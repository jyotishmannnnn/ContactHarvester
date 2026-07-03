"""Content extraction: turn a fetched page into a :class:`PageResult`.

Combines BeautifulSoup parsing, regex email/phone harvesting, mailto and
LinkedIn link detection, PDF text extraction and offline NLP enrichment.
"""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from ..core.config import Config
from ..core.models import Contact, EmailRecord, PageResult, PageType, ValidationStatus
from ..utils.logging_conf import get_logger
from ..utils.normalize import (
    find_emails,
    find_phones,
    normalize_email,
    normalize_url,
    registered_domain,
)
from .classifier import PageClassifier
from .fetcher import FetchResponse
from .nlp import NLPEnricher
from .pdf_extractor import extract_pdf_text

log = get_logger("extractor")

_LINKEDIN_RE = re.compile(r"https?://([a-z]{2,3}\.)?linkedin\.com/(in|company)/[^\s\"'<>]+", re.I)
_MAILTO_RE = re.compile(r"mailto:([^?\"'>\s]+)", re.I)

# Map role signals to a department for the relational Company → People model.
_DEPARTMENT_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("Executive", ("ceo", "cto", "coo", "cfo", "cmo", "founder", "president",
                   "owner", "chief", "managing director", "chairman", "director")),
    ("Human Resources", ("hr", "human resources", "recruit", "talent", "people ops")),
    ("Business Development", ("business development", "bizdev", "partnership",
                             "procurement", "sales", "alliance")),
    ("Engineering", ("engineer", "developer", "architect", "devops", "cto",
                    "head of engineering", "robotics")),
    ("Research", ("research", "scientist", "professor", "faculty", "r&d")),
    ("Marketing", ("marketing", "communications", "press", "media", "content")),
    ("Product", ("product manager", "head of product", "product owner")),
]


def _department_for(position: str, email: str) -> str:
    blob = f"{position} {email.split('@', 1)[0] if email else ''}".lower()
    for dept, keys in _DEPARTMENT_RULES:
        if any(k in blob for k in keys):
            return dept
    return ""


class Extractor:
    """Extracts structured data from fetched HTML/PDF pages."""

    def __init__(self, cfg: Config, nlp: NLPEnricher | None = None,
                 classifier: PageClassifier | None = None) -> None:
        self.cfg = cfg
        self.nlp = nlp or NLPEnricher()
        self.classifier = classifier or PageClassifier()

    def extract(self, resp: FetchResponse) -> PageResult:
        if not resp.ok:
            return PageResult(url=resp.url, final_url=resp.final_url,
                              status_code=resp.status_code, error=resp.error)
        result = self._extract_pdf(resp) if resp.is_pdf else self._extract_html(resp)
        self._finalize(result, resp)
        return result

    def _finalize(self, result: PageResult, resp: FetchResponse) -> None:
        """Classify the page and stamp page-type/department onto every contact."""
        result.page_type = self.classifier.classify(
            url=result.final_url or result.url,
            html=resp.text if not resp.is_pdf else "",
            title=result.title, text=result.text, is_pdf=result.is_pdf,
        )
        for c in result.contacts:
            c.page_type = result.page_type
            if not c.department:
                c.department = _department_for(c.position, c.email)
            if not c.sources:
                c.sources = [c.source_url] if c.source_url else []

    # --- PDF -----------------------------------------------------------
    def _extract_pdf(self, resp: FetchResponse) -> PageResult:
        text = extract_pdf_text(resp.content)
        emails = find_emails(text)
        phones = find_phones(text)
        domain = registered_domain(resp.final_url or resp.url)
        result = PageResult(
            url=resp.url, final_url=resp.final_url, status_code=resp.status_code,
            title=resp.final_url.rsplit("/", 1)[-1], is_pdf=True, phones=phones,
            text=text[:200_000],
        )
        result.emails = [
            EmailRecord(address=e, source_url=resp.final_url or resp.url,
                        validation=ValidationStatus.UNKNOWN,
                        confidence=self._email_confidence(e, domain))
            for e in emails
        ]
        # Best-effort people from PDF text.
        for person in self.nlp.extract_people(text):
            result.contacts.append(self._person_to_contact(person, resp, domain))
        self._attach_emails_to_contacts(result, domain)
        return result

    # --- HTML ----------------------------------------------------------
    def _extract_html(self, resp: FetchResponse) -> PageResult:
        soup = BeautifulSoup(resp.text, "lxml")
        base_url = resp.final_url or resp.url
        domain = registered_domain(base_url)

        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()

        title = (soup.title.string or "").strip() if soup.title else ""
        visible_text = soup.get_text(separator="\n")

        # Emails: from visible text + mailto links + raw html (catches attributes).
        emails: set[str] = set(find_emails(visible_text))
        emails.update(find_emails(resp.text))
        for m in _MAILTO_RE.finditer(resp.text):
            e = normalize_email(m.group(1))
            if e:
                emails.add(e)

        phones = set(find_phones(visible_text))
        # tel: links
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if href.lower().startswith("tel:"):
                phones.update(find_phones(href[4:]))

        # Links (absolute, same-ish scope handled later by pipeline).
        links: set[str] = set()
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue
            absolute = normalize_url(urljoin(base_url, href))
            if absolute:
                links.add(absolute)

        linkedin_links = sorted({m.group(0) for m in _LINKEDIN_RE.finditer(resp.text)})

        result = PageResult(
            url=resp.url, final_url=base_url, status_code=resp.status_code,
            title=title, phones=sorted(phones), links=sorted(links),
            text=visible_text[:200_000],
        )
        result.emails = [
            EmailRecord(address=e, source_url=base_url,
                        validation=ValidationStatus.UNKNOWN,
                        confidence=self._email_confidence(e, domain))
            for e in sorted(emails)
        ]

        # People via NLP; attach a shared LinkedIn/site if only one present.
        default_linkedin = linkedin_links[0] if linkedin_links else ""
        for person in self.nlp.extract_people(visible_text):
            contact = self._person_to_contact(person, resp, domain)
            contact.linkedin = default_linkedin
            result.contacts.append(contact)

        self._attach_emails_to_contacts(result, domain)
        return result

    # --- helpers -------------------------------------------------------
    def _person_to_contact(self, person: dict, resp: FetchResponse, domain: str) -> Contact:
        return Contact(
            name=person.get("name", ""),
            position=person.get("position", ""),
            location=person.get("location", ""),
            website=f"https://{domain}" if domain else (resp.final_url or resp.url),
            source_url=resp.final_url or resp.url,
            organization=domain,
            confidence=0.55,
        )

    def _attach_emails_to_contacts(self, result: PageResult, domain: str) -> None:
        """Match discovered emails to named contacts by first/last name tokens;
        leftover emails become their own standalone Contact rows."""
        from ..utils.normalize import split_name

        unclaimed = {e.address for e in result.emails}
        for contact in result.contacts:
            first, last = split_name(contact.name)
            for er in result.emails:
                local = er.address.split("@", 1)[0].lower()
                if first and last and (first in local and last in local):
                    contact.email = er.address
                    contact.confidence = min(1.0, contact.confidence + 0.25)
                    unclaimed.discard(er.address)
                    break
                if last and len(last) > 3 and last in local:
                    contact.email = er.address
                    unclaimed.discard(er.address)
                    break

        # Standalone emails (info@, contact@, or unmatched personal ones).
        for er in result.emails:
            if er.address in unclaimed:
                result.contacts.append(
                    Contact(
                        email=er.address,
                        inferred_email=er.inferred,
                        email_status=er.validation,
                        website=f"https://{domain}" if domain else result.final_url,
                        organization=domain,
                        source_url=er.source_url or result.final_url,
                        confidence=er.confidence,
                    )
                )

    @staticmethod
    def _email_confidence(email: str, domain: str) -> float:
        """Higher confidence when the email lives on the site's own domain."""
        edomain = email.split("@", 1)[-1] if "@" in email else ""
        if domain and edomain.endswith(domain):
            return 0.85
        generic = email.split("@", 1)[0] in {
            "info", "contact", "hello", "support", "admin", "office",
        }
        return 0.7 if generic else 0.6
