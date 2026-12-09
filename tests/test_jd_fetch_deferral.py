"""Two fixes from the 2026-12-09 audit of the PM Eval sheet.

1. A JD that failed to download for a passing reason (LinkedIn refusing every retry
   with a 429, Naukri's blank bot-wall page) is deferred: not evaluated, not written,
   so its URL stays unseen and a later run fetches it again. 68 of 89 UNVERIFIED rows
   were that.
2. The model's "thin" label is overruled on a JD of THIN_JD_MAX_CHARS or more:
   63 of 84 THIN JD rows were longer than that, some 15,000 characters.

All offline — no network, no API key.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core_eval_hosted as core
from decision_rules import decide, THIN_JD_PREFIX


@pytest.fixture
def limiter(monkeypatch):
    lim = core.RateLimiter()
    monkeypatch.setattr(core, "LI_LIMITER", lim)
    return lim


def _li_job(n=1):
    return {"title": "Senior Product Manager", "company": f"Co{n}", "source": "LinkedIn",
            "url": f"https://www.linkedin.com/jobs/view/{n}", "job_id": str(n)}


def _no_model(monkeypatch):
    calls = []
    monkeypatch.setattr(core, "extract_features",
                        lambda *a, **k: calls.append(1) or pytest.fail("model was called"))
    return calls


# ── transient-failure detection
def test_a_rate_limit_giveup_is_transient(monkeypatch, limiter):
    def refused(_):
        limiter.giveups += 1          # what _li_get_with_retry does after 3 x 429
        return ""
    monkeypatch.setattr(core, "fetch_jd_guest", refused)
    assert core.fetch_jd_text(_li_job()) == ""
    assert core.jd_fetch_was_transient() is True


def test_an_empty_answer_without_a_giveup_is_not_transient(monkeypatch, limiter):
    """The guest endpoint answered and there was no JD — retrying won't change that."""
    monkeypatch.setattr(core, "fetch_jd_guest", lambda _: "")
    assert core.fetch_jd_text(_li_job()) == ""
    assert core.jd_fetch_was_transient() is False


def test_the_flag_resets_on_the_next_fetch(monkeypatch, limiter):
    def refused(_):
        limiter.giveups += 1
        return ""
    monkeypatch.setattr(core, "fetch_jd_guest", refused)
    core.fetch_jd_text(_li_job())
    monkeypatch.setattr(core, "fetch_jd_guest", lambda _: "a real JD " * 50)
    assert core.fetch_jd_text(_li_job(2))
    assert core.jd_fetch_was_transient() is False


# ── evaluate_job_features defers instead of filing UNVERIFIED
def test_a_transient_failure_is_deferred_without_a_model_call(monkeypatch):
    monkeypatch.setattr(core, "fetch_jd_text", lambda job: "")
    monkeypatch.setattr(core, "jd_fetch_was_transient", lambda: True)
    _no_model(monkeypatch)
    ev = core.evaluate_job_features(_li_job(), decide)
    assert ev["decision"] == "Deferred"


def test_a_permanent_failure_is_still_filed_unverified(monkeypatch):
    """No transient signal (e.g. Naukri page with a real title but no JD block): the
    row is written, flagged, so it isn't re-fetched every run forever."""
    monkeypatch.setattr(core, "fetch_jd_text", lambda job: "")
    monkeypatch.setattr(core, "jd_fetch_was_transient", lambda: False)
    monkeypatch.setattr(core, "extract_features",
                        lambda job, jd, note="": ({"jd_quality": "garbage", "is_pm_role": True,
                                                   "reason": "no JD"}, jd))
    ev = core.evaluate_job_features(_li_job(), decide)
    assert ev["decision"] == "Maybe"
    assert ev["reason"].startswith("UNVERIFIED JD")


def test_the_batch_leaves_deferred_jobs_unsaved_and_carries_on(monkeypatch, limiter):
    decisions = iter(["Deferred", "Deferred", "Deferred", "Deferred", "Apply"])
    monkeypatch.setattr(core, "evaluate_job_features",
                        lambda job, d, n="": {"decision": next(decisions), "reason": "r",
                                              "gap": "None", "jd": "", "features": {}})
    monkeypatch.setattr(core.time, "sleep", lambda s: None)
    jobs = [_li_job(i) for i in range(5)]
    ok, reason = core.evaluate_batch(jobs, decider=decide)
    # 4 deferrals in a row are not CONSECUTIVE_ERROR_LIMIT API failures.
    assert reason == ""
    assert [j["company"] for j in ok] == ["Co4"]


# ── THIN JD only on JDs that are actually short
def _extract(monkeypatch, jd, quality="thin"):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "stub")
    monkeypatch.setattr(core, "build_feature_prompt", lambda *a, **k: "prefix")
    monkeypatch.setattr(core, "claude_structured", lambda *a, **k: (
        {"is_pm_role": True, "title_level": "senior", "years_min": None, "years_max": None,
         "domain_class": "core", "hard_blockers": [], "requires_managing_pms": None,
         "jd_quality": quality, "fit_score": 80, "reason": "r", "gap": "None"}, {}))
    features, _ = core.extract_features(_li_job(), jd)
    return features


def test_a_long_jd_is_not_thin_whatever_the_model_says(monkeypatch):
    f = _extract(monkeypatch, "Responsibilities and context. " * 200)
    assert f["jd_quality"] == "ok"
    assert THIN_JD_PREFIX not in decide(f)[1]


def test_a_short_jd_keeps_the_models_thin_label(monkeypatch):
    jd = "We are hiring a product manager to own our app. " * 10      # ~490 chars
    assert core.MIN_JD_CHARS <= len(jd) < core.THIN_JD_MAX_CHARS
    f = _extract(monkeypatch, jd)
    assert f["jd_quality"] == "thin"
    assert decide(f)[1].startswith(THIN_JD_PREFIX)


def test_the_length_check_never_upgrades_garbage(monkeypatch):
    f = _extract(monkeypatch, "x" * 100, quality="ok")
    assert f["jd_quality"] == "garbage"
