from datetime import UTC, date, datetime

from job_tracker.constants import SHEET_HEADERS
from job_tracker.errors import SheetFormatError
from job_tracker.models import Application, Status
from job_tracker.normalize import application_key, normalize_company, normalize_role
from job_tracker.parsing import thread_id_from_link


def sanitize_cell(value: str) -> str:
    if value and value[0] in "=-+@":
        return "'" + value
    return value


def unsanitize_cell(value: str) -> str:
    if value.startswith("'") and len(value) > 1 and value[1] in "=-+@":
        return value[1:]
    return value


def follow_up_due(status: Status, last_update: date | None, today: date, quiet_days: int) -> str:
    if status != Status.APPLIED or last_update is None:
        return "no"
    if (today - last_update).days >= quiet_days:
        return "yes"
    return "no"


def application_to_row(app: Application, today: date, quiet_days: int = 10) -> list[str]:
    days = ""
    if app.last_update is not None:
        days = str((today - app.last_update).days)
    values = [
        app.company,
        app.role,
        app.source,
        app.date_applied.isoformat() if app.date_applied else "",
        app.last_update.isoformat() if app.last_update else "",
        app.status.value,
        days,
        follow_up_due(app.status, app.last_update, today, quiet_days),
        app.gmail_link,
        app.notes,
    ]
    if app.manual:
        values.append(app.manual)
    return [sanitize_cell(value) for value in values]


def copy_notes_onto(applications: list[Application], existing: list[list[str]]) -> None:
    """Keep Notes. A blank-role note attaches to the most recent row only."""
    from job_tracker.normalize import normalize_company, roles_similar

    previous = []
    for row in existing[1:] if existing else []:
        parsed = row_to_application(row)
        if parsed is not None and parsed.notes.strip():
            previous.append(parsed)
    for old in previous:
        candidates = []
        for app in applications:
            if normalize_company(old.company) != normalize_company(app.company):
                continue
            if old.role and app.role and not roles_similar(old.role, app.role, old.company):
                continue
            candidates.append(app)
        if not candidates:
            continue
        target = max(candidates, key=lambda app: app.last_update or date.min)
        if old.notes not in target.notes:
            target.notes = f"{target.notes} | {old.notes}".strip(" |")


def row_to_application(row: list[str]) -> Application | None:
    cells = [unsanitize_cell(cell) for cell in list(row) + [""] * 10]
    if not any(cell.strip() for cell in cells[:10]):
        return None
    company = cells[0].strip()
    if not company:
        return None
    role = cells[1].strip()
    source = cells[2].strip() or "Email"
    applied = _parse_date(cells[3])
    updated = _parse_date(cells[4])
    try:
        status = Status(cells[5].strip().lower())
    except ValueError:
        status = Status.NEEDS_ACTION
    link = cells[8].strip()
    thread_id = thread_id_from_link(link)
    updated_ts = None
    if updated is not None:
        updated_ts = datetime.combine(updated, datetime.min.time(), tzinfo=UTC)
    return Application(
        company=company,
        role=role,
        source=source,
        date_applied=applied,
        last_update=updated,
        last_update_ts=updated_ts,
        status=status,
        gmail_link=link,
        notes=cells[9],
        manual=cells[10].strip() if len(cells) > 10 else "",
        thread_id=thread_id,
        thread_ids=[thread_id] if thread_id else [],
        key=application_key(company, role, thread_id),
    )


def applications_from_sheet(rows: list[list[str]]) -> list[Application]:
    if not rows:
        return []
    parsed = []
    for row in rows[1:]:
        app = row_to_application(row)
        if app is not None:
            parsed.append(app)
    return parsed


def merge_sheet_rows(
    existing: list[list[str]],
    applications: list[Application],
    today: date,
    quiet_days: int = 10,
) -> list[list[str]]:
    _require_header(existing)
    parsed = [row_to_application(row) for row in existing[1:]] if existing else []
    used: set[int] = set()
    output: list[list[str]] = []

    for row_app in parsed:
        if row_app is None:
            continue
        match = _match_index(row_app, applications, used)
        if match is None:
            output.append(application_to_row(row_app, today, quiet_days))
            continue
        used.add(match)
        combined = combine_with_sheet(applications[match], row_app)
        output.append(application_to_row(combined, today, quiet_days))

    for index, app in enumerate(applications):
        if index not in used:
            output.append(application_to_row(app, today, quiet_days))

    return [list(SHEET_HEADERS), *output]


def combine_with_sheet(fresh: Application, sheet: Application) -> Application:
    """Keep user Notes, a manually filled role, and an earlier applied date."""
    applied_dates = [value for value in (fresh.date_applied, sheet.date_applied) if value]
    date_applied = min(applied_dates) if applied_dates else None
    sheet_is_newer = bool(sheet.last_update and fresh.last_update and sheet.last_update > fresh.last_update)
    if sheet_is_newer:
        status = sheet.status
        last_update = sheet.last_update
        link = sheet.gmail_link
        thread_id = sheet.thread_id or fresh.thread_id
    else:
        status = fresh.status
        last_update = fresh.last_update or sheet.last_update
        link = fresh.gmail_link or sheet.gmail_link
        thread_id = fresh.thread_id or sheet.thread_id
    thread_ids = list(dict.fromkeys([*fresh.thread_ids, *sheet.thread_ids]))
    if fresh.source and fresh.source != "Email":
        source = fresh.source
    else:
        source = sheet.source or fresh.source or "Email"
    return fresh.model_copy(
        update={
            "company": fresh.company or sheet.company,
            "role": fresh.role or sheet.role,
            "source": source,
            "date_applied": date_applied,
            "last_update": last_update,
            "status": status,
            "gmail_link": link,
            "thread_id": thread_id,
            "thread_ids": thread_ids,
            "notes": sheet.notes,
            "key": application_key(fresh.company or sheet.company, fresh.role or sheet.role, thread_id),
        }
    )


def pad_grid(rows: list[list[str]], height: int, width: int = 10) -> list[list[str]]:
    padded: list[list[str]] = []
    for row in rows:
        cells = list(row[:width])
        cells += [""] * (width - len(cells))
        padded.append(cells)
    while len(padded) < height:
        padded.append([""] * width)
    return padded


def quote_sheet_tab(tab: str) -> str:
    return "'" + tab.replace("'", "''") + "'"


def _require_header(existing: list[list[str]]) -> None:
    if not existing:
        return
    header = list(existing[0][: len(SHEET_HEADERS)])
    header += [""] * (len(SHEET_HEADERS) - len(header))
    if header == list(SHEET_HEADERS):
        return
    if any(cell.strip() for cell in header):
        expected = ", ".join(SHEET_HEADERS)
        raise SheetFormatError(
            f"The sheet header does not match this tracker. Expected the first row to be: {expected}."
        )


def _match_index(row_app: Application, applications: list[Application], used: set[int]) -> int | None:
    for index, app in enumerate(applications):
        if index in used:
            continue
        if row_app.thread_id and row_app.thread_id in set(app.thread_ids or [app.thread_id]):
            return index
        if normalize_role(row_app.role) and normalize_role(app.role):
            same = application_key(row_app.company, row_app.role, "") == application_key(
                app.company, app.role, ""
            )
            if same:
                return index
        if (
            not normalize_role(row_app.role)
            and not normalize_role(app.role)
            and normalize_company(row_app.company) == normalize_company(app.company)
            and row_app.thread_id
            and row_app.thread_id == app.thread_id
        ):
            return index
    return None


def _parse_date(value: str) -> date | None:
    text = value.strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None
