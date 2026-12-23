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


def noise_reason(email: EmailMessage) -> str:
    """Suggestions, welcomes, digests, and verification mail are not applications.

    A confirmation, a request to finish an application, or "wants your application"
    is not noise.
    """
    subject = (email.subject or "").lower()
    domain = sender_domain(email.from_addr)
    blob = f"{subject}\n{(email.body or '')[:2500]}".lower()
    if "here's what's next" in blob or "here’s what’s next" in blob:
        return "Welcome, digest, or onboarding"
    if _confirmed_application(blob):
        return ""
    if _job_suggestion(domain, blob):
        return "Job suggestion"
    if "wants your application" in blob or "finish your application" in blob:
        return ""
    if "complete your application" in blob or "complete the application" in blob:
        return ""

    if domain.endswith("ziprecruiter.com") and any(
        phrase in blob
        for phrase in (
            "opening for you",
            "jobs recommended for you",
            "still interested in these jobs",
            "recommended for you",
            "jobs we picked",
        )
    ):
        return "ZipRecruiter suggestion"

    indeed_host = domain.endswith("indeed.com") or domain.endswith("match.indeed.com")
    indeed_invite = any(
        phrase in blob
        for phrase in (
            "could be a great match",
            "invitation to apply",
            "invited to apply",
            "know you are interested",
            "know you're interested",
        )
    )
    if indeed_host and indeed_invite and "interview" not in blob and not _confirmed_application(blob):
        return "Indeed suggestion"

    if domain.endswith("linkedin.com") and any(
        phrase in blob
        for phrase in (
            "saved job",
            "jobs you saved",
            "salary insights",
            "post digest",
            "daily digest",
            "weekly digest",
        )
    ):
        return "LinkedIn digest or saved-job reminder"

    if any(
        phrase in blob
        for phrase in (
            "came across your profile",
            "encourage you to apply",
            "inviting you to apply",
            "would you be interested in applying",
            "are you interested in applying",
        )
    ):
        return "Recruiter outreach"

    if any(
        phrase in blob
        for phrase in (
            "career fair",
            "here's what's next",
            "here’s what’s next",
            "salary insights",
            "welcome to indeed",
            "welcome to ziprecruiter",
            "welcome to linkedin",
            "welcome to handshake",
            "welcome to the board",
            "welcome to teamwork",
            "welcome to ihire",
            "earn your degree",
            "degree program",
        )
    ):
        return "Welcome, digest, or onboarding"

    if "tutorial" in blob and "assessment" in blob:
        return "Tutorial or test assessment"
    if "practice assessment" in blob or "test assessment" in blob:
        return "Tutorial or test assessment"

    if any(
        phrase in blob
        for phrase in (
            "equal employment opportunity",
            "eeo questionnaire",
            "voluntary self-identification",
            "self identification survey",
            "please complete this survey",
            "experience survey",
        )
    ):
        return "Survey or EEO follow-up"

    if domain.endswith("myworkday.com") and any(
        phrase in blob
        for phrase in (
            "verification code",
            "verify your account",
            "verify your email",
        )
    ):
        return "Workday verification"

    if "federal student aid" in blob or "student aid report" in blob:
        return "Student aid mail"

    return ""


def _confirmed_application(text: str) -> bool:
    return any(
        phrase in text
        for phrase in (
            "application is complete",
            "application was sent",
            "application has been sent",
            "application sent to",
            "received your application",
            "we received your application",
            "application was submitted",
            "successfully submitted",
            "submitted successfully",
            "thank you for applying",
            "thanks for applying",
        )
    )


def _job_suggestion(domain: str, blob: str) -> bool:
    """Board suggestions and service promos are not applications."""
    suggestion = any(
        phrase in blob
        for phrase in (
            "could be a great match",
            "recommended for you",
            "opening for you",
            "jobs recommended for you",
            "still interested in these jobs",
        )
    )
    board = (
        domain.endswith(
            (
                "indeed.com",
                "ziprecruiter.com",
                "linkedin.com",
                "ihire.com",
                "ihirebanking.com",
                "teamworkonline.com",
                "haystackapp.com",
            )
        )
        or "ihire" in domain
    )
    if suggestion and (board or "submit a quick application" in blob):
        return True
    if domain.endswith("linkedin.com") and any(
        phrase in blob
        for phrase in (
            "your posts",
            "post analytics",
            "posts got",
            "see what's happening",
            "see what’s happening",
        )
    ):
        return True
    board_promo = "ihire" in domain or domain.endswith(("teamworkonline.com", "haystackapp.com"))
    if board_promo and "application" not in blob and "interview" not in blob:
        return True
    return False


def exclusion_reason(email: EmailMessage) -> tuple[bool, str]:
    subject = email.subject.lower()
    domain = sender_domain(email.from_addr)
    _name, addr = split_address(email.from_addr)
    addr = addr.lower()
    noise = noise_reason(email)
    if noise:
        return True, noise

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
