"""Polite HTTP fetching layer.

Handles:

* user-agent rotation,
* per-domain rate limiting (thread-safe),
* retry with exponential backoff,
* robots.txt checking (cached per domain),
* transparent detection of PDF vs HTML responses.
"""

from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass
from urllib import robotparser
from urllib.parse import urlparse

import requests

from ..core.config import Config
from ..utils.logging_conf import get_logger
from ..utils.normalize import registered_domain

log = get_logger("fetcher")


@dataclass
class FetchResponse:
    """A normalized HTTP response."""

    url: str
    final_url: str
    status_code: int
    content: bytes
    text: str
    content_type: str
    ok: bool
    error: str = ""

    @property
    def is_pdf(self) -> bool:
        return "application/pdf" in self.content_type.lower() or self.final_url.lower().endswith(
            ".pdf"
        )

    @property
    def is_html(self) -> bool:
        return "html" in self.content_type.lower() or (not self.is_pdf and bool(self.text))


class _DomainRateLimiter:
    """Enforces a minimum delay between requests to the same domain."""

    def __init__(self, min_interval: float) -> None:
        self.min_interval = max(0.0, min_interval)
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, domain: str) -> None:
        if self.min_interval <= 0:
            return
        while True:
            with self._lock:
                now = time.monotonic()
                last = self._last.get(domain, 0.0)
                elapsed = now - last
                if elapsed >= self.min_interval:
                    self._last[domain] = now
                    return
                sleep_for = self.min_interval - elapsed
            time.sleep(sleep_for)


class Fetcher:
    """Thread-safe HTTP client used by every scraper."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.session = requests.Session()
        self._rate = _DomainRateLimiter(cfg.network.rate_limit_per_domain)
        self._robots: dict[str, robotparser.RobotFileParser | None] = {}
        self._robots_lock = threading.Lock()

    # --- user agents ---------------------------------------------------
    def _headers(self) -> dict[str, str]:
        agents = self.cfg.network.user_agents or [
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
        ]
        return {
            "User-Agent": random.choice(agents),
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/pdf,*/*;q=0.8",
        }

    # --- robots --------------------------------------------------------
    def _robots_for(self, url: str) -> robotparser.RobotFileParser | None:
        parsed = urlparse(url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        with self._robots_lock:
            if base in self._robots:
                return self._robots[base]
        rp = robotparser.RobotFileParser()
        rp.set_url(f"{base}/robots.txt")
        try:
            resp = self.session.get(
                f"{base}/robots.txt",
                headers=self._headers(),
                timeout=self.cfg.network.timeout,
                verify=self.cfg.network.verify_ssl,
            )
            if resp.status_code == 200:
                rp.parse(resp.text.splitlines())
            else:
                rp = None  # no robots -> allow
        except Exception as exc:
            log.debug("robots.txt fetch failed for %s: %s", base, exc)
            rp = None
        with self._robots_lock:
            self._robots[base] = rp
        return rp

    def allowed(self, url: str) -> bool:
        """Return True if fetching ``url`` is permitted (or robots checks are off)."""
        if not self.cfg.network.respect_robots:
            return True
        rp = self._robots_for(url)
        if rp is None:
            return True
        agent = self.cfg.network.user_agents[0] if self.cfg.network.user_agents else "*"
        try:
            return rp.can_fetch(agent, url) or rp.can_fetch("*", url)
        except Exception:
            return True

    # --- fetch ---------------------------------------------------------
    def fetch(self, url: str) -> FetchResponse:
        """Fetch a URL with retries, rate limiting and robots enforcement."""
        if not self.allowed(url):
            log.info("Blocked by robots.txt: %s", url)
            return FetchResponse(url, url, 0, b"", "", "", ok=False, error="blocked-by-robots")

        domain = registered_domain(url) or urlparse(url).netloc
        attempts = max(1, self.cfg.network.max_retries)
        backoff = self.cfg.network.retry_backoff
        last_err = ""

        for attempt in range(1, attempts + 1):
            self._rate.wait(domain)
            try:
                resp = self.session.get(
                    url,
                    headers=self._headers(),
                    timeout=self.cfg.network.timeout,
                    verify=self.cfg.network.verify_ssl,
                    allow_redirects=True,
                    stream=False,
                )
                content_type = resp.headers.get("Content-Type", "")
                text = ""
                if "html" in content_type.lower() or content_type == "":
                    resp.encoding = resp.encoding or resp.apparent_encoding
                    text = resp.text
                ok = resp.status_code < 400
                if not ok:
                    last_err = f"HTTP {resp.status_code}"
                    if resp.status_code in (429, 500, 502, 503, 504) and attempt < attempts:
                        wait = backoff * attempt
                        log.warning("Retry %d for %s after %s (waiting %.1fs)",
                                    attempt, url, last_err, wait)
                        time.sleep(wait)
                        continue
                return FetchResponse(
                    url=url,
                    final_url=str(resp.url),
                    status_code=resp.status_code,
                    content=resp.content,
                    text=text,
                    content_type=content_type,
                    ok=ok,
                    error=last_err,
                )
            except requests.RequestException as exc:
                last_err = str(exc)
                if attempt < attempts:
                    wait = backoff * attempt
                    log.warning("Fetch error for %s (attempt %d): %s — retrying in %.1fs",
                                url, attempt, exc, wait)
                    time.sleep(wait)
                else:
                    log.error("Fetch failed for %s after %d attempts: %s", url, attempts, exc)

        return FetchResponse(url, url, 0, b"", "", "", ok=False, error=last_err or "unknown-error")

    def close(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass
