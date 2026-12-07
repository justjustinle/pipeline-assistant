"""Cleaning company names and domains, so two systems' records can be compared."""
import re
from difflib import SequenceMatcher

LEGAL_WORDS = {
    "ltd", "limited", "inc", "incorporated", "plc", "llc", "llp", "gmbh", "group", "holdings",
    "co", "corp", "corporation", "company", "the", "uk", "service", "services",
}
PERSONAL_DOMAINS = {"gmail.com", "outlook.com", "hotmail.com", "hotmail.co.uk", "yahoo.com",
                    "yahoo.co.uk", "icloud.com", "live.com"}


def normalize_name(name: str | None) -> str:
    if not name:
        return ""
    s = name.lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    words = [w for w in s.split() if w not in LEGAL_WORDS]
    return " ".join(words)


def name_similarity(a: str | None, b: str | None) -> float:
    """0..1. Compares cleaned names, and also with spaces removed ("Blue Yonder" vs "BlueYonder")."""
    na, nb = normalize_name(a), normalize_name(b)
    if not na or not nb:
        return 0.0
    return max(SequenceMatcher(None, na, nb).ratio(),
               SequenceMatcher(None, na.replace(" ", ""), nb.replace(" ", "")).ratio())


def domain_from_email(email: str | None) -> str | None:
    if not email or "@" not in email:
        return None
    return email.rsplit("@", 1)[1].strip().lower() or None


def domain_from_url(url: str | None) -> str | None:
    if not url:
        return None
    s = re.sub(r"^[a-z]+://", "", url.strip().lower())
    s = s.split("/", 1)[0]
    return s.removeprefix("www.") or None


def is_personal_domain(domain: str | None) -> bool:
    return domain in PERSONAL_DOMAINS


def domain_stem(domain: str | None) -> str | None:
    """holloway.co.uk and holloway.com share the stem 'holloway'."""
    if not domain:
        return None
    return domain.split(".", 1)[0] or None
