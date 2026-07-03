"""Contact scoring engine — turns raw contacts into ranked leads.

The philosophy is *quality over quantity*: a ``founder@`` on a real company
site outranks an ``info@`` on a news article. Every contact is scored 0-100
from a weighted model that considers:

* **position / title** (decision-maker > HR/BD > generic),
* **email prefix** (``ceo@`` > ``contact@`` > ``info@`` > ``press@``),
* **page type** (company site boosts, news/blog/forum penalize),
* **validation** (verified > likely > unknown > invalid),
* **domain match** (email on the company's own domain),
* **crawl depth** (shallower pages are more authoritative),
* **base extraction confidence**.

The engine also derives a human-facing :class:`ValidationConfidence`
(Very High … Unknown) by combining the mechanical validation status with
pattern/domain consistency signals.
"""

from __future__ import annotations

import re

from ..utils.normalize import registered_domain, split_name
from .models import (
    Contact,
    ContactPriority,
    PageType,
    ValidationConfidence,
    ValidationStatus,
)

# --------------------------------------------------------------------------
# Title taxonomy. Order matters within a tier: longer / more specific first
# so "head of engineering" beats a bare "engineer".
# --------------------------------------------------------------------------
DECISION_MAKER_TITLES: list[str] = [
    "chief executive officer", "chief technology officer", "chief operating officer",
    "chief financial officer", "chief marketing officer", "chief product officer",
    "chief information officer", "chief scientist", "managing director",
    "co-founder", "cofounder", "founder", "owner", "proprietor",
    "president", "chairman", "chairperson", "chairwoman",
    "research director", "director of research", "head of engineering",
    "head of ai", "head of artificial intelligence", "head of robotics",
    "head of product", "head of technology", "head of research",
    "vice president", "managing partner", "general partner", "principal",
    "ceo", "cto", "coo", "cfo", "cmo", "cio", "cpo", "vp", "md",
    "director", "head of", "innovation manager", "innovation director",
]

HR_TITLES: list[str] = [
    "head of talent", "head of people", "talent acquisition", "hr manager",
    "human resources manager", "human resources", "recruiter", "recruiting",
    "people operations", "hr business partner", "hr", "talent",
]

BUSINESS_TITLES: list[str] = [
    "business development", "bizdev", "partnership manager", "partnerships",
    "partner manager", "procurement", "purchasing", "vendor manager",
    "alliances", "channel manager",
]

# Named roles that are relevant but not top-tier decision makers.
RELEVANT_TITLES: list[str] = [
    "engineer", "scientist", "researcher", "manager", "lead", "specialist",
    "analyst", "consultant", "professor", "faculty", "officer", "coordinator",
    "designer", "developer", "architect", "administrator", "associate",
]

# --------------------------------------------------------------------------
# Email prefix taxonomy.
# --------------------------------------------------------------------------
ROLE_PREFIXES_HIGH: set[str] = {
    "ceo", "founder", "founders", "cofounder", "co-founder", "cto", "coo",
    "cfo", "cmo", "president", "owner", "md", "director", "chief",
    "partnerships", "partnership", "bd", "businessdevelopment",
    "procurement", "innovation",
}
ROLE_PREFIXES_MID: set[str] = {
    "hr", "careers", "jobs", "recruiting", "recruitment", "talent",
    "hello", "contact", "office", "enquiries", "inquiries", "reception",
}
GENERIC_PREFIXES_LOW: set[str] = {
    "info", "support", "admin", "sales", "marketing", "newsletter",
    "press", "media", "author", "editor", "journalist", "writer",
    "noreply", "no-reply", "donotreply", "webmaster", "postmaster",
    "abuse", "help", "feedback", "subscribe", "unsubscribe",
}

_PAGE_TYPE_MULTIPLIER: dict[PageType, float] = {
    PageType.COMPANY: 1.0,
    PageType.UNIVERSITY: 0.9,
    PageType.GOVERNMENT: 0.85,
    PageType.DIRECTORY: 0.7,
    PageType.PERSONAL: 0.7,
    PageType.GITHUB: 0.65,
    PageType.REPOSITORY: 0.6,
    PageType.DOCUMENTATION: 0.55,
    PageType.BLOG: 0.5,
    PageType.NEWS: 0.4,
    PageType.FORUM: 0.35,
    PageType.UNKNOWN: 0.75,
}


def _match_title(text: str, titles: list[str]) -> str | None:
    low = f" {text.lower()} "
    for t in titles:
        # word-ish boundary so "hr" doesn't match "chair"
        if re.search(rf"(?<![a-z]){re.escape(t)}(?![a-z])", low):
            return t
    return None


def classify_priority(contact: Contact) -> tuple[ContactPriority, str]:
    """Classify a contact's business priority. Returns (priority, reason)."""
    position = contact.position or ""
    prefix = contact.email.split("@", 1)[0].lower() if contact.email else ""
    prefix_base = re.split(r"[.\-_+]", prefix)[0] if prefix else ""

    # 1) Explicit title wins.
    if t := _match_title(position, DECISION_MAKER_TITLES):
        return ContactPriority.DECISION_MAKER, f"title '{t}'"
    if t := _match_title(position, HR_TITLES):
        return ContactPriority.HR_TALENT, f"title '{t}'"
    if t := _match_title(position, BUSINESS_TITLES):
        return ContactPriority.BUSINESS, f"title '{t}'"

    # 2) Email prefix signals a role even without a title.
    if prefix in ROLE_PREFIXES_HIGH or prefix_base in ROLE_PREFIXES_HIGH:
        if prefix_base in {"hr", "careers", "jobs", "recruiting", "talent"}:
            return ContactPriority.HR_TALENT, f"prefix '{prefix}@'"
        if prefix_base in {"partnerships", "partnership", "bd",
                           "businessdevelopment", "procurement"}:
            return ContactPriority.BUSINESS, f"prefix '{prefix}@'"
        return ContactPriority.DECISION_MAKER, f"prefix '{prefix}@'"
    if prefix_base in {"hr", "careers", "jobs", "recruiting", "recruitment", "talent"}:
        return ContactPriority.HR_TALENT, f"prefix '{prefix}@'"

    # 3) Named person with a lesser title.
    if t := _match_title(position, RELEVANT_TITLES):
        return ContactPriority.RELEVANT, f"title '{t}'"

    # 4) Generic mailboxes.
    if prefix_base in GENERIC_PREFIXES_LOW:
        return ContactPriority.LOW, f"generic '{prefix}@'"
    if prefix_base in ROLE_PREFIXES_MID:
        return ContactPriority.GENERIC, f"prefix '{prefix}@'"

    # 5) A real person name with an email but no known title => relevant.
    if contact.name and len(contact.name.split()) >= 2:
        return ContactPriority.RELEVANT, "named individual"
    if contact.email and not prefix_base:
        return ContactPriority.GENERIC, "unlabelled mailbox"
    return ContactPriority.RELEVANT, "uncategorized"


# Base points contributed by each priority bucket (out of ~55).
_PRIORITY_BASE: dict[ContactPriority, int] = {
    ContactPriority.DECISION_MAKER: 55,
    ContactPriority.HR_TALENT: 42,
    ContactPriority.BUSINESS: 45,
    ContactPriority.RELEVANT: 30,
    ContactPriority.GENERIC: 18,
    ContactPriority.LOW: 8,
}

_VALIDATION_POINTS: dict[ValidationStatus, int] = {
    ValidationStatus.VERIFIED: 20,
    ValidationStatus.LIKELY: 13,
    ValidationStatus.UNKNOWN: 5,
    ValidationStatus.INVALID: -25,
}


def _domain_match(contact: Contact) -> bool:
    if not contact.email or "@" not in contact.email:
        return False
    edom = registered_domain(contact.email)
    site = registered_domain(contact.website or contact.organization or contact.source_url)
    return bool(edom and site and edom == site)


def compute_validation_confidence(
    contact: Contact, pattern_consistent: bool = False
) -> ValidationConfidence:
    """Derive the human-facing confidence tier from all available signals.

    Combines the mechanical status with domain match, inference flag and
    whether the address matches the domain's learned naming pattern.
    """
    status = contact.email_status
    if not contact.email:
        return ValidationConfidence.UNKNOWN
    if status == ValidationStatus.INVALID:
        return ValidationConfidence.LOW
    domain_ok = _domain_match(contact)

    if status == ValidationStatus.VERIFIED and not contact.inferred_email:
        return ValidationConfidence.VERY_HIGH
    if status == ValidationStatus.VERIFIED and contact.inferred_email:
        return ValidationConfidence.HIGH
    if status == ValidationStatus.LIKELY and not contact.inferred_email and domain_ok:
        return ValidationConfidence.HIGH
    if status == ValidationStatus.LIKELY and (domain_ok or pattern_consistent):
        return ValidationConfidence.MEDIUM
    if status == ValidationStatus.LIKELY:
        return ValidationConfidence.MEDIUM if not contact.inferred_email else ValidationConfidence.LOW
    if contact.inferred_email:
        return ValidationConfidence.LOW if pattern_consistent else ValidationConfidence.UNKNOWN
    return ValidationConfidence.LOW


def score_contact(contact: Contact, pattern_consistent: bool = False) -> Contact:
    """Score a contact in place (0-100) and set priority/reason/confidence.

    Reusable as a standalone unit (see :func:`contactharvester.api.score_contact`).
    """
    priority, reason = classify_priority(contact)
    contact.priority = priority

    score = float(_PRIORITY_BASE.get(priority, 25))

    # Validation contribution.
    score += _VALIDATION_POINTS.get(contact.email_status, 0)

    # Domain match bonus — email lives on the company's own domain.
    if _domain_match(contact):
        score += 8
    elif contact.email and not contact.inferred_email:
        score -= 4  # free-mail / off-domain address

    # Page-type multiplier applied to the role portion (keeps generics low).
    multiplier = _PAGE_TYPE_MULTIPLIER.get(contact.page_type, 0.75)

    # Depth penalty: deeper pages are less authoritative.
    depth_penalty = min(10, max(0, contact.depth) * 4)
    score -= depth_penalty

    # Reward richer records (name + phone + linkedin present).
    if contact.name and len(contact.name.split()) >= 2:
        score += 5
    if contact.phone:
        score += 3
    if contact.linkedin:
        score += 4

    # Inferred addresses are never allowed to look verified.
    if contact.inferred_email:
        score -= 8

    # Blend with base extraction confidence and page multiplier.
    score = score * (0.6 + 0.4 * multiplier)
    score += contact.confidence * 6

    contact.contact_score = int(max(0, min(100, round(score))))
    contact.validation_confidence = compute_validation_confidence(contact, pattern_consistent)

    conf_bits = [reason]
    if _domain_match(contact):
        conf_bits.append("on-domain")
    if contact.inferred_email:
        conf_bits.append("inferred")
    conf_bits.append(f"page={contact.page_type.value}")
    conf_bits.append(f"valid={contact.validation_confidence.value}")
    contact.score_reason = "; ".join(conf_bits)
    return contact


def score_contacts(contacts: list[Contact], patterns: dict[str, str] | None = None) -> list[Contact]:
    """Score a batch, using learned domain patterns for consistency checks."""
    patterns = patterns or {}
    for c in contacts:
        consistent = _matches_pattern(c, patterns)
        score_contact(c, pattern_consistent=consistent)
    contacts.sort(key=lambda c: c.contact_score, reverse=True)
    return contacts


def _matches_pattern(contact: Contact, patterns: dict[str, str]) -> bool:
    """Return True if the email's local part matches the domain's learned pattern."""
    if not contact.email or "@" not in contact.email:
        return False
    domain = registered_domain(contact.email)
    pattern = patterns.get(domain)
    if not pattern or not contact.name:
        return False
    first, last = split_name(contact.name)
    if not (first and last):
        return False
    local = contact.email.split("@", 1)[0].lower()
    from ..email_tools.inference import _patterns  # local import avoids cycle

    return _patterns(first, last).get(pattern) == local
