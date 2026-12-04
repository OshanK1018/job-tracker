from dataclasses import dataclass
from datetime import date, timedelta

from job_tracker.classifier import LLMClient, classify_email
from job_tracker.clock import local_today
from job_tracker.config import Settings
from job_tracker.constants import LOGIC_VERSION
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
from job_tracker.models import EmailMessage
from job_tracker.rules import route_email
from job_tracker.sheets import applications_from_sheet, merge_sheet_rows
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
    dropped_without_company: int = 0
    applications: int = 0


def resolve_since(store: Store, today: date, initial_days: int, overlap_days: int) -> date:
    raw = store.get_meta("last_sync")
    if not raw:
        return today - timedelta(days=initial_days)
    return date.fromisoformat(raw) - timedelta(days=overlap_days)


def load_messages(gmail: GmailClient, store: Store, query: str) -> tuple[list[EmailMessage], int, int]:
    """Fetch mail, writing each body to sqlite before the next one is requested.

    A rerun uses the saved body and does not call Gmail get again. Classifications
    are stored separately, one message at a time, inside ``classify_email``.
    """
    if not hasattr(gmail, "list_message_refs"):
        messages = gmail.search(query)
        for message in messages:
            store.save_message(message)
        return messages, 0, len(messages)

    refs = gmail.list_message_refs(query)
    by_id: dict[str, EmailMessage] = {}
    missing: list[str] = []
    cached = 0
    for ref in refs:
        hit = store.get_message(ref["id"])
        if hit is not None:
            by_id[ref["id"]] = hit
            cached += 1
        else:
            missing.append(ref["id"])
    fetched = gmail.get_messages(missing, on_message=store.save_message)
    for message in fetched:
        by_id[message.id] = message
    ordered = [by_id[ref["id"]] for ref in refs if ref["id"] in by_id]
    return ordered, cached, len(fetched)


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
        if result.method == "rules":
            stats.classified_rules += 1
        else:
            stats.classified_llm += 1
        classified.append((email, result))

    pairs = [(email, result) for email, result in classified if result is not None]
    stats.dropped_without_company = sum(1 for _email, result in pairs if not (result.company or "").strip())
    applications = merge_applications(pairs)  # type: ignore[arg-type]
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
        messages, cached_count, fetched_count = load_messages(gmail, store, build_search_query(since))
        updated, stats = build_sheet_update(
            messages,
            sheets.read_rows(),
            store=store,
            llm=llm,
            today=today,
            owner_email=settings.owner_email,
            quiet_days=settings.followup_quiet_days,
        )
        stats.messages_cached = cached_count
        stats.messages_fetched = fetched_count
        sheets.write_rows(updated)
        store.set_meta("last_sync", today.isoformat())
        return stats
    finally:
        if own_store and close_store:
            store.close()
