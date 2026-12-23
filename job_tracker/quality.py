"""Deterministic cleanup of cached labels. This module does not call Claude."""

import re

from job_tracker.mail import clean_capture, sender_domain, split_address
from job_tracker.models import Classification, EmailMessage, Status
from job_tracker.normalize import clean_company_candidate, display_role, strip_ats_suffix, strip_invisible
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
    "educative.io",
    "udacity.com",
    "coursera.org",
    "codepath.org",
    "pmi.org",
    "scholarshipowl.com",
    "newegg.com",
    "redditmail.com",
    "grubhub.com",
    "uber.com",
    "aldi.com",
    "shop.app",
    "abercrombie.com",
    "topgolf.com",
    "klarna.com",
    "horacemann.com",
    "salliemae.com",
    "glassdoor.com",
    "haystackapp.com",
    "public.govdelivery.com",
    "reddit.com",
    "studentaid.gov",
)

# Hosts that are promos even when the parent domain is an ATS or a board.
# indeed.com itself stays, so a real Indeed confirmation is not dropped.
# match.indeed.com is not listed: invitations go to Claude, and only a clear
# job alert with no application context is dropped.
_ALERT_HOSTS = (
    "jobalert.indeed.com",
    "connect.dice.com",
    "em.linkedin.com",
    "newsletters.nyc.gov",
    "notification.capitalone.com",
    "communication.capitalone.com",
    "prospect.salliemae.com",
)

# Follow-up recipients. match.indeed.com stays blocked here even though a
# message from that host can still be a real invitation.
_RECIPIENT_BLOCK_HOSTS = _ALERT_HOSTS + ("match.indeed.com",)

# Career sites and assessment vendors. mail. and e. subdomains of these hosts
# are hiring mail, not marketing.
_HIRING_SENDER_DOMAINS = (
    "amazon.jobs",
    "modernhire.com",
    "hirevue.com",
    "successfactors.com",
    "sapsf.com",
    "sparkhire.com",
    "vidcruiter.com",
    "codility.com",
    "hackerrank.com",
    "codesignal.com",
    "harver.com",
    "pymetrics.com",
    "criteriacorp.com",
    "testgorilla.com",
    "paradox.ai",
    "myinterview.com",
    "outmatch.com",
    "talview.com",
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
    "dayforcehcm.com",
    "dayforce.com",
    "smartrecruiters.com",
    "workable.com",
    "workablemail.com",
    "jobvite.com",
    "taleo.net",
    "bamboohr.com",
    "applytojob.com",
    "jazzhr.com",
    "ziprecruiter.com",
    "indeed.com",
    "linkedin.com",
    "careerplug.com",
    "paylocity.com",
    "ultipro.com",
    "ukg.com",
    "joinhandshake.com",
    "breezy.hr",
    "breezyhr.com",
    "directdental.com",
    "gem.com",
)

_BOARD_NAMES = {
    "indeed.com": "Indeed",
    "ziprecruiter.com": "ZipRecruiter",
    "craigslist.org": "Craigslist",
    "linkedin.com": "LinkedIn",
    "greenhouse.io": "Greenhouse",
    "greenhouse-mail.io": "Greenhouse",
    "ashbyhq.com": "Ashby",
    "myworkday.com": "Workday",
    "lever.co": "Lever",
    "icims.com": "iCIMS",
    "dayforcehcm.com": "Dayforce",
    "dayforce.com": "Dayforce",
    "smartrecruiters.com": "SmartRecruiters",
    "workable.com": "Workable",
    "workablemail.com": "Workable",
    "jobvite.com": "Jobvite",
    "taleo.net": "Taleo",
    "bamboohr.com": "BambooHR",
    "applytojob.com": "JazzHR",
    "jazzhr.com": "JazzHR",
    "careerplug.com": "CareerPlug",
    "paylocity.com": "Paylocity",
    "ultipro.com": "UKG",
    "ukg.com": "UKG",
    "joinhandshake.com": "Handshake",
    "breezy.hr": "Breezy HR",
    "breezyhr.com": "Breezy HR",
    "directdental.com": "DirectDental",
    "ihire.com": "iHire",
    "ihirebanking.com": "iHire",
    "teamworkonline.com": "Teamwork Online",
    "gem.com": "Gem",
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
    "breezy hr",
    "breezy",
    "breezy mail",
    "gem",
    "directdental",
    "direct dental",
}

# Recruiting relays. The employer is the display name or the cached label, not the domain.
_STAFFING_DOMAINS = ("phaxis.com",)

# Longest-match words for a smashed domain label such as peaceofmindpestcontrol.
_SMASH_WORDS = (
    "academy",
    "agency",
    "and",
    "associates",
    "auto",
    "body",
    "care",
    "cedar",
    "center",
    "centre",
    "clinic",
    "college",
    "community",
    "consulting",
    "control",
    "dental",
    "design",
    "east",
    "education",
    "electric",
    "family",
    "farm",
    "finance",
    "for",
    "group",
    "harbor",
    "health",
    "home",
    "homes",
    "hospital",
    "house",
    "insurance",
    "lab",
    "labs",
    "law",
    "legal",
    "management",
    "medical",
    "mind",
    "north",
    "of",
    "office",
    "offices",
    "partners",
    "peace",
    "pest",
    "pine",
    "properties",
    "realty",
    "school",
    "services",
    "shop",
    "sign",
    "south",
    "staffing",
    "studio",
    "systems",
    "the",
    "university",
    "valley",
    "west",
    "aston",
    "carter",
    "jennifer",
    "temps",
    "rent",
    "quest",
    "nyc",
    "ny",
    "nj",
    "ca",
    "tx",
    "fl",
)
_SMASH_BY_LENGTH = tuple(sorted(set(_SMASH_WORDS), key=len, reverse=True))
_SMASH_SMALL = {"of", "and", "the", "for"}
_SMASH_UPPER = {"ny", "nj", "ca", "tx", "fl", "nyc"}

_CORP_WORDS = {
    "inc",
    "llc",
    "ltd",
    "corp",
    "corporation",
    "company",
    "co",
    "plc",
    "agency",
    "group",
    "labs",
    "lab",
    "services",
    "service",
    "office",
    "offices",
    "shop",
    "shops",
    "center",
    "centre",
    "associates",
    "partners",
    "consulting",
    "staffing",
    "health",
    "care",
    "dental",
    "law",
    "clinic",
    "school",
    "college",
    "university",
    "hospital",
    "studio",
    "systems",
    "solutions",
    "incorporated",
    "limited",
    "enterprises",
}

_SENTENCE_MARK = re.compile(
    r"[?!;]|(\b(i|we|please|thanks|thank|attached|submitted|looking|interested)\b)",
    re.I,
)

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


# Recruiting products that relay mail. Extra hosts come from JOB_RELAY_DOMAINS.
DEFAULT_RELAY_DOMAINS = ("clearcompany.com", "testedrecruits.com")


def is_relay_domain(domain: str, extra: str = "") -> bool:
    """ATS, job board, staffing, and recruiting hosts are not people to write back to."""
    host = (domain or "").lower().strip()
    if not host:
        return False
    registered = registrable_domain(host)
    extras = tuple(item.strip().lower().lstrip("@") for item in extra.split(",") if item.strip())
    domains = tuple(_ATS_DOMAINS) + tuple(_BOARD_NAMES) + tuple(_STAFFING_DOMAINS)
    domains += DEFAULT_RELAY_DOMAINS + extras
    return any(registered == item or host == item or host.endswith("." + item) for item in domains)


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


def _host_matches(domain: str, hosts: tuple[str, ...]) -> bool:
    host = (domain or "").lower()
    return any(host == item or host.endswith("." + item) for item in hosts)


def pre_claude_skip(email: EmailMessage, denylist: set[str]) -> str:
    """Drop retail, courses, and board promos before a Claude call.

    ATS confirmations and hiring vendors stay. gmail.com is not a denylisted
    domain. match.indeed.com is dropped only when it is a job alert with no
    application or invitation context.
    """
    from job_tracker.filters import noise_reason

    noise = noise_reason(email)
    if noise:
        return noise
    domain = sender_domain(email.from_addr)
    text = f"{email.subject}\n{email.body}".lower()
    # sfcustomeremail.com is Salesforce marketing. Keep it only when the
    # message itself is about an application or an interview.
    if _host_matches(domain, ("sfcustomeremail.com",)):
        if _has_application_or_interview(text):
            return ""
        return "promo_sender"
    if _is_hiring_sender(domain):
        return ""
    if _host_matches(domain, ("match.indeed.com",)):
        if _clear_job_alert(text):
            return "denylist"
        return ""
    if _host_matches(domain, _ALERT_HOSTS):
        return "denylist"
    if _is_ats(domain):
        return ""
    registered = registrable_domain(domain)
    blocked = registered in denylist or _host_matches(domain, tuple(denylist))
    if blocked:
        return "denylist"
    if _has_strong_application_signal(text):
        return ""
    if _promo_sender(email):
        return "promo_sender"
    if "is still available" in text or "questionnaire alert" in text:
        return "promo"
    return ""


def is_marketing_recipient(address: str) -> bool:
    """True for notification and denylisted marketing mailboxes."""
    addr = (address or "").lower()
    if "@" not in addr:
        return False
    domain = addr.split("@", 1)[1]
    if domain.startswith("notification.") or domain.startswith("notifications."):
        return True
    if _host_matches(domain, _RECIPIENT_BLOCK_HOSTS):
        return True
    registered = registrable_domain(domain)
    return registered in set(DEFAULT_DENY_DOMAINS) or _host_matches(domain, DEFAULT_DENY_DOMAINS)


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
    if _is_survey(email, classification):
        return "survey"
    if is_sent_by_user(email, owner_email):
        return sent_standalone_reason(
            email,
            classification,
            user_name=user_name,
            owner_email=owner_email,
        )
    domain = sender_domain(email.from_addr)
    text = f"{email.subject}\n{email.body}".lower()
    if _is_hiring_sender(domain) and _has_hiring_context(text):
        return ""
    early = pre_claude_skip(email, denylist)
    if early:
        return early
    if _is_ats(domain):
        return ""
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
    company, _role = extract_sent_employer(
        email,
        classification,
        user_name=user_name,
        owner_email=owner_email,
    )
    if company:
        return ""
    if _personal_webmail(email.to_addr):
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
) -> tuple[str | None, str | None]:
    """Employer and role for one sent message.

    The subject, a Company line, or the recipient wins. A company that only
    appears in cover-letter prose (Starbucks, a school) does not.
    """
    subject = email.subject or ""
    body = email.body or ""
    text_company, text_role = _employer_in_application_text(subject, body)
    cached = _real_employer(classification.company, email, user_name=user_name, owner_email=owner_email)
    written = _real_employer(text_company, email, user_name=user_name, owner_email=owner_email)
    recipient = None
    if not _message_board(email):
        recipient = _real_employer(
            _recipient_company(email.to_addr),
            email,
            user_name=user_name,
            owner_email=owner_email,
        )
    confident = classification.method == "llm" or classification.is_application is True
    if written:
        company = written
    elif confident and cached:
        # The employer often appears in the letter. A confident label stays.
        company = cached
    elif recipient and _only_in_cover_letter(cached, body, written):
        company = recipient
    elif cached and not _only_in_cover_letter(cached, body, written) and not _looks_like_person(cached):
        company = cached
    else:
        company = recipient
    role = _sent_role(
        text_role or _role_from_sent_subject(subject) or classification.role,
        email,
        user_name,
        owner_email,
    )
    return company, role


def _only_in_cover_letter(name: str | None, body: str, explicit: str | None) -> bool:
    """True when the name shows up in the prose and was not stated as the employer."""
    if not name or not body:
        return False
    if explicit and name.lower() == explicit.lower():
        return False
    return name.lower() in body.lower()


def _line_is_application_statement(line: str) -> re.Match[str] | None:
    match = _SENT_ROLE_AT.search(line)
    if not match:
        return None
    # A cover-letter paragraph mentions other employers. A real statement is the line.
    if len(line.strip()) - len(match.group(0)) > 24:
        return None
    return match


def _employer_in_application_text(subject: str, body: str) -> tuple[str | None, str | None]:
    lines = [subject]
    for raw in (body or "").splitlines():
        if len(raw) <= 180:
            lines.append(raw)
    for line in lines:
        match = _line_is_application_statement(line)
        if match:
            role = clean_capture(match.group(1))
            company = clean_capture(match.group(2))
            if company:
                return company, role
    line = re.search(r"(?im)^company:\s*(.+)$", body or "")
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


def _real_employer(
    raw: str | None,
    email: EmailMessage,
    *,
    user_name: str,
    owner_email: str,
) -> str | None:
    cleaned = sanitize_company(raw, user_name=user_name, owner_email=owner_email)
    if not cleaned or _looks_like_board(cleaned):
        return None
    if _same_party(cleaned, user_name, owner_email) or _names_the_sender(cleaned, email):
        return None
    return cleaned


def _sent_role(raw: str | None, email: EmailMessage, user_name: str, owner_email: str) -> str | None:
    role = sanitize_role(raw)
    if not role:
        return None
    if _same_party(role, user_name, owner_email) or _names_the_sender(role, email):
        return None
    return role


def _recipient_company(to_header: str) -> str | None:
    """Display name first. A smashed domain is the last resort, and staffing relays skip it."""
    staffing = _matches_domain(to_header, _STAFFING_DOMAINS)
    webmail = _personal_webmail(to_header)
    display = _display_company(to_header)
    if display and display.lower() not in _GENERIC_RECIPIENT:
        _name, addr = split_address(to_header)
        local = addr.split("@", 1)[0].lower() if "@" in addr else ""
        generic_mailbox = local in {"jobs", "careers", "hiring", "hr", "info", "recruiting", "talent"}
        if "@" in display or (_looks_like_person(display) and not generic_mailbox):
            return None
        return _desmash_phrase(display) or display
    if staffing or webmail or _matches_domain(to_header, tuple(_BOARD_NAMES)):
        return None
    return _company_from_domain(sender_domain(to_header))


def _looks_like_domain_abbrev(name: str, email: EmailMessage) -> bool:
    compact = re.sub(r"[^a-z0-9]", "", (name or "").lower())
    if not compact or " " in (name or "").strip() or len(compact) > 12:
        return False
    domain = sender_domain(email.from_addr) or sender_domain(email.to_addr)
    label = registrable_domain(domain).split(".")[0] if domain else ""
    return compact == re.sub(r"[^a-z0-9]", "", label.lower())


def _company_from_domain(domain: str) -> str | None:
    if not domain or _is_ats(domain) or _is_hiring_sender(domain):
        return None
    if _host_matches(domain, ("sfcustomeremail.com",)):
        return None
    label = registrable_domain(domain).split(".")[0]
    if not label or label in _WEBMAIL_DOMAINS or label in {"gmail", "yahoo", "outlook", "hotmail"}:
        return None
    # A city mail domain is not the employer. nyc.gov must not become "Nyc".
    if label in {"nyc", "cityofnewyork", "state", "gov"} or domain.endswith(".gov"):
        return None
    parts: list[str] = []
    for chunk in re.split(r"[-_]+", label):
        if not chunk or chunk.isdigit():
            continue
        parts.append(_desmash_token(chunk) or chunk.capitalize())
    if not parts:
        return None
    return " ".join(parts)


def _desmash_phrase(text: str) -> str | None:
    if " " in text:
        return None
    return _desmash_token(text)


def _desmash_token(token: str) -> str | None:
    parts = _split_smashed(re.sub(r"[^a-z0-9]", "", token.lower()))
    if not parts:
        return None
    words: list[str] = []
    for index, part in enumerate(parts):
        if part in _SMASH_UPPER:
            words.append(part.upper())
        elif index > 0 and part in _SMASH_SMALL:
            words.append(part)
        else:
            words.append(part.capitalize())
    return " ".join(words)


def _split_smashed(token: str) -> list[str] | None:
    if len(token) < 4:
        return None
    parts: list[str] = []
    index = 0
    while index < len(token):
        match = ""
        for word in _SMASH_BY_LENGTH:
            if token.startswith(word, index):
                match = word
                break
        if not match:
            return None
        parts.append(match)
        index += len(match)
    if len(parts) < 2:
        return None
    return parts


def _matches_domain(header: str, domains: tuple[str, ...]) -> bool:
    domain = sender_domain(header)
    registered = registrable_domain(domain)
    return any(registered == item or domain == item or domain.endswith("." + item) for item in domains)


def _message_board(email: EmailMessage) -> str | None:
    return _board_name(email.to_addr, "") or _board_name(email.from_addr, "")


def _looks_like_personal_name(name: str) -> bool:
    """A person, including names with an internal capital. Not an employer."""
    words = (name or "").split()
    if not 1 <= len(words) <= 3:
        return False
    if any(word.lower().strip(".") in _CORP_WORDS or word.lower() in {"of", "the", "and"} for word in words):
        return False
    return all(re.fullmatch(r"[A-Z][A-Za-z'\-]+", word) for word in words)


def _looks_like_person(name: str) -> bool:
    words = name.split()
    if len(words) != 2:
        return False
    if any(word.lower().strip(".") in _CORP_WORDS for word in words):
        return False
    return all(re.fullmatch(r"[A-Z][a-z]+(?:'[A-Z][a-z]+)?", word) for word in words)


def _is_survey(email: EmailMessage, classification: Classification) -> bool:
    blob = f"{email.subject}\n{classification.company or ''}\n{email.from_addr}".lower()
    return "candidate experience survey" in blob


def _signature_company(body: str, *skip: str) -> str | None:
    match = re.search(
        r"(?im)^(?:thank you|best regards|thanks|regards|sincerely|cheers|best)[,!]?\s*$",
        body or "",
    )
    if not match:
        return None
    skipped = {item.lower() for item in skip if item}
    for raw in (body or "")[match.end() :].splitlines():
        line = raw.strip().strip("-").strip()
        if not line or "@" in line or line.lower().startswith("http"):
            continue
        if line.lower() in skipped or _looks_like_person(line):
            continue
        cleaned = sanitize_company(line)
        if cleaned and not _looks_like_person(cleaned):
            return cleaned
    return None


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


def _prefer_rules(email: EmailMessage, result: Classification, owner_email: str) -> Classification | None:
    """Replace a frozen ambiguous label when the rules can now decide.

    A confident rules label stays. Noise mail is dropped. A model label with
    is_application true stays unless the message is noise.
    """
    from job_tracker.filters import exclusion_reason, noise_reason
    from job_tracker.rules import decide_without_model

    # A Claude rejection or interview stays, even when a later rule disagrees.
    if result.method == "llm" and result.status in {Status.REJECTED, Status.INTERVIEW}:
        return result
    if noise_reason(email):
        return None
    excluded, _why = exclusion_reason(email)
    if result.is_application is False and (excluded or pre_claude_skip(email, set(DEFAULT_DENY_DOMAINS))):
        return result
    # Confident Claude labels that already name a company stay, unless they are noise.
    if result.method == "llm" and result.company and result.is_application is not False:
        return result
    decision = decide_without_model(email, owner_email)
    if result.is_application is False:
        if (
            decision.action == "rules"
            and decision.classification is not None
            and decision.classification.company
        ):
            return decision.classification
        return result
    if decision.action == "skip":
        # Keep the cached label so is_non_job can record the drop reason.
        return result
    if decision.action == "rules" and decision.classification is not None:
        decided = decision.classification
        # Rules may fill a missing company. Keep the Claude role when rules found none.
        if result.role and not decided.role:
            decided = decided.model_copy(update={"role": result.role})
        kept_company = sanitize_company(result.company, email.from_addr) if result.company else None
        sent = "SENT" in email.label_ids
        if kept_company and not sent and not kept_company.lower().startswith("unknown"):
            decided = decided.model_copy(update={"company": kept_company})
        if result.method == "llm" and result.company and not decided.company:
            return result
        if result.status in {Status.REJECTED, Status.INTERVIEW} and decided.status not in {
            Status.REJECTED,
            Status.INTERVIEW,
        }:
            return result.model_copy(update={"company": decided.company or result.company})
        return decided
    if result.method == "llm" and result.company:
        return result
    if result.is_application is True or (result.method == "rules" and result.confidence >= 0.8):
        return result
    return result


def _still_uncertain(email: EmailMessage, result: Classification) -> bool:
    """True for a leftover model label the rules still cannot decide."""
    if result.is_application is True or result.activity_only:
        return False
    if result.method == "llm" and result.company:
        return False
    if result.method == "rules" and result.confidence >= 0.8:
        return False
    if result.is_application is False:
        return True
    status, _reason = detect_body_status(email.body)
    if status is not None:
        return False
    return result.is_application is None


def _inherit_thread_replies(
    items: list[tuple[EmailMessage, Classification]],
) -> list[tuple[EmailMessage, Classification]]:
    """A reply keeps the company and role already established on its thread."""
    grouped: dict[str, list[tuple[EmailMessage, Classification]]] = {}
    for email, result in items:
        if email.thread_id:
            grouped.setdefault(email.thread_id, []).append((email, result))
    replaced: dict[str, Classification] = {}
    for group in grouped.values():
        ordered = sorted(group, key=lambda pair: (pair[0].date, pair[0].id))
        anchor_email = None
        anchor = None
        for email, result in ordered:
            if _REPLY_SUBJECT.match(email.subject or ""):
                continue
            if result.company and result.is_application is not False:
                anchor_email = email
                anchor = result
                break
        if anchor is None or anchor_email is None:
            continue
        for email, result in ordered:
            if email.id == anchor_email.id:
                continue
            reminder = bool(
                re.search(r"(?i)\b(?:reminder|interview|schedule|meeting)\b", email.subject or "")
            )
            if not _REPLY_SUBJECT.match(email.subject or "") and not result.activity_only and not reminder:
                continue
            replaced[email.id] = result.model_copy(
                update={
                    "company": anchor.company,
                    "role": anchor.role or result.role,
                    "source": anchor.source or result.source,
                    "is_application": True,
                }
            )
    if not replaced:
        return items
    return [(email, replaced.get(email.id, result)) for email, result in items]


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
        if result.is_application is False and result.method == "llm":
            drop("not_job_related")
            continue
        result = _prefer_rules(email, result, owner_email)
        if result is None:
            drop("not_job_related")
            continue
        if result.is_application is False:
            drop("not_job_related")
            continue
        if _is_survey(email, result):
            drop("survey")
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
        extracted, extracted_role = extract_sent_employer(
            email,
            result,
            user_name=user_name,
            owner_email=owner_email,
        )
        board = _message_board(email)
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
                            "is_application": True,
                        }
                    ),
                )
            )
            continue
        company = (tracked.company if tracked and tracked.company else None) or extracted
        company = _reject_owner_company(company, email, user_name=user_name, owner_email=owner_email)
        if not company and board:
            company = f"Unknown ({board})"
        if not company:
            reason = sent_standalone_reason(email, result, user_name=user_name, owner_email=owner_email)
            drop(reason or "sent")
            continue
        role = _clean_role(extracted_role or (tracked.role if tracked else None) or result.role, company)
        source = board or "Sent"
        if not board and tracked and tracked.source not in {"", "Email"}:
            source = tracked.source
        status = result.status if result.status in {Status.REJECTED, Status.INTERVIEW} else Status.APPLIED
        incoming.append(
            (
                email,
                result.model_copy(
                    update={
                        "company": company,
                        "role": role,
                        "source": source,
                        "status": status,
                        "activity_only": False,
                        "is_application": True,
                    }
                ),
            )
        )
    incoming = _inherit_thread_replies(incoming)
    kept: list[tuple[EmailMessage, Classification]] = []
    for email, result in incoming:
        if _still_uncertain(email, result):
            drop("uncertain")
            continue
        kept.append((email, result))
    return kept, drops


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
    display = _polish_company(_strip_ats_company(_agent_brand(_display_company(from_header) or "")))
    if _same_party(display or "", user_name, owner_email):
        display = ""
    had_link = bool(raw) and ("http" in raw.lower() or "](" in raw)
    if had_link and display:
        return display
    cleaned = _polish_company(_strip_ats_company(_agent_brand(_tidy_company(raw))))
    if _same_party(cleaned, user_name, owner_email) or _looks_like_comma_name(cleaned):
        cleaned = ""
    if cleaned and not _company_is_junk(cleaned):
        return cleaned
    return display or None


def sanitize_role(raw: str | None) -> str | None:
    text = _clean_role_phrasing(_tidy_company(raw))
    if not text or _role_is_junk(text):
        return None
    return text


def _clean_role_phrasing(text: str) -> str:
    """'the Software Engineering Intern role' and a submitted-job sentence."""
    if not text:
        return ""
    cleaned = text
    for _ in range(3):
        updated = re.sub(r"(?i)\s+was submitted successfully\.?$", "", cleaned).strip()
        updated = re.sub(r"(?i)\s+has been submitted(?: successfully)?\.?$", "", updated).strip()
        updated = re.sub(r"(?i)^the\s+", "", updated).strip()
        updated = re.sub(r"(?i)^position\s+of\s*", "", updated).strip()
        updated = re.sub(r"(?i)\s+(?:role|position|job)$", "", updated).strip()
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned


def resolve_company_and_source(
    email: EmailMessage,
    raw_company: str | None,
    raw_source: str,
    *,
    user_name: str = "",
    owner_email: str = "",
) -> tuple[str | None, str]:
    """Employer from the message. Boards stay in Source, not Company."""
    board = _board_name(email.from_addr, raw_company or "") or _board_name(email.to_addr, raw_company or "")
    company = sanitize_company(
        raw_company,
        "" if board else email.from_addr,
        user_name=user_name,
        owner_email=owner_email,
    )
    if company and _looks_like_domain_abbrev(company, email):
        fuller = _employer_not_ats(
            _employer_from_text(email.subject, email.body),
            _employer_display_name(email),
            user_name=user_name,
            owner_email=owner_email,
        )
        if fuller and not _looks_like_domain_abbrev(fuller, email):
            company = fuller
    if _is_ats_name(company or "") or _looks_like_board(company or ""):
        if not board and company:
            board = _board_name("", company)
        company = None
    if board and not company:
        employer = _employer_not_ats(
            _employer_from_text(email.subject, email.body),
            _employer_display_name(email),
            user_name=user_name,
            owner_email=owner_email,
        )
        if employer and not _looks_like_board(employer):
            return employer, board
        if board in _JOB_BOARDS:
            return f"Unknown ({board})", board
        return "Unknown", board
    if not company and _is_ats_name(raw_company or ""):
        employer = _employer_not_ats(
            _employer_from_text(email.subject, email.body),
            _employer_display_name(email),
            user_name=user_name,
            owner_email=owner_email,
        )
        return employer or "Unknown", board or raw_source or "Email"
    sender_name, _addr = split_address(email.from_addr)
    local = _addr.split("@", 1)[0].lower() if "@" in (_addr or "") else ""
    generic_local = local in {"jobs", "careers", "hiring", "hr", "info", "recruiting", "talent"}
    personal_mailbox = (
        bool(local) and not generic_local and "noreply" not in local and "no-reply" not in local
    )
    given = (sender_name or "").split()
    single_given_name = (
        bool(company)
        and (_personal_webmail(email.from_addr) or personal_mailbox)
        and len(given) >= 1
        and company.lower() == given[0].lower()
        and re.fullmatch(r"[A-Za-z][A-Za-z'\-]+", company) is not None
    )
    same_as_sender = (
        bool(company)
        and company.lower() == (sender_name or "").lower()
        and personal_mailbox
        and _looks_like_personal_name(company)
    )
    named_person = (
        single_given_name
        or same_as_sender
        or (
            bool(company)
            and _looks_like_person(company)
            and (_personal_webmail(email.from_addr) or same_as_sender)
        )
    )
    if named_person:
        fallback = _signature_company(email.body, company or "", sender_name)
        fallback = fallback or _company_from_domain(sender_domain(email.from_addr))
        if fallback and not _looks_like_person(fallback):
            return fallback, raw_source or "Email"
        if single_given_name or _looks_like_person(company or ""):
            return None, raw_source or "Email"
        return "Unknown", raw_source or "Email"
    if company and _is_staffing_brand(company, email.from_addr):
        display = _display_company(email.from_addr)
        if display and not _looks_like_person(display) and not _is_staffing_brand(display, email.from_addr):
            return display, raw_source or "Email"
        company = ""
    if company and (re.search(r"\S+@\S+\.\S+", company) or company.lower() in {"nyc", "the"}):
        fallback = _signature_company(email.body, company, sender_name)
        if fallback and not _looks_like_person(fallback) and "@" not in fallback:
            return fallback, raw_source or "Email"
        company = ""
    if company:
        return company, board or raw_source or "Email"
    if _matches_domain(email.from_addr, _STAFFING_DOMAINS):
        display = _display_company(email.from_addr)
        if display and not _looks_like_person(display):
            return display, raw_source or "Email"
    signature = _signature_company(email.body, sender_name)
    if signature and not _looks_like_person(signature):
        return signature, raw_source or "Email"
    display = _employer_display_name(email)
    if display and not _looks_like_board(display) and not _is_ats_name(display):
        cleaned = sanitize_company(display, "", user_name=user_name, owner_email=owner_email)
        if cleaned:
            return cleaned, raw_source or "Email"
    domain_company = _company_from_domain(sender_domain(email.from_addr))
    if domain_company:
        cleaned = sanitize_company(domain_company, "", user_name=user_name, owner_email=owner_email)
        if cleaned and not _looks_like_person(cleaned):
            return cleaned, raw_source or "Email"
    return None, raw_source or "Email"


def _is_staffing_brand(company: str, header: str) -> bool:
    if not _matches_domain(header, _STAFFING_DOMAINS):
        return False
    brand = _company_from_domain(sender_domain(header))
    return bool(brand) and company.lower() == brand.lower()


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
    text = clean_company_candidate(strip_invisible(raw)).strip()
    text = re.sub(r"\]\(https?://\S*", " ", text)
    text = re.sub(r"https?://\S+", " ", text)
    text = text.replace("](", " ")
    text = text.replace("…", " ").replace("...", " ")
    # Keep a closing parenthesis. Stripping it turned "Nurse (RN)" into "Nurse (RN".
    text = re.sub(r"\s+", " ", text).strip(" \t-–—:[]\"'`“”‘’")
    text = text.strip("\"'")
    return text


def _company_is_junk(text: str) -> bool:
    # Real employer names can be long. A sentence is still junk.
    if len(text) < 2 or len(text) > 160:
        return True
    lowered = text.lower()
    if "http" in lowered or "](" in text:
        return True
    words = text.split()
    if len(words) > 12:
        return True
    if re.search(r"\b(i|we|my|live|checkout|select)\b", text, re.IGNORECASE) and len(words) > 3:
        return True
    if text.endswith("...") or text.endswith("…"):
        return True
    if ":" in text and len(text.split(":", 1)[1].split()) > 2:
        return True
    if _SENTENCE_MARK.search(text):
        return True
    if _looks_like_street_address(text):
        return True
    if _looks_like_subject_or_fragment(text):
        return True
    return False


def _looks_like_subject_or_fragment(text: str) -> bool:
    lowered = text.lower()
    if any(
        phrase in lowered
        for phrase in (
            "further action",
            "may be required",
            "for your job",
            "all rights reserved",
            "(c)",
            "©",
        )
    ):
        return True
    if text[:1].islower() and (text.lower().startswith(("our ", "your ", "we ", "i ")) or " " in text):
        return True
    if re.search(r"\([^)]*$", text):
        return True
    return False


def _looks_like_street_address(text: str) -> bool:
    """A postal address is not an employer."""
    value = (text or "").strip(" |")
    street = re.search(
        r"\b(?:st|street|ave|avenue|rd|road|dr|drive|blvd|ln|lane|way|pkwy|parkway|ct|court)\b",
        value,
        re.IGNORECASE,
    )
    zip_code = re.search(r"\b\d{5}(?:-\d{4})?\b", value)
    if street and zip_code:
        return True
    return bool(re.match(r"^\d+\s+\S+", value) and (street or zip_code or "," in value))


def _has_strong_application_signal(text: str) -> bool:
    return any(phrase in text for phrase in _STRONG_APPLICATION)


def _has_hiring_context(text: str) -> bool:
    return any(phrase in text for phrase in _HIRING_CONTEXT)


def _clear_job_alert(text: str) -> bool:
    """A board digest with no application or invitation language."""
    if any(phrase in text for phrase in _APPLICATION_OR_INVITATION):
        return False
    return any(phrase in text for phrase in _JOB_ALERT_PHRASES)


def _is_hiring_sender(domain: str) -> bool:
    return _host_matches(domain, _HIRING_SENDER_DOMAINS)


def _is_ats_name(name: str) -> bool:
    compact = re.sub(r"[^a-z0-9]", "", (name or "").lower())
    return compact in _ATS_NAME_KEYS


def _employer_display_name(email: EmailMessage) -> str | None:
    """A noreply mailbox can name the employer. A person's mailbox cannot."""
    display = _display_company(email.from_addr)
    if not display:
        return None
    if not _looks_like_person(display):
        return display
    _name, addr = split_address(email.from_addr)
    local = addr.split("@", 1)[0].lower() if "@" in addr else ""
    if not local or "noreply" in local or "no-reply" in local:
        return display
    return None


def _employer_not_ats(
    *candidates: str | None,
    user_name: str = "",
    owner_email: str = "",
) -> str | None:
    for candidate in candidates:
        if not candidate:
            continue
        cleaned = sanitize_company(candidate, "", user_name=user_name, owner_email=owner_email)
        if cleaned and not _is_ats_name(cleaned) and not _looks_like_board(cleaned):
            return cleaned
    return None


def _is_ats(domain: str) -> bool:
    registered = registrable_domain(domain)
    return any(registered == item or domain == item or domain.endswith("." + item) for item in _ATS_DOMAINS)


def _promo_sender(email: EmailMessage) -> bool:
    domain = sender_domain(email.from_addr)
    if _is_hiring_sender(domain) or _is_ats(domain):
        return False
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
    if "craigslist" in lowered:
        return "Craigslist"
    label = _BOARD_LABELS.get(lowered.strip())
    if label:
        return label
    return None


def _looks_like_board(company: str) -> bool:
    return _board_name("", company) is not None


def _employer_from_text(subject: str, body: str) -> str | None:
    text = f"{subject}\n{body}"
    patterns = (
        r"(?i)your application to\s+([A-Z][^.\n]{1,120}?)(?=\s+(?:was|has|is)\b|[.]|$)",
        r"(?i)your application for\s+.+?\s+at\s+([^.\n]{2,160})",
        r"(?i)applied to\s+.+?\s+at\s+([^.\n]{2,160})",
        r"(?i)\bat ([A-Z][^.\n]{1,160})",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return match.group(1).strip()
    return None


_JUNK_COMPANY_NAMES = {
    "hiring team",
    "this time",
    "the team",
    "recruiting team",
    "a great organization",
    "great organization",
    "an organization",
    "temp jobs inbox",
    "jobs inbox",
    "careers inbox",
    "work",
    "haystackapp",
    "haystack",
    "teamworkonline",
    "teamwork online",
    "ihirebanking partners",
    "ihire banking partners",
}

# Product names that are an ATS, not the employer. BambooHR and ApplyToJob
# showed up as duplicate rows next to the real company.
_ATS_NAME_KEYS = frozenset(
    {
        "applytojob",
        "bamboohr",
        "jazzhr",
        "greenhouse",
        "mygreenhouse",
        "myworkday",
        "icims",
        "dayforce",
        "dayforcehcm",
        "jobvite",
        "taleo",
        "smartrecruiters",
        "workable",
        "paylocity",
        "careerplug",
        "ultipro",
        "successfactors",
        "breezyhr",
        "breezy",
        "breezymail",
        "gem",
        "directdental",
    }
)

_JOB_BOARDS = frozenset({"Indeed", "ZipRecruiter", "Craigslist", "LinkedIn"})
_BOARD_LABELS = {name.lower(): name for name in _BOARD_NAMES.values()}

_FOOTER_COMPANY = frozenset(
    {
        "view as webpage",
        "view in browser",
        "view this email in your browser",
        "unsubscribe",
        "unsubscribe here",
        "email preferences",
        "manage preferences",
    }
)

_HIRING_CONTEXT = (
    "interview",
    "assessment",
    "application received",
    "candidate",
)

_JOB_ALERT_PHRASES = (
    "jobs you may like",
    "job alert",
    "jobs for you",
    "new jobs",
    "jobs match",
    "recommended job",
)

_APPLICATION_OR_INVITATION = _HIRING_CONTEXT + (
    "your application",
    "application for",
    "invitation",
    "invited",
    "invite you",
    "applied",
)


def _has_application_or_interview(text: str) -> bool:
    return any(phrase in text for phrase in ("application", "interview", "assessment"))


def _polish_company(text: str) -> str:
    if not text:
        return ""
    network = re.search(r"(?i)^join (?:the )?(.+?) talent network$", text.strip())
    if network:
        text = network.group(1).strip()
    text = strip_ats_suffix(text)
    text = re.sub(r"(?i)\s+using\s+.+\s+services$", "", text).strip()
    text = re.sub(r"(?i)\s+and our products$", "", text).strip()
    text = re.sub(r"(?i)\s+and$", "", text).strip()
    text = re.sub(r"(?i)\s+workday$", "", text).strip()
    text = re.sub(r"(?i)^hris\s+", "", text).strip()
    text = re.sub(r"(?i)^(.+?)\.com\s+recruiting$", r"\1", text).strip()
    text = re.sub(r"(?i)\s+recruiting$", "", text).strip()
    team = re.match(
        r"(?i)^(?:the\s+)?(.+?)\s+(?:recruitment|recruiting|talent acquisition)\s+team$",
        text,
    )
    if team:
        text = team.group(1).strip()
    text = _strip_team_suffix(text)
    lowered = text.lower().strip(" *")
    text = text.strip(" *")
    if lowered in _JUNK_COMPANY_NAMES or lowered in _FOOTER_COMPANY or _looks_like_comma_name(text):
        return ""
    if _looks_like_street_address(text) or _company_phrase_is_junk(text):
        return ""
    if _is_ats_name(text) or _looks_like_board(text):
        return ""
    return text


def _strip_team_suffix(text: str) -> str:
    cleaned = text.strip(" *")
    patterns = (
        r"(?i)^people at\s+(.+)$",
        r"(?i)^(?:the\s+)?(.+?)\s+(?:hiring|talent|recruiting)\s+team$",
        r"(?i)^(?:the\s+)?(.+?)\s+team$",
    )
    if cleaned.lower() in {"hiring team", "talent team", "recruiting team", "the team"}:
        return ""
    for pattern in patterns:
        match = re.match(pattern, cleaned)
        if match and match.group(1).strip():
            return match.group(1).strip(" *")
    return cleaned


def _company_phrase_is_junk(text: str) -> bool:
    lowered = text.lower()
    if re.search(r"\S+@\S+\.\S+", text) or lowered in {"the", "nyc", "noreply"}:
        return True
    if any(
        phrase in lowered
        for phrase in (
            "has been received",
            "feel free",
            "taking the time",
            "questionnaire alert",
            "candidate experience",
            "here's what's next",
            "here’s what’s next",
        )
    ):
        return True
    compact = re.sub(r"[^a-z0-9]", "", lowered)
    return compact in {
        "talemetryservice",
        "ceipalmail",
        "wrenapp",
        "monster",
        "monstercom",
        "healthcaresource",
        "ihire",
        "ihirebanking",
        "ihirebankingpartners",
        "haystackapp",
        "haystack",
        "teamworkonline",
        "dayforce",
        "dayforcehcm",
        "directdentaljobs",
        "directdental",
    }


def _looks_like_comma_name(text: str) -> bool:
    return re.fullmatch(r"[A-Z][a-z]+,\s+[A-Z][a-z]+", text or "") is not None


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
