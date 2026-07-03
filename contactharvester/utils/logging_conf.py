"""Central logging configuration.

Provides a rotating file log plus optional console output, and an in-memory
queue handler the GUI drains to show live logs without blocking worker threads.
"""

from __future__ import annotations

import logging
import logging.handlers
import queue
from pathlib import Path

_QUEUE_HANDLER: "QueueLogHandler | None" = None


class QueueLogHandler(logging.Handler):
    """A handler that pushes formatted records onto a thread-safe queue.

    The GUI polls :meth:`drain` on its own timer, so logging from worker
    threads never touches Tk directly.
    """

    def __init__(self, maxsize: int = 10_000) -> None:
        super().__init__()
        self.queue: "queue.Queue[str]" = queue.Queue(maxsize=maxsize)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            try:
                self.queue.put_nowait(msg)
            except queue.Full:
                # Drop the oldest line to make room; live log is best-effort.
                try:
                    self.queue.get_nowait()
                    self.queue.put_nowait(msg)
                except queue.Empty:
                    pass
        except Exception:  # pragma: no cover - logging must never raise
            self.handleError(record)

    def drain(self, limit: int = 500) -> list[str]:
        """Return up to ``limit`` pending log lines."""
        out: list[str] = []
        for _ in range(limit):
            try:
                out.append(self.queue.get_nowait())
            except queue.Empty:
                break
        return out


def setup_logging(
    *,
    level: str = "INFO",
    log_file: str | Path | None = None,
    console: bool = True,
) -> logging.Logger:
    """Configure the root ``contactharvester`` logger and return it."""
    global _QUEUE_HANDLER

    logger = logging.getLogger("contactharvester")
    logger.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    logger.handlers.clear()
    logger.propagate = False

    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    if log_file:
        log_path = Path(log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            log_path, maxBytes=5_000_000, backupCount=3, encoding="utf-8"
        )
        fh.setFormatter(fmt)
        logger.addHandler(fh)

    if console:
        ch = logging.StreamHandler()
        ch.setFormatter(fmt)
        logger.addHandler(ch)

    _QUEUE_HANDLER = QueueLogHandler()
    _QUEUE_HANDLER.setFormatter(fmt)
    logger.addHandler(_QUEUE_HANDLER)

    return logger


def get_logger(name: str | None = None) -> logging.Logger:
    """Return a child logger under the ``contactharvester`` namespace."""
    if name:
        return logging.getLogger(f"contactharvester.{name}")
    return logging.getLogger("contactharvester")


def get_queue_handler() -> QueueLogHandler | None:
    """Return the shared queue handler for the GUI live-log view."""
    return _QUEUE_HANDLER
