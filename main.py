#!/usr/bin/env python3
"""ContactHarvester entry point.

Usage:
    python main.py                     # launch the desktop GUI
    python main.py --gui               # same as above
    python main.py --cli "AI companies Germany"   # headless harvest
    python main.py --cli "Professors IIT Bombay" --format xlsx --output out.xlsx

The CLI runs the exact same pipeline as the GUI and prints progress to the
console, then exports the deduplicated contacts.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from contactharvester.core.config import load_config
from contactharvester.core.models import Contact
from contactharvester.core.pipeline import Callbacks, HarvestController, Progress
from contactharvester.export.exporters import export_company_json, export_contacts
from contactharvester.utils.logging_conf import get_logger, setup_logging


def _run_cli(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    cfg.ensure_dirs()
    setup_logging(level=cfg.logging.level, log_file=cfg.log_path, console=True)
    log = get_logger("cli")

    if args.no_validate:
        cfg.email.validate = False
    if args.smtp:
        cfg.email.smtp_check = True
    if args.depth is not None:
        cfg.search.crawl_depth = args.depth
    if args.max_sites is not None:
        cfg.search.max_sites_to_visit = args.max_sites

    last_line = {"n": 0}

    def on_progress(p: Progress) -> None:
        if p.processed != last_line["n"]:
            last_line["n"] = p.processed
            pct = int(p.fraction * 100)
            print(f"\r[{pct:3d}%] pages {p.processed}/{p.total_seen} "
                  f"| contacts {p.contacts}   ", end="", flush=True)

    def on_status(s: str) -> None:
        log.debug("status: %s", s)

    controller = HarvestController(
        cfg, Callbacks(on_progress=on_progress, on_status=on_status)
    )
    print(f"Harvesting: {args.query!r}\n")
    controller.start(args.query, resume=not args.fresh)

    try:
        while controller.is_running:
            time.sleep(0.3)
    except KeyboardInterrupt:
        print("\nInterrupted — cancelling (state is saved, re-run to resume)…")
        controller.cancel()
        controller.wait(timeout=10)

    contacts: list[Contact] = controller.get_contacts()
    companies = controller.get_companies()
    stats = controller.get_analytics()
    print(f"\n\nDiscovered {len(contacts)} unique contacts "
          f"across {len(companies)} companies.")
    print("-- Analytics " + "-" * 30)
    print(f"  Pages crawled / skipped / failed : "
          f"{stats.pages_crawled} / {stats.pages_skipped} / {stats.pages_failed}")
    print(f"  Decision makers                  : {stats.decision_makers}")
    print(f"  HR / recruiters                  : {stats.hr_contacts}")
    print(f"  Business development             : {stats.business_contacts}")
    print(f"  Verified / inferred emails       : "
          f"{stats.verified_emails} / {stats.inferred_emails}")
    print(f"  Duplicates removed               : {stats.duplicates_removed}")
    print(f"  Avg contact score / confidence   : "
          f"{stats.avg_contact_score} / {stats.avg_confidence}")
    print(f"  Validation success rate          : {stats.validation_success_rate}%")

    fmt = args.format or cfg.export.default_format
    if fmt == "nested":
        out_path = Path(args.output) if args.output else cfg.export_path / "companies.json"
        if contacts:
            result = export_company_json(companies, contacts, out_path)
            print(f"\nExported nested JSON to: {result}")
        else:
            print("\nNothing to export.")
    else:
        ext = {"csv": ".csv", "xlsx": ".xlsx", "json": ".json",
               "sqlite": ".sqlite"}.get(fmt, ".csv")
        out_path = Path(args.output) if args.output else cfg.export_path / f"contacts{ext}"
        if contacts:
            result = export_contacts(contacts, out_path, fmt)
            print(f"\nExported to: {result}")
        else:
            print("\nNothing to export.")

    controller.close()
    return 0


def _run_gui(args: argparse.Namespace) -> int:
    try:
        from contactharvester.ui.app import run_app
    except Exception as exc:  # pragma: no cover - GUI deps missing
        print(f"Could not start GUI ({exc}).")
        print("Install GUI deps with:  pip install customtkinter")
        print("Or run headless:        python main.py --cli \"your query\"")
        return 1
    run_app(args.config)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ContactHarvester",
        description="Free, open-source public contact discovery tool.",
    )
    p.add_argument("--config", help="Path to config.yaml", default=None)

    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--gui", action="store_true", help="Launch the desktop GUI (default)")
    mode.add_argument("--cli", dest="query", metavar="QUERY",
                      help="Run headless with the given search query")

    p.add_argument("--format", choices=["csv", "xlsx", "json", "sqlite", "nested"],
                   help="Export format (CLI). 'nested' = company→contacts JSON")
    p.add_argument("--output", help="Output file path (CLI)")
    p.add_argument("--depth", type=int, help="Crawl depth override")
    p.add_argument("--max-sites", type=int, dest="max_sites",
                   help="Max sites to visit override")
    p.add_argument("--no-validate", action="store_true", help="Skip email validation")
    p.add_argument("--smtp", action="store_true", help="Enable SMTP handshake check")
    p.add_argument("--fresh", action="store_true",
                   help="Start a new job instead of resuming")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.query:
        return _run_cli(args)
    return _run_gui(args)


if __name__ == "__main__":
    sys.exit(main())
