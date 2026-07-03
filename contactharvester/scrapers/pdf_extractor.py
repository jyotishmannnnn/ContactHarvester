"""PDF text extraction for email/phone harvesting.

Uses ``pypdf`` to pull text out of PDF byte streams. Failures are swallowed
and logged so a single corrupt PDF never stops a crawl.
"""

from __future__ import annotations

import io

from ..utils.logging_conf import get_logger

log = get_logger("pdf")


def extract_pdf_text(data: bytes, max_pages: int = 50) -> str:
    """Return concatenated text from the first ``max_pages`` pages of a PDF."""
    if not data:
        return ""
    try:
        from pypdf import PdfReader  # type: ignore
    except Exception as exc:  # pragma: no cover - dependency missing
        log.warning("pypdf unavailable, cannot read PDFs: %s", exc)
        return ""

    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as exc:
        log.warning("Failed to open PDF: %s", exc)
        return ""

    chunks: list[str] = []
    for i, page in enumerate(reader.pages):
        if i >= max_pages:
            break
        try:
            chunks.append(page.extract_text() or "")
        except Exception as exc:
            log.debug("PDF page %d extraction failed: %s", i, exc)
    return "\n".join(chunks)
