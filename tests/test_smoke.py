"""Offline smoke tests — exercise the non-network parts of the pipeline.

Run with:  python -m pytest -q   (or)   python tests/test_smoke.py
No internet, no paid APIs, no external services required.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

# Allow running directly (python tests/test_smoke.py) as well as via pytest.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from contactharvester import api
from contactharvester.core.analytics import AnalyticsTracker
from contactharvester.core.config import load_config
from contactharvester.core.dedup import deduplicate
from contactharvester.core.domain_profile import CompanyProfiler
from contactharvester.core.models import (
    Company,
    Contact,
    ContactPriority,
    PageResult,
    PageType,
    ValidationConfidence,
    ValidationStatus,
)
from contactharvester.core.scoring import classify_priority, score_contact, score_contacts
from contactharvester.core.state import StateStore
from contactharvester.email_tools.inference import EmailInferencer
from contactharvester.export.exporters import export_company_json, export_contacts
from contactharvester.scrapers.classifier import PageClassifier
from contactharvester.scrapers.extractor import Extractor
from contactharvester.scrapers.fetcher import FetchResponse
from contactharvester.utils import normalize


def test_normalize_email_and_url():
    assert normalize.normalize_email("  John.Doe (at) Example (dot) COM ") == "john.doe@example.com"
    assert normalize.normalize_url("https://www.Example.com/path/") == "https://example.com/path"
    assert normalize.registered_domain("mailto:a@sub.iitb.ac.in") == "iitb.ac.in"


def test_find_emails_and_phones():
    text = "Reach us at info@acme.io or hr(at)acme(dot)io. Call +91 98765 43210."
    emails = normalize.find_emails(text)
    assert "info@acme.io" in emails
    assert "hr@acme.io" in emails
    assert normalize.find_phones(text)


def test_extractor_html():
    cfg = load_config()
    html = """
    <html><head><title>Team</title></head><body>
      <h1>Acme Robotics</h1>
      <p>Jane Smith - Chief Executive Officer</p>
      <a href="mailto:jane.smith@acme.io">Email Jane</a>
      <a href="/about">About</a>
      <a href="https://linkedin.com/in/janesmith">LinkedIn</a>
    </body></html>
    """
    resp = FetchResponse(
        url="https://acme.io/team", final_url="https://acme.io/team",
        status_code=200, content=html.encode(), text=html,
        content_type="text/html", ok=True,
    )
    result = Extractor(cfg).extract(resp)
    addrs = {e.address for e in result.emails}
    assert "jane.smith@acme.io" in addrs
    assert any("about" in link for link in result.links)


def test_inference_learns_and_guesses():
    cfg = load_config()
    inf = EmailInferencer(cfg)
    known = [Contact(name="Jane Smith", email="jane.smith@acme.io")]
    learned = inf.learn_pattern(known)
    assert learned.get("acme.io") == "first.last"
    missing = [Contact(name="Bob Jones", website="https://acme.io")]
    guessed = inf.infer_for_contacts(missing, learned)
    assert guessed and guessed[0].email == "bob.jones@acme.io"
    assert guessed[0].inferred_email is True


def test_dedup_merges():
    a = Contact(name="Jane Smith", email="jane@acme.io", phone="")
    b = Contact(name="Jane Smith", email="jane@acme.io", phone="+1 555 1234",
                position="CEO")
    merged = deduplicate([a, b])
    assert len(merged) == 1
    assert merged[0].phone and merged[0].position == "CEO"


def test_export_roundtrip():
    contacts = [
        Contact(name="Jane Smith", email="jane@acme.io", email_status=ValidationStatus.LIKELY),
        Contact(name="Info", email="info@acme.io", inferred_email=True),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        for fmt, ext in [("csv", ".csv"), ("json", ".json"),
                         ("xlsx", ".xlsx"), ("sqlite", ".sqlite")]:
            out = Path(tmp) / f"c{ext}"
            path = export_contacts(contacts, out, fmt)
            assert path.exists() and path.stat().st_size > 0


def test_state_store_resume():
    with tempfile.TemporaryDirectory() as tmp:
        store = StateStore(Path(tmp) / "state.sqlite")
        job = store.create_job("test query")
        store.add_many_to_frontier(job, [("https://a.com", 0), ("https://b.com", 0)])
        claim = store.next_queued(job)
        assert claim is not None
        store.mark_frontier(claim[0], "done")
        store.upsert_contact(job, Contact(name="X", email="x@a.com"), "email:x@a.com")
        assert store.contact_count(job) == 1
        # Simulate crash mid-flight then resume.
        store.next_queued(job)  # claims b.com -> in_progress
        store.requeue_in_progress(job)
        counts = store.frontier_counts(job)
        assert counts.get("queued", 0) == 1
        assert store.find_resumable_job("test query") == job
        store.close()


def test_scoring_ranks_decision_makers_over_generic():
    founder = Contact(name="Jane Smith", position="Founder & CEO",
                      email="jane@acme.io", website="https://acme.io",
                      page_type=PageType.COMPANY, email_status=ValidationStatus.LIKELY)
    support = Contact(email="support@acme.io", website="https://acme.io",
                      page_type=PageType.COMPANY, email_status=ValidationStatus.LIKELY)
    score_contact(founder)
    score_contact(support)
    assert founder.priority == ContactPriority.DECISION_MAKER
    assert support.priority == ContactPriority.LOW
    assert founder.contact_score > support.contact_score
    assert 0 <= support.contact_score <= 100 and 0 <= founder.contact_score <= 100


def test_classify_priority_email_prefix():
    ceo = Contact(email="ceo@acme.io")
    hr = Contact(email="hr@acme.io")
    editor = Contact(email="editor@news.com")
    assert classify_priority(ceo)[0] == ContactPriority.DECISION_MAKER
    assert classify_priority(hr)[0] == ContactPriority.HR_TALENT
    assert classify_priority(editor)[0] == ContactPriority.LOW


def test_page_classifier():
    clf = PageClassifier()
    assert clf.classify("https://github.com/acme/repo") == PageType.GITHUB
    assert clf.classify("https://acme.io/about-us") == PageType.COMPANY
    assert clf.classify("https://techmagazine.com/story/x") == PageType.NEWS
    assert clf.classify("https://iitb.ac.in/faculty") == PageType.UNIVERSITY
    # Listicle pages are directories wherever hosted.
    assert clf.classify("https://somesite.com/x",
                        title="Top 20 AI Companies in Germany") == PageType.DIRECTORY
    assert clf.classify("https://builtin.com/robotics/x") == PageType.DIRECTORY


def test_validation_confidence_tiers():
    verified = Contact(email="jane@acme.io", website="https://acme.io",
                       email_status=ValidationStatus.VERIFIED)
    score_contact(verified)
    assert verified.validation_confidence == ValidationConfidence.VERY_HIGH
    inferred = Contact(email="ceo@acme.io", website="https://acme.io",
                       inferred_email=True, email_status=ValidationStatus.UNKNOWN)
    score_contact(inferred)
    assert inferred.validation_confidence in (
        ValidationConfidence.LOW, ValidationConfidence.UNKNOWN)


def test_role_mailbox_inference():
    cfg = load_config()
    inf = EmailInferencer(cfg)
    roles = {e.address for e in inf.infer_role_mailboxes("acme.io")}
    assert "ceo@acme.io" in roles and "founder@acme.io" in roles
    assert all(e.inferred for e in inf.infer_role_mailboxes("acme.io"))


def test_dedup_preserves_sources():
    a = Contact(name="Jane Smith", email="jane@acme.io",
                source_url="https://acme.io/team")
    b = Contact(name="Jane Smith", email="jane@acme.io",
                source_url="https://acme.io/about", position="CEO")
    merged = deduplicate([a, b])
    assert len(merged) == 1
    assert "https://acme.io/team" in merged[0].sources
    assert "https://acme.io/about" in merged[0].sources


def test_domain_profiler_summary():
    text = ("Acme Robotics builds autonomous robots and AI solutions. "
            "We are a robotics company based in Germany. Our team of 120 engineers "
            "uses Python, ROS and PyTorch. Contact us to request a demo.")
    page = PageResult(url="https://acme.de/about", final_url="https://acme.de/about",
                      status_code=200, title="About | Acme Robotics",
                      page_type=PageType.COMPANY, text=text,
                      links=["https://linkedin.com/company/acme",
                             "https://acme.de/careers"])
    company = CompanyProfiler().profile("acme.de", [page])
    assert company.industry in ("Robotics", "Artificial Intelligence")
    assert company.country == "Germany"
    assert "Python" in company.technologies or "ROS" in company.technologies
    assert company.linkedin and company.careers_url
    assert 0 < len(company.summary.split()) <= 151


def test_analytics_compute():
    tracker = AnalyticsTracker()
    tracker.set("raw_contacts", 5)
    tracker.incr("pages_crawled", 3)
    contacts = [
        Contact(name="A B", email="a@x.io", organization="x.io",
                priority=ContactPriority.DECISION_MAKER,
                email_status=ValidationStatus.VERIFIED, contact_score=80),
        Contact(email="info@x.io", organization="x.io",
                priority=ContactPriority.LOW, contact_score=15),
    ]
    a = tracker.compute(contacts)
    assert a.contacts_found == 2 and a.decision_makers == 1
    assert a.duplicates_removed == 3 and a.pages_crawled == 3
    assert a.companies_discovered == 1


def test_nested_export():
    companies = [Company(domain="acme.io", name="Acme", industry="Robotics")]
    contacts = [Contact(name="Jane", email="jane@acme.io", website="https://acme.io",
                        organization="acme.io", contact_score=90)]
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "nested.json"
        export_company_json(companies, contacts, out)
        import json
        tree = json.loads(out.read_text(encoding="utf-8"))
        assert tree and tree[0]["company"]["domain"] == "acme.io"
        assert tree[0]["contacts"][0]["email"] == "jane@acme.io"


def test_api_surface():
    # score_contact + validate_email (syntax path, no network needed for INVALID)
    c = api.score_contact(Contact(email="founder@acme.io", position="Founder"))
    assert c.priority == ContactPriority.DECISION_MAKER
    status, conf = api.validate_email("not-an-email")
    assert status == ValidationStatus.INVALID
    assert conf == ValidationConfidence.LOW


def test_person_name_cleaner():
    from contactharvester.scrapers.nlp import _clean_person_name
    assert _clean_person_name("Doug J.\nFounder") == "Doug J."
    assert _clean_person_name("Jane  Smith") == "Jane Smith"
    assert _clean_person_name("Managing Partner") == ""
    assert _clean_person_name("Innovation Hackathon") == ""
    assert _clean_person_name("Crunchbase Pro's") == ""
    assert _clean_person_name("Adyen Employee Reviews") == ""
    assert _clean_person_name("Pranay Jain") == "Pranay Jain"


def _run_all():
    fns = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
    passed = 0
    for fn in fns:
        fn()
        print(f"  PASS  {fn.__name__}")
        passed += 1
    print(f"\n{passed}/{len(fns)} smoke tests passed.")


if __name__ == "__main__":
    _run_all()
