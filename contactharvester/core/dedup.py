"""Deduplication and merging of discovered contacts.

Contacts are keyed by (in priority order): normalized email, else normalized
(name + domain), else phone, else source. When two contacts share a key their
fields are merged so **no metadata is lost**: every source URL is unioned, the
most informative value of each field wins, the strongest validation and highest
score/confidence are kept, and a real (non-inferred) email always beats an
inferred one.
"""

from __future__ import annotations

from ..utils.logging_conf import get_logger
from ..utils.normalize import normalize_email, registered_domain, slug_name
from .models import Contact, ContactPriority, ValidationConfidence, ValidationStatus

log = get_logger("dedup")

_STATUS_RANK = {
    ValidationStatus.VERIFIED: 4,
    ValidationStatus.LIKELY: 3,
    ValidationStatus.UNKNOWN: 2,
    ValidationStatus.INVALID: 1,
}

_CONFIDENCE_RANK = {
    ValidationConfidence.VERY_HIGH: 5,
    ValidationConfidence.HIGH: 4,
    ValidationConfidence.MEDIUM: 3,
    ValidationConfidence.LOW: 2,
    ValidationConfidence.UNKNOWN: 1,
}

_PRIORITY_RANK = {
    ContactPriority.DECISION_MAKER: 6,
    ContactPriority.BUSINESS: 5,
    ContactPriority.HR_TALENT: 4,
    ContactPriority.RELEVANT: 3,
    ContactPriority.GENERIC: 2,
    ContactPriority.LOW: 1,
}


def _key(contact: Contact) -> str:
    email = normalize_email(contact.email)
    if email:
        return f"email:{email}"
    name = slug_name(contact.name)
    domain = registered_domain(contact.website or contact.organization or contact.source_url)
    if name:
        return f"name:{name}|{domain}"
    if contact.phone:
        return f"phone:{''.join(ch for ch in contact.phone if ch.isdigit())}"
    return f"src:{contact.source_url}"


def _better(a: str, b: str) -> str:
    a, b = (a or "").strip(), (b or "").strip()
    return b if len(b) > len(a) else a


def _merge_two(base: Contact, other: Contact) -> Contact:
    base.name = _better(base.name, other.name)
    base.position = _better(base.position, other.position)
    base.phone = _better(base.phone, other.phone)
    base.website = _better(base.website, other.website)
    base.linkedin = _better(base.linkedin, other.linkedin)
    base.location = _better(base.location, other.location)
    base.department = _better(base.department, other.department)
    base.organization = _better(base.organization, other.organization)
    base.notes = _better(base.notes, other.notes)
    base.score_reason = _better(base.score_reason, other.score_reason)

    # Union every source URL — provenance across About/Team/Press/PDF/LinkedIn.
    merged_sources = list(dict.fromkeys([*base.sources, *other.sources,
                                         base.source_url, other.source_url]))
    base.sources = [s for s in merged_sources if s]
    if not base.source_url and other.source_url:
        base.source_url = other.source_url

    # Prefer a real (non-inferred) email over an inferred one.
    if not base.email and other.email:
        base.email, base.inferred_email = other.email, other.inferred_email
    elif base.email and other.email and base.inferred_email and not other.inferred_email:
        base.email, base.inferred_email = other.email, False

    # Keep the strongest validation signals.
    if _STATUS_RANK.get(other.email_status, 2) > _STATUS_RANK.get(base.email_status, 2):
        base.email_status = other.email_status
    if _CONFIDENCE_RANK.get(other.validation_confidence, 1) > \
            _CONFIDENCE_RANK.get(base.validation_confidence, 1):
        base.validation_confidence = other.validation_confidence

    # Keep the most authoritative page type / shallowest depth.
    if _PRIORITY_RANK.get(other.priority, 0) > _PRIORITY_RANK.get(base.priority, 0):
        base.priority = other.priority
    base.depth = min(base.depth, other.depth) if other.depth else base.depth
    base.confidence = max(base.confidence, other.confidence)
    base.contact_score = max(base.contact_score, other.contact_score)
    return base


def deduplicate(contacts: list[Contact]) -> list[Contact]:
    """Merge duplicate contacts and return the deduplicated list."""
    merged: dict[str, Contact] = {}
    order: list[str] = []
    for c in contacts:
        if c.is_empty:
            continue
        c.email = normalize_email(c.email)
        key = _key(c)
        if key in merged:
            _merge_two(merged[key], c)
        else:
            merged[key] = c
            order.append(key)
    result = [merged[k] for k in order]
    if len(result) != len(contacts):
        log.info("Deduplicated %d -> %d contacts", len(contacts), len(result))
    return result
