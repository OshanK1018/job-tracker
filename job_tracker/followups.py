import re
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


def followup_blocked(app: Application, today: date, *, max_age_days: int = 60) -> bool:
    """True when this row must never get a draft."""
    if not app.company.strip() or unknown_employer(app.company) or junk_followup_company(app.company):
        return True
    if "no followup" in app.notes.lower().replace("-", ""):
        return True
    if app.last_update is not None and (today - app.last_update).days > max_age_days:
        return True
    return False


def junk_followup_company(company: str) -> bool:
    text = company.strip().lower()
    if not text:
        return True
    if "test co" in text or text.startswith("join "):
        return True
    # "Community Center" is a real employer. Only the marketing phrases match.
    return any(
        phrase in text
        for phrase in ("talent network", "talent community", "glassdoor community", "newsletter")
    )


def select_followups(
    applications: list[Application],
    today: date,
    drafted_on: dict[str, date],
    quiet_days: int = 10,
    redraft_days: int = 7,
    *,
    limit: int = 10,
    max_age_days: int = 60,
) -> list[Application]:
    selected = []
    for app in applications:
        if not is_followup_due(app, today, quiet_days):
            continue
        if followup_blocked(app, today, max_age_days=max_age_days):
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


def choose_reply_target(
    messages: list[dict],
    owner_email: str = "",
    relay_domains: str = "",
) -> tuple[str, str]:
    """Most recent usable address, and the latest message's RFC Message-ID.

    Reply-To wins over From. When the latest message is one the owner sent,
    its To (then Cc) is the employer. Noreply, notification, and relay hosts
    are skipped.
    """
    from job_tracker.mail import split_address
    from job_tracker.quality import is_relay_domain

    def relay(domain: str) -> bool:
        return is_relay_domain(domain, relay_domains)

    ordered = sorted(messages, key=lambda item: int(item.get("internalDate") or 0), reverse=True)
    rfc_id = _header(ordered[0], "Message-ID") if ordered else ""
    if ordered and _from_is_owner(ordered[0], owner_email, split_address):
        for name in ("To", "Cc"):
            addr = _first_usable(_header(ordered[0], name), owner_email, split_address, relay)
            if addr:
                return addr, rfc_id
    for message in ordered:
        for name in ("Reply-To", "From"):
            addr = _first_usable(_header(message, name), owner_email, split_address, relay)
            if addr:
                return addr, rfc_id
    return "", rfc_id


def cached_messages_as_metadata(emails: list) -> list[dict]:
    """Headers saved in sqlite, shaped like a Gmail metadata thread."""
    from datetime import UTC

    rows = []
    for email in emails:
        moment = email.date
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        rows.append(
            {
                "internalDate": str(int(moment.timestamp() * 1000)),
                "payload": {
                    "headers": [
                        {"name": "From", "value": email.from_addr},
                        {"name": "To", "value": email.to_addr},
                    ]
                },
            }
        )
    return rows


def _header(message: dict, name: str) -> str:
    headers = (message.get("payload") or {}).get("headers") or []
    for header in headers:
        if str(header.get("name", "")).lower() == name.lower():
            return str(header.get("value") or "")
    return ""


def _from_is_owner(message: dict, owner_email: str, split_address) -> bool:
    if not owner_email:
        return False
    _name, addr = split_address(_header(message, "From"))
    return addr.lower() == owner_email.lower()


def _first_usable(value: str, owner_email: str, split_address, is_relay_domain) -> str:
    from email.utils import getaddresses

    for _name, addr in getaddresses([value or ""]):
        usable = _usable_address(addr, owner_email, split_address, is_relay_domain)
        if usable:
            return usable
    return ""


def _usable_address(value: str, owner_email: str, split_address, is_relay_domain) -> str:
    _name, addr = split_address(value)
    addr = addr.lower()
    if "@" not in addr:
        return ""
    if owner_email and addr == owner_email.lower():
        return ""
    local = addr.split("@", 1)[0].split("+", 1)[0]
    if local in {"notification", "notifications"}:
        return ""
    if re.search(r"no[-_.]?reply|do[-_.]?not[-_.]?reply|donotreply", local):
        return ""
    domain = addr.split("@", 1)[1]
    if is_relay_domain(domain):
        return ""
    from job_tracker.quality import is_marketing_recipient

    if is_marketing_recipient(addr):
        return ""
    return addr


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
