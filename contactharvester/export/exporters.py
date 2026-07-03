"""Export discovered contacts to CSV, Excel, JSON, SQLite or nested JSON."""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path

from ..core.models import Company, Contact
from ..utils.logging_conf import get_logger
from ..utils.normalize import registered_domain

log = get_logger("export")

FIELDNAMES = [
    "name", "position", "department", "email", "inferred_email",
    "email_status", "validation_confidence", "contact_score", "priority",
    "phone", "website", "linkedin", "location", "organization",
    "page_type", "confidence", "source_url", "sources", "score_reason", "notes",
]


def _row(contact: Contact) -> dict:
    d = contact.to_dict()
    # Flatten list field for tabular formats.
    d["sources"] = " | ".join(contact.sources)
    return d


def _rows(contacts: list[Contact]) -> list[dict]:
    return [_row(c) for c in contacts]


def export_csv(contacts: list[Contact], path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDNAMES, extrasaction="ignore")
        writer.writeheader()
        for row in _rows(contacts):
            writer.writerow(row)
    log.info("Exported %d contacts to CSV: %s", len(contacts), path)
    return path


def export_json(contacts: list[Contact], path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Preserve the sources list (don't flatten) in JSON.
    with path.open("w", encoding="utf-8") as fh:
        json.dump([c.to_dict() for c in contacts], fh, indent=2, ensure_ascii=False)
    log.info("Exported %d contacts to JSON: %s", len(contacts), path)
    return path


def export_company_json(
    companies: list[Company], contacts: list[Contact], path: str | Path
) -> Path:
    """Export the relational Company → contacts tree as nested JSON.

    Shape::

        [{ "company": {...}, "contacts": [ {...}, ... ] }, ...]

    Contacts whose domain matches no profiled company are grouped under a
    synthetic entry keyed by their domain so nothing is dropped.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    by_domain: dict[str, list[Contact]] = {}
    for c in contacts:
        dom = registered_domain(c.website or c.organization or c.source_url)
        by_domain.setdefault(dom, []).append(c)

    company_map = {c.domain: c for c in companies}
    tree: list[dict] = []
    seen_domains: set[str] = set()

    # Profiled companies first (sorted by their best contact score).
    for company in sorted(
        companies,
        key=lambda co: max((c.contact_score for c in by_domain.get(co.domain, [])),
                           default=0),
        reverse=True,
    ):
        seen_domains.add(company.domain)
        rows = sorted(by_domain.get(company.domain, []),
                      key=lambda c: c.contact_score, reverse=True)
        tree.append({
            "company": company.to_dict(),
            "contacts": [c.to_dict() for c in rows],
        })

    # Any leftover domains without a profile.
    for dom, rows in by_domain.items():
        if dom in seen_domains or not dom:
            continue
        tree.append({
            "company": {"domain": dom, "name": dom},
            "contacts": [c.to_dict() for c in sorted(
                rows, key=lambda c: c.contact_score, reverse=True)],
        })

    with path.open("w", encoding="utf-8") as fh:
        json.dump(tree, fh, indent=2, ensure_ascii=False)
    log.info("Exported %d companies / %d contacts to nested JSON: %s",
             len(tree), len(contacts), path)
    return path


def export_xlsx(contacts: list[Contact], path: str | Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "Contacts"

    header_fill = PatternFill("solid", fgColor="1F6AA5")
    header_font = Font(bold=True, color="FFFFFF")
    ws.append([f.replace("_", " ").title() for f in FIELDNAMES])
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font

    for row in _rows(contacts):
        ws.append([row.get(f, "") for f in FIELDNAMES])

    # Reasonable column widths.
    widths = {"name": 24, "position": 22, "email": 30, "website": 28,
              "linkedin": 30, "source_url": 34, "organization": 22}
    for idx, f in enumerate(FIELDNAMES, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = widths.get(f, 14)
    ws.freeze_panes = "A2"

    wb.save(path)
    log.info("Exported %d contacts to Excel: %s", len(contacts), path)
    return path


def export_sqlite(contacts: list[Contact], path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        # Column types derived from field names so schema tracks FIELDNAMES.
        int_cols = {"inferred_email", "contact_score"}
        real_cols = {"confidence"}
        col_defs = []
        for f in FIELDNAMES:
            if f in int_cols:
                col_defs.append(f"{f} INTEGER")
            elif f in real_cols:
                col_defs.append(f"{f} REAL")
            else:
                col_defs.append(f"{f} TEXT")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS contacts "
            f"(id INTEGER PRIMARY KEY AUTOINCREMENT, {', '.join(col_defs)})"
        )
        conn.execute("DELETE FROM contacts")
        conn.executemany(
            f"INSERT INTO contacts ({','.join(FIELDNAMES)}) "
            f"VALUES ({','.join('?' for _ in FIELDNAMES)})",
            [tuple(row.get(f) for f in FIELDNAMES) for row in _rows(contacts)],
        )
        conn.commit()
    finally:
        conn.close()
    log.info("Exported %d contacts to SQLite: %s", len(contacts), path)
    return path


_EXPORTERS = {
    "csv": export_csv,
    "json": export_json,
    "xlsx": export_xlsx,
    "excel": export_xlsx,
    "sqlite": export_sqlite,
    "db": export_sqlite,
}


def export_contacts(contacts: list[Contact], path: str | Path, fmt: str) -> Path:
    """Dispatch to the exporter for ``fmt`` (csv/json/xlsx/sqlite)."""
    fmt = fmt.lower().strip()
    exporter = _EXPORTERS.get(fmt)
    if not exporter:
        raise ValueError(f"Unsupported export format: {fmt!r}")
    return exporter(contacts, path)
