from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from zoneinfo import ZoneInfo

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
)
from job_tracker.google_io import (
    GmailClient,
    SheetsClient,
    build_gmail_client,
    build_llm,
    build_sheets_client,
)
from job_tracker.models import Classification, EmailMessage
from job_tracker.quality import ambiguous_for_model, is_non_job, parse_deny_domains
from job_tracker.rules import route_email
from job_tracker.sheets import application_to_row, applications_from_sheet, copy_notes_onto, merge_sheet_rows
from job_tracker.store import Store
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
    drops: dict[str, int] = field(default_factory=dict)
    status_counts: dict[str, int] = field(default_factory=dict)

    def estimated_usd(self) -> float:
        return (self.input_tokens / 1_000_000) * 2 + (self.output_tokens / 1_000_000) * 10


def remember_since(store: Store, since: date) -> None:
    raw = store.get_meta("earliest_since")
    if raw is None or date.fromisoformat(raw) > since:
        store.set_meta("earliest_since", since.isoformat())


def _copy_usage(stats: SyncStats, llm: LLMClient) -> None:
    usage = getattr(llm, "usage", None)
    if usage is None:
        return
    stats.claude_calls = int(getattr(usage, "calls", 0) or 0)
    stats.input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
    stats.output_tokens = int(getattr(usage, "output_tokens", 0) or 0)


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
        if hit is not None:
            consider(hit, True)
        else:
            missing.append(ref["id"])

    def on_message(message: EmailMessage) -> None:
        store.save_message(message)
        consider(message, False)

    gmail.get_messages(missing, on_message=on_message)


def _classify_one(
    email: EmailMessage,
    pairs: list[tuple[EmailMessage, object]],
    stats: SyncStats,
    *,
    store: Store,
    llm: LLMClient,
    owner_email: str,
) -> None:
    stats.fetched += 1
    cached = store.get_classification(email.id, LOGIC_VERSION)
    if cached is not None:
        stats.cached += 1
        pairs.append((email, cached))
        return
    decision = route_email(email, owner_email)
    if decision.action == "skip":
        stats.excluded += 1
        return
    result = classify_email(email, store=store, llm=llm, owner_email=owner_email)
    if result is None:
        stats.excluded += 1
        return
    _count_method(stats, result.method)
    pairs.append((email, result))


def _count_method(stats: SyncStats, method: str) -> None:
    if method == "rules":
        stats.classified_rules += 1
    elif method == "fallback":
        stats.classified_fallback += 1
    else:
        stats.classified_llm += 1


def note_fallback_streak(method: str, *, limit: int, streak: list[int]) -> None:
    """Raise after ``limit`` model fallbacks in a row. A real label resets the streak."""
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
    from job_tracker.quality import resolve_company_and_source, sanitize_role

    prepared = []
    for email, result in pairs:
        if result is None or is_non_job(
            email, result, denylist, owner_email=owner_email, user_name=user_name
        ):
            continue
        company, source = resolve_company_and_source(
            email,
            result.company,
            result.source,
            user_name=user_name,
            owner_email=owner_email,
        )
        if not company:
            continue
        role = sanitize_role(result.role)
        prepared.append(
            (email, result.model_copy(update={"company": company, "source": source, "role": role}))
        )
    return prepared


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
            stats.excluded += 1
            continue
        result = classify_email(email, store=store, llm=llm, owner_email=owner_email)
        if result is None:
            stats.excluded += 1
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
    return _run(settings, since, today=today, gmail=gmail, sheets=sheets, llm=llm, store=store)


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
    store = store or Store(settings.database_path)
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
) -> list[FollowupResult]:
    today = today or local_today(settings)
    own_store = store is None
    store = store or Store(settings.database_path)
    try:
        if sheets is None or (gmail is None and not dry_run):
            settings.require_for_followups(dry_run=dry_run)
        sheets = sheets or build_sheets_client(settings)
        if llm is None and settings.anthropic_api_key:
            llm = build_llm(settings)
        rows = sheets.read_rows()
        due = select_followups(
            applications_from_sheet(rows),
            today,
            store.followup_dates(),
            settings.followup_quiet_days,
            settings.followup_redraft_days,
        )
        results: list[FollowupResult] = []
        for app in due:
            text = _draft_text(app, today, llm)
            contact = store.get_contact(app.key)
            draft_id = ""
            if not dry_run:
                if gmail is None:
                    gmail = build_gmail_client(settings)
                draft_id = gmail.create_draft(to=contact, subject=text.subject, body=text.body)
                store.save_followup(app.key, today, draft_id)
            days = (today - app.last_update).days if app.last_update else 0
            results.append(
                FollowupResult(
                    company=app.company,
                    role=app.role,
                    days=days,
                    subject=text.subject,
                    body=text.body,
                    draft_id=draft_id,
                    dry_run=dry_run,
                    app_key=app.key,
                )
            )
        return results
    finally:
        if own_store:
            store.close()


def _draft_text(app, today: date, llm: LLMClient | None) -> DraftText:
    if llm is None:
        return render_followup(app)
    subject, body = llm.write_followup(build_followup_prompt(app, today))
    return DraftText(subject=subject, body=body)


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
) -> SyncStats:
    today = today or local_today(settings)
    own_store = store is None
    store = store or Store(settings.database_path)
    try:
        if gmail is None or sheets is None or llm is None:
            settings.require_for_sync()
        gmail = gmail or build_gmail_client(settings)
        sheets = sheets or build_sheets_client(settings)
        llm = llm or build_llm(settings)
        sheets.ensure_tab()
        remember_since(store, since)
        denylist = parse_deny_domains(settings.deny_domains)
        zone = ZoneInfo(settings.timezone)
        pairs: list[tuple[EmailMessage, object]] = []
        stats = SyncStats()
        existing = sheets.read_rows()
        fallback_streak = [0]

        def consider(email: EmailMessage, from_cache: bool) -> None:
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
            )
            if len(pairs) == before:
                return
            note_fallback_streak(
                pairs[-1][1].method,
                limit=settings.fallback_abort_after,
                streak=fallback_streak,
            )

        try:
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
        store.set_meta("last_sync", today.isoformat())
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
    from job_tracker.quality import resolve_company_and_source, sanitize_role

    labels = store.list_classifications(LOGIC_VERSION)
    pairs: list[tuple[EmailMessage, Classification]] = []
    drops: dict[str, int] = {}
    for email in store.list_messages():
        label = labels.get(email.id)
        if label is None:
            drops["no_classification"] = drops.get("no_classification", 0) + 1
            continue
        reason = is_non_job(email, label, denylist, owner_email=owner_email, user_name=user_name)
        if reason:
            drops[reason] = drops.get(reason, 0) + 1
            continue
        company, source = resolve_company_and_source(
            email,
            label.company,
            label.source,
            user_name=user_name,
            owner_email=owner_email,
        )
        if not company:
            drops["no_company"] = drops.get("no_company", 0) + 1
            continue
        role = sanitize_role(label.role)
        pairs.append((email, label.model_copy(update={"company": company, "source": source, "role": role})))
    return pairs, drops


def run_rebuild(
    settings: Settings,
    *,
    since: date | None = None,
    today: date | None = None,
    sheets: SheetsClient | None = None,
    store: Store | None = None,
    dry_run: bool = False,
) -> SyncStats:
    """Rewrite the sheet from sqlite. Does not call Claude."""
    today = today or local_today(settings)
    own_store = store is None
    store = store or Store(settings.database_path)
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
        manual = _unmatched_rows(existing, apps, today, settings.followup_quiet_days)
        sheets.write_rows([list(SHEET_HEADERS), *body, *manual])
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


def _unmatched_rows(existing, apps, today: date, quiet_days: int) -> list[list[str]]:
    from job_tracker.normalize import normalize_company, roles_similar
    from job_tracker.sheets import row_to_application

    rows = []
    for row in existing[1:] if existing else []:
        parsed = row_to_application(row)
        if parsed is None:
            continue
        if _matches_application(parsed, apps, normalize_company, roles_similar):
            continue
        rows.append(application_to_row(parsed, today, quiet_days))
    return rows


def _matches_application(old, apps, normalize_company, roles_similar) -> bool:
    for app in apps:
        if normalize_company(old.company) != normalize_company(app.company):
            continue
        if not old.role or not app.role or roles_similar(old.role, app.role):
            return True
    return False


def ambiguous_messages(store: Store, denylist: set[str]) -> list[tuple[EmailMessage, Classification]]:
    labels = store.list_classifications(LOGIC_VERSION)
    found = []
    for email in store.list_messages():
        label = labels.get(email.id)
        if label is not None and ambiguous_for_model(email, label, denylist):
            found.append((email, label))
    return found


def estimate_ambiguous_spend(count: int) -> tuple[int, int, float]:
    """Rough per-call size: a truncated body plus a short tool response. Not a quote."""
    input_tokens = count * 1500
    output_tokens = count * 200
    usd = (input_tokens / 1_000_000) * 2 + (output_tokens / 1_000_000) * 10
    return input_tokens, output_tokens, usd


def run_classify_ambiguous(settings: Settings, *, yes: bool, store: Store | None = None) -> SyncStats:
    own_store = store is None
    store = store or Store(settings.database_path)
    try:
        denylist = parse_deny_domains(settings.deny_domains)
        pending = ambiguous_messages(store, denylist)
        stats = SyncStats()
        if not yes:
            return stats
        if not settings.anthropic_api_key:
            raise JobTrackerError("Missing environment variable: ANTHROPIC_API_KEY")
        llm = build_llm(settings)
        for email, _label in pending:
            classify_email(email, store=store, llm=llm, owner_email=settings.owner_email, ignore_cache=True)
        _copy_usage(stats, llm)
        return stats
    finally:
        if own_store:
            store.close()
