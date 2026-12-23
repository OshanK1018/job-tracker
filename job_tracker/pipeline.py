from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from job_tracker.budget import SpendLedger
from job_tracker.classifier import LLMClient, classify_email
from job_tracker.clock import local_today
from job_tracker.config import Settings
from job_tracker.constants import LOGIC_VERSION, SHEET_HEADERS
from job_tracker.errors import JobTrackerError
from job_tracker.filters import build_search_query
from job_tracker.followups import (
    DraftText,
    FollowupResult,
    build_followup_prompt,
    render_followup,
    select_followups,
    sign_body,
)
from job_tracker.google_io import (
    GmailClient,
    SheetsClient,
    build_gmail_client,
    build_llm,
    build_sheets_client,
)
from job_tracker.models import Classification, EmailMessage, Status
from job_tracker.quality import ambiguous_for_model, parse_deny_domains
from job_tracker.rules import route_email
from job_tracker.sheets import application_to_row, applications_from_sheet, copy_notes_onto, merge_sheet_rows
from job_tracker.store import Store, open_store
from job_tracker.tracker import merge_applications


@dataclass
class SyncStats:
    fetched: int = 0
    messages_cached: int = 0
    messages_fetched: int = 0
    excluded: int = 0
    cached: int = 0
    classified_rules: int = 0
    classified_llm: int = 0
    classified_fallback: int = 0
    dropped_without_company: int = 0
    claude_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    applications: int = 0
    followups_due: int = 0
    classified_budget: int = 0
    budget_stopped: bool = False
    claude_unavailable: str = ""
    drops: dict[str, int] = field(default_factory=dict)
    status_counts: dict[str, int] = field(default_factory=dict)

    def estimated_usd(self) -> float:
        return (self.input_tokens / 1_000_000) * 2 + (self.output_tokens / 1_000_000) * 10


def remember_since(store: Store, since: date) -> None:
    raw = store.get_meta("earliest_since")
    if raw is None or date.fromisoformat(raw) > since:
        store.set_meta("earliest_since", since.isoformat())


def _make_ledger(store: Store, settings: Settings, command: str, today: date, sheets) -> SpendLedger:
    sheet_total = 0.0
    if sheets is not None and hasattr(sheets, "read_meta"):
        raw = str(sheets.read_meta().get("total_usd") or "0")
        try:
            sheet_total = float(raw)
        except ValueError:
            sheet_total = 0.0

    def publish(usd: float) -> None:
        if sheets is not None and hasattr(sheets, "write_meta"):
            sheets.write_meta({"total_usd": f"{usd:.6f}", "last_sync": today.isoformat()})

    return SpendLedger(
        store,
        settings,
        command=command,
        today=today,
        sheet_total=sheet_total,
        on_total=publish,
    )


def _copy_usage(stats: SyncStats, llm: LLMClient) -> None:
    usage = getattr(llm, "usage", None)
    if usage is None:
        return
    stats.claude_calls = int(getattr(usage, "calls", 0) or 0)
    stats.input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
    stats.output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
    budget = getattr(llm, "budget", None)
    if budget is not None and getattr(budget, "stopped", False):
        stats.budget_stopped = True
    reason = getattr(llm, "unavailable_reason", "") or ""
    if reason:
        stats.claude_unavailable = reason


def resolve_since(store: Store, today: date, initial_days: int, overlap_days: int) -> date:
    raw = store.get_meta("last_sync")
    if not raw:
        return today - timedelta(days=initial_days)
    return date.fromisoformat(raw) - timedelta(days=overlap_days)


def load_messages(gmail: GmailClient, store: Store, query: str) -> tuple[list[EmailMessage], int, int]:
    """Fetch mail, writing each body to sqlite before the next one is requested."""
    ordered: list[EmailMessage] = []
    cached = 0
    fetched = 0

    def consider(message: EmailMessage, from_cache: bool) -> None:
        nonlocal cached, fetched
        if from_cache:
            cached += 1
        else:
            fetched += 1
        ordered.append(message)

    collect_messages(gmail, store, query, consider)
    return ordered, cached, fetched


def collect_messages(
    gmail: GmailClient,
    store: Store,
    query: str,
    consider: Callable[[EmailMessage, bool], None],
) -> None:
    """Cached messages are handed off before any new Gmail get.

    ``consider`` runs as soon as a body is available, including after a later
    get fails. Classifications can commit before the fetch gives up.
    """
    if not hasattr(gmail, "list_message_refs"):
        for message in gmail.search(query):
            store.save_message(message)
            consider(message, False)
        return

    refs = gmail.list_message_refs(query)
    missing: list[str] = []
    for ref in refs:
        hit = store.get_message(ref["id"])
        if hit is not None and _cached_message_is_usable(store, hit):
            consider(hit, True)
        else:
            missing.append(ref["id"])

    def on_message(message: EmailMessage) -> None:
        store.save_message(message)
        consider(message, False)

    gmail.get_messages(missing, on_message=on_message)


def _publish_run_meta(sheets, store: Store, today: date) -> None:
    if sheets is None or not hasattr(sheets, "write_meta"):
        return
    current = sheets.read_meta() if hasattr(sheets, "read_meta") else {}
    try:
        sheet_total = float(current.get("total_usd") or 0)
    except ValueError:
        sheet_total = 0.0
    total = max(store.total_spend_usd(), sheet_total)
    sheets.write_meta({"total_usd": f"{total:.6f}", "last_sync": today.isoformat()})


def _retry_unlabeled(gmail, store: Store, consider, owner_email: str, denylist: set[str]) -> None:
    """Classify saved messages that still need Claude, even outside the sync window."""
    from job_tracker.quality import pre_claude_skip

    labels = store.list_classifications(LOGIC_VERSION)
    refetch: list[str] = []
    for email in store.list_messages():
        if email.id in labels:
            continue
        if pre_claude_skip(email, denylist):
            _save_skip(store, email, "denylist")
            continue
        if not email.body:
            refetch.append(email.id)
            continue
        decision = route_email(email, owner_email)
        if decision.action == "skip":
            _save_skip(store, email, decision.skip_reason or "rules")
            continue
        # Rules-only decisions are saved here too, so a backlog outside the
        # sync window does not wait on Claude.
        consider(email, True)
    if refetch and hasattr(gmail, "get_messages"):
        gmail.get_messages(refetch, on_message=lambda message: consider(message, False))


def _cached_message_is_usable(store: Store, email: EmailMessage) -> bool:
    """A header-only row is enough when its classification is already stored."""
    if getattr(store, "store_bodies", True) or email.body:
        return True
    return store.get_classification(email.id, LOGIC_VERSION) is not None


def _save_skip(store: Store, email: EmailMessage, reason: str) -> None:
    """Remember a rule skip under LOGIC_VERSION so a later run does not download it again.

    Bump LOGIC_VERSION when routing rules change. An old marker would keep
    skipping a message that the new rules should classify.
    """
    from job_tracker.models import Status

    store.save_classification(
        email.id,
        Classification(
            company=None,
            role=None,
            status=Status.APPLIED,
            confidence=0.99,
            reason=reason,
            method="rules",
            source="Email",
            is_application=False,
        ),
        LOGIC_VERSION,
    )


def _classify_one(
    email: EmailMessage,
    pairs: list[tuple[EmailMessage, object]],
    stats: SyncStats,
    *,
    store: Store,
    llm: LLMClient,
    owner_email: str,
    denylist: set[str],
) -> None:
    from job_tracker.quality import pre_claude_skip

    stats.fetched += 1
    cached = store.get_classification(email.id, LOGIC_VERSION)
    if cached is not None:
        stats.cached += 1
        if cached.is_application is False:
            stats.excluded += 1
            return
        pairs.append((email, cached))
        return
    if pre_claude_skip(email, denylist):
        _save_skip(store, email, "denylist")
        stats.excluded += 1
        return
    decision = route_email(email, owner_email)
    if decision.action == "skip":
        _save_skip(store, email, decision.skip_reason or "rules")
        stats.excluded += 1
        return
    result = classify_email(email, store=store, llm=llm, owner_email=owner_email)
    if result is None:
        stats.excluded += 1
        return
    _count_method(stats, result.method)
    if result.method == "budget" and result.is_application is not True:
        return
    pairs.append((email, result))


def _count_method(stats: SyncStats, method: str) -> None:
    if method == "rules":
        stats.classified_rules += 1
    elif method == "fallback":
        stats.classified_fallback += 1
    elif method == "budget":
        stats.classified_budget += 1
        stats.budget_stopped = True
    else:
        stats.classified_llm += 1


def note_fallback_streak(method: str, *, limit: int, streak: list[int]) -> None:
    """Raise after ``limit`` model fallbacks in a row. A real label resets the streak."""
    if method == "budget":
        return
    if method == "fallback":
        streak[0] += 1
        if limit > 0 and streak[0] >= limit:
            raise JobTrackerError(
                f"Claude returned no tool call for {streak[0]} emails in a row. "
                "The run stopped so those labels are not cached. "
                "They will be sent to Claude again on the next run. "
                "Partial sheet progress was kept. "
                "Set FALLBACK_ABORT_AFTER to change this limit."
            )
        return
    streak[0] = 0


def prepare_pairs(pairs, denylist: set[str], *, owner_email: str = "", user_name: str = ""):
    from job_tracker.quality import select_applications

    kept, _drops = select_applications(
        pairs,
        denylist,
        owner_email=owner_email,
        user_name=user_name,
    )
    return kept


def _write_progress(
    sheets,
    pairs,
    existing,
    stats: SyncStats,
    today: date,
    quiet_days: int,
    store: Store,
    *,
    denylist: set[str],
    zone,
    since: date | None,
    owner_email: str = "",
    user_name: str = "",
) -> None:
    classified = prepare_pairs(pairs, denylist, owner_email=owner_email, user_name=user_name)
    missing_company = [
        result for _email, result in pairs if result is not None and not (result.company or "").strip()
    ]
    stats.dropped_without_company = len(missing_company)
    applications = merge_applications(classified, zone=zone, since=since)  # type: ignore[arg-type]
    stats.applications = len(applications)
    for app in applications:
        if app.contact_email:
            store.save_contact(app.key, app.contact_email)
    sheets.write_rows(merge_sheet_rows(existing, applications, today, quiet_days))


def build_sheet_update(
    messages: list[EmailMessage],
    existing_rows: list[list[str]],
    *,
    store: Store,
    llm: LLMClient,
    today: date,
    owner_email: str = "",
    quiet_days: int = 10,
) -> tuple[list[list[str]], SyncStats]:
    stats = SyncStats(fetched=len(messages))
    classified: list[tuple[EmailMessage, object]] = []
    for email in messages:
        cached = store.get_classification(email.id, LOGIC_VERSION)
        if cached is not None:
            stats.cached += 1
            classified.append((email, cached))
            continue
        decision = route_email(email, owner_email)
        if decision.action == "skip":
            _save_skip(store, email, decision.skip_reason or "rules")
            stats.excluded += 1
            continue
        from job_tracker.quality import pre_claude_skip

        if pre_claude_skip(email, parse_deny_domains("")):
            _save_skip(store, email, "denylist")
            stats.excluded += 1
            continue
        result = classify_email(email, store=store, llm=llm, owner_email=owner_email)
        if result is None or (result.method == "budget" and result.is_application is not True):
            stats.excluded += 1
            if result is not None:
                _count_method(stats, result.method)
            continue
        _count_method(stats, result.method)
        classified.append((email, result))

    pairs = [(email, result) for email, result in classified if result is not None]
    stats.dropped_without_company = sum(1 for _email, result in pairs if not (result.company or "").strip())
    applications = merge_applications(prepare_pairs(pairs, set()))  # type: ignore[arg-type]
    stats.applications = len(applications)
    for app in applications:
        if app.contact_email:
            store.save_contact(app.key, app.contact_email)
    rows = merge_sheet_rows(existing_rows, applications, today, quiet_days)
    return rows, stats


def run_backfill(
    settings: Settings,
    since: date,
    *,
    today: date | None = None,
    gmail: GmailClient | None = None,
    sheets: SheetsClient | None = None,
    llm: LLMClient | None = None,
    store: Store | None = None,
) -> SyncStats:
    return _run(
        settings,
        since,
        today=today,
        gmail=gmail,
        sheets=sheets,
        llm=llm,
        store=store,
        command="backfill",
    )


def run_sync(
    settings: Settings,
    *,
    today: date | None = None,
    gmail: GmailClient | None = None,
    sheets: SheetsClient | None = None,
    llm: LLMClient | None = None,
    store: Store | None = None,
) -> SyncStats:
    today = today or local_today(settings)
    own_store = store is None
    store = store or open_store(settings)
    try:
        since = resolve_since(
            store,
            today,
            settings.initial_sync_days,
            settings.sync_overlap_days,
        )
        return _run(
            settings,
            since,
            today=today,
            gmail=gmail,
            sheets=sheets,
            llm=llm,
            store=store,
            close_store=False,
            command="sync",
        )
    finally:
        if own_store:
            store.close()


def run_followups(
    settings: Settings,
    *,
    dry_run: bool,
    today: date | None = None,
    gmail: GmailClient | None = None,
    sheets: SheetsClient | None = None,
    llm: LLMClient | None = None,
    store: Store | None = None,
    limit: int = 10,
    with_text: bool = False,
) -> list[FollowupResult]:
    today = today or local_today(settings)
    own_store = store is None
    store = store or open_store(settings)
    try:
        call_model = (not dry_run) or with_text
        if sheets is None or (gmail is None and not dry_run):
            settings.require_for_followups(dry_run=dry_run and not with_text)
        sheets = sheets or build_sheets_client(settings)
        if call_model and llm is None and settings.anthropic_api_key:
            llm = build_llm(settings, _make_ledger(store, settings, "followups", today, sheets))
        elif not call_model:
            llm = None
        rows = sheets.read_rows()
        due = select_followups(
            applications_from_sheet(rows),
            today,
            store.followup_dates(),
            settings.followup_quiet_days,
            settings.followup_redraft_days,
            limit=limit,
            max_age_days=settings.followup_max_age_days,
        )
        results: list[FollowupResult] = []
        for app in due:
            contact = store.get_contact(app.key) or app.contact_email
            thread_id = app.thread_id
            if thread_id and (gmail is not None or not dry_run):
                if gmail is None:
                    gmail = build_gmail_client(settings)
            contact, rfc_message_id = _recipient_for_draft(
                app,
                contact,
                gmail,
                settings.owner_email,
                store,
                settings.relay_domains,
            )
            if not contact:
                results.append(_followup_row(app, today, dry_run=dry_run, skipped="no_address"))
                continue
            text = _draft_text(app, today, llm, settings.user_name)
            draft_id = ""
            if not dry_run:
                if gmail is None:
                    gmail = build_gmail_client(settings)
                draft_id = gmail.create_draft(
                    to=contact,
                    subject=text.subject,
                    body=text.body,
                    thread_id=thread_id,
                    message_id=rfc_message_id,
                )
                store.save_followup(app.key, today, draft_id)
            results.append(
                _followup_row(
                    app,
                    today,
                    dry_run=dry_run,
                    subject=text.subject,
                    body=text.body,
                    draft_id=draft_id,
                )
            )
        return results
    finally:
        if own_store:
            store.close()


def _recipient_for_draft(
    app,
    contact: str,
    gmail,
    owner_email: str,
    store: Store | None = None,
    relay_domains: str = "",
) -> tuple[str, str]:
    from job_tracker.followups import (
        _usable_address,
        cached_messages_as_metadata,
        choose_reply_target,
    )
    from job_tracker.mail import split_address
    from job_tracker.quality import is_relay_domain

    def relay(domain: str) -> bool:
        return is_relay_domain(domain, relay_domains)

    rfc_id = ""
    found = ""
    if app.thread_id and gmail is not None and hasattr(gmail, "thread_reply_target"):
        found, rfc_id = gmail.thread_reply_target(app.thread_id, owner_email, relay_domains)
    elif app.thread_id and gmail is not None and hasattr(gmail, "thread_metadata"):
        found, rfc_id = choose_reply_target(
            gmail.thread_metadata(app.thread_id),
            owner_email,
            relay_domains,
        )
    elif app.thread_id and store is not None:
        cached = store.messages_for_thread(app.thread_id)
        found, rfc_id = choose_reply_target(
            cached_messages_as_metadata(cached),
            owner_email,
            relay_domains,
        )
    # A stored noreply or relay address must not hide a real address in the thread.
    usable = _usable_address(contact, owner_email, split_address, relay)
    if not usable:
        usable = _usable_address(found, owner_email, split_address, relay)
    return usable, rfc_id


def _followup_row(
    app,
    today: date,
    *,
    dry_run: bool,
    subject: str = "",
    body: str = "",
    draft_id: str = "",
    skipped: str = "",
) -> FollowupResult:
    days = (today - app.last_update).days if app.last_update else 0
    applied = app.date_applied.isoformat() if app.date_applied else ""
    return FollowupResult(
        company=app.company,
        role=app.role,
        days=days,
        subject=subject,
        body=body,
        draft_id=draft_id,
        dry_run=dry_run,
        app_key=app.key,
        date_applied=applied,
        skipped=skipped,
    )


def followup_tab_rows(results: list[FollowupResult]) -> list[list[str]]:
    rows = [["Company", "Role", "Date applied", "Days quiet", "Draft created"]]
    for item in results:
        created = "n" if item.skipped or item.dry_run or not item.draft_id else "y"
        rows.append([item.company, item.role, item.date_applied, str(item.days), created])
    return rows


def _draft_text(app, today: date, llm: LLMClient | None, user_name: str) -> DraftText:
    if llm is None:
        return render_followup(app, user_name)
    subject, body = llm.write_followup(build_followup_prompt(app, today, user_name))
    return DraftText(subject=subject, body=sign_body(body, user_name))


def _run(
    settings: Settings,
    since: date,
    *,
    today: date | None,
    gmail: GmailClient | None,
    sheets: SheetsClient | None,
    llm: LLMClient | None,
    store: Store | None,
    close_store: bool = True,
    command: str = "sync",
) -> SyncStats:
    today = today or local_today(settings)
    own_store = store is None
    store = store or open_store(settings)
    try:
        if gmail is None or sheets is None or llm is None:
            settings.require_for_sync()
        gmail = gmail or build_gmail_client(settings)
        sheets = sheets or build_sheets_client(settings)
        llm = llm or build_llm(settings, _make_ledger(store, settings, command, today, sheets))
        sheets.ensure_tab()
        remember_since(store, since)
        denylist = parse_deny_domains(settings.deny_domains)
        zone = ZoneInfo(settings.timezone)
        pairs: list[tuple[EmailMessage, object]] = []
        stats = SyncStats()
        existing = sheets.read_rows()
        fallback_streak = [0]
        seen: set[str] = set()

        def consider(email: EmailMessage, from_cache: bool) -> None:
            if email.id in seen:
                return
            seen.add(email.id)
            if from_cache:
                stats.messages_cached += 1
            else:
                stats.messages_fetched += 1
            before = len(pairs)
            _classify_one(
                email,
                pairs,
                stats,
                store=store,
                llm=llm,
                owner_email=settings.owner_email,
                denylist=denylist,
            )
            if len(pairs) == before:
                return
            if getattr(llm, "unavailable", False):
                return
            note_fallback_streak(
                pairs[-1][1].method,
                limit=settings.fallback_abort_after,
                streak=fallback_streak,
            )

        try:
            _retry_unlabeled(gmail, store, consider, settings.owner_email, denylist)
            collect_messages(gmail, store, build_search_query(since), consider)
        except Exception as fetch_error:
            try:
                _write_progress(
                    sheets,
                    pairs,
                    existing,
                    stats,
                    today,
                    settings.followup_quiet_days,
                    store,
                    denylist=denylist,
                    zone=zone,
                    since=since,
                    owner_email=settings.owner_email,
                    user_name=settings.user_name,
                )
            except Exception as write_error:
                fetch_error.add_note(
                    "Saving partial progress to the sheet also failed: "
                    f"{type(write_error).__name__}: {write_error}"
                )
            raise
        _write_progress(
            sheets,
            pairs,
            existing,
            stats,
            today,
            settings.followup_quiet_days,
            store,
            denylist=denylist,
            zone=zone,
            since=since,
            owner_email=settings.owner_email,
            user_name=settings.user_name,
        )
        _copy_usage(stats, llm)
        if not stats.budget_stopped:
            store.set_meta("last_sync", today.isoformat())
        _publish_run_meta(sheets, store, today)
        return stats
    finally:
        if own_store and close_store:
            store.close()


def partition_cached(
    store: Store,
    denylist: set[str],
    *,
    owner_email: str = "",
    user_name: str = "",
) -> tuple[list[tuple[EmailMessage, Classification]], dict[str, int]]:
    from job_tracker.quality import select_applications

    labels = store.list_classifications(LOGIC_VERSION)
    raw: list[tuple[EmailMessage, Classification]] = []
    drops: dict[str, int] = {}
    for email in store.list_messages():
        label = labels.get(email.id)
        if label is None:
            drops["no_classification"] = drops.get("no_classification", 0) + 1
            continue
        raw.append((email, label))
    kept, reasons = select_applications(
        raw,
        denylist,
        owner_email=owner_email,
        user_name=user_name,
    )
    for reason, count in reasons.items():
        drops[reason] = drops.get(reason, 0) + count
    return kept, drops


def run_rebuild(
    settings: Settings,
    *,
    since: date | None = None,
    today: date | None = None,
    sheets: SheetsClient | None = None,
    store: Store | None = None,
    dry_run: bool = False,
    replace: bool = False,
) -> SyncStats:
    """Rewrite the sheet from sqlite. Does not call Claude."""
    today = today or local_today(settings)
    own_store = store is None
    store = store or open_store(settings)
    try:
        if since is None:
            raw = store.get_meta("earliest_since")
            since = date.fromisoformat(raw) if raw else None
        denylist = parse_deny_domains(settings.deny_domains)
        owner_email = settings.owner_email
        if sheets is None and not dry_run and not owner_email:
            owner_email = _profile_email(settings) or owner_email
        pairs, drops = partition_cached(
            store,
            denylist,
            owner_email=owner_email,
            user_name=settings.user_name,
        )
        apps = merge_applications(pairs, zone=ZoneInfo(settings.timezone), since=since)
        stats = _rebuild_stats(apps, today, settings.followup_quiet_days, drops)
        if dry_run:
            return stats
        if sheets is None:
            settings.require_google_files()
            if not settings.sheet_id:
                raise JobTrackerError("Missing environment variable: SHEET_ID")
            sheets = build_sheets_client(settings)
        sheets.ensure_tab()
        existing = sheets.read_rows()
        copy_notes_onto(apps, existing)
        body = [application_to_row(app, today, settings.followup_quiet_days) for app in apps]
        manual = _unmatched_rows(
            existing,
            apps,
            today,
            settings.followup_quiet_days,
            replace=replace,
        )
        header = list(SHEET_HEADERS)
        if replace:
            header.append("Manual")
            body = [_with_manual_cell(row) for row in body]
            manual = [_with_manual_cell(row) for row in manual]
        sheets.write_rows([header, *body, *manual])
        return stats
    finally:
        if own_store:
            store.close()


def _profile_email(settings: Settings) -> str:
    try:
        profile = build_gmail_client(settings).get_profile()
    except Exception:
        return ""
    return str(profile.get("emailAddress") or "")


def _rebuild_stats(apps, today: date, quiet_days: int, drops: dict[str, int]) -> SyncStats:
    from job_tracker.sheets import follow_up_due

    stats = SyncStats(applications=len(apps), claude_calls=0)
    stats.drops = drops
    counts = {"applied": 0, "rejected": 0, "interview": 0, "needs_action": 0}
    due = 0
    for app in apps:
        counts[app.status.value] = counts.get(app.status.value, 0) + 1
        if follow_up_due(app.status, app.last_update, today, quiet_days) == "yes":
            due += 1
    stats.status_counts = counts
    stats.followups_due = due
    return stats


def _unmatched_rows(
    existing,
    apps,
    today: date,
    quiet_days: int,
    *,
    replace: bool = False,
) -> list[list[str]]:
    from job_tracker.normalize import normalize_company, roles_similar
    from job_tracker.sheets import row_to_application

    rows = []
    for row in existing[1:] if existing else []:
        parsed = row_to_application(row)
        if parsed is None:
            continue
        if _matches_application(parsed, apps, normalize_company, roles_similar):
            continue
        if replace and not _keep_manual_row(parsed):
            continue
        rows.append(application_to_row(parsed, today, quiet_days))
    return rows


def _with_manual_cell(row: list[str]) -> list[str]:
    if len(row) >= len(SHEET_HEADERS) + 1:
        return row
    return [*row, ""]


def _keep_manual_row(parsed) -> bool:
    if (parsed.notes or "").strip():
        return True
    marker = (parsed.manual or "").strip().lower()
    return marker in {"1", "true", "yes", "y", "manual", "x"}


def _matches_application(old, apps, normalize_company, roles_similar) -> bool:
    for app in apps:
        if normalize_company(old.company) != normalize_company(app.company):
            continue
        if not old.role or not app.role or roles_similar(old.role, app.role, old.company):
            return True
    return False


def ambiguous_messages(
    store: Store,
    denylist: set[str],
    *,
    owner_email: str = "",
) -> list[tuple[EmailMessage, Classification | None]]:
    from job_tracker.quality import pre_claude_skip

    labels = store.list_classifications(LOGIC_VERSION)
    found: list[tuple[EmailMessage, Classification | None]] = []
    for email in store.list_messages():
        label = labels.get(email.id)
        if label is None:
            if not email.body or pre_claude_skip(email, denylist):
                continue
            decision = route_email(email, owner_email)
            if decision.action == "llm":
                found.append((email, None))
            continue
        if ambiguous_for_model(email, label, denylist):
            found.append((email, label))
    return found


def estimate_ambiguous_spend(
    count: int,
    *,
    model: str,
    input_rate: float,
    output_rate: float,
) -> tuple[int, int, float]:
    """Rough per-call size: a truncated body plus a short tool response. Not a quote."""
    from job_tracker.budget import price_usd

    input_tokens = count * 1500
    output_tokens = count * 200
    usd = price_usd(input_tokens, output_tokens, input_rate, output_rate)
    return input_tokens, output_tokens, usd


def run_daily(
    settings: Settings,
    *,
    limit: int = 10,
    today: date | None = None,
    gmail: GmailClient | None = None,
    sheets: SheetsClient | None = None,
    llm: LLMClient | None = None,
    store: Store | None = None,
) -> tuple[SyncStats, list[FollowupResult]]:
    """Incremental sync, then a limited follow-up pass, then today's quiet list."""
    today = today or local_today(settings)
    own_store = store is None
    store = store or open_store(settings)
    try:
        stats = run_sync(
            settings,
            today=today,
            gmail=gmail,
            sheets=sheets,
            llm=llm,
            store=store,
        )
        if stats.budget_stopped:
            writer = sheets or build_sheets_client(settings)
            writer.write_tab("Follow-ups", followup_tab_rows([]))
            return stats, []
        results = run_followups(
            settings,
            dry_run=False,
            today=today,
            gmail=gmail,
            sheets=sheets,
            llm=llm,
            store=store,
            limit=limit,
        )
        writer = sheets or build_sheets_client(settings)
        writer.write_tab("Follow-ups", followup_tab_rows(results))
        return stats, results
    finally:
        if own_store:
            store.close()


def _weaker_than_existing(label: Classification | None, decided: Classification) -> bool:
    """A Claude rejection or interview must not be replaced by a weaker status."""
    if label is None or label.method != "llm":
        return False
    if label.status not in {Status.REJECTED, Status.INTERVIEW}:
        return False
    if decided.is_application is False:
        return True
    return decided.status not in {Status.REJECTED, Status.INTERVIEW}


def _classify_rules_only(store: Store, settings: Settings, pending, stats: SyncStats) -> SyncStats:
    """Label only the pending queue. Existing confident labels are left alone."""
    from job_tracker.filters import exclusion_reason
    from job_tracker.models import Status
    from job_tracker.quality import pre_claude_skip
    from job_tracker.rules import decide_without_model

    denylist = parse_deny_domains(settings.deny_domains)
    pending_ids = {email.id for email, _label in pending}
    labels = store.list_classifications(LOGIC_VERSION)
    # Unlabeled mail that the rules can now decide is part of the backlog even
    # when it is no longer in the Claude estimate. Rules labels and skip
    # markers are rechecked so a later rules fix can replace them.
    candidates: list[tuple[EmailMessage, Classification | None]] = list(pending)
    seen = set(pending_ids)
    for email in store.list_messages():
        if email.id in seen or not email.body:
            continue
        label = labels.get(email.id)
        if label is None or label.method == "rules":
            candidates.append((email, label))
            seen.add(email.id)

    thread_company: dict[str, str] = {}
    thread_role: dict[str, str] = {}
    for email in store.list_messages():
        label = labels.get(email.id)
        if not email.thread_id or label is None or not label.company:
            continue
        if label.is_application is False:
            continue
        thread_company.setdefault(email.thread_id, label.company)
        if label.role:
            thread_role.setdefault(email.thread_id, label.role)

    undecided: list[tuple[EmailMessage, Classification | None]] = []
    for email, label in candidates:
        excluded, _why = exclusion_reason(email)
        blocked = bool(excluded or pre_claude_skip(email, denylist))
        if blocked:
            # Denylist and exclusion skips stay excluded. Do not rewrite them.
            if label is None:
                _save_skip(store, email, "denylist")
                stats.excluded += 1
            continue
        locked = label is not None and label.method == "llm"
        if locked and label.is_application is True:
            continue
        if locked and label.status in {Status.REJECTED, Status.INTERVIEW}:
            # Keep the Claude decision. Rules may fill a missing company only
            # when they agree on the same status.
            decision = decide_without_model(
                email,
                settings.owner_email,
                thread_company.get(email.thread_id),
                thread_role.get(email.thread_id),
            )
            if (
                decision.action == "rules"
                and decision.classification is not None
                and decision.classification.status == label.status
                and not label.company
                and decision.classification.company
            ):
                store.save_classification(
                    email.id,
                    label.model_copy(update={"company": decision.classification.company}),
                    LOGIC_VERSION,
                )
            continue
        if locked and label.company and label.is_application is not False:
            continue
        decision = decide_without_model(
            email,
            settings.owner_email,
            thread_company.get(email.thread_id),
            thread_role.get(email.thread_id),
        )
        if decision.action == "rules" and decision.classification is not None:
            if _weaker_than_existing(label, decision.classification):
                stats.classified_fallback += 1
                continue
            decided = decision.classification
            if label is not None and label.role and not decided.role:
                decided = decided.model_copy(update={"role": label.role})
            store.save_classification(email.id, decided, LOGIC_VERSION)
            stats.classified_rules += 1
            if email.thread_id and decided.company:
                thread_company.setdefault(email.thread_id, decided.company)
                if decided.role:
                    thread_role.setdefault(email.thread_id, decided.role)
            continue
        if decision.action == "skip" and (label is None or label.method == "rules"):
            _save_skip(store, email, decision.skip_reason or "rules")
            stats.excluded += 1
            continue
        undecided.append((email, label))
        stats.classified_fallback += 1

    for email, label in undecided:
        company = thread_company.get(email.thread_id)
        if not company:
            continue
        decision = decide_without_model(
            email,
            settings.owner_email,
            company,
            thread_role.get(email.thread_id),
        )
        if decision.action != "rules" or decision.classification is None:
            continue
        if _weaker_than_existing(label, decision.classification):
            continue
        store.save_classification(email.id, decision.classification, LOGIC_VERSION)
        stats.classified_rules += 1
        stats.classified_fallback = max(0, stats.classified_fallback - 1)
    return stats


def run_classify_ambiguous(
    settings: Settings,
    *,
    yes: bool,
    rules_only: bool = False,
    store: Store | None = None,
) -> SyncStats:
    own_store = store is None
    store = store or open_store(settings)
    try:
        denylist = parse_deny_domains(settings.deny_domains)
        pending = ambiguous_messages(store, denylist, owner_email=settings.owner_email)
        stats = SyncStats()
        if rules_only:
            return _classify_rules_only(store, settings, pending, stats)
        if not yes:
            return stats
        if not settings.anthropic_api_key:
            raise JobTrackerError("Missing environment variable: ANTHROPIC_API_KEY")
        llm = build_llm(
            settings,
            _make_ledger(store, settings, "classify-ambiguous", local_today(settings), None),
        )
        for email, _label in pending:
            classify_email(email, store=store, llm=llm, owner_email=settings.owner_email, ignore_cache=True)
        _copy_usage(stats, llm)
        return stats
    finally:
        if own_store:
            store.close()
