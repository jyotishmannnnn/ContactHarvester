"""Offline NLP enrichment.

Uses spaCy's small English model (``en_core_web_sm``) to pull PERSON,
ORG and GPE (location) entities out of messy page text. If spaCy or the
model is unavailable the module degrades gracefully to regex heuristics,
so the app still works offline with zero extra downloads.
"""

from __future__ import annotations

import re
import threading

from ..utils.logging_conf import get_logger

log = get_logger("nlp")

# Common role/title words used both by the NLP path (to attach positions) and
# the regex fallback (to detect a "Name — Title" line).
_TITLE_WORDS = [
    "ceo", "cto", "cfo", "coo", "cmo", "founder", "co-founder", "cofounder",
    "president", "vice president", "vp", "director", "managing director",
    "head", "chief", "manager", "lead", "principal", "professor", "prof",
    "associate professor", "assistant professor", "dean", "chairman",
    "chairperson", "partner", "engineer", "scientist", "researcher",
    "officer", "administrator", "coordinator", "recruiter", "hr",
    "human resources", "talent", "owner", "proprietor", "secretary",
    "treasurer", "consultant", "specialist", "analyst",
]

_TITLE_RE = re.compile(
    r"\b(" + "|".join(re.escape(t) for t in _TITLE_WORDS) + r")\b",
    re.IGNORECASE,
)

_NAME_LINE_RE = re.compile(
    r"^\s*([A-Z][a-z]+(?:\s+[A-Z]\.?)?(?:\s+[A-Z][a-z]+){1,2})\s*[,\-–|:]\s*(.+)$"
)

# Tokens that mark where a name ends and a title begins (spaCy often glues
# "Jane Smith Founder" into one PERSON span). Cutting here recovers the name.
_TITLE_TOKENS = {
    "ceo", "cto", "coo", "cfo", "cmo", "founder", "founders", "cofounder",
    "co-founder", "president", "chairman", "chairperson", "director",
    "managing", "partner", "vp", "head", "chief", "manager", "lead",
    "principal", "professor", "prof", "dean", "officer", "owner", "recruiter",
    "engineer", "scientist", "consultant", "specialist", "analyst", "pro",
    "pro's", "pros",
}
# A plausible name token: capitalized word or an initial like "J." (allows
# hyphens/apostrophes inside real surnames, but no digits or stray symbols).
_NAME_TOKEN_RE = re.compile(r"^[A-Z][A-Za-z'’\-]*\.?$")

# Generic nouns that appear in spaCy false-positive "PERSON" spans
# (e.g. "Innovation Hackathon", "Product Management", "Employee Reviews").
# If a name's first or last token is one of these, it isn't a person.
_NON_SURNAME = {
    "reviews", "review", "leadership", "management", "hackathon", "confidence",
    "employee", "employees", "companies", "company", "careers", "jobs",
    "solutions", "technologies", "technology", "robotics", "innovation",
    "product", "products", "services", "team", "hub", "platform", "software",
    "systems", "labs", "ventures", "capital", "group", "global", "india",
    "welcome", "overview", "summary", "profile", "results", "achieve",
    "entrepreneur", "outstanding", "award", "awards", "winner", "webinar",
    "conference", "event", "events", "news", "blog", "story", "stories",
}


def _clean_person_name(raw: str) -> str:
    """Sanitize a spaCy PERSON span into a clean two/three-token name.

    Collapses embedded whitespace/newlines, truncates at the first title word,
    and rejects spans that don't look like a real person's name. Returns "" if
    the span is unusable (so junk like "Managing Partner" is dropped).
    """
    name = re.sub(r"\s+", " ", (raw or "").strip())
    if not name:
        return ""
    tokens = name.split(" ")
    kept: list[str] = []
    for tok in tokens:
        if tok.lower().strip(".,") in _TITLE_TOKENS:
            break  # title starts here — stop
        kept.append(tok)
    if not (2 <= len(kept) <= 4):
        return ""
    # First and last token must look like names; no apostrophe-s noise.
    if any("'s" in t.lower() or "’s" in t.lower() for t in kept):
        return ""
    if not (_NAME_TOKEN_RE.match(kept[0]) and _NAME_TOKEN_RE.match(kept[-1])):
        return ""
    if kept[0].lower().strip(".") in _NON_SURNAME or \
            kept[-1].lower().strip(".") in _NON_SURNAME:
        return ""
    cleaned = " ".join(kept)
    return cleaned if len(cleaned) <= 50 else ""


class NLPEnricher:
    """Lazy-loading spaCy wrapper with a regex fallback."""

    def __init__(self) -> None:
        self._nlp = None
        self._tried = False
        self._lock = threading.Lock()

    def _ensure_model(self):
        if self._tried:
            return self._nlp
        with self._lock:
            if self._tried:
                return self._nlp
            self._tried = True
            try:
                import spacy  # type: ignore

                try:
                    self._nlp = spacy.load(
                        "en_core_web_sm", disable=["lemmatizer", "tagger"]
                    )
                    log.info("spaCy model en_core_web_sm loaded for NLP enrichment.")
                except OSError:
                    log.warning(
                        "spaCy model 'en_core_web_sm' not installed. "
                        "Run: python -m spacy download en_core_web_sm. "
                        "Falling back to regex name/title heuristics."
                    )
                    self._nlp = None
            except Exception as exc:
                log.warning("spaCy unavailable (%s); using regex fallback.", exc)
                self._nlp = None
        return self._nlp

    # --- public API ----------------------------------------------------
    def extract_people(self, text: str, max_chars: int = 200_000) -> list[dict[str, str]]:
        """Return a list of ``{"name", "position", "location"}`` dicts."""
        if not text:
            return []
        text = text[:max_chars]
        nlp = self._ensure_model()
        if nlp is not None:
            try:
                return self._extract_spacy(nlp, text)
            except Exception as exc:  # pragma: no cover - defensive
                log.debug("spaCy extraction failed, using regex: %s", exc)
        return self._extract_regex(text)

    # --- spaCy path ----------------------------------------------------
    def _extract_spacy(self, nlp, text: str) -> list[dict[str, str]]:
        doc = nlp(text)
        people: list[dict[str, str]] = []
        locations = [e.text.strip() for e in doc.ents if e.label_ in ("GPE", "LOC")]
        default_loc = locations[0] if locations else ""

        seen: set[str] = set()
        for ent in doc.ents:
            if ent.label_ != "PERSON":
                continue
            name = _clean_person_name(ent.text)
            if not name:
                continue
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            # Look at a small window around the mention for a title.
            window = text[max(0, ent.start_char - 80): ent.end_char + 80]
            title_match = _TITLE_RE.search(window)
            position = title_match.group(0).title() if title_match else ""
            people.append({"name": name, "position": position, "location": default_loc})
        return people

    # --- regex fallback ------------------------------------------------
    def _extract_regex(self, text: str) -> list[dict[str, str]]:
        people: list[dict[str, str]] = []
        seen: set[str] = set()
        for line in text.splitlines():
            line = line.strip()
            if not line or len(line) > 120:
                continue
            m = _NAME_LINE_RE.match(line)
            if not m:
                continue
            name, rest = _clean_person_name(m.group(1)), m.group(2).strip()
            if not name or not _TITLE_RE.search(rest):
                continue
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            title_match = _TITLE_RE.search(rest)
            position = title_match.group(0).title() if title_match else rest[:60]
            people.append({"name": name, "position": position, "location": ""})
        return people
