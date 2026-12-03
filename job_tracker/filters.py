import re
from datetime import date, timedelta

from job_tracker.mail import sender_domain, split_address
from job_tracker.models import EmailMessage

_SECURITY_PHRASES = (
    "security code",
    "verification code",
    "one-time password",
    "one-time code",
    "one time password",
    "one time code",
    "authentication code",
    "sign-in code",
    "signin code",
    "login code",
    "passcode",
    "email verification",
    "verify your email",
    "verify your account",
)


def build_search_query(since: date) -> str:
    """Gmail ``after:`` is exclusive, so subtract one day to include ``since``."""
    start = since - timedelta(days=1)
    terms = " OR ".join(
        [
            "application",
            "applied",
            "interview",
            '"thank you for"',
            '"your interest"',
            "recruiter",
            '"phone screen"',
            "assessment",
            "greenhouse",
            "workday",
            "ashby",
            '"next steps"',
        ]
    )
    return f"after:{start.strftime('%Y/%m/%d')} ({terms}) -from:jobalerts-noreply@linkedin.com"


def exclusion_reason(email: EmailMessage) -> tuple[bool, str]:
    subject = email.subject.lower()
    domain = sender_domain(email.from_addr)
    _name, addr = split_address(email.from_addr)
    addr = addr.lower()

    if addr == "jobalerts-noreply@linkedin.com" or "jobalerts-noreply@" in email.from_addr.lower():
        return True, "LinkedIn job alert sender"

    if domain.endswith("linkedin.com") and any(
        phrase in subject
        for phrase in (
            "job alert",
            "jobs you may be interested",
            "new jobs for",
            "jobs for you",
        )
    ):
        return True, "LinkedIn job alert"

    if domain.endswith("ziprecruiter.com") and any(
        phrase in subject
        for phrase in (
            "jobs you might like",
            "jobs for you",
            "recommended job",
            "new jobs",
            "job alert",
        )
    ):
        return True, "ZipRecruiter suggestion"

    if (
        domain.endswith("dice.com")
        and "application" not in subject
        and any(
            phrase in subject
            for phrase in (
                "might like",
                "recommended",
                "weekly",
                "promo",
                "hiring now",
                "jobs for you",
                "special offer",
                "newsletter",
            )
        )
    ):
        return True, "Dice promotion"

    if (
        "handshake" in domain
        and "application sent" not in subject
        and any(
            phrase in subject
            for phrase in (
                "match",
                "profile",
                "recommended",
                "jobs for you",
                "top applicant",
                "complete your profile",
            )
        )
    ):
        return True, "Handshake match or profile email"

    if _is_security_subject(subject):
        return True, "Security code or verification email"

    return False, ""


def is_excluded(email: EmailMessage) -> bool:
    excluded, _reason = exclusion_reason(email)
    return excluded


def _is_security_subject(subject: str) -> bool:
    if any(phrase in subject for phrase in _SECURITY_PHRASES):
        return True
    return re.search(r"\botp\b", subject) is not None
