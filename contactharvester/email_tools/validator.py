"""Lightweight email validation without any paid API.

Layers, cheapest first:

1. **Regex** syntax check.
2. **MX / A record** lookup via ``dnspython`` (domain can receive mail).
3. **SMTP handshake** (optional) — connect to the MX host and issue
   ``MAIL FROM`` / ``RCPT TO`` without sending a message.

Results map onto :class:`ValidationStatus`. MX results are cached per domain.
"""

from __future__ import annotations

import smtplib
import socket
import threading

from ..core.config import Config
from ..core.models import ValidationStatus
from ..utils.logging_conf import get_logger
from ..utils.normalize import is_valid_email_syntax

log = get_logger("validator")


class EmailValidator:
    """Validate emails using DNS/MX and an optional SMTP probe."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._mx_cache: dict[str, list[str]] = {}
        self._cache_lock = threading.Lock()

    # --- MX lookup -----------------------------------------------------
    def _mx_hosts(self, domain: str) -> list[str]:
        with self._cache_lock:
            if domain in self._mx_cache:
                return self._mx_cache[domain]

        hosts: list[str] = []
        try:
            import dns.resolver  # type: ignore

            try:
                answers = dns.resolver.resolve(domain, "MX", lifetime=8)
                mx = sorted(
                    ((r.preference, str(r.exchange).rstrip(".")) for r in answers),
                    key=lambda x: x[0],
                )
                hosts = [h for _, h in mx]
            except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN):
                hosts = []
            except Exception as exc:
                log.debug("MX lookup error for %s: %s", domain, exc)
            if not hosts:
                # Fall back to an A record — some domains accept mail on the apex.
                try:
                    dns.resolver.resolve(domain, "A", lifetime=8)
                    hosts = [domain]
                except Exception:
                    hosts = []
        except Exception:
            # dnspython missing — fall back to a plain socket resolution.
            try:
                socket.gethostbyname(domain)
                hosts = [domain]
            except Exception:
                hosts = []

        with self._cache_lock:
            self._mx_cache[domain] = hosts
        return hosts

    # --- SMTP probe ----------------------------------------------------
    def _smtp_probe(self, email: str, mx_hosts: list[str]) -> ValidationStatus | None:
        """Return VERIFIED / INVALID from an SMTP RCPT, or None if inconclusive."""
        for host in mx_hosts[:2]:
            try:
                with smtplib.SMTP(timeout=self.cfg.email.smtp_timeout) as smtp:
                    smtp.connect(host, 25)
                    smtp.ehlo_or_helo_if_needed()
                    smtp.mail(self.cfg.email.smtp_from)
                    code, _ = smtp.rcpt(email)
                    if code in (250, 251):
                        return ValidationStatus.VERIFIED
                    if code in (550, 551, 553):
                        return ValidationStatus.INVALID
            except (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError,
                    socket.timeout, ConnectionRefusedError, OSError) as exc:
                log.debug("SMTP probe to %s failed: %s", host, exc)
                continue
            except Exception as exc:
                log.debug("SMTP probe error: %s", exc)
                continue
        return None

    # --- public API ----------------------------------------------------
    def validate(self, email: str) -> ValidationStatus:
        """Validate a single email, returning its :class:`ValidationStatus`."""
        email = (email or "").strip().lower()
        if not is_valid_email_syntax(email):
            return ValidationStatus.INVALID
        if not self.cfg.email.validate:
            return ValidationStatus.UNKNOWN

        domain = email.split("@", 1)[-1]
        mx_hosts = self._mx_hosts(domain)
        if not mx_hosts:
            return ValidationStatus.INVALID

        if self.cfg.email.smtp_check:
            probe = self._smtp_probe(email, mx_hosts)
            if probe is not None:
                return probe

        # Syntax OK + domain can receive mail => "likely".
        return ValidationStatus.LIKELY
