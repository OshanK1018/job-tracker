import re
from email.utils import parseaddr

_GENERIC_LOCAL = {
    "no-reply",
    "noreply",
    "do-not-reply",
    "donotreply",
    "notifications",
    "notification",
    "workday",
    "mail",
    "info",
    "jobs",
    "careers",
    "hiring",
}

_GENERIC_DISPLAY = {
    "careerplug",
    "ziprecruiter",
    "indeed",
    "linkedin",
    "handshake",
    "workable",
    "workday",
    "greenhouse",
    "ashby",
    "dice",
    "no reply",
    "noreply",
    "notifications",
    "do not reply",
}


def split_address(header: str) -> tuple[str, str]:
    name, addr = parseaddr(header or "")
    return name.strip().strip('"'), addr.strip()


def sender_domain(header: str) -> str:
    _name, addr = split_address(header)
    if "@" not in addr:
        return ""
    return addr.split("@", 1)[1].lower()


def bare_subject(subject: str) -> str:
    text = subject.strip()
    return re.sub(r"^(?:re|fw|fwd)\s*:\s*", "", text, flags=re.IGNORECASE).strip()


def clean_capture(value: str | None, *, limit: int = 100) -> str | None:
    if not value:
        return None
    text = value.strip().strip("\"'“”")
    text = re.sub(r"\s+", " ", text)
    text = re.split(r"\.\s+|\s+[|•·]\s+|\s+-\s+", text)[0]
    text = text.strip(" \t.,-–—:;!")
    if len(text) < 2 or len(text) > limit:
        return None
    return text


def company_from_workday_address(header: str) -> str | None:
    """Workday often puts the employer only in the From local part.

    ``acme@myworkday.com`` becomes ``Acme``. Generic locals such as
    ``no-reply`` are ignored. A human display name wins when it is present.
    """
    name, addr = split_address(header)
    display = clean_capture(name)
    if display and display.lower() not in _GENERIC_DISPLAY:
        return display
    local = addr.split("@", 1)[0].lower() if "@" in addr else ""
    if not local or local in _GENERIC_LOCAL:
        return None
    words = [word for word in re.split(r"[._-]+", local) if word and not word.isdigit()]
    if not words:
        return None
    return " ".join(word.capitalize() for word in words)


def human_contact(header: str) -> str:
    """Return a reply address when the sender is not a bulk no-reply mailbox."""
    _name, addr = split_address(header)
    addr = addr.lower()
    if "@" not in addr:
        return ""
    local = addr.split("@", 1)[0]
    if re.search(
        r"no[-_.]?reply|do[-_.]?not[-_.]?reply|notifications?|mailer-daemon|jobalerts",
        local,
    ):
        return ""
    return addr
