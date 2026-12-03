import re

from job_tracker.constants import MISSING_ROLE

_COMPANY_SUFFIX = re.compile(r"\b(incorporated|inc|llc|ltd|limited|corp|corporation|company|co|plc)\b")


def normalize_company(name: str) -> str:
    text = name.lower().replace("&", " and ")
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


def application_key(company: str, role: str | None, thread_id: str = "") -> str:
    """Role-bearing applications merge across threads.

    When the role is missing, the Gmail thread stays part of the key so two
    role-less applications at the same company are not collapsed.
    """
    company_key = normalize_company(company)
    if not company_key:
        return ""
    role_key = normalize_role(role)
    if role_key:
        return f"{company_key}||{role_key}"
    return f"{company_key}||{MISSING_ROLE}||{thread_id}"
