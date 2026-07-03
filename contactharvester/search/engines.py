"""Free web-search adapters.

Two engines are supported without any paid API:

* **DuckDuckGo** via the ``duckduckgo-search`` package (HTML endpoint).
* **Bing** by parsing the public HTML result page.

Each adapter returns a list of :class:`SearchResult`. The :class:`SearchManager`
tries engines in priority order and merges/deduplicates their hits.
"""

from __future__ import annotations

import html
import random
import re
import time
from urllib.parse import parse_qs, quote_plus, urlparse

import requests

from ..core.config import Config
from ..core.models import SearchResult
from ..utils.logging_conf import get_logger
from ..utils.normalize import normalize_url, registered_domain

log = get_logger("search")


class SearchEngine:
    """Base class for a search engine adapter."""

    name = "base"

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def _headers(self) -> dict[str, str]:
        agents = self.cfg.network.user_agents or [
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
        ]
        return {
            "User-Agent": random.choice(agents),
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }

    def search(self, query: str, limit: int) -> list[SearchResult]:  # pragma: no cover
        raise NotImplementedError


class DuckDuckGoEngine(SearchEngine):
    """Primary engine — uses the ``duckduckgo-search`` library when available,
    and falls back to parsing the lite HTML endpoint otherwise."""

    name = "duckduckgo"

    def search(self, query: str, limit: int) -> list[SearchResult]:
        results = self._search_lib(query, limit)
        if not results:
            results = self._search_html(query, limit)
        return results

    def _search_lib(self, query: str, limit: int) -> list[SearchResult]:
        try:
            # The package was renamed from ``duckduckgo_search`` to ``ddgs``;
            # support both so either install works.
            try:
                from ddgs import DDGS  # type: ignore
            except Exception:
                from duckduckgo_search import DDGS  # type: ignore
        except Exception:
            return []
        out: list[SearchResult] = []
        try:
            with DDGS(timeout=self.cfg.network.timeout) as ddgs:
                for hit in ddgs.text(query, max_results=limit):
                    url = normalize_url(hit.get("href", ""))
                    if not url:
                        continue
                    out.append(
                        SearchResult(
                            title=hit.get("title", "").strip(),
                            url=url,
                            snippet=hit.get("body", "").strip(),
                            engine=self.name,
                        )
                    )
        except Exception as exc:  # network / rate-limit issues
            log.warning("DuckDuckGo library search failed: %s", exc)
        return out

    def _search_html(self, query: str, limit: int) -> list[SearchResult]:
        url = "https://html.duckduckgo.com/html/"
        try:
            resp = requests.post(
                url,
                data={"q": query},
                headers=self._headers(),
                timeout=self.cfg.network.timeout,
                verify=self.cfg.network.verify_ssl,
            )
            resp.raise_for_status()
        except Exception as exc:
            log.warning("DuckDuckGo HTML search failed: %s", exc)
            return []

        out: list[SearchResult] = []
        pattern = re.compile(
            r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
            re.DOTALL,
        )
        for m in pattern.finditer(resp.text):
            href, title_html = m.group(1), m.group(2)
            href = self._unwrap_ddg(href)
            title = re.sub(r"<[^>]+>", "", title_html)
            url_norm = normalize_url(html.unescape(href))
            if url_norm:
                out.append(
                    SearchResult(
                        title=html.unescape(title).strip(),
                        url=url_norm,
                        engine=self.name,
                    )
                )
            if len(out) >= limit:
                break
        return out

    @staticmethod
    def _unwrap_ddg(href: str) -> str:
        """DuckDuckGo wraps external links in a redirect (uddg param)."""
        if "duckduckgo.com/l/" in href or href.startswith("//duckduckgo.com/l/"):
            q = parse_qs(urlparse(href if "://" in href else "https:" + href).query)
            if "uddg" in q:
                return q["uddg"][0]
        return href


class BingEngine(SearchEngine):
    """Secondary engine — parses the public Bing HTML results page."""

    name = "bing"

    def search(self, query: str, limit: int) -> list[SearchResult]:
        url = f"https://www.bing.com/search?q={quote_plus(query)}&count={limit}"
        try:
            resp = requests.get(
                url,
                headers=self._headers(),
                timeout=self.cfg.network.timeout,
                verify=self.cfg.network.verify_ssl,
            )
            resp.raise_for_status()
        except Exception as exc:
            log.warning("Bing search failed: %s", exc)
            return []

        out: list[SearchResult] = []
        # Result titles live in <h2><a href="...">title</a></h2>.
        pattern = re.compile(
            r'<li class="b_algo".*?<h2><a[^>]+href="([^"]+)"[^>]*>(.*?)</a></h2>',
            re.DOTALL,
        )
        for m in pattern.finditer(resp.text):
            href, title_html = m.group(1), m.group(2)
            title = re.sub(r"<[^>]+>", "", title_html)
            url_norm = normalize_url(html.unescape(href))
            if url_norm and url_norm.startswith("http"):
                out.append(
                    SearchResult(
                        title=html.unescape(title).strip(),
                        url=url_norm,
                        engine=self.name,
                    )
                )
            if len(out) >= limit:
                break
        return out


_ENGINE_REGISTRY: dict[str, type[SearchEngine]] = {
    DuckDuckGoEngine.name: DuckDuckGoEngine,
    BingEngine.name: BingEngine,
}


class SearchManager:
    """Runs the configured engines in order and merges deduplicated results."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.engines: list[SearchEngine] = []
        for name in cfg.search.engines:
            cls = _ENGINE_REGISTRY.get(name)
            if cls:
                self.engines.append(cls(cfg))
            else:
                log.warning("Unknown search engine in config: %s", name)
        if not self.engines:
            self.engines.append(DuckDuckGoEngine(cfg))

    def search(self, query: str) -> list[SearchResult]:
        """Search all engines, dedup by URL, then rank by lead quality.

        Ranking prefers company/startup-database/official sources and penalizes
        blogs, news, magazines and social sites so the crawler spends its budget
        on real companies rather than articles about them.
        """
        limit = self.cfg.search.results_per_engine
        seen: set[str] = set()
        merged: list[SearchResult] = []
        for rank, engine in enumerate(self.engines):
            log.info("Searching %s for %r", engine.name, query)
            try:
                hits = engine.search(query, limit)
            except Exception as exc:  # pragma: no cover - defensive
                log.error("Engine %s crashed: %s", engine.name, exc)
                hits = []
            log.info("%s returned %d results", engine.name, len(hits))
            for position, hit in enumerate(hits):
                key = hit.url
                if key and key not in seen:
                    seen.add(key)
                    # Preserve original engine ordering as a mild positional signal.
                    hit.rank_score = -position * 0.1
                    merged.append(hit)
            time.sleep(0.5)  # be polite between engines

        if self.cfg.search.rank_results:
            merged = self._rank(merged)
        log.info("Merged search yielded %d unique URLs", len(merged))
        return merged

    def _rank(self, results: list[SearchResult]) -> list[SearchResult]:
        """Score each result and drop/reorder by relevance to real companies."""
        prefer = [s.lower() for s in self.cfg.search.prefer_sources]
        avoid = [s.lower() for s in self.cfg.search.avoid_sources]
        ranked: list[SearchResult] = []
        for r in results:
            url_l = r.url.lower()
            domain = registered_domain(r.url).lower()
            score = r.rank_score
            for p in prefer:
                if p in url_l or p in domain:
                    score += 6
            for a in avoid:
                if a in url_l or a in domain:
                    score -= 8
            # A homepage-ish URL (short path) is more likely a company site.
            path = url_l.split(domain, 1)[-1] if domain in url_l else ""
            if path in ("", "/"):
                score += 3
            # Long article-style slugs are usually blog/news posts.
            if path.count("-") >= 4:
                score -= 3
            r.rank_score = score
            if score >= self.cfg.search.min_result_score:
                ranked.append(r)
        ranked.sort(key=lambda x: x.rank_score, reverse=True)
        dropped = len(results) - len(ranked)
        if dropped:
            log.info("Search ranking dropped %d low-quality results", dropped)
        return ranked
