import re

from job_tracker.constants import MISSING_ROLE

_COMPANY_SUFFIX = re.compile(r"\b(incorporated|inc|llc|ltd|limited|corp|corporation|company|co|plc)\b")


def normalize_company(name: str) -> str:
    text = name.lower().replace("&", " and ")
    text = text.replace("…", " ").replace("...", " ")
    text = text.replace(".", "")
    text = text.replace("'", "").replace("’", "")
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    text = _COMPANY_SUFFIX.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_role(role: str | None) -> str:
    if not role:
        return ""
    text = role.lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9\s+#/]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def roles_similar(left: str | None, right: str | None) -> bool:
    """True when two titles are the same job with a small wording difference."""
    a = normalize_role(left)
    b = normalize_role(right)
    if not a or not b or (a != b and (len(a.split()) < 2 or len(b.split()) < 2)):
        return a == b and bool(a)
    if a == b:
        return True
    left_words = set(a.split())
    right_words = set(b.split())
    if min(len(left_words), len(right_words)) < 2:
        return False
    if len(left_words) <= len(right_words):
        shorter, longer = left_words, right_words
    else:
        shorter, longer = right_words, left_words
    if shorter <= longer:
        return True
    shared = len(left_words & right_words)
    return shared >= 2 and shared / min(len(left_words), len(right_words)) >= 0.8


def application_key(company: str, role: str | None, thread_id: str = "") -> str:
    """Role-bearing applications merge across threads.

    Role-less mail also shares one key per company. ``merge_applications``
    leaves that row alone only when the company already has two different roles.
    """
    company_key = normalize_company(company)
    if not company_key:
        return ""
    role_key = normalize_role(role)
    if role_key:
        return f"{company_key}||{role_key}"
    # No-role mail shares one key per company. A later pass keeps it separate
    # only when that company already has two different roles.
    return f"{company_key}||{MISSING_ROLE}"
