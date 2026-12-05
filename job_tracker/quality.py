"""Deterministic cleanup of cached labels. This module does not call Claude."""

import re

from job_tracker.mail import clean_capture, sender_domain, split_address
from job_tracker.models import Classification, EmailMessage
from job_tracker.rules import detect_body_status

# Retail and rewards mail that showed up as fake applications. Extra domains
# can be added with JOB_DENY_DOMAINS. These are sender domains, not message text.
DEFAULT_DENY_DOMAINS = (
    "walgreens.com",
    "elephantstock.com",
    "sofi.com",
    "sofi.org",
    "fandango.com",
    "nike.com",
    "disneystore.com",
    "shopdisney.com",
    "disneyonbroadway.com",
    "target.com",
    "walmart.com",
    "lyft.com",
    "doordash.com",
    "amazon.com",
    "jomashop.com",
    "chase.com",
    "insideapple.apple.com",
)

# Leftmost label of a marketing subdomain. Compared only when the mail has no ATS signal.
_PROMO_SUBDOMAIN_LABELS = frozenset({"em", "e", "m", "mail", "email", "news", "promo", "marketing", "mcmap"})

_ATS_DOMAINS = (
    "greenhouse.io",
    "greenhouse-mail.io",
    "lever.co",
    "ashbyhq.com",
    "myworkday.com",
    "workday.com",
    "icims.com",
    "smartrecruiters.com",
    "workable.com",
    "workablemail.com",
    "jobvite.com",
    "taleo.net",
    "bamboohr.com",
    "ziprecruiter.com",
    "indeed.com",
    "linkedin.com",
    "careerplug.com",
    "paylocity.com",
    "ultipro.com",
    "ukg.com",
    "joinhandshake.com",
)

_BOARD_NAMES = {
    "indeed.com": "Indeed",
    "ziprecruiter.com": "ZipRecruiter",
    "linkedin.com": "LinkedIn",
    "greenhouse.io": "Greenhouse",
    "greenhouse-mail.io": "Greenhouse",
    "ashbyhq.com": "Ashby",
    "myworkday.com": "Workday",
    "lever.co": "Lever",
    "icims.com": "iCIMS",
    "smartrecruiters.com": "SmartRecruiters",
    "workable.com": "Workable",
    "workablemail.com": "Workable",
    "jobvite.com": "Jobvite",
    "taleo.net": "Taleo",
    "bamboohr.com": "BambooHR",
    "careerplug.com": "CareerPlug",
    "paylocity.com": "Paylocity",
    "ultipro.com": "UKG",
    "ukg.com": "UKG",
    "joinhandshake.com": "Handshake",
}

_STRONG_APPLICATION = (
    "your application for",
    "your application to",
    "thank you for applying",
    "thanks for applying",
    "application received",
    "application was sent",
    "application is complete",
    "we received your application",
    "we've received your application",
    "we have received your application",
    "we'll contact you if",
    "we will contact you if",
    "if there's a match",
    "if there is a match",
    "phone screen",
    "invite you to an interview",
    "invite you to interview",
)

_PROMO = (
    "shop now",
    "% off",
    "percent off",
    "rewards",
    "your order",
    "has shipped",
    "shipping",
    "exclusive offer",
    "limited time",
    "promo code",
    "apple card",
    "movie ticket",
    "rewards points",
    "ultimate rewards",
    "use card",
)

_GENERIC_DISPLAY = {
    "no reply",
    "noreply",
    "notifications",
    "mailer",
    "do not reply",
}


def parse_deny_domains(extra: str) -> set[str]:
    domains = {item.strip().lower().lstrip("@") for item in extra.split(",") if item.strip()}
    return set(DEFAULT_DENY_DOMAINS) | domains


def registrable_domain(host: str) -> str:
    """eTLD+1, so m.sofi.org and sofi.org share a key and sofi.com does not."""
    host = (host or "").lower().strip().strip(".")
    multi = ("co.uk", "com.au", "co.jp", "com.br", "co.nz", "co.in")
    for suffix in multi:
        if host.endswith("." + suffix):
            left = host[: -(len(suffix) + 1)]
            label = left.split(".")[-1] if left else ""
            return f"{label}.{suffix}" if label else host
    parts = [part for part in host.split(".") if part]
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host


def is_non_job(
    email: EmailMessage,
    classification: Classification,
    denylist: set[str],
    *,
    owner_email: str = "",
    user_name: str = "",
) -> str:
    """Return a drop reason, or an empty string to keep the message."""
    if classification.is_application is False:
        return "not_job_related"
    if is_sent_by_user(email, owner_email):
        return "sent"
    domain = sender_domain(email.from_addr)
    registered = registrable_domain(domain)
    if registered in denylist or any(domain == item or domain.endswith("." + item) for item in denylist):
        return "denylist"
    if _is_ats(domain):
        return ""
    text = f"{email.subject}\n{email.body}".lower()
    signal = _has_strong_application_signal(text)
    if _promo_sender(email) and not signal:
        return "promo_sender"
    has_unsubscribe = bool(email.list_unsubscribe) or "unsubscribe" in text
    promo = any(phrase in text for phrase in _PROMO)
    if has_unsubscribe and promo and not signal:
        return "promo"
    role = _tidy_company(classification.role)
    if role and _role_is_junk(role) and not signal:
        return "junk_role"
    if _same_party(classification.company or "", user_name, owner_email):
        return "user_name"
    return ""


def is_sent_by_user(email: EmailMessage, owner_email: str) -> bool:
    if "SENT" in email.label_ids:
        return True
    if not owner_email:
        return False
    _name, addr = split_address(email.from_addr)
    return addr.lower() == owner_email.lower()


def sanitize_company(
    raw: str | None,
    from_header: str = "",
    *,
    user_name: str = "",
    owner_email: str = "",
) -> str | None:
    """Drop markdown, URLs, and sentence fragments. Prefer a clean display name."""
    display = _display_company(from_header)
    if _same_party(display or "", user_name, owner_email):
        display = None
    had_link = bool(raw) and ("http" in raw.lower() or "](" in raw)
    if had_link and display:
        return _agent_brand(display) or display
    cleaned = _agent_brand(_tidy_company(raw))
    if _same_party(cleaned, user_name, owner_email):
        cleaned = ""
    if cleaned and not _company_is_junk(cleaned):
        return cleaned
    if display:
        return _agent_brand(display) or display
    return None


def sanitize_role(raw: str | None) -> str | None:
    text = _tidy_company(raw)
    if not text or _role_is_junk(text):
        return None
    return text


def resolve_company_and_source(
    email: EmailMessage,
    raw_company: str | None,
    raw_source: str,
    *,
    user_name: str = "",
    owner_email: str = "",
) -> tuple[str | None, str]:
    """Employer from the message. Boards stay in Source, not Company."""
    board = _board_name(email.from_addr, raw_company or "")
    company = sanitize_company(
        raw_company,
        "" if board else email.from_addr,
        user_name=user_name,
        owner_email=owner_email,
    )
    if board and (not company or _looks_like_board(company)):
        employer = sanitize_company(
            _employer_from_text(email.subject, email.body),
            "",
            user_name=user_name,
            owner_email=owner_email,
        )
        if employer and not _looks_like_board(employer):
            return employer, board
        return f"Unknown ({board})", board
    if company:
        return company, board or raw_source or "Email"
    return None, raw_source or "Email"


def ambiguous_for_model(email: EmailMessage, classification: Classification, denylist: set[str]) -> bool:
    """True when only Claude could still decide, and the cache has no flag yet."""
    if is_non_job(email, classification, denylist):
        return False
    if classification.is_application is not None:
        return False
    status, _reason = detect_body_status(email.body)
    return status is None


def _tidy_company(raw: str | None) -> str:
    if not raw:
        return ""
    text = raw.strip()
    text = re.sub(r"\]\(https?://\S*", " ", text)
    text = re.sub(r"https?://\S+", " ", text)
    text = text.replace("](", " ")
    text = text.replace("…", " ").replace("...", " ")
    text = re.sub(r"\s+", " ", text).strip(" \t-–—:[]()\"'")
    return text


def _company_is_junk(text: str) -> bool:
    if len(text) < 2 or len(text) > 80:
        return True
    lowered = text.lower()
    if "http" in lowered or "](" in text:
        return True
    words = text.split()
    if len(words) > 6:
        return True
    if re.search(r"\b(i|we|my|live|checkout|select)\b", text, re.IGNORECASE) and len(words) > 3:
        return True
    if text.endswith("...") or text.endswith("…"):
        return True
    if ":" in text and len(text.split(":", 1)[1].split()) > 2:
        return True
    return False


def _has_strong_application_signal(text: str) -> bool:
    return any(phrase in text for phrase in _STRONG_APPLICATION)


def _is_ats(domain: str) -> bool:
    registered = registrable_domain(domain)
    return any(registered == item or domain == item or domain.endswith("." + item) for item in _ATS_DOMAINS)


def _promo_sender(email: EmailMessage) -> bool:
    domain = sender_domain(email.from_addr)
    labels = [label for label in domain.split(".") if label]
    if len(labels) >= 3 and labels[0] in _PROMO_SUBDOMAIN_LABELS:
        return True
    _name, addr = split_address(email.from_addr)
    local = addr.split("@", 1)[0].lower() if "@" in addr else ""
    return local in _PROMO_SUBDOMAIN_LABELS


def _board_name(from_header: str, company: str) -> str | None:
    domain = sender_domain(from_header)
    registered = registrable_domain(domain)
    for item, name in _BOARD_NAMES.items():
        if registered == item or domain == item or domain.endswith("." + item):
            return name
    lowered = company.lower()
    if "ziprecruiter" in lowered:
        return "ZipRecruiter"
    if lowered.strip() in {"indeed", "indeed apply"} or "indeed apply" in lowered:
        return "Indeed"
    return None


def _looks_like_board(company: str) -> bool:
    return _board_name("", company) is not None


def _employer_from_text(subject: str, body: str) -> str | None:
    text = f"{subject}\n{body}"
    patterns = (
        r"(?i)your application to\s+([^.\n]{2,80})",
        r"(?i)your application for\s+.+?\s+at\s+([^.\n]{2,80})",
        r"(?i)applied to\s+.+?\s+at\s+([^.\n]{2,80})",
        r"(?i)\bat ([A-Z][^.\n]{1,80})",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return match.group(1).strip()
    return None


def _agent_brand(text: str) -> str:
    if not text:
        return ""
    prefixed = re.match(r"^.+?\s+[-–—]\s+(.+?)\s+agent$", text, re.IGNORECASE)
    if prefixed:
        return prefixed.group(1).strip()
    suffixed = re.match(r"^(.+?)\s+agent(?:\s+.+)?$", text, re.IGNORECASE)
    if suffixed:
        brand = suffixed.group(1).strip()
        if brand and brand.lower() not in {"an", "a", "the"}:
            return brand
    return text


def _role_is_junk(text: str) -> bool:
    lowered = text.lower()
    if "purpose of applying" in lowered or "applying for a" in lowered:
        return True
    if len(text.split()) > 8:
        return True
    return False


def _same_party(text: str, user_name: str = "", owner_email: str = "") -> bool:
    if not text:
        return False
    if owner_email and text.lower() == owner_email.lower():
        return True
    if user_name and text.lower() == user_name.lower():
        return True
    return False


def _display_company(from_header: str) -> str | None:
    name, _addr = split_address(from_header)
    cleaned = clean_capture(name)
    if not cleaned or cleaned.lower() in _GENERIC_DISPLAY:
        return None
    if _company_is_junk(cleaned):
        return None
    return cleaned
