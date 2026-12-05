"""Deterministic cleanup of cached labels. This module does not call Claude."""

import re

from job_tracker.mail import clean_capture, sender_domain, split_address
from job_tracker.models import Classification, EmailMessage, Status
from job_tracker.normalize import display_role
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

_GENERIC_RECIPIENT = _GENERIC_DISPLAY | {
    "jobs",
    "careers",
    "hiring",
    "recruiting",
    "talent",
    "hr",
    "info",
}

# Company strings that are an ATS or a board, not an employer.
_NOT_AN_EMPLOYER = {
    "mygreenhouse",
    "my greenhouse",
    "glassdoor community",
    "glassdoor",
    "myworkday",
    "workday",
    "greenhouse",
}

_WEBMAIL_DOMAINS = frozenset(
    {
        "gmail.com",
        "googlemail.com",
        "yahoo.com",
        "ymail.com",
        "hotmail.com",
        "outlook.com",
        "live.com",
        "msn.com",
        "icloud.com",
        "me.com",
        "mac.com",
        "aol.com",
        "proton.me",
        "protonmail.com",
        "pm.me",
        "gmx.com",
        "mail.com",
        "comcast.net",
        "verizon.net",
        "att.net",
        "sbcglobal.net",
        "cox.net",
    }
)

_SENT_ROLE_AT = re.compile(r"(?i)\b(?:application|applying)\s+for\s+(.+?)\s+at\s+([^,\n.]{2,80})")
_REPLY_SUBJECT = re.compile(r"(?i)^\s*(re|fw|fwd)\s*:")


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
        return sent_standalone_reason(
            email,
            classification,
            user_name=user_name,
            owner_email=owner_email,
        )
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


def sent_standalone_reason(
    email: EmailMessage,
    classification: Classification,
    *,
    user_name: str = "",
    owner_email: str = "",
) -> str:
    """Drop reason for one sent message, ignoring other messages in the thread.

    An empty string means the message can stand alone as an application.
    A reply on a thread that is already tracked is decided later, in batch.
    """
    company, _role, in_text = extract_sent_employer(
        email,
        classification,
        user_name=user_name,
        owner_email=owner_email,
    )
    if company:
        return ""
    if _personal_webmail(email.to_addr) and not in_text:
        return "webmail"
    if _same_party(classification.company or "", user_name, owner_email) or _names_the_sender(
        classification.company or "", email
    ):
        return "user_name"
    return "sent"


def extract_sent_employer(
    email: EmailMessage,
    classification: Classification,
    *,
    user_name: str = "",
    owner_email: str = "",
) -> tuple[str | None, str | None, bool]:
    """Employer, role, and whether the employer was written in the subject or body."""
    subject = email.subject or ""
    body = email.body or ""
    text_company, text_role = _employer_in_application_text(subject, body)
    role = text_role or _role_from_sent_subject(subject)
    company = text_company
    in_text = bool(text_company)
    webmail = _personal_webmail(email.to_addr)
    if not company and not webmail:
        company = _recipient_company(email.to_addr)
    if not company and not (webmail and not in_text):
        cached = sanitize_company(
            classification.company,
            user_name=user_name,
            owner_email=owner_email,
        )
        if cached and not _names_the_sender(cached, email):
            company = cached
    company = _reject_owner_company(company, email, user_name=user_name, owner_email=owner_email)
    if role and (_same_party(role, user_name, owner_email) or _names_the_sender(role, email)):
        role = None
    if company:
        company = sanitize_company(company, user_name=user_name, owner_email=owner_email)
    return company, role, in_text


def _employer_in_application_text(subject: str, body: str) -> tuple[str | None, str | None]:
    text = f"{subject}\n{body}"
    match = _SENT_ROLE_AT.search(text)
    if match:
        role = clean_capture(match.group(1))
        company = clean_capture(match.group(2))
        if company:
            return company, role
    line = re.search(r"(?im)^company:\s*(.+)$", body)
    if line:
        company = clean_capture(line.group(1))
        if company and company.lower() not in {"the employer", "the company", "the team"}:
            return company, None
    return None, None


def _role_from_sent_subject(subject: str) -> str | None:
    bare = re.sub(r"(?i)^(?:re|fw|fwd)\s*:\s*", "", subject.strip())
    match = re.match(r"(?i)^(.+?)\s+application\s+[—–-]\s+.+$", bare)
    if not match:
        return None
    return clean_capture(match.group(1))


def _recipient_company(to_header: str) -> str | None:
    display = _display_company(to_header)
    if display and display.lower() not in _GENERIC_RECIPIENT:
        return display
    domain = sender_domain(to_header)
    if not domain or _personal_webmail(to_header):
        return None
    label = registrable_domain(domain).split(".")[0]
    if not label or label in _WEBMAIL_DOMAINS or label in {"gmail", "yahoo", "outlook", "hotmail"}:
        return None
    words = [word.capitalize() for word in re.split(r"[-_]+", label) if word and not word.isdigit()]
    if not words:
        return None
    return " ".join(words)


def _personal_webmail(header: str) -> bool:
    domain = sender_domain(header)
    if not domain:
        return False
    registered = registrable_domain(domain)
    return registered in _WEBMAIL_DOMAINS or domain in _WEBMAIL_DOMAINS


def _names_the_sender(text: str, email: EmailMessage) -> bool:
    sender_name, sender_addr = split_address(email.from_addr)
    return _same_party(text, sender_name, sender_addr)


def _reject_owner_company(
    company: str | None,
    email: EmailMessage,
    *,
    user_name: str,
    owner_email: str,
) -> str | None:
    if not company:
        return None
    if _same_party(company, user_name, owner_email) or _names_the_sender(company, email):
        return None
    return company


def _is_reply_on_tracked_thread(email: EmailMessage, earliest, earliest_id: str) -> bool:
    """A later note in a thread that already has an application."""
    if email.date < earliest or (email.date == earliest and email.id < earliest_id):
        return False
    if email.date > earliest or email.id != earliest_id:
        return True
    return _REPLY_SUBJECT.match(email.subject or "") is not None


class _TrackedThread:
    __slots__ = ("company", "role", "source", "earliest", "earliest_id")

    def __init__(self, company: str, role: str | None, source: str, earliest, earliest_id: str):
        self.company = company
        self.role = role
        self.source = source
        self.earliest = earliest
        self.earliest_id = earliest_id


def select_applications(
    pairs,
    denylist: set[str],
    *,
    owner_email: str = "",
    user_name: str = "",
) -> tuple[list[tuple[EmailMessage, Classification]], dict[str, int]]:
    """Keep real applications. Sent mail stays when it names an employer.

    A reply on a thread that is already tracked updates last activity only.
    """
    incoming: list[tuple[EmailMessage, Classification]] = []
    sent: list[tuple[EmailMessage, Classification]] = []
    drops: dict[str, int] = {}

    def drop(reason: str) -> None:
        drops[reason] = drops.get(reason, 0) + 1

    for email, result in pairs:
        if result is None:
            drop("no_classification")
            continue
        if is_sent_by_user(email, owner_email):
            sent.append((email, result))
            continue
        reason = is_non_job(email, result, denylist, owner_email=owner_email, user_name=user_name)
        if reason:
            drop(reason)
            continue
        company, source = resolve_company_and_source(
            email,
            result.company,
            result.source,
            user_name=user_name,
            owner_email=owner_email,
        )
        if not company:
            drop("no_company")
            continue
        role = _clean_role(result.role, company)
        incoming.append(
            (email, result.model_copy(update={"company": company, "source": source, "role": role}))
        )

    threads: dict[str, _TrackedThread] = {}
    for email, result in incoming:
        if not email.thread_id:
            continue
        current = threads.get(email.thread_id)
        if current is None:
            threads[email.thread_id] = _TrackedThread(
                result.company or "",
                result.role,
                result.source,
                email.date,
                email.id,
            )
            continue
        if email.date < current.earliest or (
            email.date == current.earliest and email.id < current.earliest_id
        ):
            current.earliest = email.date
            current.earliest_id = email.id
        if not current.role and result.role:
            current.role = result.role
        if not current.company and result.company:
            current.company = result.company

    for email, result in sent:
        tracked = threads.get(email.thread_id) if email.thread_id else None
        extracted, extracted_role, _in_text = extract_sent_employer(
            email,
            result,
            user_name=user_name,
            owner_email=owner_email,
        )
        reply = (
            tracked
            and tracked.company
            and _is_reply_on_tracked_thread(email, tracked.earliest, tracked.earliest_id)
        )
        if reply:
            incoming.append(
                (
                    email,
                    result.model_copy(
                        update={
                            "company": tracked.company,
                            "role": tracked.role,
                            "source": tracked.source or result.source,
                            "activity_only": True,
                        }
                    ),
                )
            )
            continue
        company = (tracked.company if tracked and tracked.company else None) or extracted
        company = _reject_owner_company(company, email, user_name=user_name, owner_email=owner_email)
        if not company:
            reason = sent_standalone_reason(email, result, user_name=user_name, owner_email=owner_email)
            drop(reason or "sent")
            continue
        role = _clean_role(extracted_role or (tracked.role if tracked else None) or result.role, company)
        source = "Sent"
        if tracked and tracked.source not in {"", "Email"}:
            source = tracked.source
        incoming.append(
            (
                email,
                result.model_copy(
                    update={
                        "company": company,
                        "role": role,
                        "source": source,
                        "status": Status.APPLIED,
                        "activity_only": False,
                    }
                ),
            )
        )
    return incoming, drops


def _clean_role(raw: str | None, company: str) -> str | None:
    text = sanitize_role(raw)
    if not text:
        return None
    cleaned = display_role(text, company)
    return cleaned or None


def sanitize_company(
    raw: str | None,
    from_header: str = "",
    *,
    user_name: str = "",
    owner_email: str = "",
) -> str | None:
    """Drop markdown, URLs, and sentence fragments. Prefer a clean display name."""
    display = _strip_ats_company(_agent_brand(_display_company(from_header) or ""))
    if _same_party(display or "", user_name, owner_email):
        display = ""
    had_link = bool(raw) and ("http" in raw.lower() or "](" in raw)
    if had_link and display:
        return display
    cleaned = _strip_ats_company(_agent_brand(_tidy_company(raw)))
    if _same_party(cleaned, user_name, owner_email):
        cleaned = ""
    if cleaned and not _company_is_junk(cleaned):
        return cleaned
    return display or None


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
    # Keep a closing parenthesis. Stripping it turned "Nurse (RN)" into "Nurse (RN".
    text = re.sub(r"\s+", " ", text).strip(" \t-–—:[]\"'")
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


def _strip_ats_company(text: str) -> str:
    """'MyWorkday T-Mobile' is T-Mobile. 'MyGreenhouse' is not an employer."""
    if not text:
        return ""
    compact = re.sub(r"\s+", " ", text).strip()
    if compact.lower() in _NOT_AN_EMPLOYER:
        return ""
    match = re.match(r"(?i)^my\s*workday\b[\s:\-|]+(.+)$", compact)
    if not match:
        match = re.match(r"(?i)^my\s*greenhouse\b[\s:\-|]+(.+)$", compact)
    if not match:
        return compact
    rest = match.group(1).strip(" \t-–—:|")
    if not rest or rest.lower() in _NOT_AN_EMPLOYER:
        return ""
    return rest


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
