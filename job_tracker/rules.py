# Changing this module changes who is classified and what status they get.
# Bump LOGIC_VERSION in job_tracker/constants.py in the same change.
import re
from typing import Literal

from pydantic import BaseModel, Field

from job_tracker.filters import exclusion_reason
from job_tracker.mail import (
    bare_subject,
    clean_capture,
    company_from_workday_address,
    sender_domain,
    split_address,
)
from job_tracker.models import Classification, EmailMessage, RuleHints, Status
from job_tracker.normalize import clean_company_candidate

_INCOMPLETE = re.compile(
    "|".join(
        [
            r"application (?:is|was|remains) (?:still )?incomplete",
            r"application is not complete",
            r"started your application",
            r"finish your application",
            r"complete your application",
            r"complete the application",
            r"have not finished your application",
            r"haven(?:'|’)t finished your application",
            r"has not been submitted",
            r"hasn(?:'|’)t been submitted",
            r"application was not submitted",
            r"not yet been submitted",
            r"not yet submitted",
            r"pick up where you left off",
        ]
    ),
    re.IGNORECASE,
)

_REJECTION = re.compile(
    "|".join(
        [
            r"move forward with other",
            r"moving forward with other",
            r"proceed with other candidates",
            r"proceeding with other",
            r"pursue other candidates",
            r"pursuing other candidates",
            r"decided to pursue other",
            r"not moving forward",
            r"not be moving forward",
            r"won't be moving forward",
            r"will not be moving forward",
            r"not be progressing",
            r"will not be progressing",
            r"no longer (?:be )?under consideration",
            r"not under consideration",
            r"not selected",
            r"wasn(?:'|’)t the right fit",
            r"was not the right fit",
            r"not the right fit",
            r"unable to review your application",
            r"successful in filling (?:our|the) (?:role|position)",
            r"successfully filled (?:our|the) (?:role|position)",
            r"application was unsuccessful",
            r"application has been unsuccessful",
            r"regret to inform",
            r"we regret",
            r"sorry to inform",
            r"position has been filled",
            r"role has been filled",
            r"position is no longer",
            r"filled the (?:position|role)",
            r"we have filled the",
            r"unable to offer you",
            r"will not be offered",
            r"chosen another candidate",
            r"selected another candidate",
            r"not be considered for",
            r"decided not to move forward",
        ]
    ),
    re.IGNORECASE,
)

# "if you are not selected" is a condition, not a decision.
_CONDITIONAL_REJECTION = re.compile(
    r"if you (?:are|were|aren(?:'|’)t|are not|'re|’re)\s*$",
    re.IGNORECASE,
)

_INTERVIEW = re.compile(
    "|".join(
        [
            r"invite you to (?:an |a )?(?:interview|phone screen)",
            r"like to (?:schedule|arrange|set up) (?:an |a )?(?:interview|phone screen|call|chat)",
            r"schedule (?:an |a )?(?:interview|phone screen)",
            r"your interview (?:is|has been) (?:scheduled|confirmed)",
            r"interview confirmation",
            r"video interview(?: invitation)?",
            r"interview invitation",
            r"invitation to interview",
            r"upcoming interview",
            r"interview reminder",
            r"reminder(?: about| for)? your (?:upcoming )?interview",
            r"schedule your interview",
            r"interview scheduling",
            r"phone screen(?:ing)?",
            r"technical interview",
            r"on-?site interview",
            r"next round",
        ]
    ),
    re.IGNORECASE,
)

_NEEDS_ACTION = re.compile(
    "|".join(
        [
            r"action required",
            r"please (?:complete|submit|upload|fill out|respond|sign)",
            r"please reply(?!\s+to this email if)(?!\s+if you have)(?!\s+to unsubscribe)",
            r"coding (?:assessment|challenge|exercise)",
            r"take-home",
            r"take home (?:assignment|test|challenge)",
            r"background check",
            r"offer letter",
            r"awaiting your response",
            r"complete the (?:assessment|application|form)",
        ]
    ),
    re.IGNORECASE,
)

_APPLIED = re.compile(
    "|".join(
        [
            r"application is complete",
            r"application was sent",
            r"application has been sent",
            r"we (?:have )?received your application",
            r"received your application",
            r"application was submitted",
            r"application (?:has been |was )?received",
            r"successfully submitted",
            r"submitted successfully",
            r"has been received",
            r"was viewed",
            r"received your resume",
            r"thank you for applying",
            r"thanks for applying",
            r"we(?:'|’)ll contact you if",
            r"we will contact you if",
            r"if there(?:'|’)s a match",
            r"if there is a match",
            r"if we find a match",
        ]
    ),
    re.IGNORECASE,
)

# Footers that say "please reply" are not a request for the applicant to act.
_REPLY_BOILERPLATE = re.compile(
    "|".join(
        [
            r"please reply to this email if you have (?:any )?questions",
            r"please reply if you have (?:any )?questions",
            r"please reply to unsubscribe",
            r"do not reply(?: to this (?:email|message))?",
            r"this (?:email|message) (?:was sent from|is) an? (?:unmonitored|no[- ]reply)",
        ]
    ),
    re.IGNORECASE,
)

_AMBIGUOUS_SUBJECTS = (
    "thank you for applying",
    "thank you for your application",
    "thank you for your interest",
    "thanks for your interest",
    "important information about your application",
    "update on your application",
    "regarding your application",
    "your application status",
    "application update",
)

_JOB_HINTS = (
    "application",
    "applied",
    "applying",
    "interview",
    "recruiter",
    "recruiting",
    "phone screen",
    "assessment",
    "candidate",
    "offer",
    "position",
    "opportunity",
)

_SENT_SUBJECT = re.compile(
    r"^(.+?)\s+application\s+[—–-]\s+(.+)$",
    re.IGNORECASE,
)


class RouteDecision(BaseModel):
    action: Literal["skip", "rules", "llm"]
    classification: Classification | None = None
    hints: RuleHints = Field(default_factory=RuleHints)
    skip_reason: str = ""


def _rejection_match(text: str) -> re.Match[str] | None:
    for match in _REJECTION.finditer(text):
        prefix = text[max(0, match.start() - 32) : match.start()]
        if _CONDITIONAL_REJECTION.search(prefix):
            continue
        return match
    return None


def detect_body_status(body: str) -> tuple[Status | None, str]:
    """Status comes from the body. A friendly subject is not evidence.

    An unfinished application is needs_action even when later sentences sound
    like a rejection. A conditional "if you are not selected" is not a decision.
    Boilerplate "please reply" footers are ignored.
    """
    text = _REPLY_BOILERPLATE.sub(" ", body or "")
    if match := _INCOMPLETE.search(text):
        return Status.NEEDS_ACTION, f"Body says “{match.group(0)}”."
    if match := _rejection_match(text):
        return Status.REJECTED, f"Body says “{match.group(0)}”."
    if match := _INTERVIEW.search(text):
        return Status.INTERVIEW, f"Body says “{match.group(0)}”."
    if match := _NEEDS_ACTION.search(text):
        return Status.NEEDS_ACTION, f"Body says “{match.group(0)}”."
    if match := _APPLIED.search(text):
        return Status.APPLIED, f"Body says “{match.group(0)}”."
    return None, ""


def detect_message_status(email: EmailMessage) -> tuple[Status | None, str]:
    """Body status, plus a clear interview subject when the body is silent."""
    status, reason = detect_body_status(email.body)
    if status in {Status.REJECTED, Status.INTERVIEW, Status.NEEDS_ACTION}:
        return status, reason
    subject = bare_subject(email.subject)
    if match := _INTERVIEW.search(subject):
        return Status.INTERVIEW, f"Subject says “{match.group(0)}”."
    return status, reason


def _rules_label(hints: RuleHints, status: Status, reason: str) -> Classification:
    return Classification(
        company=hints.company,
        role=hints.role,
        status=status,
        confidence=0.9,
        reason=reason,
        method="rules",
        source=hints.source or "Email",
        is_application=True,
    )


def offline_classification(email: EmailMessage, hints: RuleHints) -> Classification | None:
    """A confident rules label, or None when the message must stay out of the sheet."""
    status = hints.body_status
    reason = hints.body_reason
    if status is None:
        status, reason = detect_message_status(email)
    company = _usable_company(hints.company, email)
    if company and company != hints.company:
        hints = hints.model_copy(update={"company": company})
    if status is not None and company:
        return _rules_label(hints, status, reason or "Body status from local rules.")
    if hints.high_confidence and company and not hints.requires_llm and status is None:
        return _rules_label(
            hints,
            Status.APPLIED,
            hints.template_reason or "Matched a confirmation template.",
        )
    return None


def looks_like_job_email(email: EmailMessage) -> bool:
    text = f"{email.subject}\n{email.body[:2000]}".lower()
    return any(hint in text for hint in _JOB_HINTS)


def is_ambiguous_subject(subject: str) -> bool:
    text = bare_subject(subject).lower()
    return any(phrase in text for phrase in _AMBIGUOUS_SUBJECTS)


_GENERIC_COMPANY_WORDS = {
    "jobs",
    "careers",
    "hiring",
    "no reply",
    "noreply",
    "notifications",
    "recruiting",
    "talent",
    "hr",
    "nyc",
    "the",
    "work",
    "team",
    "your",
    "thank",
    "thanks",
    "update",
    "application",
    "interview",
    "reminder",
    "hello",
    "hi",
    "reply",
    "post",
    "info",
    "video",
    "phone",
    "virtual",
}

_ATS_OR_BOARD_NAMES = {
    "icims",
    "dayforce",
    "dayforcehcm",
    "workday",
    "myworkday",
    "greenhouse",
    "lever",
    "indeed",
    "ziprecruiter",
    "linkedin",
    "ashby",
    "workable",
    "smartrecruiters",
    "jobvite",
    "taleo",
    "bamboohr",
    "careerplug",
    "handshake",
    "glassdoor",
    "ihire",
    "ihirebanking",
    "ihirebanking partners",
    "haystack",
    "haystackapp",
    "teamworkonline",
    "teamwork online",
    "breezy mail",
    "breezy",
    "gem",
}

_WEBMAIL_DOMAINS = {
    "gmail.com",
    "googlemail.com",
    "yahoo.com",
    "hotmail.com",
    "outlook.com",
    "live.com",
    "icloud.com",
    "aol.com",
    "proton.me",
    "protonmail.com",
}

_BOARD_OR_ATS_DOMAINS = (
    "ziprecruiter.com",
    "indeed.com",
    "linkedin.com",
    "greenhouse.io",
    "greenhouse-mail.io",
    "myworkday.com",
    "workday.com",
    "ashbyhq.com",
    "lever.co",
    "icims.com",
    "dayforcehcm.com",
    "dayforce.com",
    "workable.com",
    "workablemail.com",
    "joinhandshake.com",
    "careerplug.com",
    "glassdoor.com",
    "ihire.com",
    "ihirebanking.com",
    "haystackapp.com",
    "teamworkonline.com",
    "smartrecruiters.com",
    "craigslist.org",
    "gem.com",
)

_SUBJECT_COMPANY = (
    re.compile(r"(?i)^(.+?)\s+interview confirmation\b"),
    re.compile(r"(?i)^(.+?)\s+interview (?:invitation|reminder|scheduling)\b"),
    re.compile(
        r"(?i)^(?!your\b)(?!thank)(?!update\b)(.+?)\s+application"
        r"(?:\s+(?:received|confirmation|update))?\s*$"
    ),
    re.compile(r"(?i)^thank(?:s| you) for applying to\s+(.+)$"),
    re.compile(r"(?i)^thank(?:s| you) for your application to\s+(.+)$"),
    re.compile(r"(?i)^your application to\s+(.+?)(?:\s+was|\s+has|\s+is|$)"),
)


def _looks_like_person_name(name: str) -> bool:
    words = (name or "").split()
    if len(words) != 2:
        return False
    return all(re.fullmatch(r"[A-Z][a-z]+(?:'[A-Z][a-z]+)?", word) for word in words)


def _looks_like_address(name: str) -> bool:
    text = (name or "").strip()
    if re.search(r"\b\d{5}(?:-\d{4})?\b", text) and re.search(
        r"\b(?:st|street|ave|avenue|rd|road|dr|drive|blvd|ln|lane|way|pkwy|parkway|ct|court)\b",
        text,
        re.IGNORECASE,
    ):
        return True
    return bool(re.match(r"^\d+\s+\w+", text) and re.search(r"\b[A-Z]{2}\b", text))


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
    return bool(re.search(r"\([^)]*$", text))


def _is_domain_abbrev(name: str, email: EmailMessage | None) -> bool:
    compact = re.sub(r"[^a-z0-9]", "", (name or "").lower())
    if not compact or " " in (name or "").strip() or len(compact) > 12:
        return False
    if email is None:
        return len(compact) <= 8
    domain = sender_domain(email.from_addr) or sender_domain(email.to_addr)
    label = domain.split(".")[-2] if domain.count(".") >= 1 else domain
    return compact == re.sub(r"[^a-z0-9]", "", label.lower())


def _usable_company(name: str | None, email: EmailMessage | None = None) -> str | None:
    cleaned = clean_company_candidate(name) if name else ""
    cleaned = re.sub(r"(?i)\s+(?:was|has been|is)\s+received\.?$", "", cleaned).strip()
    company = clean_capture(cleaned) if cleaned else None
    if not company:
        return None
    lowered = company.lower().strip(" |")
    compact = re.sub(r"[^a-z0-9]", "", lowered)
    if lowered in _GENERIC_COMPANY_WORDS or lowered in _ATS_OR_BOARD_NAMES or compact in _ATS_OR_BOARD_NAMES:
        return None
    if "@" in company or _looks_like_address(company) or _looks_like_subject_or_fragment(company):
        return None
    if email is not None:
        display, _addr = split_address(email.from_addr)
        if (
            display
            and company.lower() == display.lower()
            and _looks_like_person_name(display)
            and not _mailbox_is_generic(email.from_addr)
        ):
            return None
    return company


def _mailbox_is_generic(header: str) -> bool:
    _name, addr = split_address(header)
    local = addr.split("@", 1)[0].lower() if "@" in addr else ""
    if not local:
        return False
    if any(token in local for token in ("noreply", "no-reply", "donotreply", "notification")):
        return True
    return local in {"jobs", "careers", "hiring", "hr", "info", "recruiting", "talent", "mail"}


def _safe_display_company(email: EmailMessage) -> str | None:
    """Employer from the From display name. A person or a bare city label is not one."""
    display, _addr = split_address(email.from_addr)
    if _looks_like_person_name(display or "") and not _mailbox_is_generic(email.from_addr):
        return None
    return _usable_company(display, email)


def _company_from_subject(subject: str) -> str | None:
    text = bare_subject(subject)
    for pattern in _SUBJECT_COMPANY:
        match = pattern.search(text)
        if match:
            company = _usable_company(match.group(1))
            if company:
                return company
    return None


def _company_from_signature(body: str, skip: str = "") -> str | None:
    match = re.search(
        r"(?im)^(?:thank you|best regards|thanks|regards|sincerely|cheers|best)[,!]?\s*$",
        body or "",
    )
    if not match:
        return None
    skipped = {skip.lower()} if skip else set()
    for raw in (body or "")[match.end() :].splitlines():
        line = raw.strip().strip("-").strip()
        if not line or "@" in line or line.lower().startswith("http"):
            continue
        if line.lower() in skipped or _looks_like_person_name(line):
            continue
        company = _usable_company(line)
        if company:
            return company
    return None


def _domain_blocked(domain: str) -> bool:
    host = (domain or "").lower()
    if not host or host in _WEBMAIL_DOMAINS:
        return True
    if host.endswith(".gov") or host in {"example.com", "example.org", "example.net"}:
        return True
    return any(host == item or host.endswith("." + item) for item in _BOARD_OR_ATS_DOMAINS)


def _company_from_domain(domain: str) -> str | None:
    if _domain_blocked(domain):
        return None
    host = domain.lower()
    parts = [part for part in host.split(".") if part]
    if len(parts) < 2:
        return None
    label = parts[-2]
    if label in {"mail", "email", "smtp", "jobs", "careers", "noreply", "notifications"}:
        if len(parts) >= 3:
            label = parts[-3]
        else:
            return None
    if not label or label in {"nyc", "cityofnewyork", "state"}:
        return None
    words = [chunk.capitalize() for chunk in re.split(r"[-_]+", label) if chunk and not chunk.isdigit()]
    return _usable_company(" ".join(words)) if words else None


def _company_from_icims_host(domain: str) -> str | None:
    host = (domain or "").lower()
    if not host.endswith(".icims.com"):
        return None
    label = host[: -len(".icims.com")].split(".")[-1]
    if not label or label in {"www", "jobs", "careers", "talent", "secure"}:
        return None
    return _usable_company(label.replace("-", " ").title())


def fill_company(email: EmailMessage, current: str | None = None, owner_email: str = "") -> str | None:
    """Employer from the label, subject, sender, signature, or a non-board domain."""
    found = _usable_company(current, email)
    if found and not _is_domain_abbrev(found, email):
        return found
    if is_owner_sent(email, owner_email):
        display, _addr = split_address(email.to_addr)
        person = _looks_like_person_name(display or "") and not _mailbox_is_generic(email.to_addr)
        recipient = None if person else _usable_company(display)
        return (
            recipient
            or _company_from_subject(email.subject)
            or (None if person else _company_from_domain(sender_domain(email.to_addr)))
        )
    display_name, _addr = split_address(email.from_addr)
    named = (
        _company_from_subject(email.subject)
        or _safe_display_company(email)
        or _company_from_signature(email.body, display_name)
        or _company_from_icims_host(sender_domain(email.from_addr))
        or _usable_company(_generic_company(email.subject, email.body), email)
    )
    if named:
        return named
    if found:
        return found
    status, _reason = detect_message_status(email)
    if status is None and not looks_like_job_email(email):
        return None
    return _company_from_domain(sender_domain(email.from_addr))


def decide_without_model(
    email: EmailMessage,
    owner_email: str = "",
    thread_company: str | None = None,
    thread_role: str | None = None,
) -> RouteDecision:
    """Rules decision for the Claude queue. Does not call a model.

    A clear body status is enough when the employer can be read from the
    message. Sent mail uses the subject, a Company line, or the recipient.
    A reply or reminder inherits the employer already known on its thread.
    """
    decision = route_email(email, owner_email)
    if decision.action == "skip":
        return decision
    hints = decision.hints
    filled = fill_company(email, hints.company, owner_email)
    thread_named = _usable_company(thread_company)
    if thread_named and (not filled or _is_domain_abbrev(filled, email)):
        filled = thread_named
    elif not filled:
        filled = thread_named
    if filled:
        hints = hints.model_copy(update={"company": filled})
    if thread_role and not hints.role:
        hints = hints.model_copy(update={"role": thread_role})
    if decision.action == "rules" and decision.classification is not None:
        classified = decision.classification
        if filled and classified.company != filled:
            classified = classified.model_copy(update={"company": filled})
        if thread_role and not classified.role:
            classified = classified.model_copy(update={"role": thread_role})
        if _usable_company(classified.company, email):
            return RouteDecision(action="rules", hints=hints, classification=classified)
    decided = offline_classification(email, hints)
    if decided is None:
        return RouteDecision(action="llm", hints=hints)
    return RouteDecision(action="rules", hints=hints, classification=decided)


def route_email(email: EmailMessage, owner_email: str = "") -> RouteDecision:
    excluded, why = exclusion_reason(email)
    if excluded:
        return RouteDecision(action="skip", skip_reason=why)

    extracted = extract_fields(email, owner_email=owner_email)
    body_status, body_reason = detect_message_status(email)
    hints = extracted.model_copy(update={"body_status": body_status, "body_reason": body_reason})
    filled = fill_company(email, hints.company, owner_email)
    if filled:
        hints = hints.model_copy(update={"company": filled})
    elif hints.company and not _usable_company(hints.company, email):
        hints = hints.model_copy(update={"company": None})

    # A clear body status decides Workday, Greenhouse, and everyone else.
    # requires_llm only remains when the body does not say which status it is.
    if body_status is not None and hints.company:
        return RouteDecision(
            action="rules",
            hints=hints,
            classification=_rules_label(hints, body_status, body_reason or hints.template_reason),
        )

    if hints.high_confidence and hints.company and not hints.requires_llm:
        return RouteDecision(
            action="rules",
            hints=hints,
            classification=Classification(
                company=hints.company,
                role=hints.role,
                status=Status.APPLIED,
                confidence=0.95,
                reason=hints.template_reason or "Matched a confirmation template.",
                method="rules",
                source=hints.source or "Email",
                is_application=True,
            ),
        )

    job_like = bool(hints.source) or looks_like_job_email(email) or is_ambiguous_subject(email.subject)
    if not job_like:
        return RouteDecision(action="skip", skip_reason="Not a job-application email", hints=hints)
    return RouteDecision(action="llm", hints=hints)


def extract_fields(email: EmailMessage, owner_email: str = "") -> RuleHints:
    if is_owner_sent(email, owner_email):
        # Never read a cover letter for the employer. Starbucks in the prose
        # is not the company on the To line.
        return _extract_sent(email)

    domain = sender_domain(email.from_addr)
    subject = bare_subject(email.subject)
    body = email.body

    if domain.endswith("ziprecruiter.com"):
        return _ziprecruiter(subject, body)
    if domain.endswith("workablemail.com") or domain.endswith("workable.com"):
        return _workable(subject, body)
    if domain.endswith("linkedin.com"):
        return _linkedin(subject, body)
    if "handshake" in domain:
        return _handshake(subject, body)
    if domain.endswith("indeed.com"):
        return _indeed(subject, body)
    if domain.endswith("careerplug.com"):
        return _careerplug(email.from_addr, subject, body)
    if domain.endswith("myworkday.com"):
        return _workday(email.from_addr, body)
    if domain.endswith("greenhouse-mail.io") or domain.endswith("greenhouse.io"):
        return _ats_hint("Greenhouse", email.from_addr, subject, body)
    if domain.endswith("ashbyhq.com"):
        return _ats_hint("Ashby", email.from_addr, subject, body)
    if domain.endswith("icims.com"):
        return _ats_hint("iCIMS", email.from_addr, subject, body)
    if domain.endswith("dayforcehcm.com") or domain.endswith("dayforce.com"):
        return _ats_hint("Dayforce", email.from_addr, subject, body)
    if domain.endswith("gem.com"):
        return _ats_hint("Gem", email.from_addr, subject, body)

    return RuleHints(
        company=_generic_company(subject, body),
        role=extract_role(body),
    )


def is_owner_sent(email: EmailMessage, owner_email: str) -> bool:
    if "SENT" in email.label_ids:
        return True
    if not owner_email:
        return False
    _name, addr = split_address(email.from_addr)
    return addr.lower() == owner_email.lower()


def extract_role(body: str) -> str | None:
    patterns = (
        r"(?im)^role:\s*(.+)$",
        r"(?im)^position:\s*(.+)$",
        r"(?i)you applied for\s+(.+)",
        r"(?i)application for\s+(.+)",
        r"(?i)for the\s+(.+?)\s+role",
    )
    for pattern in patterns:
        match = re.search(pattern, body)
        if match:
            role = clean_capture(match.group(1))
            if role:
                return role
    return None


def _generic_company(subject: str, body: str) -> str | None:
    return (
        _company_line(body)
        or _search_company(r"[Aa]pplication to\s+([A-Z][^.,\n]{1,80})", body)
        or _search_company(r"[Aa]pplying to\s+([A-Z][^.,\n]{1,80})", f"{subject}\n{body}")
        or _thanks_company(subject)
        or _thanks_company(body)
        or _search_company(r"[Ii]nterest in\s+([A-Z][^.,\n]{1,80})", f"{subject}\n{body}")
        or _search_company(r"\bat ([A-Z][^.,\n]{1,80})", body)
    )


def _company_line(body: str) -> str | None:
    match = re.search(r"(?im)^company:\s*(.+)$", body)
    if not match:
        return None
    company = _usable_company(clean_capture(match.group(1)))
    if not company or company.lower() in _NOT_A_COMPANY:
        return None
    return company


_NOT_A_COMPANY = {
    "the employer",
    "the company",
    "the team",
    "the role",
    "this role",
    "this time",
    "your application",
}


def _search_company(pattern: str, text: str) -> str | None:
    match = re.search(pattern, text)
    if not match:
        return None
    captured = re.sub(r"(?i)\s+(?:was|has been|is)\s+received\.?$", "", match.group(1)).strip()
    company = _usable_company(clean_capture(captured))
    if not company or company.lower() in _NOT_A_COMPANY:
        return None
    return company


def _ziprecruiter(subject: str, body: str) -> RuleHints:
    role = None
    if re.search(r"application is complete", subject, re.IGNORECASE):
        quoted = re.search(r"""["“']([^"”']+)["”']""", subject)
        if quoted:
            role = clean_capture(quoted.group(1))
    company = _search_company(r"\bat ([^!\n]{2,80})!", body) or _company_line(body)
    return RuleHints(
        company=company,
        role=role,
        source="ZipRecruiter",
        high_confidence=bool(role and company),
        template_reason='ZipRecruiter subject: Your "role" application is complete.',
    )


def _workable(subject: str, body: str) -> RuleHints:
    company = _thanks_company(subject) or _thanks_company(body)
    role = extract_role(body)
    return RuleHints(
        company=company,
        role=role,
        source="Workable",
        high_confidence=bool(company),
        template_reason="Workable “Thanks for applying to {company}”.",
    )


def _linkedin(subject: str, body: str) -> RuleHints:
    match = re.search(r"(?i)^your application was sent to\s+(.+)$", subject)
    if not match:
        match = re.search(r"(?i)^your application to\s+(.+?)\s+was sent$", subject)
    company = clean_capture(match.group(1)) if match else _generic_company(subject, body)
    role = extract_role(body)
    return RuleHints(
        company=company,
        role=role,
        source="LinkedIn",
        high_confidence=bool(company and role and match),
        template_reason="LinkedIn “Your application was sent to {company}”.",
    )


def _handshake(subject: str, body: str) -> RuleHints:
    match = re.search(r"(?i)^application sent to\s+(.+)$", subject)
    company = clean_capture(match.group(1)) if match else None
    return RuleHints(
        company=company,
        role=extract_role(body),
        source="Handshake",
        high_confidence=bool(company),
        template_reason="Handshake “Application sent to {company}”.",
    )


def _indeed(subject: str, body: str) -> RuleHints:
    match = re.search(r"(?i)^indeed application:\s*(.+)$", subject)
    role = clean_capture(match.group(1)) if match else extract_role(body)
    company = _company_line(body) or _generic_company(subject, body)
    return RuleHints(
        company=company,
        role=role,
        source="Indeed",
        high_confidence=bool(role and company and match),
        template_reason="Indeed “Indeed Application: {role}”.",
    )


def _careerplug(from_addr: str, subject: str, body: str) -> RuleHints:
    confirmation = bool(
        re.search(
            r"application received|thank you for applying|thanks for applying|"
            r"we received your application",
            f"{subject}\n{body}",
            re.IGNORECASE,
        )
    )
    company = _thanks_company(subject) or _thanks_company(body) or _company_line(body)
    if not company:
        display, _addr = split_address(from_addr)
        cleaned = clean_capture(display)
        if cleaned and cleaned.lower() not in {"careerplug", "notifications"}:
            company = cleaned
    return RuleHints(
        company=company,
        role=extract_role(body),
        source="CareerPlug",
        high_confidence=bool(confirmation and company),
        template_reason="CareerPlug application confirmation.",
    )


def _workday(from_addr: str, body: str) -> RuleHints:
    company = company_from_workday_address(from_addr) or _generic_company("", body)
    return RuleHints(
        company=company,
        role=extract_role(body),
        source="Workday",
        requires_llm=True,
        template_reason="Workday status is read from the body by the model.",
    )


def _ats_hint(source: str, from_addr: str, subject: str, body: str) -> RuleHints:
    display, _addr = split_address(from_addr)
    display_company = _usable_company(clean_capture(display))
    if display_company and display_company.lower() in {source.lower(), "no reply", "notifications"}:
        display_company = None
    company = _generic_company(subject, body) or display_company
    return RuleHints(
        company=company,
        role=extract_role(body),
        source=source,
        requires_llm=True,
        template_reason=f"{source} status is read from the body by the model.",
    )


def _extract_sent(email: EmailMessage) -> RuleHints:
    subject = bare_subject(email.subject)
    match = _SENT_SUBJECT.match(subject)
    role = clean_capture(match.group(1)) if match else None
    # Group 2 of the subject pattern is the applicant's own name, not the employer.
    company = _company_line(email.body)
    if not company:
        applied = re.search(r"(?i)^application for\s+(.+?)\s+at\s+(.+)$", subject)
        if applied:
            role = role or clean_capture(applied.group(1))
            company = clean_capture(applied.group(2))
    if not company:
        display, _addr = split_address(email.to_addr)
        company = clean_capture(display)
        _display, addr = split_address(email.to_addr)
        local = addr.split("@", 1)[0].lower() if "@" in addr else ""
        generic_mailbox = local in {"jobs", "careers", "hiring", "hr", "info", "recruiting", "talent"}
        person = bool(company) and _looks_like_person_name(company)
        if company and (re.search(r"\S+@\S+\.\S+", company) or (person and not generic_mailbox)):
            company = None
        company = _usable_company(company)
    if not company and (role or re.search(r"(?i)\bapplication\b", subject)):
        display, _addr = split_address(email.to_addr)
        if not (_looks_like_person_name(display or "") and not _mailbox_is_generic(email.to_addr)):
            company = _company_from_domain(sender_domain(email.to_addr))
    return RuleHints(
        company=company,
        role=role,
        source="Sent",
        high_confidence=bool(company and (role or re.search(r"(?i)\bapplication\b", subject))),
        template_reason="Sent mail. Employer from the subject, a Company line, or the recipient.",
    )


def _thanks_company(text: str) -> str | None:
    match = re.search(r"(?i)thank(?:s| you) for applying to\s+(.+)", text)
    if not match:
        return None
    captured = re.sub(r"(?i)^(?:the\s+)?role at\s+", "", match.group(1)).strip()
    return _usable_company(clean_capture(captured))
