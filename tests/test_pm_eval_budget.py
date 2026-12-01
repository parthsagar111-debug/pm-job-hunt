"""PM Eval: evaluation gets its own LinkedIn backoff budget (2026-12-01).

The 1 Dec 09:35 24h run searched in 6 minutes with 5 refusals, then spent the rest of
the shared 30-minute budget fetching LinkedIn JDs during evaluation and stopped at job
62 of 153, skipping 44 LinkedIn jobs. Every LinkedIn job's JD is fetched in that phase,
so it needs an allowance of its own, as Global Visa's JD phase got on 2026-11-19.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core_eval_hosted as core


@pytest.fixture
def pm(monkeypatch):
    import importlib
    monkeypatch.setenv("ANTHROPIC_API_KEY", "stub")
    monkeypatch.delenv("TIME_RANGE", raising=False)
    monkeypatch.delenv("SOURCES_ONLY", raising=False)
    import pm_eval_hosted as mod
    importlib.reload(mod)
    lim = core.RateLimiter()
    monkeypatch.setattr(core, "LI_LIMITER", lim)   # what evaluate_batch reads
    monkeypatch.setattr(mod, "LI_LIMITER", lim)    # what pm_eval_hosted reads
    monkeypatch.setattr(mod, "SPREADSHEET_ID", "sheet")
    monkeypatch.setattr(mod, "load_candidate_profile", lambda: "x" * 300)
    monkeypatch.setattr(mod, "preflight_api_check", lambda: None)
    monkeypatch.setattr(mod, "load_seen_urls", lambda *a, **k: set())
    monkeypatch.setattr(mod, "run_summary", lambda *a, **k: None)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    return mod, lim


def _job(n):
    return {"source": "Naukri", "job_id": f"nk_{n}", "title": "Product Manager",
            "company": f"Co{n}", "location": "Mumbai", "posted": "1 hour ago",
            "url": f"https://www.naukri.com/job-listings-{n}"}


def test_evaluation_starts_with_a_fresh_budget_after_a_costly_search(pm, monkeypatch):
    mod, lim = pm

    def costly_search(*a, **k):
        lim.record_backoff(core.LI_BACKOFF_BUDGET_S)   # the search used its whole 30 min
        return [_job(1), _job(2)]
    monkeypatch.setattr(mod, "selected_sources", lambda: [("Naukri", costly_search)])

    seen = {}
    def fake_batch(jobs, decider=None):
        seen["blocked"] = lim.is_blocked()
        seen["budget"]  = lim.budget_s
        raise SystemExit("stop")                        # nothing after this matters here
    monkeypatch.setattr(mod, "evaluate_batch", fake_batch)

    with pytest.raises(SystemExit):
        mod.main()
    assert seen == {"blocked": False, "budget": mod.LI_EVAL_BACKOFF_BUDGET_S}


def test_a_hard_block_during_the_search_still_counts_in_evaluation(pm, monkeypatch):
    mod, lim = pm

    def blocked_search(*a, **k):
        for _ in range(core.LI_GIVEUP_LIMIT):
            lim.record_giveup()
        return [_job(1)]
    monkeypatch.setattr(mod, "selected_sources", lambda: [("Naukri", blocked_search)])

    seen = {}
    def fake_batch(jobs, decider=None):
        seen["blocked"] = lim.is_blocked()
        raise SystemExit("stop")
    monkeypatch.setattr(mod, "evaluate_batch", fake_batch)

    with pytest.raises(SystemExit):
        mod.main()
    assert seen == {"blocked": True}


def test_the_job_timeout_leaves_room_for_both_budgets():
    """The Sheet is written only after evaluation — a timed-out job saves nothing."""
    import yaml
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, ".github", "workflows", "pm_eval.yml"), encoding="utf-8") as fh:
        wf = yaml.safe_load(fh)
    timeout = next(iter(wf["jobs"].values()))["timeout-minutes"]
    import pm_eval_hosted as mod
    budgets_min = (core.LI_BACKOFF_BUDGET_S + mod.LI_EVAL_BACKOFF_BUDGET_S) / 60
    assert timeout >= budgets_min + 60      # plus pacing, Chrome sources and Claude calls
