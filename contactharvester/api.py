"""ContactHarvester public API.

A small, stable facade over the internals so other projects can reuse the
engine without touching the GUI or the pipeline plumbing. Every function is
synchronous and side-effect-light (except :func:`discover_contacts`, which
runs a full crawl).

Example::

    from contactharvester import api

    results = api.search_companies("robotics startups India")
    outcome = api.discover_contacts("AI companies Germany", max_sites=10)
    api.export_results(outcome.contacts, "leads.xlsx", "xlsx")
    api.export_company_json(outcome.companies, outcome.contacts, "leads.json")
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .core.analytics import Analytics
from .core.config import Config, load_config
from .core.domain_profile import CompanyProfiler
from .core.models import (
    Company,
    Contact,
    PageResult,
    SearchResult,
    ValidationConfidence,
    ValidationStatus,
)
from .core.pipeline import Callbacks, HarvestController
from .core.scoring import score_contact as _score_contact
from .email_tools.validator import EmailValidator
from .export.exporters import export_contacts
from .export.exporters import export_company_json as _export_company_json
from .scrapers.classifier import PageClassifier
from .scrapers.extractor import Extractor
from .scrapers.fetcher import Fetcher
from .search.engines import SearchManager
from .utils.normalize import registered_domain


@dataclass
class HarvestOutcome:
    """Everything a completed harvest produces."""

    query: str
    contacts: list[Contact] = field(default_factory=list)
    companies: list[Company] = field(default_factory=list)
    analytics: Analytics = field(default_factory=Analytics)


def _cfg(cfg: Config | None) -> Config:
    c = cfg or load_config()
    c.ensure_dirs()
    return c


# --------------------------------------------------------------------------
# search_companies
# --------------------------------------------------------------------------
def search_companies(query: str, cfg: Config | None = None) -> list[SearchResult]:
    """Run the ranked multi-engine search and return quality-ordered results."""
    return SearchManager(_cfg(cfg)).search(query)


# --------------------------------------------------------------------------
# crawl_company
# --------------------------------------------------------------------------
def crawl_company(
    url: str, cfg: Config | None = None, max_pages: int | None = None
) -> tuple[Company, list[PageResult]]:
    """Crawl a single company's site (root + priority pages) and profile it.

    Returns the built :class:`Company` profile and the crawled pages.
    """
    config = _cfg(cfg)
    fetcher = Fetcher(config)
    extractor = Extractor(config, classifier=PageClassifier())
    profiler = CompanyProfiler()

    from urllib.parse import urljoin, urlparse

    parsed = urlparse(url if "://" in url else "http://" + url)
    root = f"{parsed.scheme or 'https'}://{parsed.netloc}"
    domain = registered_domain(url)
    limit = max_pages if max_pages is not None else config.crawl.max_pages_per_site

    seen: set[str] = set()
    to_visit = [url, root]
    pages: list[PageResult] = []
    try:
        while to_visit and len(pages) < limit:
            target = to_visit.pop(0)
            if target in seen:
                continue
            seen.add(target)
            resp = fetcher.fetch(target)
            if not resp.ok:
                continue
            page = extractor.extract(resp)
            pages.append(page)
            # Queue same-domain priority links.
            for link in page.links:
                if registered_domain(link) != domain or link in seen:
                    continue
                low = link.lower()
                if any(kw in low for kw in config.crawl.priority_keywords):
                    to_visit.append(urljoin(root, link))
    finally:
        fetcher.close()

    company = profiler.profile(domain, pages)
    return company, pages


# --------------------------------------------------------------------------
# discover_contacts (full pipeline)
# --------------------------------------------------------------------------
def discover_contacts(
    query: str,
    cfg: Config | None = None,
    *,
    max_sites: int | None = None,
    depth: int | None = None,
    validate: bool | None = None,
    resume: bool = False,
    on_progress=None,
) -> HarvestOutcome:
    """Run the full harvest pipeline and return contacts, companies, analytics.

    This blocks until the crawl completes. For a non-blocking / controllable
    run (pause/resume/cancel) use :class:`~contactharvester.core.pipeline.HarvestController`.
    """
    config = _cfg(cfg)
    if max_sites is not None:
        config.search.max_sites_to_visit = max_sites
    if depth is not None:
        config.search.crawl_depth = depth
    if validate is not None:
        config.email.validate = validate

    controller = HarvestController(config, Callbacks(on_progress=on_progress))
    controller.start(query, resume=resume)
    controller.wait()
    outcome = HarvestOutcome(
        query=query,
        contacts=controller.get_contacts(),
        companies=controller.get_companies(),
        analytics=controller.get_analytics(),
    )
    controller.close()
    return outcome


# --------------------------------------------------------------------------
# score_contact
# --------------------------------------------------------------------------
def score_contact(contact: Contact, pattern_consistent: bool = False) -> Contact:
    """Score a single contact (0-100) in place and return it."""
    return _score_contact(contact, pattern_consistent=pattern_consistent)


# --------------------------------------------------------------------------
# validate_email
# --------------------------------------------------------------------------
def validate_email(
    email: str, cfg: Config | None = None, smtp: bool | None = None
) -> tuple[ValidationStatus, ValidationConfidence]:
    """Validate an email; return (mechanical status, human confidence tier)."""
    config = _cfg(cfg)
    if smtp is not None:
        config.email.smtp_check = smtp
    validator = EmailValidator(config)
    status = validator.validate(email)
    contact = Contact(email=email, email_status=status)
    scored = _score_contact(contact)
    return status, scored.validation_confidence


# --------------------------------------------------------------------------
# export_results
# --------------------------------------------------------------------------
def export_results(contacts: list[Contact], path: str | Path, fmt: str) -> Path:
    """Export contacts to csv / xlsx / json / sqlite."""
    return export_contacts(contacts, path, fmt)


def export_company_json(
    companies: list[Company], contacts: list[Contact], path: str | Path
) -> Path:
    """Export the relational Company → contacts structure as nested JSON."""
    return _export_company_json(companies, contacts, path)
