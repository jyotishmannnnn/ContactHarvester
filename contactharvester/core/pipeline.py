"""The harvest pipeline — ties search, crawl, extraction, validation,
inference, dedup and persistence together.

The :class:`HarvestController` runs a job on a background thread pool and
exposes pause / resume / cancel plus progress and per-contact callbacks so
the GUI (or a CLI) can drive it. All crawl state lives in
:class:`~contactharvester.core.state.StateStore`, so an interrupted run
resumes exactly where it stopped.
"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import urlparse

from ..email_tools.inference import EmailInferencer
from ..email_tools.validator import EmailValidator
from ..scrapers.classifier import PAGE_TYPE_CONFIDENCE, PageClassifier
from ..scrapers.extractor import Extractor
from ..scrapers.fetcher import Fetcher
from ..scrapers.nlp import NLPEnricher
from ..search.engines import SearchManager
from ..utils.logging_conf import get_logger
from ..utils.normalize import normalize_url, registered_domain
from .analytics import Analytics, AnalyticsTracker
from .config import Config
from .dedup import _key as dedup_key
from .dedup import deduplicate
from .domain_profile import CompanyProfiler
from .models import Company, Contact, PageResult, PageType
from .scoring import score_contacts
from .state import StateStore

log = get_logger("pipeline")


@dataclass
class Progress:
    """Snapshot handed to the progress callback."""

    status: str = "idle"
    processed: int = 0
    total_seen: int = 0
    contacts: int = 0
    current_url: str = ""

    @property
    def fraction(self) -> float:
        return (self.processed / self.total_seen) if self.total_seen else 0.0


@dataclass
class Callbacks:
    """Optional hooks the caller can supply. All are called off the UI thread."""

    on_progress: Callable[[Progress], None] | None = None
    on_contact: Callable[[Contact], None] | None = None
    on_status: Callable[[str], None] | None = None
    on_done: Callable[[list[Contact]], None] | None = None

    def progress(self, p: Progress) -> None:
        if self.on_progress:
            self.on_progress(p)

    def contact(self, c: Contact) -> None:
        if self.on_contact:
            self.on_contact(c)

    def status(self, s: str) -> None:
        log.info(s)
        if self.on_status:
            self.on_status(s)

    def done(self, contacts: list[Contact]) -> None:
        if self.on_done:
            self.on_done(contacts)


class HarvestController:
    """Runs (and controls) a single harvest job."""

    def __init__(self, cfg: Config, callbacks: Callbacks | None = None) -> None:
        self.cfg = cfg
        cfg.ensure_dirs()
        self.cb = callbacks or Callbacks()

        self.store = StateStore(cfg.db_path)
        self.fetcher = Fetcher(cfg)
        self.nlp = NLPEnricher()
        self.classifier = PageClassifier()
        self.extractor = Extractor(cfg, self.nlp, self.classifier)
        self.searcher = SearchManager(cfg)
        self.validator = EmailValidator(cfg)
        self.inferencer = EmailInferencer(cfg)
        self.profiler = CompanyProfiler(self.nlp)
        self.analytics = AnalyticsTracker()

        self._cancel = threading.Event()
        self._pause = threading.Event()   # set == paused
        self._running = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

        # Crawled pages held in memory (per domain) for company profiling.
        self._pages_by_domain: dict[str, list[PageResult]] = {}
        self._pages_lock = threading.Lock()
        self._external_seeded = 0   # companies discovered via directory-following

        self.job_id: int | None = None
        self.progress = Progress()

    # --- control -------------------------------------------------------
    def start(self, query: str, resume: bool = True) -> None:
        """Start a harvest for ``query`` on a background thread."""
        if self._running.is_set():
            log.warning("Harvest already running; ignoring start().")
            return
        self._cancel.clear()
        self._pause.clear()
        self._thread = threading.Thread(
            target=self._run, args=(query, resume), name="harvest", daemon=True
        )
        self._thread.start()

    def pause(self) -> None:
        self._pause.set()
        self.cb.status("Paused.")
        if self.job_id is not None:
            self.store.set_job_status(self.job_id, "paused")

    def resume(self) -> None:
        self._pause.clear()
        self.cb.status("Resumed.")
        if self.job_id is not None:
            self.store.set_job_status(self.job_id, "running")

    def cancel(self) -> None:
        self._cancel.set()
        self._pause.clear()  # unblock any paused waits so the run can exit
        self.cb.status("Cancelling...")

    @property
    def is_running(self) -> bool:
        return self._running.is_set()

    def wait(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    # --- internal helpers ---------------------------------------------
    def _wait_if_paused(self) -> None:
        while self._pause.is_set() and not self._cancel.is_set():
            time.sleep(0.2)

    def _emit_progress(self, current_url: str = "") -> None:
        counts = self.store.frontier_counts(self.job_id) if self.job_id else {}
        done = counts.get("done", 0) + counts.get("failed", 0)
        total = sum(counts.values())
        self.progress.processed = done
        self.progress.total_seen = total
        self.progress.contacts = self.store.contact_count(self.job_id) if self.job_id else 0
        self.progress.current_url = current_url
        self.cb.progress(self.progress)

    # --- main run ------------------------------------------------------
    def _run(self, query: str, resume: bool) -> None:
        self._running.set()
        self.progress = Progress(status="starting")
        try:
            job_id = self.store.find_resumable_job(query) if resume else None
            if job_id is not None:
                self.job_id = job_id
                self.store.requeue_in_progress(job_id)
                self.store.set_job_status(job_id, "running")
                self.cb.status(f"Resuming job #{job_id} for {query!r}.")
            else:
                self.job_id = self.store.create_job(query)
                self.cb.status(f"Started job #{self.job_id} for {query!r}.")
                self._seed_frontier(query)

            self.progress.status = "crawling"
            self._crawl()

            if self._cancel.is_set():
                self.store.set_job_status(self.job_id, "cancelled")
                self.cb.status("Harvest cancelled.")
            else:
                self._post_process()
                self.store.set_job_status(self.job_id, "completed")
                self.cb.status("Harvest complete.")

            contacts = self.store.get_contacts(self.job_id)
            self.cb.done(contacts)
        except Exception as exc:  # pragma: no cover - top-level guard
            log.exception("Harvest failed: %s", exc)
            self.cb.status(f"Error: {exc}")
            if self.job_id is not None:
                self.store.set_job_status(self.job_id, "failed")
        finally:
            self._running.clear()
            self.fetcher.close()

    def _seed_frontier(self, query: str) -> None:
        self.cb.status("Searching the web...")
        results = self.searcher.search(query)
        self.analytics.set("search_results", len(results))
        limit = self.cfg.search.max_sites_to_visit
        seeds: list[tuple[str, int]] = []
        seen_domains: set[str] = set()
        for r in results:
            if len(seen_domains) >= limit:
                break
            seeds.append((r.url, 0))
            # Also seed the site root so we can find its contact pages.
            root = self._root_url(r.url)
            dom = registered_domain(root)
            if root and dom and dom not in seen_domains:
                seen_domains.add(dom)
                seeds.append((root, 0))
        self.analytics.set("companies_searched", len(seen_domains))
        self.store.add_many_to_frontier(self.job_id, seeds)
        self.cb.status(
            f"Seeded {len(seeds)} URLs across {len(seen_domains)} domains "
            f"(ranked from {len(results)} results)."
        )
        self._emit_progress()

    @staticmethod
    def _root_url(url: str) -> str:
        p = urlparse(url if "://" in url else "http://" + url)
        if not p.netloc:
            return ""
        return normalize_url(f"{p.scheme or 'https'}://{p.netloc}")

    def _crawl(self) -> None:
        max_workers = max(1, self.cfg.network.global_concurrency)
        in_flight: set[Future] = set()
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="fetch") as pool:
            while not self._cancel.is_set():
                self._wait_if_paused()
                if self._cancel.is_set():
                    break

                # Fill the pool up to capacity.
                while len(in_flight) < max_workers:
                    claim = self.store.next_queued(self.job_id)
                    if claim is None:
                        break
                    row_id, url, depth = claim
                    fut = pool.submit(self._process_url, row_id, url, depth)
                    in_flight.add(fut)

                if not in_flight:
                    break  # nothing running and nothing queued -> done

                # Reap finished tasks.
                done = {f for f in in_flight if f.done()}
                if not done:
                    time.sleep(0.05)
                    continue
                for fut in done:
                    in_flight.discard(fut)
                    exc = fut.exception()
                    if exc:
                        log.error("Worker error: %s", exc)
                self._emit_progress()

            # Drain remaining futures on cancel/exit.
            for fut in in_flight:
                fut.cancel()

    def _process_url(self, row_id: int, url: str, depth: int) -> None:
        if self._cancel.is_set():
            self.store.mark_frontier(row_id, "queued")
            return
        if self.store.is_visited(self.job_id, url):
            self.store.mark_frontier(row_id, "done")
            return

        self.store.mark_visited(self.job_id, url)
        self.cb.status(f"Fetching: {url}")
        resp = self.fetcher.fetch(url)
        if not resp.ok:
            self.store.mark_frontier(row_id, "failed")
            self.analytics.incr("pages_failed")
            log.info("Skipped %s (%s)", url, resp.error)
            return

        page = self.extractor.extract(resp)
        self.analytics.incr("pages_crawled")

        # Keep the page (text/links/type) for later company profiling.
        domain = registered_domain(page.final_url or page.url)
        if domain:
            with self._pages_lock:
                self._pages_by_domain.setdefault(domain, []).append(page)

        # Lower confidence for contacts found on non-company pages.
        multiplier = PAGE_TYPE_CONFIDENCE.get(page.page_type, 0.6)
        for contact in page.contacts:
            if contact.is_empty:
                continue
            contact.depth = depth
            contact.confidence = round(contact.confidence * multiplier, 3)
            self.analytics.incr("raw_contacts")
            self.store.upsert_contact(self.job_id, contact, dedup_key(contact))
            self.cb.contact(contact)

        # Follow links.
        if page.page_type in (PageType.DIRECTORY, PageType.NEWS):
            # A listing/listicle: jump out to the real company sites it links.
            if self.cfg.crawl.follow_directories:
                self._enqueue_external_companies(page.links, url)
        elif depth < self.cfg.search.crawl_depth:
            self._enqueue_priority_links(page.links, url, depth + 1)

        self.store.mark_frontier(row_id, "done")

    def _enqueue_external_companies(self, links: list[str], base_url: str) -> None:
        """From a directory/listicle page, seed the external company homepages
        it links to (one per new domain), skipping other aggregators/social."""
        from ..scrapers.classifier import is_noncompany_domain

        base_domain = registered_domain(base_url)
        additions: list[tuple[str, int]] = []
        seen_domains: set[str] = set()
        per_page_cap = self.cfg.crawl.max_pages_per_site
        with self._pages_lock:
            budget_left = self.cfg.crawl.max_external_companies - self._external_seeded
        if budget_left <= 0:
            return
        for link in links:
            if len(additions) >= min(per_page_cap, budget_left):
                break
            dom = registered_domain(link)
            if not dom or dom == base_domain or dom in seen_domains:
                continue
            if is_noncompany_domain(dom):
                continue
            seen_domains.add(dom)
            root = self._root_url(link)
            if root:
                # Seed at depth 0 so each company gets a full priority-page crawl.
                additions.append((root, 0))
        if additions:
            with self._pages_lock:
                self._external_seeded += len(additions)
            self.analytics.incr("search_results", len(additions))
            self.store.add_many_to_frontier(self.job_id, additions)
            log.info("Followed listing %s -> %d company sites (%d/%d budget)",
                     base_url, len(additions), self._external_seeded,
                     self.cfg.crawl.max_external_companies)

    def _enqueue_priority_links(self, links: list[str], base_url: str, depth: int) -> None:
        """Smart crawl: follow only high-value pages, skip blog/news/tag/etc.

        Honors ``crawl.priority_keywords`` (allow-list) and
        ``crawl.skip_keywords`` (deny-list). When ``company_pages_only`` is on,
        a link must match a priority keyword (or be a PDF) to be followed.
        """
        base_domain = registered_domain(base_url)
        keywords = [k.lower() for k in self.cfg.crawl.priority_keywords]
        skips = [k.lower() for k in self.cfg.crawl.skip_keywords]
        strict = self.cfg.crawl.company_pages_only
        additions: list[tuple[str, int]] = []
        per_site = self.cfg.crawl.max_pages_per_site
        added = skipped = 0
        for link in links:
            if added >= per_site:
                break
            if registered_domain(link) != base_domain:
                continue  # stay on the same site
            low = link.lower()
            is_pdf = low.endswith(".pdf")
            if is_pdf and not self.cfg.crawl.follow_pdfs:
                continue
            if is_pdf:
                additions.append((link, depth))
                added += 1
                continue
            # Deny-list: skip low-value pages.
            if any(sk in low for sk in skips):
                skipped += 1
                continue
            is_priority = any(kw in low for kw in keywords)
            if strict and not is_priority:
                skipped += 1
                continue
            if is_priority or not strict:
                additions.append((link, depth))
                added += 1
        if skipped:
            self.analytics.incr("pages_skipped", skipped)
        if additions:
            self.store.add_many_to_frontier(self.job_id, additions)

    # --- post processing ----------------------------------------------
    def _post_process(self) -> None:
        self.cb.status("Post-processing: inference, validation, scoring, dedup...")
        contacts = self.store.get_contacts(self.job_id)

        # Only invent emails for real company domains — never for directories,
        # news sites, forums, GitHub, etc. (avoids junk like ceo@crunchbase.com).
        company_domains = self._company_domains()

        # 1) Pattern inference for named people missing an email.
        learned = self.inferencer.learn_pattern(contacts)
        inferred = [
            c for c in self.inferencer.infer_for_contacts(contacts, learned)
            if registered_domain(c.website or c.organization or c.source_url)
            in company_domains
        ]

        # 2) Generic + high-value role mailbox guesses per company domain.
        inferred_mailboxes: list[Contact] = []
        for dom in sorted(company_domains):
            guesses = (self.inferencer.infer_role_mailboxes(dom)
                       + self.inferencer.infer_common_mailboxes(dom))
            for er in guesses:
                inferred_mailboxes.append(
                    Contact(
                        email=er.address, inferred_email=True,
                        website=f"https://{dom}", organization=dom,
                        source_url=er.source_url, confidence=er.confidence,
                        page_type=PageType.COMPANY,
                        notes="inferred mailbox",
                    )
                )

        for c in inferred:
            if c.page_type == PageType.UNKNOWN:
                c.page_type = PageType.COMPANY

        all_contacts = contacts + inferred + inferred_mailboxes

        # 3) Validate emails (respects config toggles).
        if self.cfg.email.validate:
            self.cb.status("Validating emails...")
            cache: dict[str, object] = {}
            for c in all_contacts:
                if self._cancel.is_set():
                    break
                if not c.email:
                    continue
                if c.email in cache:
                    c.email_status = cache[c.email]  # type: ignore[assignment]
                else:
                    status = self.validator.validate(c.email)
                    cache[c.email] = status
                    c.email_status = status

        # 4) Score every contact (0-100) with priority + validation confidence.
        self.cb.status("Scoring leads...")
        score_contacts(all_contacts, learned)

        # 5) Deduplicate + merge (source-preserving), then persist the final set.
        # Record the true pre-dedup total so "duplicates removed" is accurate.
        self.analytics.set("raw_contacts", len(all_contacts))
        final = deduplicate(all_contacts)
        final.sort(key=lambda c: c.contact_score, reverse=True)
        self.store.clear_contacts(self.job_id)
        for c in final:
            self.store.upsert_contact(self.job_id, c, dedup_key(c))
        self.cb.status(f"Finalized {len(final)} unique contacts.")

        # 6) Build company profiles + summaries.
        self._profile_companies()

        # 7) Analytics.
        stats = self.analytics.compute(final)
        self.store.save_analytics(self.job_id, json.dumps(stats.to_dict()))
        self.cb.status(
            f"Done: {stats.contacts_found} contacts, "
            f"{stats.decision_makers} decision-makers, "
            f"{stats.companies_discovered} companies, "
            f"avg score {stats.avg_contact_score}."
        )
        self._emit_progress()

    # Page types that represent a real organization worth inferring emails for.
    _COMPANY_LIKE = {
        PageType.COMPANY, PageType.UNIVERSITY, PageType.GOVERNMENT,
        PageType.PERSONAL, PageType.UNKNOWN,
    }

    def _company_domains(self) -> set[str]:
        """Domains classified as a real company/org (not directory/news/forum)."""
        with self._pages_lock:
            pages_by_domain = dict(self._pages_by_domain)
        non_company = {
            PageType.DIRECTORY, PageType.NEWS, PageType.FORUM, PageType.GITHUB,
            PageType.REPOSITORY, PageType.BLOG, PageType.DOCUMENTATION,
        }
        allowed: set[str] = set()
        for domain, pages in pages_by_domain.items():
            types = {p.page_type for p in pages}
            if PageType.COMPANY in types:
                allowed.add(domain)          # an explicit company page settles it
            elif (types & self._COMPANY_LIKE) and not (types & non_company):
                allowed.add(domain)          # org-like and no directory/news/etc.
        return allowed

    def _profile_companies(self) -> None:
        self.cb.status("Profiling companies...")
        with self._pages_lock:
            pages_by_domain = dict(self._pages_by_domain)
        for domain, pages in pages_by_domain.items():
            if self._cancel.is_set():
                break
            try:
                company = self.profiler.profile(domain, pages)
                self.store.upsert_company(self.job_id, company)
            except Exception as exc:  # pragma: no cover - defensive
                log.warning("Profiling failed for %s: %s", domain, exc)

    # --- convenience ---------------------------------------------------
    def get_contacts(self) -> list[Contact]:
        if self.job_id is None:
            return []
        return self.store.get_contacts(self.job_id)

    def get_companies(self) -> list[Company]:
        if self.job_id is None:
            return []
        return self.store.get_companies(self.job_id)

    def get_analytics(self) -> Analytics:
        if self.job_id is None:
            return Analytics()
        return self.analytics.snapshot()

    def close(self) -> None:
        try:
            self.store.close()
        except Exception:
            pass
