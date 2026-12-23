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
            r"please (?:complete|submit|upload|fill out|respond|reply|sign)",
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
            r"successfully submitted",
            r"submitted successfully",
            r"has been received",
            r"was viewed",
            r"received your resume",
            r"we(?:'|’)ll contact you if",
            r"we will contact you if",
            r"if there(?:'|’)s a match",
            r"if there is a match",
            r"if we find a match",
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
    """
    text = body or ""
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
        status, reason = detect_body_status(email.body)
    if status is not None and hints.company:
        return _rules_label(hints, status, reason or "Body status from local rules.")
    if hints.high_confidence and hints.company and not hints.requires_llm and status is None:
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


def _safe_display_company(email: EmailMessage) -> str | None:
    """Employer from the From display name. A person or a bare city label is not one."""
    display, _addr = split_address(email.from_addr)
    company = clean_capture(display)
    if not company:
        return None
    generic = {
        "jobs",
        "careers",
        "hiring",
        "no reply",
        "noreply",
        "notifications",
        "recruiting",
        "nyc",
        "the",
    }
    if company.lower() in generic or "@" in company:
        return None
    words = company.split()
    if len(words) == 2 and all(re.fullmatch(r"[A-Z][a-z]+", word) for word in words):
        return None
    return company


def decide_without_model(email: EmailMessage, owner_email: str = "") -> RouteDecision:
    """Rules decision for the Claude queue. Does not call a model.

    A clear body status is enough when the employer can be read from the
    message. Sent mail uses the subject, a Company line, or the recipient.
    """
    decision = route_email(email, owner_email)
    if decision.action != "llm":
        return decision
    hints = decision.hints
    if not hints.company:
        filled = _safe_display_company(email)
        if filled:
            hints = hints.model_copy(update={"company": filled})
    decided = offline_classification(email, hints)
    if decided is None:
        return RouteDecision(action="llm", hints=hints)
    return RouteDecision(action="rules", hints=hints, classification=decided)


def route_email(email: EmailMessage, owner_email: str = "") -> RouteDecision:
    excluded, why = exclusion_reason(email)
    if excluded:
        return RouteDecision(action="skip", skip_reason=why)

    extracted = extract_fields(email, owner_email=owner_email)
    body_status, body_reason = detect_body_status(email.body)
    hints = extracted.model_copy(update={"body_status": body_status, "body_reason": body_reason})
    if body_status is not None and not hints.company:
        display, _addr = split_address(email.from_addr)
        display_company = clean_capture(display)
        generic = {"jobs", "careers", "hiring", "no reply", "noreply", "notifications", "recruiting"}
        if display_company and display_company.lower() not in generic:
            hints = hints.model_copy(update={"company": display_company})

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
        or _search_company(r"[Ii]nterest in\s+([A-Z][^.,\n]{1,80})", f"{subject}\n{body}")
        or _search_company(r"\bat ([A-Z][^.,\n]{1,80})", body)
    )


def _company_line(body: str) -> str | None:
    match = re.search(r"(?im)^company:\s*(.+)$", body)
    if not match:
        return None
    company = clean_capture(match.group(1))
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
    company = clean_capture(match.group(1))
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
    display_company = clean_capture(display)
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
        person = (
            bool(company)
            and len(company.split()) == 2
            and all(re.fullmatch(r"[A-Z][a-z]+", word) for word in company.split())
        )
        if company and (re.search(r"\S+@\S+\.\S+", company) or (person and not generic_mailbox)):
            company = None
    return RuleHints(
        company=company,
        role=role,
        source="Sent",
        high_confidence=bool(company),
        template_reason="Sent mail. Employer from the subject, a Company line, or the recipient.",
    )


def _thanks_company(text: str) -> str | None:
    match = re.search(r"(?i)thank(?:s| you) for applying to\s+(.+)", text)
    if not match:
        return None
    return clean_capture(match.group(1))
