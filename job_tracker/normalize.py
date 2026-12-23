import re

from job_tracker.constants import MISSING_ROLE

_INVISIBLE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff\u00ad]")
_COPYRIGHT_PREFIX = re.compile(r"(?i)^\s*(?:\(c\)|©|\(copyright\)|copyright)\s*(?:\d{4})?\s*")
_RIGHTS_RESERVED = re.compile(r"(?i)\s*(?:,?\s*)?all rights reserved\.?\s*$")
_REMINDER_PREFIX = re.compile(r"(?i)^reminder:\s*")
_YOUR_PREFIX = re.compile(r"(?i)^your\s+")
_VIDEO_SUFFIX = re.compile(r"(?i)\s+(?:video(?:\s+interview)?|interview)\s*$")
_PERSON_AT_ORG = re.compile(r"^([A-Z][a-z]+)\s+at\s+(.+)$")
_TRAILING_CLAUSE = re.compile(
    r"(?i)(?:\s+and giving us\b|\s+for giving us\b|!\s+We\b|,\s+we\b|\s+and taking the time\b).*$"
)
_LEGAL_SUFFIX_PERIOD = re.compile(r"(?i)(?:\binc|\bs\.a|\bp\.c)\.$")


def strip_invisible(text: str) -> str:
    return _INVISIBLE.sub("", text or "")


def clean_company_candidate(raw: str | None) -> str:
    """Strip copyright, reminder, and person-at-org wrappers from a company string."""
    text = strip_invisible(raw or "").strip()
    if not text:
        return ""
    text = _COPYRIGHT_PREFIX.sub("", text).strip()
    text = _RIGHTS_RESERVED.sub("", text).strip(" ,")
    keep_period = bool(_LEGAL_SUFFIX_PERIOD.search(text))
    if not keep_period:
        text = text.rstrip(".")
    elif not text.endswith("."):
        text += "."
    text = _REMINDER_PREFIX.sub("", text).strip()
    text = _TRAILING_CLAUSE.sub("", text).strip(" ,!")
    if _YOUR_PREFIX.match(text) and _VIDEO_SUFFIX.search(text):
        text = _YOUR_PREFIX.sub("", text).strip()
        text = _VIDEO_SUFFIX.sub("", text).strip()
    person_at = _PERSON_AT_ORG.match(text)
    if person_at and person_at.group(1).lower() not in {"people", "jobs", "careers", "team"}:
        text = person_at.group(2).strip()
    return text


_COMPANY_SUFFIX = re.compile(r"\b(incorporated|inc|llc|llp|ltd|limited|corp|corporation|company|co|plc|lp)\b")
# Trailing words that do not make a second employer. "Insurance" is not in
# this list: Mercury and Mercury Insurance are different companies.
_TRAILING_ORG = (
    "staffing group",
    "health system",
    "consulting",
    "foundation",
)
_ATS_SUFFIX = re.compile(
    r"(?i)\s*@\s*(?:icims|greenhouse|lever|workday|myworkday|taleo|bamboohr|jazzhr|applytojob|"
    r"ashby|jobvite|workable|smartrecruiters|ukg|paylocity|successfactors|ultipro|careerplug)\b.*$"
)
_UNKNOWN_BOARD = re.compile(r"(?i)^unknown\s*\(([^)]+)\)\s*$")
_RECRUITING_TEAM = re.compile(r"^(?:the\s+)?(.+?)\s+(?:recruitment|recruiting|talent acquisition)\s+team$")
_RECRUITING_TEAM_DISPLAY = re.compile(
    r"(?i)^(?:the\s+)?(.+?)\s+(?:recruitment|recruiting|talent acquisition)\s+team$"
)

# Abbreviations and spelling variants that are the same employer.
# Roles stay on their own rows. Keys are the output of _company_key plus the
# trailing-organization trim below.
_COMPANY_ALIASES = {
    "mta": "metropolitan transportation authority",
    "mta new york city transit": "metropolitan transportation authority",
    "astoncarter": "aston carter",
    "jennifertemps": "jennifer temps",
    "rentquestnyc": "rent quest nyc",
    "nyu langone": "nyu langone health",
    "nyu langone health system": "nyu langone health",
    "nyu langone hospitals": "nyu langone health",
    "center for family support": "center for family support",
    "center for family support cfs": "center for family support",
    "the center for family support": "center for family support",
    "the center for family support cfs": "center for family support",
}

_CANONICAL_COMPANY = {
    "metropolitan transportation authority": "Metropolitan Transportation Authority",
    "aston carter": "Aston Carter",
    "jennifer temps": "Jennifer Temps",
    "rent quest nyc": "Rent Quest NYC",
    "nyu langone health": "NYU Langone Health",
    "center for family support": "The Center for Family Support",
    "compu vision": "Compu-Vision",
    "beacon hill": "Beacon Hill",
    "orsero group": "Orsero Group",
    "trexquant investment": "Trexquant Investment",
    "tunnel to towers": "Tunnel to Towers",
    "city of new york": "City of New York",
    "oakwood dental arts": "Oakwood Dental Arts",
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
    if text.startswith("the "):
        text = text[4:]
    for phrase in _TRAILING_ORG:
        if text.endswith(" " + phrase):
            text = text[: -(len(phrase) + 1)].strip()
    if text.startswith("gruppo "):
        text = f"{text[len('gruppo ') :]} group"
    return _COMPANY_ALIASES.get(text, text)


def company_display_name(name: str) -> str:
    """Prefer the employer over an abbreviation or a recruiting-team label."""
    stripped = strip_ats_suffix(name.strip()).strip(" \t\"'`“”‘’*")
    stripped = re.sub(r"^[\s\"'`“”‘’*]+", "", stripped)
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
