"""Normalization helpers for domains, URLs, emails, phones and names.

Everything here is pure and side-effect free so it can be reused by the
deduplication layer, the extractors and the exporters alike.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse, urlunparse

import tldextract

# tldextract normally hits the network once to refresh the public-suffix list.
# Pin it to the bundled snapshot so the app stays fully offline-capable.
_EXTRACT = tldextract.TLDExtract(suffix_list_urls=())

_EMAIL_RE = re.compile(
    r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}",
)

# Grab a run of digits and common separators, then filter by digit count.
_PHONE_RE = re.compile(r"(?<!\w)(\+?\d[\d\s().\-]{5,}\d)(?!\w)")


def normalize_url(url: str) -> str:
    """Return a canonical URL: lower-case scheme/host, no fragment, no trailing slash."""
    url = (url or "").strip()
    if not url:
        return ""
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", url):
        url = "http://" + url
    parts = urlparse(url)
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    path = parts.path.rstrip("/")
    return urlunparse((scheme, netloc, path, "", parts.query, ""))


def registered_domain(url_or_email: str) -> str:
    """Extract the registrable domain (e.g. ``iitb.ac.in``) from a URL or email."""
    value = (url_or_email or "").strip().lower()
    if "@" in value and "://" not in value:
        value = value.split("@", 1)[-1]
    ext = _EXTRACT(value)
    if ext.domain and ext.suffix:
        return f"{ext.domain}.{ext.suffix}"
    return ext.domain or ""


def normalize_domain(value: str) -> str:
    """Alias kept for readability at call sites that pass a bare host."""
    return registered_domain(value)


def normalize_email(email: str) -> str:
    """Lower-case and trim an email; strip obvious obfuscation artifacts."""
    email = (email or "").strip().lower()
    email = email.replace("(at)", "@").replace("[at]", "@").replace(" at ", "@")
    email = email.replace("(dot)", ".").replace("[dot]", ".").replace(" dot ", ".")
    # Addresses never contain whitespace; drop any introduced by de-obfuscation.
    email = re.sub(r"\s+", "", email)
    email = email.strip(".,;:<>()[]{}\"'")
    return email


def is_valid_email_syntax(email: str) -> bool:
    """Cheap regex syntax check."""
    return bool(_EMAIL_RE.fullmatch((email or "").strip()))


def find_emails(text: str) -> list[str]:
    """Return all syntactically valid, de-obfuscated emails found in text."""
    if not text:
        return []
    # De-obfuscate a copy first so "name (at) x (dot) com" is caught.
    deob = (
        text.replace("(at)", "@").replace("[at]", "@")
        .replace(" at ", "@").replace("(dot)", ".").replace("[dot]", ".")
        .replace(" dot ", ".")
    )
    found = set()
    for chunk in (text, deob):
        for m in _EMAIL_RE.findall(chunk):
            e = normalize_email(m)
            if is_valid_email_syntax(e):
                found.add(e)
    return sorted(found)


def find_phones(text: str) -> list[str]:
    """Return candidate phone numbers, filtered to plausible lengths."""
    if not text:
        return []
    out: set[str] = set()
    for m in _PHONE_RE.finditer(text):
        raw = m.group(0).strip()
        digits = re.sub(r"\D", "", raw)
        if 7 <= len(digits) <= 15:
            out.add(re.sub(r"\s+", " ", raw))
    return sorted(out)


def slug_name(name: str) -> str:
    """Normalize a person name for dedup keys: lower-case, single-spaced, no titles."""
    name = (name or "").strip().lower()
    name = re.sub(r"\b(dr|prof|mr|mrs|ms|shri|smt|sir)\.?\b", "", name)
    name = re.sub(r"[^\w\s.\-]", "", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name


def split_name(name: str) -> tuple[str, str]:
    """Best-effort split into (first, last). Returns ('','') when unusable."""
    cleaned = slug_name(name)
    parts = [p for p in cleaned.split(" ") if p]
    if len(parts) >= 2:
        return parts[0], parts[-1]
    if len(parts) == 1:
        return parts[0], ""
    return "", ""
