from datetime import date

from pydantic import BaseModel

from job_tracker.models import Application, Status


class DraftText(BaseModel):
    subject: str
    body: str


class FollowupResult(BaseModel):
    company: str
    role: str
    days: int
    subject: str
    body: str
    draft_id: str = ""
    dry_run: bool = False
    app_key: str = ""
    date_applied: str = ""
    skipped: str = ""


def is_followup_due(app: Application, today: date, quiet_days: int = 10) -> bool:
    if app.status != Status.APPLIED or app.last_update is None:
        return False
    return (today - app.last_update).days >= quiet_days


def draft_is_fresh(drafted_on: date | None, today: date, redraft_days: int = 7) -> bool:
    """True when a draft was saved less than ``redraft_days`` ago."""
    if drafted_on is None:
        return False
    return (today - drafted_on).days < redraft_days


def select_followups(
    applications: list[Application],
    today: date,
    drafted_on: dict[str, date],
    quiet_days: int = 10,
    redraft_days: int = 7,
    *,
    limit: int = 10,
) -> list[Application]:
    selected = []
    for app in applications:
        if not is_followup_due(app, today, quiet_days):
            continue
        if unknown_employer(app.company):
            continue
        if draft_is_fresh(drafted_on.get(app.key), today, redraft_days):
            continue
        selected.append(app)
    selected.sort(key=lambda app: (app.date_applied or date.min, app.company), reverse=True)
    if limit < 0:
        return selected
    return selected[:limit]


def sign_body(body: str, user_name: str) -> str:
    name = (user_name or "").strip()
    if not name:
        return body
    if body.rstrip().endswith(name):
        return body
    return body.rstrip() + "\n\n" + name


def unknown_employer(company: str) -> bool:
    text = company.strip().lower()
    return text == "unknown" or text.startswith("unknown (")


def render_followup(app: Application, user_name: str = "") -> DraftText:
    applied = app.date_applied.isoformat() if app.date_applied else "recently"
    if app.role:
        subject = f"Following up on my {app.role} application"
        role_phrase = f"the {app.role} role"
    else:
        subject = f"Following up on my application to {app.company}"
        role_phrase = "the open role"
    body = (
        "Hello,\n\n"
        f"I applied for {role_phrase} at {app.company} on {applied}. "
        "I am still interested and wanted to ask if you need anything else from me, "
        "or if there is an update on the process.\n\n"
        "Thank you for your time."
    )
    return DraftText(subject=subject, body=sign_body(body, user_name))


def build_followup_prompt(app: Application, today: date, user_name: str = "") -> str:
    days = ""
    if app.last_update is not None:
        days = str((today - app.last_update).days)
    applied = app.date_applied.isoformat() if app.date_applied else "unknown"
    return (
        "Write a short, polite follow-up email about a job application.\n"
        f"Company: {app.company}\n"
        f"Role: {app.role or 'unknown'}\n"
        f"Date applied: {applied}\n"
        f"Days since the last update: {days}\n\n"
        "Constraints:\n"
        "- Plain text, under 120 words.\n"
        "- Do not invent experience, projects, a phone number, or a street address.\n"
        "- Do not include a personal email address.\n"
        "- Do not say the email has already been sent.\n"
        "- No markdown.\n"
        "- Put the subject and the body in the tool fields.\n"
        + (f"- End the body with this signature and nothing after it: {user_name}\n" if user_name else "")
    )
