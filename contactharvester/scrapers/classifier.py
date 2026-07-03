"""Page-type classification.

Decides whether a fetched page is an actual company site, a news article,
blog, directory, forum, government/university site, documentation, a GitHub
repo or a personal site. The pipeline uses this to lower confidence for
non-company sources so the scoring engine ranks real companies higher.

Classification is heuristic and offline: it combines host signals (TLD,
known platforms) with URL-path and on-page markers.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from ..core.models import PageType
from ..utils.normalize import registered_domain

# Hosts that are unambiguous by domain.
_KNOWN_HOSTS: dict[str, PageType] = {
    "github.com": PageType.GITHUB,
    "gitlab.com": PageType.REPOSITORY,
    "bitbucket.org": PageType.REPOSITORY,
    "medium.com": PageType.BLOG,
    "substack.com": PageType.BLOG,
    "wordpress.com": PageType.BLOG,
    "blogspot.com": PageType.BLOG,
    "reddit.com": PageType.FORUM,
    "quora.com": PageType.FORUM,
    "stackoverflow.com": PageType.FORUM,
    "stackexchange.com": PageType.FORUM,
    "ycombinator.com": PageType.FORUM,
    "readthedocs.io": PageType.DOCUMENTATION,
    "readthedocs.org": PageType.DOCUMENTATION,
    "wikipedia.org": PageType.DIRECTORY,
    "crunchbase.com": PageType.DIRECTORY,
    "linkedin.com": PageType.DIRECTORY,
    "facebook.com": PageType.DIRECTORY,
    "twitter.com": PageType.DIRECTORY,
    "x.com": PageType.DIRECTORY,
    "yelp.com": PageType.DIRECTORY,
    "glassdoor.com": PageType.DIRECTORY,
    "indeed.com": PageType.DIRECTORY,
    # Startup / company aggregators and tech-media listings — NOT the target
    # company, so contacts here must not get inferred @thatsite.com emails.
    "builtin.com": PageType.DIRECTORY,
    "f6s.com": PageType.DIRECTORY,
    "wellfound.com": PageType.DIRECTORY,
    "angel.co": PageType.DIRECTORY,
    "producthunt.com": PageType.DIRECTORY,
    "g2.com": PageType.DIRECTORY,
    "clutch.co": PageType.DIRECTORY,
    "goodfirms.co": PageType.DIRECTORY,
    "owler.com": PageType.DIRECTORY,
    "zoominfo.com": PageType.DIRECTORY,
    "tracxn.com": PageType.DIRECTORY,
    "startupranking.com": PageType.DIRECTORY,
    "ambitionbox.com": PageType.DIRECTORY,
    "similarweb.com": PageType.DIRECTORY,
}

# News / magazine hosts (partial-match on registrable domain).
_NEWS_HINTS = [
    "news", "magazine", "times", "herald", "tribune", "post", "gazette",
    "bloomberg", "reuters", "techcrunch", "forbes", "wired", "verge",
    "guardian", "bbc", "cnn", "cnbc", "venturebeat", "businessinsider",
    "hindustantimes", "indiatimes", "thehindu", "livemint", "yourstory",
    "inc42", "entrepreneur", "fastcompany", "engadget", "zdnet",
]

_DIRECTORY_HINTS = [
    "directory", "listing", "yellowpages", "justdial", "sulekha", "clutch",
    "goodfirms", "trustpilot", "g2.com", "capterra", "owler", "zoominfo",
    "angel.co", "wellfound", "startupranking", "tracxn", "designrush",
    "sourcescrub", "grata", "topsoftwarecompanies", "softwarecompanies",
    "softwaresuggest", "getapp", "featured", "50pros", "manifest",
    "techbehemoths", "goodfirms", "themanifest",
]

# Listicle / "top N companies" pages are listings of *other* companies, not a
# company site — regardless of what domain they live on.
_LISTICLE_RE = re.compile(
    r"\b(top\s+\d+|best\s+\d+|\d+\s+best|\d+\s+top|list of|"
    r"companies\s+(in|to|for)\b|\d{1,3}\s+[\w &/\-]{0,40}\bcompanies\b|"
    r"leading\s+[\w ]+\bcompanies\b|directory of|compare\s+\d+)\b",
    re.I,
)

_BLOG_PATH = re.compile(r"/(blog|news|article|articles|post|posts|story|stories|"
                        r"press|tag|tags|category|categories|archive|author)/", re.I)
_DOC_PATH = re.compile(r"/(docs?|documentation|api|reference|manual|wiki|guide)/", re.I)
_FORUM_PATH = re.compile(r"/(forum|thread|topic|discussion|comment|community)/", re.I)
_COMPANY_PATH = re.compile(
    r"/(about|about-us|company|team|leadership|management|people|founders?|"
    r"executives?|staff|contact|contact-us|careers?|jobs|our-team|who-we-are)", re.I)

_COMPANY_MARKERS = [
    "our team", "our mission", "our products", "our services", "our solutions",
    "founded in", "headquarters", "get in touch", "request a demo",
    "our customers", "our clients", "we build", "we provide", "we help",
    "leadership team", "management team", "career opportunities",
    "©", "all rights reserved", "privacy policy", "terms of service",
]
_ARTICLE_MARKERS = [
    "published", "min read", "share this article", "read more",
    "by ", "posted on", "comments", "related articles", "subscribe to our newsletter",
]


class PageClassifier:
    """Heuristic page-type classifier."""

    def classify(self, url: str, html: str = "", title: str = "",
                 text: str = "", is_pdf: bool = False) -> PageType:
        if is_pdf:
            # PDFs are usually company brochures / staff lists — treat as company-ish.
            return PageType.COMPANY

        parsed = urlparse(url if "://" in url else "http://" + url)
        host = parsed.netloc.lower()
        domain = registered_domain(url)
        path = parsed.path.lower()

        # 1) Known platforms.
        for known, ptype in _KNOWN_HOSTS.items():
            if host == known or host.endswith("." + known) or domain == known:
                return ptype

        # 2) TLD-based institutions.
        if re.search(r"\.(gov|gov\.[a-z]{2}|mil)(/|$)", host + "/"):
            return PageType.GOVERNMENT
        if re.search(r"\.(edu|ac\.[a-z]{2}|edu\.[a-z]{2})(/|$)", host + "/"):
            return PageType.UNIVERSITY

        # 3) Domain-name hints.
        dom_l = domain.lower()
        if any(h in dom_l for h in _NEWS_HINTS):
            return PageType.NEWS
        if any(h in dom_l for h in _DIRECTORY_HINTS):
            return PageType.DIRECTORY

        # 4) Listicle detection: "Top 20 AI Companies …" is a listing, not a
        # company site, wherever it is hosted.
        if _LISTICLE_RE.search(title or "") or _LISTICLE_RE.search(text[:400] or ""):
            return PageType.DIRECTORY

        # 4) URL path hints.
        if _FORUM_PATH.search(path):
            return PageType.FORUM
        if _DOC_PATH.search(path):
            return PageType.DOCUMENTATION
        if _BLOG_PATH.search(path):
            # Path says blog/news, but the domain might still be a company.
            if _looks_like_company(text, html):
                return PageType.BLOG  # a company's own blog is still a blog page
            return PageType.NEWS
        if _COMPANY_PATH.search(path):
            return PageType.COMPANY

        # 5) Content markers as a tie-breaker.
        blob = f"{title}\n{text}".lower()
        company_hits = sum(1 for m in _COMPANY_MARKERS if m in blob)
        article_hits = sum(1 for m in _ARTICLE_MARKERS if m in blob)
        if company_hits >= 2 and company_hits >= article_hits:
            return PageType.COMPANY
        if article_hits >= 2 and article_hits > company_hits:
            return PageType.NEWS

        # 6) Personal site heuristic: short host, "portfolio"/"resume" markers.
        if any(w in blob for w in ("portfolio", "my resume", "personal website",
                                   "about me")):
            return PageType.PERSONAL

        # Default: assume company (a plain corporate homepage) but low-confidence.
        return PageType.COMPANY if company_hits else PageType.UNKNOWN


def _looks_like_company(text: str, html: str) -> bool:
    blob = (text or "").lower()
    return sum(1 for m in _COMPANY_MARKERS if m in blob) >= 2


# Social/link-shortener/app hosts that are never a crawl target company.
_SKIP_HOSTS = {
    "linkedin.com", "facebook.com", "twitter.com", "x.com", "instagram.com",
    "youtube.com", "youtu.be", "t.co", "bit.ly", "reddit.com", "quora.com",
    "medium.com", "wikipedia.org", "apple.com", "play.google.com",
    "apps.apple.com", "wa.me", "whatsapp.com", "t.me", "pinterest.com",
    "tiktok.com", "github.com", "gitlab.com", "google.com", "goo.gl",
}


def is_noncompany_domain(domain: str) -> bool:
    """True if a domain is a known directory / news / social / aggregator host.

    Used when following a listicle's outbound links so we skip other aggregators
    and jump straight to real company sites.
    """
    d = (domain or "").lower()
    if not d:
        return True
    if d in _SKIP_HOSTS or any(d == h or d.endswith("." + h) for h in _SKIP_HOSTS):
        return True
    if d in _KNOWN_HOSTS:
        return True
    if any(h in d for h in _NEWS_HINTS) or any(h in d for h in _DIRECTORY_HINTS):
        return True
    return False


# Confidence multiplier the pipeline applies to a page's contacts.
PAGE_TYPE_CONFIDENCE: dict[PageType, float] = {
    PageType.COMPANY: 1.0,
    PageType.UNIVERSITY: 0.9,
    PageType.GOVERNMENT: 0.85,
    PageType.PERSONAL: 0.7,
    PageType.DIRECTORY: 0.65,
    PageType.GITHUB: 0.6,
    PageType.REPOSITORY: 0.55,
    PageType.DOCUMENTATION: 0.5,
    PageType.BLOG: 0.45,
    PageType.NEWS: 0.35,
    PageType.FORUM: 0.3,
    PageType.UNKNOWN: 0.6,
}
