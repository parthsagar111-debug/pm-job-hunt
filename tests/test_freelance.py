"""Freelance feed: job-type gate, hard overrides, routing, criteria parsing, workflow.

All offline. Postings are paraphrased from the 2026-11-26 sample run.
"""

import io
import os
import sys

import pytest
import yaml
from bs4 import BeautifulSoup

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import core_eval_hosted as core
import freelance_eval_hosted as fe
import sheets_writer as sw


# ── job-type gate
@pytest.mark.parametrize("etype", ["Contract", "Part-time", "Temporary", "Other"])
def test_non_fulltime_types_pass(etype):
    keep, why = fe.passes_job_type_gate(etype, "Marketing Manager", "Plain JD text.")
    assert keep and etype in why


@pytest.mark.parametrize("title,jd", [
    ("Freelance Video Editor", "Edit videos."),
    ("Project Manager", "Role: Project Manager\nLocation: Remote\nDuration: 3 months"),
    ("Growth Lead", "This is a part-time engagement, 20 hours a week."),
    ("Fractional CMO", "Lead marketing."),
    ("Consultant", "Paid hourly, $25/hr."),
    ("Analyst", "This is a 6-month contract role."),
    ("Designer", "Engagement Model: Freelance / Project-Based Work"),
])
def test_fulltime_label_with_freelance_wording_passes(title, jd):
    # LinkedIn's Employment type is often left at the Full-time default.
    keep, _ = fe.passes_job_type_gate("Full-time", title, jd)
    assert keep


@pytest.mark.parametrize("jd", [
    "You will own contract management with vendors.",
    "Experience with smart contracts and Solidity.",
    "Negotiate supplier contracts; contract manufacturing background.",
    "Full-time role at our Bengaluru office. Competitive salary and benefits.",
])
def test_plain_fulltime_is_dropped(jd):
    keep, why = fe.passes_job_type_gate("Full-time", "Senior Product Manager", jd)
    assert not keep and "Full-time" in why


def test_internship_without_wording_is_dropped():
    assert not fe.passes_job_type_gate("Internship", "Marketing Intern", "Learn marketing.")[0]


def test_missing_employment_type_falls_back_to_wording():
    assert not fe.passes_job_type_gate("", "Product Manager", "Join our team.")[0]
    assert fe.passes_job_type_gate("", "Product Manager", "Freelance engagement.")[0]


# ── overrides
def ev(**kw):
    base = {"category": "role", "decision": "Maybe", "fit_score": 60, "reason": "r", "gap": "None",
            "eligible": "yes", "eligibility_evidence": "", "language_required": "None",
            "pay_model": "hourly", "pay_rate": "", "unpaid_trial": False, "gig_doable": False,
            "engagement": "contract", "duration": ""}
    base.update(kw)
    return base


@pytest.mark.parametrize("kw,needle", [
    ({"eligible": "no", "eligibility_evidence": "US & Canada residents only"}, "Not open to India"),
    ({"language_required": "Spanish"}, "Requires Spanish"),
    ({"language_required": "Lithuanian"}, "Requires Lithuanian"),
    ({"pay_model": "commission_only"}, "Commission-only"),
    ({"unpaid_trial": True}, "Unpaid sample work"),
])
def test_hard_blockers_force_skip(kw, needle):
    e = fe.apply_overrides(ev(decision="Apply", **kw))
    assert e["decision"] == "Skip" and needle in e["reason"] and e["model_decision"] == "Apply"


@pytest.mark.parametrize("lang", ["None", "English", "Hindi", "", "English, Hindi"])
def test_english_hindi_never_block(lang):
    assert fe.apply_overrides(ev(decision="Apply", language_required=lang))["decision"] == "Apply"


def test_unclear_eligibility_is_not_a_blocker():
    assert fe.apply_overrides(ev(eligible="unclear"))["decision"] == "Maybe"


# ── routing
def test_routing():
    assert fe.route(ev(decision="Apply")) == sw.TAB_APPLY
    assert fe.route(ev(decision="Maybe")) == sw.TAB_MAYBE
    assert fe.route(ev(decision="Skip")) == sw.TAB_SKIP
    assert fe.route(ev(category="gig", decision="Maybe")) == sw.TAB_GIGS
    assert fe.route(ev(category="gig", decision="Apply")) == sw.TAB_GIGS


def test_doable_gig_goes_to_gigs_even_when_model_says_skip():
    e = fe.apply_overrides(ev(category="gig", decision="Skip", gig_doable=True))
    assert fe.route(e) == sw.TAB_GIGS
    e = fe.apply_overrides(ev(category="gig", decision="Maybe", gig_doable=False))
    assert fe.route(e) == sw.TAB_SKIP
    e = fe.apply_overrides(ev(category="gig", gig_doable=True, language_required="Bengali"))
    assert fe.route(e) == sw.TAB_SKIP
    # An ineligible gig goes to Skip, not Gigs.
    assert fe.route(fe.apply_overrides(ev(category="gig", eligible="no"))) == sw.TAB_SKIP


def test_display_fields():
    d = fe.display_fields(ev(pay_model="monthly", pay_rate="$1,900/month",
                             engagement="part_time", duration="3 months"))
    assert d["pay_display"] == "monthly · $1,900/month"
    assert d["engagement_display"] == "part-time · 3 months"


# ── LinkedIn criteria + card parsing
CRITERIA_HTML = """
<div class="show-more-less-html__markup">Role: Project Manager\nDuration: 3 months</div>
<ul>
 <li class="description__job-criteria-item"><h3>Seniority level</h3><span>Mid-Senior level</span></li>
 <li class="description__job-criteria-item"><h3>Employment type</h3><span>Contract</span></li>
</ul>"""


def test_parse_criteria():
    c = core.parse_li_criteria(BeautifulSoup(CRITERIA_HTML, "html.parser"))
    assert c == {"Seniority level": "Mid-Senior level", "Employment type": "Contract"}


def test_fetch_detail_returns_jd_and_criteria(monkeypatch):
    class R:
        text = CRITERIA_HTML
    monkeypatch.setattr(core, "_li_get_with_retry", lambda url: R())
    jd, crit = core.fetch_jd_guest_detail("li_4494989814")
    assert "Duration" in jd and crit["Employment type"] == "Contract"
    assert core.fetch_jd_guest("li_4494989814") == jd     # the old entry point is unchanged


def test_fetch_detail_on_failure(monkeypatch):
    monkeypatch.setattr(core, "_li_get_with_retry", lambda url: None)
    assert core.fetch_jd_guest_detail("li_4494989814") == ("", {})


CARD = """<div class="base-card"><a class="base-card__full-link" href="https://in.linkedin.com/jobs/view/x-{id}"></a>
<h3 class="base-search-card__title">{title}</h3><h4 class="base-search-card__subtitle">Acme</h4>
<span class="job-search-card__location">Mumbai, Maharashtra, India</span></div>"""


def test_card_parser_default_still_pm_only_but_freelance_keeps_all():
    html = CARD.format(id="41111111", title="Freelance Video Editor") + \
           CARD.format(id="42222222", title="Product Manager")
    pm_hits, ids = core._parse_li_cards(html)
    assert [j["title"] for j in pm_hits] == ["Product Manager"] and len(ids) == 2
    all_hits, _ = core._parse_li_cards(html, title_ok=lambda t: True)
    assert len(all_hits) == 2


def test_search_is_india_only_and_paginates(monkeypatch):
    urls = []
    pages = [CARD.format(id=f"4{n}000000{n}", title=f"Role {n}") * 1 for n in range(3)]

    class R:
        def __init__(self, t): self.text = t
    def fake(url):
        urls.append(url)
        return R(pages[min(len(urls) - 1, 2)])
    monkeypatch.setattr(fe, "_li_get_with_retry", fake)
    monkeypatch.setattr(fe, "LI_MIN_NEW_PER_PAGE", 1)
    hits, scanned, n_pages = fe.search("freelance")
    assert all("location=India" in u for u in urls)
    assert len(hits) == 3 and scanned == 3


# ── prompt
def test_profile_goes_in_cached_prefix_not_job_prompt(monkeypatch):
    monkeypatch.setattr(fe, "load_candidate_profile", lambda: "PROFILE-TEXT")
    assert "PROFILE-TEXT" in fe.cached_prefix()
    p = fe.job_prompt({"title": "PM", "company": "X", "location": "Mumbai",
                       "employment_type": "Contract"}, "JD body")
    assert "PROFILE-TEXT" not in p and "Contract" in p and "JD body" in p


def test_schema_requires_every_field_the_code_decides_on():
    req, props = set(fe.FREELANCE_SCHEMA["required"]), set(fe.FREELANCE_SCHEMA["properties"])
    assert req <= props
    assert {"category", "decision", "eligible", "language_required", "pay_model",
            "unpaid_trial", "gig_doable"} <= req
    assert not {"duration", "pay_rate", "eligibility_evidence"} & req   # free text, may be omitted


def test_missing_optional_fields_dont_break_overrides_or_display():
    e = ev(decision="Apply", eligible="other_city")
    for k in ("duration", "pay_rate", "eligibility_evidence"):
        e.pop(k)
    fe.apply_overrides(e)
    fe.display_fields(e)
    assert e["decision"] == "Maybe"


# ── sheets
def test_freelance_tabs_and_headers():
    assert sw.FREELANCE_TABS == ("Apply", "Maybe", "Gigs", "Skip", "Not Freelance")
    assert "URL" in sw.HEADERS_FREELANCE and "URL" in sw.HEADERS_NOT_FREELANCE
    assert "JD" not in sw.HEADERS_NOT_FREELANCE


# ── workflow
def test_workflow_defaults_and_secrets():
    with io.open(os.path.join(ROOT, ".github", "workflows", "freelance_eval.yml"), encoding="utf-8") as fh:
        d = yaml.safe_load(fh)
    on = d.get("on") or d.get(True)
    assert on["workflow_dispatch"]["inputs"]["time_range"]["default"] == "24h"
    assert "schedule" not in on               # scheduled from cron-job.org, like the other feeds
    step = next(s for s in d["jobs"]["run"]["steps"] if s.get("run") == "python freelance_eval_hosted.py")
    for secret in ("ANTHROPIC_API_KEY", "GOOGLE_SERVICE_ACCOUNT_JSON", "CANDIDATE_PROFILE",
                   "NTFY_TOPIC", "FREELANCE_SPREADSHEET_ID"):
        assert secret in step["env"]


def test_interleave_samples_every_search():
    jobs = [{"searched": "a", "n": i} for i in range(3)] + [{"searched": "b", "n": i} for i in range(2)]
    out = fe.interleave_by_search(jobs)
    assert [(j["searched"], j["n"]) for j in out] == [("a", 0), ("b", 0), ("a", 1), ("b", 1), ("a", 2)]


# ── on-site in another Indian city: considered, capped at Maybe
def test_other_city_apply_becomes_maybe():
    e = fe.apply_overrides(ev(decision="Apply", eligible="other_city",
                              eligibility_evidence="Onsite in Bengaluru"))
    assert e["decision"] == "Maybe" and "outside Mumbai" in e["reason"] and "Bengaluru" in e["reason"]
    assert fe.route(e) == sw.TAB_MAYBE


def test_other_city_keeps_maybe_and_fit_skip():
    assert fe.apply_overrides(ev(decision="Maybe", eligible="other_city"))["decision"] == "Maybe"
    assert fe.apply_overrides(ev(decision="Skip", eligible="other_city"))["decision"] == "Skip"


def test_other_city_gig_still_goes_to_gigs_flagged():
    e = fe.apply_overrides(ev(category="gig", gig_doable=True, eligible="other_city",
                              eligibility_evidence="Kolkata"))
    assert fe.route(e) == sw.TAB_GIGS and e["reason"].startswith("Check location")


def test_other_city_still_skips_on_hard_blockers():
    e = fe.apply_overrides(ev(decision="Apply", eligible="other_city", pay_model="commission_only"))
    assert e["decision"] == "Skip"


# ── main loop: stop when the Claude API keeps refusing
def test_run_stops_after_repeated_classify_failures(monkeypatch, tmp_path):
    jobs = [{"job_id": f"li_4{n:08d}", "title": f"Contract PM {n}", "company": f"C{n}",
             "location": "Mumbai", "url": f"https://www.linkedin.com/jobs/view/4{n:08d}",
             "searched": "freelance"} for n in range(20)]
    calls = {"classify": 0}
    def failing(job, jd):
        calls["classify"] += 1
        return None
    monkeypatch.setattr(fe, "DRY_RUN", True)
    monkeypatch.setattr(fe, "load_candidate_profile", lambda: "x" * 300)
    monkeypatch.setattr(fe, "preflight_api_check", lambda: None)
    monkeypatch.setattr(fe, "collect_jobs", lambda seen: jobs)
    monkeypatch.setattr(fe, "fetch_jd_guest_detail",
                        lambda jid: ("A freelance contract role. " * 10, {"Employment type": "Contract"}))
    monkeypatch.setattr(fe, "classify", failing)
    monkeypatch.setattr(fe.os.path, "dirname", lambda p: str(tmp_path))
    fe.main()
    assert calls["classify"] == fe.MAX_CLASSIFY_FAILS_IN_A_ROW


# ── title pre-filter (first live run: 790 postings, throttled after 358 JDs)
@pytest.mark.parametrize("title", [
    "SAP FICA Consultant", "Java Developer | Remote | $25/hr", "Chemistry mentor tutor",
    "Translation Validator | Bengali", "Freelance Video Editor & Motion Graphics Designer",
    "Chartered Accountant (Remote)", "Social Media Marketing Intern", "Influencer Marketing Manager",
    "Science Teacher", "Full Stack Engineer (Claude Code)-6 month contract",
])
def test_titles_never_worth_a_jd_fetch(title):
    assert not fe.title_worth_reading(title)


@pytest.mark.parametrize("title", [
    "Business Developer Partner",                 # "developer" here is sales, let Claude judge
    "Salesforce Product Manager", "Oracle R12 EBS Lead Product Manager (Financials)",
    "Influencer Marketing & E-commerce Specialist", "Project Manager", "Fractional CMO",
    "Personalized Internet Assessor - English speakers in India", "AI Data Annotator (Remote)",
    "Google Workspace Consultant", "Head of Growth (Part-time)",
])
def test_titles_still_read(title):
    assert fe.title_worth_reading(title)


# ── off-list enum values from the first live run
def test_soft_enums_are_coerced():
    p = ev(engagement="internship", pay_model="performance_based")
    assert fe.coerce_soft_enums(p)["engagement"] == "unclear"
    assert p["pay_model"] == "not_stated"


def test_invalid_decision_is_not_coerced():
    assert fe.coerce_soft_enums(ev(decision="Strong Apply")) is None


def test_classify_recovers_from_enum_error(monkeypatch):
    def raise_enum(*a, **k):
        raise core.ClaudeEnumError("bad", ev(engagement="internship"), "engagement")
    monkeypatch.setattr(fe, "claude_structured", raise_enum)
    monkeypatch.setattr(fe, "load_candidate_profile", lambda: "x")
    out = fe.classify({"title": "t", "company": "c", "location": "l"}, "jd")
    assert out["engagement"] == "unclear" and out["decision"] == "Maybe"
