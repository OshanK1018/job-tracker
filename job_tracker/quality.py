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
    "fandango.com",
    "nike.com",
    "disneystore.com",
    "shopdisney.com",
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

_APPLICATION_SIGNAL = (
    "application",
    "applied",
    "interview",
    "recruiter",
    "phone screen",
    "thank you for applying",
    "your application",
    "candidate",
    "we'll contact you if",
    "we will contact you if",
    "if there's a match",
    "if there is a match",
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


def is_non_job(email: EmailMessage, classification: Classification, denylist: set[str]) -> str:
    """Return a reason to drop the message, or an empty string to keep it."""
    if classification.is_application is False:
        return "Model marked the message as not job related"
    domain = sender_domain(email.from_addr)
    for denied in denylist:
        if domain == denied or domain.endswith("." + denied):
            return f"Sender domain {domain} is on the denylist"
    text = f"{email.subject}\n{email.body}".lower()
    has_unsubscribe = bool(email.list_unsubscribe) or "unsubscribe" in text
    promo = any(phrase in text for phrase in _PROMO)
    signal = any(phrase in text for phrase in _APPLICATION_SIGNAL)
    if has_unsubscribe and promo and not signal:
        return "Promotional mail with no application signal"
    return ""


def sanitize_company(raw: str | None, from_header: str = "") -> str | None:
    """Drop markdown, URLs, and sentence fragments. Prefer a clean display name."""
    display = _display_company(from_header)
    had_link = bool(raw) and ("http" in raw.lower() or "](" in raw)
    if had_link and display:
        return display
    cleaned = _tidy_company(raw)
    if cleaned and not _company_is_junk(cleaned):
        return cleaned
    return display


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


def _display_company(from_header: str) -> str | None:
    name, _addr = split_address(from_header)
    cleaned = clean_capture(name)
    if not cleaned or cleaned.lower() in _GENERIC_DISPLAY:
        return None
    if _company_is_junk(cleaned):
        return None
    return cleaned
