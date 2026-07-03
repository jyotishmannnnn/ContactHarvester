"""Domain data models for ContactHarvester.

These dataclasses are the currency passed between scrapers, the pipeline,
scoring, dedup, validation and export. They are intentionally plain so they
serialize cleanly to JSON / SQLite rows.

The model is *relational*: a :class:`Company` (keyed by domain) owns many
:class:`Contact` records. Contacts still carry denormalized fields so flat
exports and the existing pipeline keep working.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ValidationStatus(str, Enum):
    """Low-level result of the mechanical email checks."""

    VERIFIED = "verified"    # SMTP handshake accepted the address
    LIKELY = "likely"        # valid syntax + domain has MX records
    UNKNOWN = "unknown"      # not checked / inconclusive
    INVALID = "invalid"      # bad syntax or no mail server


class ValidationConfidence(str, Enum):
    """Human-facing deliverability confidence, combining every validation stage."""

    VERY_HIGH = "Very High"
    HIGH = "High"
    MEDIUM = "Medium"
    LOW = "Low"
    UNKNOWN = "Unknown"


class ContactPriority(str, Enum):
    """Business priority bucket a contact falls into."""

    DECISION_MAKER = "decision_maker"   # CEO/Founder/CTO/Head of ...
    HR_TALENT = "hr_talent"             # HR / recruiter
    BUSINESS = "business"               # BD / partnerships / procurement
    RELEVANT = "relevant"               # named person with a real role
    GENERIC = "generic"                 # contact@ / hello@
    LOW = "low"                         # info@ / support@ / press@ / editor@


class PageType(str, Enum):
    """Classification of the page a contact was found on."""

    COMPANY = "company"
    NEWS = "news"
    BLOG = "blog"
    DIRECTORY = "directory"
    FORUM = "forum"
    GOVERNMENT = "government"
    UNIVERSITY = "university"
    DOCUMENTATION = "documentation"
    GITHUB = "github"
    REPOSITORY = "repository"
    PERSONAL = "personal"
    UNKNOWN = "unknown"


@dataclass
class SearchResult:
    """A single hit returned by a search engine."""

    title: str
    url: str
    snippet: str = ""
    engine: str = ""
    rank_score: float = 0.0   # relevance score assigned by the search ranker

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass
class EmailRecord:
    """An email address with provenance and validation metadata."""

    address: str
    inferred: bool = False               # True if guessed from a pattern
    validation: ValidationStatus = ValidationStatus.UNKNOWN
    source_url: str = ""
    confidence: float = 0.5

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["validation"] = self.validation.value
        return d


@dataclass
class Contact:
    """A discovered contact. Fields are best-effort; most may be empty.

    Scoring fields (``contact_score``/``priority``/``score_reason``) and
    ``validation_confidence`` are populated during post-processing.
    """

    name: str = ""
    position: str = ""
    email: str = ""
    inferred_email: bool = False
    email_status: ValidationStatus = ValidationStatus.UNKNOWN
    validation_confidence: ValidationConfidence = ValidationConfidence.UNKNOWN
    phone: str = ""
    website: str = ""
    linkedin: str = ""
    location: str = ""
    organization: str = ""
    department: str = ""
    source_url: str = ""
    sources: list[str] = field(default_factory=list)   # every URL it was seen on
    page_type: PageType = PageType.UNKNOWN
    depth: int = 0
    confidence: float = 0.5
    contact_score: int = 0                              # 0-100 lead quality
    priority: ContactPriority = ContactPriority.RELEVANT
    score_reason: str = ""
    notes: str = ""

    def __post_init__(self) -> None:
        # Ensure the primary source URL is always present in the source set.
        if self.source_url and self.source_url not in self.sources:
            self.sources.insert(0, self.source_url)

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["email_status"] = self.email_status.value
        d["validation_confidence"] = self.validation_confidence.value
        d["priority"] = self.priority.value
        d["page_type"] = self.page_type.value
        return d

    @property
    def is_empty(self) -> bool:
        """A contact carrying no usable identity is dropped by the pipeline."""
        return not (self.email or self.phone or self.name)

    @property
    def is_decision_maker(self) -> bool:
        return self.priority == ContactPriority.DECISION_MAKER

    @property
    def is_generic(self) -> bool:
        return self.priority in (ContactPriority.GENERIC, ContactPriority.LOW)


@dataclass
class Company:
    """A company/organization profile, keyed by its registrable domain."""

    domain: str
    name: str = ""
    industry: str = ""
    country: str = ""
    headquarters: str = ""
    employee_estimate: str = ""
    description: str = ""
    summary: str = ""
    outreach_reason: str = ""
    technologies: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    products: list[str] = field(default_factory=list)
    services: list[str] = field(default_factory=list)
    linkedin: str = ""
    github: str = ""
    careers_url: str = ""
    contact_url: str = ""
    website: str = ""
    page_type: PageType = PageType.UNKNOWN
    confidence: float = 0.5
    source_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["page_type"] = self.page_type.value
        return d

    def merge(self, other: "Company") -> "Company":
        """Fill empty fields from ``other`` and union list fields."""
        for f in dataclasses.fields(self):
            name = f.name
            cur = getattr(self, name)
            new = getattr(other, name)
            if isinstance(cur, list):
                merged = list(dict.fromkeys([*cur, *new]))
                setattr(self, name, merged)
            elif name == "page_type":
                if cur == PageType.UNKNOWN and new != PageType.UNKNOWN:
                    setattr(self, name, new)
            elif isinstance(cur, str) and not cur.strip() and new:
                setattr(self, name, new)
            elif name == "confidence":
                setattr(self, name, max(cur, new))
        return self


@dataclass
class PageResult:
    """Everything extracted from a single fetched page."""

    url: str
    final_url: str = ""
    status_code: int = 0
    title: str = ""
    page_type: PageType = PageType.UNKNOWN
    contacts: list[Contact] = field(default_factory=list)
    emails: list[EmailRecord] = field(default_factory=list)
    phones: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    text: str = ""            # cleaned visible text (used for profiling/summary)
    is_pdf: bool = False
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "final_url": self.final_url,
            "status_code": self.status_code,
            "title": self.title,
            "page_type": self.page_type.value,
            "contacts": [c.to_dict() for c in self.contacts],
            "emails": [e.to_dict() for e in self.emails],
            "phones": self.phones,
            "links": self.links,
            "is_pdf": self.is_pdf,
            "error": self.error,
        }
