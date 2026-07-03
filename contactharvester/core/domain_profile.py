"""Domain intelligence — build a :class:`Company` profile from crawled pages.

Everything here is offline: industry/technology detection uses curated
lexicons, entities come from the shared spaCy enricher (with a regex
fallback), and the 150-word summary is assembled from extracted facts. No
online LLM is required.
"""

from __future__ import annotations

import re
from collections import Counter
from urllib.parse import urlparse

from ..scrapers.nlp import NLPEnricher
from ..utils.logging_conf import get_logger
from ..utils.normalize import registered_domain
from .models import Company, PageResult, PageType

log = get_logger("domain_profile")

# --- lexicons -------------------------------------------------------------
INDUSTRY_LEXICON: dict[str, list[str]] = {
    "Robotics": ["robot", "robotics", "autonomous", "manipulator", "cobot", "drone"],
    "Artificial Intelligence": ["artificial intelligence", " ai ", "machine learning",
                                "deep learning", "neural network", "llm", "computer vision",
                                "nlp", "generative"],
    "Manufacturing": ["manufacturing", "factory", "production line", "cnc", "fabrication",
                      "assembly", "industrial"],
    "Healthcare": ["hospital", "healthcare", "clinic", "medical", "patient", "diagnostic",
                  "pharma", "biotech"],
    "Software": ["software", "saas", "platform", "application", "cloud", "api", "devops"],
    "Fintech": ["fintech", "payments", "banking", "lending", "insurance", "trading",
               "financial services"],
    "E-commerce": ["e-commerce", "ecommerce", "online store", "marketplace", "retail"],
    "Education": ["education", "e-learning", "edtech", "university", "college", "training"],
    "Energy": ["energy", "solar", "renewable", "battery", "power grid", "ev charging"],
    "Automotive": ["automotive", "vehicle", "car ", "mobility", "autonomous driving"],
    "Aerospace": ["aerospace", "aviation", "satellite", "space", "uav"],
    "Agriculture": ["agriculture", "agtech", "farming", "crop", "irrigation"],
    "Logistics": ["logistics", "supply chain", "warehouse", "freight", "shipping"],
    "Telecom": ["telecom", "5g", "network infrastructure", "connectivity"],
    "Consulting": ["consulting", "advisory", "consultancy"],
}

# Branded, low-ambiguity technology names. Short/common-word tokens (e.g. "Go",
# "R", "C") are deliberately excluded or spelled out ("Golang") to avoid false
# matches against ordinary prose.
TECHNOLOGY_LEXICON: list[str] = [
    "Python", "JavaScript", "TypeScript", "Golang", "Rust", "Kotlin", "Swift",
    "React", "Angular", "Vue", "Node.js", "Django", "Flask", "FastAPI",
    "TensorFlow", "PyTorch", "Kubernetes", "Docker", "AWS", "Azure",
    "Google Cloud", "GCP", "ROS", "OpenCV", "CUDA", "Apache Spark", "Kafka",
    "PostgreSQL", "MongoDB", "Redis", "GraphQL", "Terraform", "Jenkins",
    "Arduino", "Raspberry Pi", "Solidworks", "AutoCAD", "MATLAB",
]

_COUNTRY_TLD: dict[str, str] = {
    "in": "India", "de": "Germany", "us": "United States", "uk": "United Kingdom",
    "fr": "France", "jp": "Japan", "cn": "China", "ca": "Canada", "au": "Australia",
    "sg": "Singapore", "nl": "Netherlands", "ch": "Switzerland", "se": "Sweden",
    "it": "Italy", "es": "Spain", "br": "Brazil", "il": "Israel", "kr": "South Korea",
}

# Country names accepted from page text (beyond the TLD map above).
_KNOWN_COUNTRIES = sorted(set(_COUNTRY_TLD.values()) | {
    "United States", "United Kingdom", "UAE", "United Arab Emirates", "Ireland",
    "New Zealand", "Norway", "Denmark", "Finland", "Belgium", "Austria",
    "Poland", "Portugal", "Mexico", "Indonesia", "Malaysia", "Thailand",
    "Vietnam", "Philippines", "South Africa", "Nigeria", "Kenya", "Egypt",
    "Turkey", "Saudi Arabia", "Qatar", "Taiwan", "Hong Kong",
}, key=len, reverse=True)

_EMPLOYEE_RE = re.compile(
    r"(?:team of|over|more than|about|approximately|around)?\s*"
    r"(\d{1,3}(?:,\d{3})*|\d+)\s*\+?\s*"
    r"(?:employees|people|staff|team members|professionals|engineers)",
    re.I,
)
_STOPWORDS = set("""
a an the and or but if then of to in on for with without from into over under
we our us you your they their it its this that these those is are was were be been
being has have had do does did will would can could should may might must not no
more most other some such only own same so than too very s t at by as we're our
company companies solution solutions product products service services home about
contact team careers privacy policy terms cookie cookies all rights reserved page
""".split())


class CompanyProfiler:
    """Aggregates crawled pages for one domain into a :class:`Company`."""

    def __init__(self, nlp: NLPEnricher | None = None) -> None:
        self.nlp = nlp or NLPEnricher()

    def profile(self, domain: str, pages: list[PageResult]) -> Company:
        domain = registered_domain(domain) or domain
        text_parts, titles, links = [], [], []
        best_type = PageType.UNKNOWN
        home_url = ""
        meta_desc = ""
        for p in pages:
            if p.text:
                text_parts.append(p.text)
            if p.title:
                titles.append(p.title)
            links.extend(p.links)
            if p.page_type == PageType.COMPANY and best_type != PageType.COMPANY:
                best_type = PageType.COMPANY
                home_url = p.final_url or p.url
            elif best_type == PageType.UNKNOWN and p.page_type != PageType.UNKNOWN:
                best_type = p.page_type
        text = "\n".join(text_parts)
        blob = text.lower()

        company = Company(domain=domain)
        company.website = home_url or f"https://{domain}"
        company.source_url = home_url or (pages[0].final_url if pages else "")
        company.page_type = best_type if best_type != PageType.UNKNOWN else PageType.COMPANY

        company.name = self._company_name(domain, titles)
        company.description = meta_desc or self._description(text)
        company.industry = self._industry(blob)
        company.country = self._country(domain, text)
        company.headquarters = self._headquarters(text)
        company.employee_estimate = self._employees(text)
        company.technologies = self._technologies(text)
        company.keywords = self._keywords(text)
        company.products, company.services = self._products_services(text)
        self._social_and_pages(company, links)
        company.outreach_reason = self._outreach_reason(company)
        company.summary = self.build_summary(company)
        company.confidence = 0.9 if company.page_type == PageType.COMPANY else 0.5
        return company

    # --- field extractors ---------------------------------------------
    # Words/patterns that mark a title as an article/listing/bot page, not a name.
    _BAD_NAME_HINTS = (
        "cookie", "privacy", "404", "checking your browser", "just a moment",
        "attention required", "access denied", "best ", "top ", "list of",
        "companies in", "companies to", "startups in", "reviews", "roundup",
        "sign in", "log in", "loading", "robots.txt", "not found",
    )

    def _company_name(self, domain: str, titles: list[str]) -> str:
        for t in titles:
            # Titles often look like "About Us | Acme Robotics".
            parts = re.split(r"[|\-–—:·]", t)
            for part in parts:
                part = part.strip()
                low = part.lower()
                if not part or len(part) < 3 or len(part) >= 60:
                    continue
                if low in {"home", "about", "about us", "contact", "team",
                           "careers", "welcome", "ai", "menu", "services",
                           "solutions", "products", "blog", "meet your award",
                           "overview", "portfolio", "our work", "case studies"}:
                    continue
                if part[0].isdigit():          # "21 Robotics Companies in India"
                    continue
                if low.startswith(("about ", "meet ", "welcome to ", "our ")):
                    continue
                if any(w in low for w in self._BAD_NAME_HINTS):
                    continue
                return part
        # Fall back to a title-cased domain label (e.g. "comfygen" -> "Comfygen").
        base = domain.split(".")[0]
        return base.capitalize()

    def _description(self, text: str) -> str:
        for line in text.splitlines():
            line = line.strip()
            if 60 <= len(line) <= 300 and line[0:1].isupper() and "." in line:
                return line
        stripped = " ".join(text.split())
        return stripped[:220]

    def _industry(self, blob: str) -> str:
        scores: Counter[str] = Counter()
        for industry, terms in INDUSTRY_LEXICON.items():
            for term in terms:
                scores[industry] += blob.count(term)
        if scores:
            top, n = scores.most_common(1)[0]
            if n > 0:
                return top
        return ""

    def _country(self, domain: str, text: str) -> str:
        tld = domain.rsplit(".", 1)[-1] if "." in domain else ""
        if tld in _COUNTRY_TLD:
            return _COUNTRY_TLD[tld]
        # Pick the most-frequently mentioned recognized country (more robust
        # than first-match; avoids junk spaCy GPE entities like "Us"/"Cursor").
        counts: Counter[str] = Counter()
        for name in _KNOWN_COUNTRIES:
            n = len(re.findall(rf"\b{re.escape(name)}\b", text))
            if n:
                counts[name] = n
        return counts.most_common(1)[0][0] if counts else ""

    def _headquarters(self, text: str) -> str:
        m = re.search(r"(?:headquarter(?:s|ed)?|based)\s+(?:in|at)\s+([A-Z][\w .,\-]{2,40})",
                      text)
        if m:
            return m.group(1).strip().rstrip(".")
        return ""

    def _employees(self, text: str) -> str:
        m = _EMPLOYEE_RE.search(text)
        if m:
            n = m.group(1).replace(",", "")
            return f"~{n} employees"
        return ""

    def _technologies(self, text: str) -> list[str]:
        found = []
        for tech in TECHNOLOGY_LEXICON:
            if re.search(rf"(?<![\w.]){re.escape(tech)}(?![\w])", text, re.I):
                found.append(tech)
        return found

    def _keywords(self, text: str, top_n: int = 12) -> list[str]:
        words = re.findall(r"[A-Za-z][A-Za-z\-]{3,}", text.lower())
        counts = Counter(w for w in words if w not in _STOPWORDS)
        return [w for w, _ in counts.most_common(top_n)]

    def _products_services(self, text: str) -> tuple[list[str], list[str]]:
        products, services = [], []
        for m in re.finditer(r"(?:our\s+)?(?:products?|solutions?)\s*(?:include|:)?\s*"
                             r"([A-Z][\w ,&\-]{5,80})", text, re.I):
            products.append(m.group(1).strip().rstrip("."))
        for m in re.finditer(r"(?:our\s+)?services?\s*(?:include|:)?\s*"
                            r"([A-Z][\w ,&\-]{5,80})", text, re.I):
            services.append(m.group(1).strip().rstrip("."))
        return products[:5], services[:5]

    def _social_and_pages(self, company: Company, links: list[str]) -> None:
        for link in links:
            low = link.lower()
            if "linkedin.com/company" in low and not company.linkedin:
                company.linkedin = link
            elif "linkedin.com/in" in low and not company.linkedin:
                company.linkedin = link
            elif "github.com" in low and not company.github:
                company.github = link
            elif re.search(r"/(careers?|jobs)(/|$)", low) and not company.careers_url:
                company.careers_url = link
            elif re.search(r"/(contact|contact-us)(/|$)", low) and not company.contact_url:
                company.contact_url = link

    def _outreach_reason(self, company: Company) -> str:
        bits = []
        if company.industry:
            bits.append(f"operates in {company.industry}")
        if company.technologies:
            bits.append(f"uses {', '.join(company.technologies[:3])}")
        if company.careers_url:
            bits.append("is actively hiring (careers page found)")
        if company.employee_estimate:
            bits.append(f"sized at {company.employee_estimate}")
        if not bits:
            return "Potential lead — company site with public contacts."
        return "Good outreach fit: " + "; ".join(bits) + "."

    # --- summary -------------------------------------------------------
    def build_summary(self, company: Company) -> str:
        """Assemble a ~150-word structured company summary from extracted facts."""
        name = company.name or company.domain
        parts: list[str] = []
        lead = f"{name}"
        if company.industry:
            lead += f" is a company operating in the {company.industry} sector"
        else:
            lead += " is an organization"
        if company.country:
            lead += f", based in {company.country}"
        if company.headquarters:
            lead += f" (HQ: {company.headquarters})"
        lead += "."
        parts.append(lead)

        if company.description:
            parts.append(company.description if company.description.endswith(".")
                         else company.description + ".")
        if company.products:
            parts.append(f"Products/solutions: {', '.join(company.products[:3])}.")
        if company.services:
            parts.append(f"Services: {', '.join(company.services[:3])}.")
        if company.technologies:
            parts.append(f"Technologies observed: {', '.join(company.technologies[:6])}.")
        if company.employee_estimate:
            parts.append(f"Estimated size: {company.employee_estimate}.")
        if company.keywords:
            parts.append(f"Key themes: {', '.join(company.keywords[:8])}.")
        if company.outreach_reason:
            parts.append(company.outreach_reason)

        summary = " ".join(p for p in parts if p).strip()
        # Trim to ~150 words.
        words = summary.split()
        if len(words) > 150:
            summary = " ".join(words[:150]).rstrip(",;") + "…"
        return summary
