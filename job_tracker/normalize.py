import re

from job_tracker.constants import MISSING_ROLE

_COMPANY_SUFFIX = re.compile(r"\b(incorporated|inc|llc|ltd|limited|corp|corporation|company|co|plc)\b")
_ATS_SUFFIX = re.compile(
    r"(?i)\s*@\s*(?:icims|greenhouse|lever|workday|myworkday|taleo|bamboohr|jazzhr|applytojob|"
    r"ashby|jobvite|workable|smartrecruiters|ukg|paylocity|successfactors|ultipro|careerplug)\b.*$"
)
_UNKNOWN_BOARD = re.compile(r"(?i)^unknown\s*\(([^)]+)\)\s*$")
_RECRUITING_TEAM = re.compile(r"^(?:the\s+)?(.+?)\s+(?:recruitment|recruiting|talent acquisition)\s+team$")
_RECRUITING_TEAM_DISPLAY = re.compile(
    r"(?i)^(?:the\s+)?(.+?)\s+(?:recruitment|recruiting|talent acquisition)\s+team$"
)

# Abbreviations that are the same employer. Roles stay on their own rows.
_COMPANY_ALIASES = {
    "mta": "metropolitan transportation authority",
}

_CANONICAL_COMPANY = {
    "metropolitan transportation authority": "Metropolitan Transportation Authority",
}


def strip_ats_suffix(name: str) -> str:
    """'Chenega Corp @ icims' is Chenega Corp."""
    return _ATS_SUFFIX.sub("", name or "").strip()


def normalize_company(name: str) -> str:
    raw = strip_ats_suffix((name or "").strip())
    unknown = _UNKNOWN_BOARD.match(raw)
    if unknown:
        board = _company_key(unknown.group(1))
        return f"unknown {board}".strip()
    text = _company_key(raw)
    team = _RECRUITING_TEAM.match(text)
    if team:
        text = team.group(1).strip()
    return _COMPANY_ALIASES.get(text, text)


def company_display_name(name: str) -> str:
    """Prefer the employer over an abbreviation or a recruiting-team label."""
    stripped = strip_ats_suffix(name.strip())
    team = _RECRUITING_TEAM_DISPLAY.match(stripped)
    if team:
        stripped = team.group(1).strip()
    canonical = _CANONICAL_COMPANY.get(normalize_company(stripped))
    return canonical or stripped


def _company_key(name: str) -> str:
    text = re.sub(r"\([^)]*\)", " ", name)
    text = re.sub(r"(?i)\bheadquarters\b", " ", text)
    text = text.lower().replace("&", " and ")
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


_ROLE_SUFFIX = re.compile(r"^(.*)\s+[-–—|]\s+(.*)$")
_ROLE_BOILERPLATE = frozenset({"agent", "team", "member"})


def strip_role_decoration(role: str | None, company: str = "") -> str:
    """Drop a trailing company or boilerplate suffix from a title.

    ``Receptionist - State Farm Agent Team Member`` and ``Receptionist`` are
    the same role at State Farm. A one-word title is left unchanged, so
    ``Designer`` does not become a match for ``Interior Designer``.
    """
    if not role:
        return ""
    text = role.strip()
    company_words = set(normalize_company(company).split()) if company else set()
    while text:
        match = _ROLE_SUFFIX.match(text)
        if not match:
            break
        head, suffix = match.group(1).strip(), match.group(2).strip()
        if not head or not _suffix_is_decoration(suffix, company_words):
            break
        text = head
    return text


def _suffix_is_decoration(suffix: str, company_words: set[str]) -> bool:
    words = set(normalize_role(suffix).split())
    if not words:
        return False
    if company_words and words == company_words:
        return True
    extra = words - company_words
    if company_words and company_words <= words and extra <= _ROLE_BOILERPLATE:
        return True
    return words <= _ROLE_BOILERPLATE


def display_role(role: str | None, company: str = "") -> str:
    stripped = strip_role_decoration(role, company).strip()
    if stripped:
        return stripped
    return (role or "").strip()


def prefer_role_display(current: str, candidate: str, company: str = "") -> str:
    """Keep the clean title when the other one only adds a company suffix."""
    current_shown = display_role(current, company)
    candidate_shown = display_role(candidate, company)
    current_core = normalize_role(current_shown)
    candidate_core = normalize_role(candidate_shown)
    if not candidate_core:
        return current_shown or (current or "").strip()
    if not current_core or current_core == candidate_core:
        if current_core == candidate_core and len(candidate_shown) < len(current_shown):
            return candidate_shown
        return current_shown or candidate_shown
    if len(candidate_core) > len(current_core):
        return candidate_shown
    return current_shown


def roles_similar(left: str | None, right: str | None, company: str = "") -> bool:
    """True when two titles are the same job with a small wording difference."""
    a = normalize_role(strip_role_decoration(left, company))
    b = normalize_role(strip_role_decoration(right, company))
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
    role_key = normalize_role(strip_role_decoration(role, company))
    if role_key:
        return f"{company_key}||{role_key}"
    # No-role mail shares one key per company. A later pass keeps it separate
    # only when that company already has two different roles.
    return f"{company_key}||{MISSING_ROLE}"
