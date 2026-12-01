"""Telling "LinkedIn is pacing us" apart from "LinkedIn has blocked this runner".

On 2026-10-27 a Global Visa run spent 2h45m in the second state: every request
429ing, the limiter pinned at its 0.25 floor with nothing left to give, per-request
waits escalating 39s -> 64s -> 79s, then "gave up after 3 attempts", over and over.
The day before, the same feed made 3,355 requests with 2 rate-limited — so the
difference was the runner's IP, not the pacing, and no client-side backoff recovers
from it.

Adaptive backoff is right for throttling and useless against a block. These pin that
the second case is detected and stops the run in minutes.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core_eval_hosted as core


@pytest.fixture
def limiter(monkeypatch):
    lim = core.RateLimiter()
    monkeypatch.setattr(core, "LI_LIMITER", lim)
    return lim


def test_a_fresh_limiter_is_not_blocked(limiter):
    assert limiter.is_blocked() is False
    assert limiter.giveups == 0


def test_one_give_up_is_bad_luck_not_a_block(limiter):
    limiter.record_giveup()
    assert limiter.is_blocked() is False


def test_enough_consecutive_give_ups_is_a_block(limiter):
    for _ in range(core.LI_GIVEUP_LIMIT):
        limiter.record_giveup()
    assert limiter.is_blocked() is True


def test_a_single_success_clears_the_count(limiter):
    """Give-ups have to be CONSECUTIVE — a served request means we are not blocked."""
    for _ in range(core.LI_GIVEUP_LIMIT - 1):
        limiter.record_giveup()
    limiter.reward()
    assert limiter.giveups == 0
    for _ in range(core.LI_GIVEUP_LIMIT - 1):
        limiter.record_giveup()
    assert limiter.is_blocked() is False


def test_a_blocked_limiter_short_circuits_the_request(limiter, monkeypatch):
    """The point is to stop paying 30-79s per request to rediscover the block."""
    called, slept = [], []
    monkeypatch.setattr(core, "_LI_GET", lambda *a, **k: called.append(1))
    monkeypatch.setattr(core.time, "sleep", lambda s: slept.append(s))
    for _ in range(core.LI_GIVEUP_LIMIT):
        limiter.record_giveup()

    assert core._li_get_with_retry("https://www.linkedin.com/jobs/view/1") is None
    assert called == []      # no request was made
    assert slept == []       # and nothing was waited on


class _Resp:
    status_code = 429

    def raise_for_status(self):
        raise AssertionError("not reached for a 429")


def test_a_refused_request_is_recorded_as_a_give_up(limiter, monkeypatch):
    monkeypatch.setattr(core, "_LI_GET", lambda *a, **k: _Resp())
    monkeypatch.setattr(core.time, "sleep", lambda s: None)
    assert core._li_get_with_retry("https://www.linkedin.com/jobs/view/1") is None
    assert limiter.giveups == 1


def test_repeated_refusals_reach_the_block_and_then_cost_nothing(limiter, monkeypatch):
    attempts, slept = [], []
    monkeypatch.setattr(core, "_LI_GET", lambda *a, **k: attempts.append(1) or _Resp())
    monkeypatch.setattr(core.time, "sleep", lambda s: slept.append(s))

    for _ in range(core.LI_GIVEUP_LIMIT):
        core._li_get_with_retry("https://www.linkedin.com/jobs/view/1")
    assert limiter.is_blocked()
    requests_before, sleeps_before = len(attempts), len(slept)

    for _ in range(20):
        core._li_get_with_retry("https://www.linkedin.com/jobs/view/1")
    assert len(attempts) == requests_before   # 20 further calls made no requests
    assert len(slept) == sleeps_before        # and waited on nothing


def test_the_batch_stops_instead_of_grinding(limiter, monkeypatch, capsys):
    """Without this the run keeps going to its 5-hour cap, classifying nothing."""
    for _ in range(core.LI_GIVEUP_LIMIT):
        limiter.record_giveup()

    def boom(*a, **k):
        raise AssertionError("no job should be evaluated once the IP is refused")

    monkeypatch.setattr(core, "evaluate_job_features", boom)
    jobs = [{"title": f"PM {n}", "company": "ACME", "source": "LinkedIn"} for n in range(50)]
    ok, aborted = core.evaluate_batch(jobs, decider=lambda f: ("Skip", ""))

    assert ok == []
    assert aborted == "linkedin"
    assert "blocking this runner" in capsys.readouterr().out


def test_a_healthy_run_is_untouched(limiter, monkeypatch):
    """The guard must not fire on an ordinary run with the odd 429."""
    limiter.record_giveup()
    seen = []
    monkeypatch.setattr(core, "evaluate_job_features",
                        lambda job, d, r="": seen.append(job) or
                        {"decision": "Skip", "reason": "r", "gap": "None",
                         "jd": "", "features": {"jd_quality": "ok"}})
    jobs = [{"title": "PM", "company": "ACME", "source": "LinkedIn"}]
    ok, aborted = core.evaluate_batch(jobs, decider=lambda f: ("Skip", ""))
    assert len(seen) == 1
    assert aborted == ""


# ── the slow version of a block: time, not a count (2026-11-02)
def test_a_run_that_lives_in_backoff_is_blocked(limiter):
    """Give-ups are too rare to form a useful rate — the 2026-11-02 run had 10 across
    1,366 requests. What marked it out was 208 minutes spent asleep on 429s, against
    12 minutes for a PM Eval run the same week that finished and wrote 25 rows."""
    limiter.record_backoff(core.LI_BACKOFF_BUDGET_S - 1)
    assert limiter.is_blocked() is False
    limiter.record_backoff(1)
    assert limiter.is_blocked() is True


def test_a_slow_but_productive_run_is_left_alone(limiter):
    """12 minutes of backoff is a slow run, not a blocked one."""
    limiter.record_backoff(12 * 60)
    assert limiter.is_blocked() is False


def test_the_budget_separates_the_real_runs():
    """Measured: 208 and 120 minutes produced nothing; 12 minutes produced 25 rows."""
    assert 12 * 60 < core.LI_BACKOFF_BUDGET_S < 120 * 60


def test_backoff_accumulates_across_requests(limiter, monkeypatch):
    """Each 429 wait has to be recorded, or the budget never fills."""
    monkeypatch.setattr(core, "_LI_GET", lambda *a, **k: _Resp())
    monkeypatch.setattr(core.time, "sleep", lambda s: None)
    core._li_get_with_retry("https://www.linkedin.com/jobs/view/1")
    assert limiter.backoff_s > 0          # three attempts, each slept on
    first = limiter.backoff_s
    core._li_get_with_retry("https://www.linkedin.com/jobs/view/2")
    assert limiter.backoff_s > first      # and it keeps adding up


def test_the_summary_reports_time_lost(limiter):
    """It is the number that explains a long run, so it belongs in the run report."""
    limiter.record_backoff(9 * 60)
    assert "9 min in backoff" in limiter.summary()


# ── a LinkedIn block skips LinkedIn jobs only (2026-12-01)
_SOURCES = ["LinkedIn", "Naukri", "Hirist/IIMJobs", "IIMJobs", "Wellfound", "LinkedIn"]


def _fake_eval(seen):
    return (lambda job, d, r="": seen.append(job["source"]) or
            {"decision": "Skip", "reason": "r", "gap": "None", "jd": "",
             "features": {"jd_quality": "ok"}})


def test_a_linkedin_block_still_evaluates_the_other_sources(limiter, monkeypatch):
    """1 Dec backfill: 489 jobs collected, LinkedIn blocked during the search, and the
    batch stopped at job 0 — taking 100 Naukri/Hirist/IIMJobs/Wellfound jobs with it."""
    for _ in range(core.LI_GIVEUP_LIMIT):
        limiter.record_giveup()
    seen = []
    monkeypatch.setattr(core, "evaluate_job_features", _fake_eval(seen))
    monkeypatch.setattr(core.time, "sleep", lambda s: None)
    jobs = [{"title": f"PM {n}", "company": "ACME", "source": s} for n, s in enumerate(_SOURCES)]
    ok, aborted = core.evaluate_batch(jobs, decider=lambda f: ("Skip", ""))
    assert seen == ["Naukri", "Hirist/IIMJobs", "IIMJobs", "Wellfound"]
    assert len(ok) == 4
    assert aborted == "linkedin"


def test_a_block_partway_through_only_drops_the_later_linkedin_jobs(limiter, monkeypatch):
    seen = []
    def eval_then_block(job, d, r=""):
        seen.append(job["source"])
        if len(seen) == 1:                    # the first LinkedIn JD fetch trips the breaker
            for _ in range(core.LI_GIVEUP_LIMIT):
                limiter.record_giveup()
        return {"decision": "Skip", "reason": "r", "gap": "None", "jd": "",
                "features": {"jd_quality": "ok"}}
    monkeypatch.setattr(core, "evaluate_job_features", eval_then_block)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)
    jobs = [{"title": f"PM {n}", "company": "ACME", "source": s} for n, s in enumerate(_SOURCES)]
    ok, aborted = core.evaluate_batch(jobs, decider=lambda f: ("Skip", ""))
    assert seen == ["LinkedIn", "Naukri", "Hirist/IIMJobs", "IIMJobs", "Wellfound"]
    assert aborted == "linkedin"


def test_the_end_of_run_note_names_the_real_cause():
    assert "LinkedIn blocked" in core.batch_stop_note("linkedin")
    assert "API" not in core.batch_stop_note("linkedin")
    assert "Claude API errors" in core.batch_stop_note("api")
    assert core.batch_stop_note("") == ""
    assert core.batch_stop_label("PM Eval", "linkedin") == "PM Eval — partial (LinkedIn blocked)"
    assert core.batch_stop_label("PM Eval", "api") == "PM Eval — partial (API errors)"
    assert core.batch_stop_label("PM Eval", "") == "PM Eval"
