"""Run analytics — counters and derived metrics for a harvest job.

Thread-safe: worker threads increment counters while the UI/CLI reads a
snapshot. :meth:`compute` folds in metrics that depend on the final contact
set (averages, decision-maker counts, validation success, dedup reduction).
"""

from __future__ import annotations

import threading
from dataclasses import asdict, dataclass, field

from .models import Contact, ContactPriority, ValidationConfidence, ValidationStatus


@dataclass
class Analytics:
    """Aggregated statistics for a single harvest run."""

    companies_searched: int = 0
    search_results: int = 0
    pages_crawled: int = 0
    pages_skipped: int = 0
    pages_failed: int = 0
    raw_contacts: int = 0          # before dedup
    contacts_found: int = 0        # after dedup
    decision_makers: int = 0
    hr_contacts: int = 0
    business_contacts: int = 0
    generic_emails: int = 0
    inferred_emails: int = 0
    verified_emails: int = 0
    companies_discovered: int = 0
    duplicates_removed: int = 0
    avg_confidence: float = 0.0
    avg_contact_score: float = 0.0
    validation_success_rate: float = 0.0
    confidence_breakdown: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


class AnalyticsTracker:
    """Mutable, thread-safe counters that fold into an :class:`Analytics`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._a = Analytics()

    def incr(self, field_name: str, by: int = 1) -> None:
        with self._lock:
            setattr(self._a, field_name, getattr(self._a, field_name) + by)

    def set(self, field_name: str, value) -> None:
        with self._lock:
            setattr(self._a, field_name, value)

    def snapshot(self) -> Analytics:
        with self._lock:
            return Analytics(**self._a.to_dict())

    def compute(self, contacts: list[Contact]) -> Analytics:
        """Fold final-contact metrics into the analytics and return a snapshot."""
        with self._lock:
            a = self._a
            a.contacts_found = len(contacts)
            a.companies_discovered = len(
                {c.organization for c in contacts if c.organization}
            )
            a.decision_makers = sum(
                1 for c in contacts if c.priority == ContactPriority.DECISION_MAKER
            )
            a.hr_contacts = sum(
                1 for c in contacts if c.priority == ContactPriority.HR_TALENT
            )
            a.business_contacts = sum(
                1 for c in contacts if c.priority == ContactPriority.BUSINESS
            )
            a.generic_emails = sum(1 for c in contacts if c.is_generic)
            a.inferred_emails = sum(1 for c in contacts if c.inferred_email)
            a.verified_emails = sum(
                1 for c in contacts if c.email_status == ValidationStatus.VERIFIED
            )
            with_email = [c for c in contacts if c.email]
            valid = [
                c for c in with_email
                if c.email_status in (ValidationStatus.VERIFIED, ValidationStatus.LIKELY)
            ]
            a.validation_success_rate = (
                round(100 * len(valid) / len(with_email), 1) if with_email else 0.0
            )
            a.avg_confidence = (
                round(sum(c.confidence for c in contacts) / len(contacts), 3)
                if contacts else 0.0
            )
            a.avg_contact_score = (
                round(sum(c.contact_score for c in contacts) / len(contacts), 1)
                if contacts else 0.0
            )
            a.duplicates_removed = max(0, a.raw_contacts - a.contacts_found)
            breakdown: dict[str, int] = {t.value: 0 for t in ValidationConfidence}
            for c in contacts:
                breakdown[c.validation_confidence.value] += 1
            a.confidence_breakdown = breakdown
            return Analytics(**a.to_dict())
