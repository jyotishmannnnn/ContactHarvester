"""Resume-support and relational persistence via SQLite.

A single SQLite database tracks, per job:

* the job row (query, status, timestamps),
* the URL frontier (queued / done / failed) so a crawl can resume exactly
  where it stopped,
* the visited-URL set (dedup of fetches),
* **companies** (keyed by domain) and the **contacts** that belong to them,
  preserving the relational Company → Contacts structure and every source URL.

All methods are safe to call from worker threads: the connection is opened
with ``check_same_thread=False`` and writes are guarded by a re-entrant lock.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

from ..utils.logging_conf import get_logger
from .models import (
    Company,
    Contact,
    ContactPriority,
    PageType,
    ValidationConfidence,
    ValidationStatus,
)

log = get_logger("state")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    query       TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'running',
    analytics   TEXT,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS frontier (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id   INTEGER NOT NULL,
    url      TEXT NOT NULL,
    depth    INTEGER NOT NULL DEFAULT 0,
    status   TEXT NOT NULL DEFAULT 'queued',
    UNIQUE(job_id, url)
);

CREATE TABLE IF NOT EXISTS visited (
    job_id  INTEGER NOT NULL,
    url     TEXT NOT NULL,
    PRIMARY KEY (job_id, url)
);

CREATE TABLE IF NOT EXISTS companies (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id   INTEGER NOT NULL,
    domain   TEXT NOT NULL,
    name     TEXT,
    industry TEXT,
    country  TEXT,
    data     TEXT,       -- full Company as JSON
    UNIQUE(job_id, domain)
);

CREATE TABLE IF NOT EXISTS contacts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id         INTEGER NOT NULL,
    domain         TEXT,
    name           TEXT, position TEXT, email TEXT,
    inferred_email INTEGER DEFAULT 0,
    email_status   TEXT, validation_confidence TEXT,
    phone TEXT, website TEXT, linkedin TEXT, location TEXT,
    department TEXT, organization TEXT, source_url TEXT,
    sources TEXT, page_type TEXT, depth INTEGER DEFAULT 0,
    confidence REAL, contact_score INTEGER DEFAULT 0,
    priority TEXT, score_reason TEXT, notes TEXT,
    dedup_key TEXT,
    UNIQUE(job_id, dedup_key)
);

"""

_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_frontier_job_status ON frontier(job_id, status);
CREATE INDEX IF NOT EXISTS idx_contacts_job ON contacts(job_id);
CREATE INDEX IF NOT EXISTS idx_contacts_domain ON contacts(job_id, domain);
CREATE INDEX IF NOT EXISTS idx_companies_job ON companies(job_id);
"""

# Columns added since v1 — used to migrate an existing contacts table in place.
_CONTACT_COLUMNS_V2: dict[str, str] = {
    "domain": "TEXT", "validation_confidence": "TEXT", "department": "TEXT",
    "sources": "TEXT", "page_type": "TEXT", "depth": "INTEGER DEFAULT 0",
    "contact_score": "INTEGER DEFAULT 0", "priority": "TEXT",
    "score_reason": "TEXT",
}


class StateStore:
    """SQLite-backed persistence for jobs, crawl frontier, companies and contacts."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        with self._lock:
            self._conn.executescript(_SCHEMA)   # tables (IF NOT EXISTS)
            self._migrate()                     # add v2 columns to old tables
            self._conn.executescript(_INDEXES)  # indexes (need new columns)
            self._conn.commit()

    def _migrate(self) -> None:
        """Add any columns missing from a pre-v2 database (non-destructive)."""
        cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(contacts)").fetchall()
        }
        for name, decl in _CONTACT_COLUMNS_V2.items():
            if name not in cols:
                self._conn.execute(f"ALTER TABLE contacts ADD COLUMN {name} {decl}")
                log.info("Migrated contacts table: added column %s", name)
        # Older jobs table may lack the analytics column.
        job_cols = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(jobs)").fetchall()
        }
        if "analytics" not in job_cols:
            self._conn.execute("ALTER TABLE jobs ADD COLUMN analytics TEXT")

    # --- jobs ----------------------------------------------------------
    def create_job(self, query: str) -> int:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO jobs (query, status, created_at, updated_at) VALUES (?,?,?,?)",
                (query, "running", now, now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def set_job_status(self, job_id: int, status: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE jobs SET status=?, updated_at=? WHERE id=?",
                (status, time.time(), job_id),
            )
            self._conn.commit()

    def save_analytics(self, job_id: int, analytics_json: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE jobs SET analytics=?, updated_at=? WHERE id=?",
                (analytics_json, time.time(), job_id),
            )
            self._conn.commit()

    def get_job(self, job_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None

    def find_resumable_job(self, query: str) -> int | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM jobs WHERE query=? AND status IN ('running','paused') "
                "ORDER BY created_at DESC LIMIT 1",
                (query,),
            ).fetchone()
        return int(row["id"]) if row else None

    def list_jobs(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    # --- frontier ------------------------------------------------------
    def add_to_frontier(self, job_id: int, url: str, depth: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO frontier (job_id, url, depth, status) "
                "VALUES (?,?,?, 'queued')",
                (job_id, url, depth),
            )
            self._conn.commit()

    def add_many_to_frontier(self, job_id: int, urls: list[tuple[str, int]]) -> None:
        with self._lock:
            self._conn.executemany(
                "INSERT OR IGNORE INTO frontier (job_id, url, depth, status) "
                "VALUES (?,?,?, 'queued')",
                [(job_id, u, d) for u, d in urls],
            )
            self._conn.commit()

    def next_queued(self, job_id: int) -> tuple[int, str, int] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, url, depth FROM frontier "
                "WHERE job_id=? AND status='queued' ORDER BY depth, id LIMIT 1",
                (job_id,),
            ).fetchone()
            if not row:
                return None
            self._conn.execute(
                "UPDATE frontier SET status='in_progress' WHERE id=?", (row["id"],)
            )
            self._conn.commit()
            return int(row["id"]), row["url"], int(row["depth"])

    def mark_frontier(self, row_id: int, status: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE frontier SET status=? WHERE id=?", (status, row_id)
            )
            self._conn.commit()

    def requeue_in_progress(self, job_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE frontier SET status='queued' WHERE job_id=? AND status='in_progress'",
                (job_id,),
            )
            self._conn.commit()

    def frontier_counts(self, job_id: int) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM frontier WHERE job_id=? GROUP BY status",
                (job_id,),
            ).fetchall()
        return {r["status"]: r["n"] for r in rows}

    # --- visited -------------------------------------------------------
    def is_visited(self, job_id: int, url: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM visited WHERE job_id=? AND url=?", (job_id, url)
            ).fetchone()
        return row is not None

    def mark_visited(self, job_id: int, url: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO visited (job_id, url) VALUES (?,?)", (job_id, url)
            )
            self._conn.commit()

    # --- companies -----------------------------------------------------
    def upsert_company(self, job_id: int, company: Company) -> None:
        with self._lock:
            existing = self._conn.execute(
                "SELECT data FROM companies WHERE job_id=? AND domain=?",
                (job_id, company.domain),
            ).fetchone()
            if existing and existing["data"]:
                company = _company_from_json(existing["data"]).merge(company)
            self._conn.execute(
                """
                INSERT INTO companies (job_id, domain, name, industry, country, data)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(job_id, domain) DO UPDATE SET
                    name=excluded.name, industry=excluded.industry,
                    country=excluded.country, data=excluded.data
                """,
                (job_id, company.domain, company.name, company.industry,
                 company.country, json.dumps(company.to_dict(), ensure_ascii=False)),
            )
            self._conn.commit()

    def get_companies(self, job_id: int) -> list[Company]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data FROM companies WHERE job_id=? ORDER BY name", (job_id,)
            ).fetchall()
        return [_company_from_json(r["data"]) for r in rows if r["data"]]

    def get_company(self, job_id: int, domain: str) -> Company | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT data FROM companies WHERE job_id=? AND domain=?", (job_id, domain)
            ).fetchone()
        return _company_from_json(row["data"]) if row and row["data"] else None

    # --- contacts ------------------------------------------------------
    def clear_contacts(self, job_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM contacts WHERE job_id=?", (job_id,))
            self._conn.commit()

    def upsert_contact(self, job_id: int, contact: Contact, dedup_key: str) -> None:
        from ..utils.normalize import registered_domain

        domain = registered_domain(
            contact.website or contact.organization or contact.source_url
        )
        with self._lock:
            # Merge source URLs with any existing row so provenance is never lost.
            existing = self._conn.execute(
                "SELECT sources FROM contacts WHERE job_id=? AND dedup_key=?",
                (job_id, dedup_key),
            ).fetchone()
            sources = list(contact.sources)
            if existing and existing["sources"]:
                try:
                    prior = json.loads(existing["sources"])
                    sources = list(dict.fromkeys([*prior, *sources]))
                except (ValueError, TypeError):
                    pass
            self._conn.execute(
                """
                INSERT INTO contacts
                    (job_id, domain, name, position, email, inferred_email,
                     email_status, validation_confidence, phone, website, linkedin,
                     location, department, organization, source_url, sources,
                     page_type, depth, confidence, contact_score, priority,
                     score_reason, notes, dedup_key)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(job_id, dedup_key) DO UPDATE SET
                    domain=excluded.domain, name=excluded.name,
                    position=excluded.position, email=excluded.email,
                    inferred_email=excluded.inferred_email,
                    email_status=excluded.email_status,
                    validation_confidence=excluded.validation_confidence,
                    phone=excluded.phone, website=excluded.website,
                    linkedin=excluded.linkedin, location=excluded.location,
                    department=excluded.department, organization=excluded.organization,
                    source_url=excluded.source_url, sources=excluded.sources,
                    page_type=excluded.page_type, depth=excluded.depth,
                    confidence=MAX(contacts.confidence, excluded.confidence),
                    contact_score=MAX(contacts.contact_score, excluded.contact_score),
                    priority=excluded.priority, score_reason=excluded.score_reason,
                    notes=excluded.notes
                """,
                (
                    job_id, domain, contact.name, contact.position, contact.email,
                    int(contact.inferred_email), contact.email_status.value,
                    contact.validation_confidence.value, contact.phone, contact.website,
                    contact.linkedin, contact.location, contact.department,
                    contact.organization, contact.source_url,
                    json.dumps(sources, ensure_ascii=False), contact.page_type.value,
                    contact.depth, contact.confidence, contact.contact_score,
                    contact.priority.value, contact.score_reason, contact.notes,
                    dedup_key,
                ),
            )
            self._conn.commit()

    def get_contacts(self, job_id: int, domain: str | None = None) -> list[Contact]:
        with self._lock:
            if domain:
                rows = self._conn.execute(
                    "SELECT * FROM contacts WHERE job_id=? AND domain=? "
                    "ORDER BY contact_score DESC, id",
                    (job_id, domain),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM contacts WHERE job_id=? "
                    "ORDER BY contact_score DESC, id",
                    (job_id,),
                ).fetchall()
        return [_contact_from_row(r) for r in rows]

    def contact_count(self, job_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM contacts WHERE job_id=?", (job_id,)
            ).fetchone()
        return int(row["n"])

    # --- lifecycle -----------------------------------------------------
    def export_job_json(self, job_id: int) -> str:
        job = self.get_job(job_id) or {}
        payload = {
            "job": job,
            "companies": [c.to_dict() for c in self.get_companies(job_id)],
            "contacts": [c.to_dict() for c in self.get_contacts(job_id)],
            "frontier": self.frontier_counts(job_id),
        }
        return json.dumps(payload, indent=2, ensure_ascii=False)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


# --- row/JSON helpers -----------------------------------------------------
def _contact_from_row(r: sqlite3.Row) -> Contact:
    try:
        sources = json.loads(r["sources"]) if r["sources"] else []
    except (ValueError, TypeError):
        sources = []
    return Contact(
        name=r["name"] or "", position=r["position"] or "",
        email=r["email"] or "", inferred_email=bool(r["inferred_email"]),
        email_status=ValidationStatus(r["email_status"] or "unknown"),
        validation_confidence=ValidationConfidence(r["validation_confidence"] or "Unknown"),
        phone=r["phone"] or "", website=r["website"] or "",
        linkedin=r["linkedin"] or "", location=r["location"] or "",
        department=r["department"] or "", organization=r["organization"] or "",
        source_url=r["source_url"] or "", sources=sources,
        page_type=PageType(r["page_type"] or "unknown"),
        depth=int(r["depth"] or 0), confidence=r["confidence"] or 0.0,
        contact_score=int(r["contact_score"] or 0),
        priority=ContactPriority(r["priority"] or "relevant"),
        score_reason=r["score_reason"] or "", notes=r["notes"] or "",
    )


def _company_from_json(data: str) -> Company:
    d = json.loads(data)
    d["page_type"] = PageType(d.get("page_type", "unknown"))
    valid = {f for f in Company.__dataclass_fields__}
    return Company(**{k: v for k, v in d.items() if k in valid})
