"""Email-address inference.

Two jobs:

1. **Learn the pattern** a domain uses from any confirmed ``name -> email``
   pairs found while crawling (e.g. ``first.last@``, ``flast@``).
2. **Generate candidates** — for named people without an email, and for the
   generic mailboxes (info@, hr@ ...) configured in ``config.yaml``.

Every generated address is flagged ``inferred=True`` so it is clearly marked
in the UI and exports.
"""

from __future__ import annotations

from ..core.config import Config
from ..core.models import Contact, EmailRecord, ValidationStatus
from ..utils.logging_conf import get_logger
from ..utils.normalize import registered_domain, split_name

log = get_logger("inference")


def _patterns(first: str, last: str) -> dict[str, str]:
    """Map a pattern name -> local-part for the given first/last name."""
    f, l = first.lower(), last.lower()
    fi, li = (f[0] if f else ""), (l[0] if l else "")
    return {
        "first.last": f"{f}.{l}",
        "firstlast": f"{f}{l}",
        "flast": f"{fi}{l}",
        "first_last": f"{f}_{l}",
        "first": f,
        "last": l,
        "lastf": f"{l}{fi}",
        "first-last": f"{f}-{l}",
    }


class EmailInferencer:
    """Infers additional email addresses from learned or common patterns."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def learn_pattern(self, contacts: list[Contact]) -> dict[str, str]:
        """Return ``{domain: pattern_name}`` inferred from known name/email pairs."""
        learned: dict[str, str] = {}
        for c in contacts:
            if not (c.email and c.name) or c.inferred_email:
                continue
            first, last = split_name(c.name)
            if not (first and last):
                continue
            domain = registered_domain(c.email)
            local = c.email.split("@", 1)[0].lower()
            for pname, candidate in _patterns(first, last).items():
                if candidate and candidate == local:
                    learned[domain] = pname
                    break
        if learned:
            log.info("Learned email patterns: %s", learned)
        return learned

    def infer_for_contacts(
        self, contacts: list[Contact], learned: dict[str, str]
    ) -> list[Contact]:
        """Fill in ``inferred`` emails for named contacts missing one."""
        if not self.cfg.email.infer_patterns:
            return []
        out: list[Contact] = []
        for c in contacts:
            if c.email or not c.name:
                continue
            domain = registered_domain(c.website) or c.organization
            domain = registered_domain(domain) or domain
            if not domain:
                continue
            first, last = split_name(c.name)
            if not (first and last):
                continue
            pattern = learned.get(domain, "first.last")
            local = _patterns(first, last).get(pattern) or f"{first}.{last}"
            guessed = f"{local}@{domain}"
            inferred = Contact(
                name=c.name,
                position=c.position,
                email=guessed,
                inferred_email=True,
                email_status=ValidationStatus.UNKNOWN,
                phone=c.phone,
                website=c.website,
                linkedin=c.linkedin,
                location=c.location,
                organization=c.organization or domain,
                source_url=c.source_url,
                confidence=0.4,
                notes=f"inferred via '{pattern}' pattern",
            )
            out.append(inferred)
        return out

    def infer_common_mailboxes(self, domain: str, source_url: str = "") -> list[EmailRecord]:
        """Generate generic mailbox guesses (info@, hr@, ...) for a domain."""
        if not self.cfg.email.infer_patterns:
            return []
        domain = registered_domain(domain) or domain
        if not domain:
            return []
        out: list[EmailRecord] = []
        for box in self.cfg.email.common_mailboxes:
            out.append(
                EmailRecord(
                    address=f"{box}@{domain}",
                    inferred=True,
                    validation=ValidationStatus.UNKNOWN,
                    source_url=source_url,
                    confidence=0.35,
                )
            )
        return out

    def infer_role_mailboxes(self, domain: str, source_url: str = "") -> list[EmailRecord]:
        """Generate high-value role mailbox guesses (ceo@, founder@, hr@, ...).

        These are decision-maker oriented addresses configured in
        ``email.role_mailboxes``. All are clearly flagged ``inferred=True`` and
        get a slightly higher base confidence than generic guesses because the
        role itself is valuable when it lands.
        """
        if not self.cfg.email.infer_patterns:
            return []
        domain = registered_domain(domain) or domain
        if not domain:
            return []
        out: list[EmailRecord] = []
        for box in self.cfg.email.role_mailboxes:
            out.append(
                EmailRecord(
                    address=f"{box}@{domain}",
                    inferred=True,
                    validation=ValidationStatus.UNKNOWN,
                    source_url=source_url,
                    confidence=0.4,
                )
            )
        return out
