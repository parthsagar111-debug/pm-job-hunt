"""Global Visa: jobs whose JD LinkedIn refused are queued, not dropped.

On 16-19 Nov 2026 three Global Visa runs in a row wrote 0 rows. Each found 300-650
roles, then LinkedIn throttled the runner past the 30-minute backoff budget and the
breaker skipped every remaining JD fetch: 267, 567 and 330 JDs never read. Those jobs
were counted as "failed" and forgotten, and since each run only searches the last
24h, most were never seen again. The runs still finished green.
"""

import os
import sys
from datetime import datetime

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core_eval_hosted as core
import global_visa_hosted as gv


def job(n: int, **kw) -> dict:
    url = f"https://www.linkedin.com/jobs/view/{40000000 + n}"
    return {"source": "LinkedIn Global", "job_id": f"li_{40000000 + n}", "url": url,
            "title": f"Product Manager {n}", "company": f"Co{n}", "location": "London", **kw}


TODAY = datetime(2026, 11, 19)


# ── merge / prune / defer ──────────────────────────────────────────────────

def test_queued_jobs_come_first_and_skip_what_the_sheet_already_has():
    found   = [job(1), job(2)]
    pending = [job(3, attempts=1, deferred="2026-11-18"), job(4, attempts=1, deferred="2026-11-18")]
    merged  = gv.merge_pending(found, pending, seen={job(4)["url"]})
    assert [j["url"] for j in merged] == [job(3)["url"], job(1)["url"], job(2)["url"]]


def test_a_queued_job_found_again_keeps_its_history_and_is_not_doubled():
    found  = [job(1)]
    merged = gv.merge_pending(found, [job(1, attempts=2, deferred="2026-11-16")], seen=set())
    assert len(merged) == 1
    assert (merged[0]["attempts"], merged[0]["deferred"]) == (2, "2026-11-16")


def test_defer_counts_attempts_and_keeps_the_first_date():
    j = gv.defer(job(1), TODAY)
    assert (j["attempts"], j["deferred"]) == (1, "2026-11-19")
    j = gv.defer(dict(j), datetime(2026, 11, 20))
    assert (j["attempts"], j["deferred"]) == (2, "2026-11-19")


def test_prune_drops_jobs_tried_too_often_or_queued_too_long():
    keep, dropped = gv.prune_pending([
        job(1, attempts=1, deferred="2026-11-19"),
        job(2, attempts=gv.PENDING_MAX_ATTEMPTS, deferred="2026-11-19"),
        job(3, attempts=1, deferred="2026-11-01"),
    ], TODAY)
    assert [j["url"] for j in keep] == [job(1)["url"]]
    assert dropped == 2


# ── main(): what gets queued, and the exit code ────────────────────────────

@pytest.fixture
def run(monkeypatch):
    """Runs gv.main() against fakes. `fetch` decides each JD; returns what was saved."""
    lim = core.RateLimiter()
    monkeypatch.setattr(gv, "LI_LIMITER", lim)
    monkeypatch.setattr(gv, "SPREADSHEET_ID", "sheet")
    monkeypatch.setattr(gv, "TIME_RANGE", "24h")
    monkeypatch.setattr(gv, "_auth_headers", lambda: {"x-api-key": "k"})
    monkeypatch.setattr(gv, "load_seen_urls", lambda *a, **k: set())
    monkeypatch.setattr(gv, "classify", lambda j, e: ("YES", "we sponsor visas"))
    monkeypatch.setattr(gv, "print_token_report", lambda n: None)

    class Reg:
        errors = []
        def lookup(self, *a): return ""
    monkeypatch.setattr(gv, "SponsorRegistry", Reg)

    out = {"saved": None, "queue": None, "replace": None, "push": None, "searched": False}
    monkeypatch.setattr(gv, "save_visa_jobs",
                        lambda sid, k, r: (out.__setitem__("saved", [j["url"] for j in k]), (len(k), len(r)))[1])

    def save_q(sid, jobs, replace=True):
        out["queue"], out["replace"] = [dict(j) for j in jobs], replace
        return len(jobs)
    monkeypatch.setattr(gv, "save_pending_jobs", save_q)
    monkeypatch.setattr(gv, "push", lambda t, m, p="default": out.__setitem__("push", t))
    monkeypatch.setattr(gv, "load_checked_job_ids", lambda sid: set())
    monkeypatch.setattr(gv, "save_checked_jobs", lambda sid, jobs, today: len(jobs))

    def go(found, fetch, pending=(), pending_error=None, search_backoff=None):
        def collect(seen, coverage=None):
            out["searched"] = True
            if search_backoff == "spent":         # the search used the whole budget
                lim.allow_wait(10**6)
            return [dict(j) for j in found]
        monkeypatch.setattr(gv, "collect_jobs", collect)
        def load(sid):
            if pending_error:
                raise pending_error
            return [dict(j) for j in pending]
        monkeypatch.setattr(gv, "load_pending_jobs", load)
        monkeypatch.setattr(gv, "fetch_jd_guest", lambda jid: fetch(jid, lim))
        try:
            gv.main()
            out["exit"] = 0
        except SystemExit as e:
            out["exit"] = e.code
        return out
    return go


JD_PHASE_S = 60 * 60
JD = "We sponsor visas for this role.\n" + "x" * 200


def test_a_spent_budget_mid_run_queues_the_rest_but_stays_green(run):
    """19 Nov 12:42: read 340 of 695, spent the JD budget, queued the rest. That run
    did its job and exited 1 anyway; a spent budget alone is throttling, not a block."""
    def fetch(jid, lim):
        if jid.endswith("2"):                 # 2nd job: the give-up that spends the budget
            lim.giveups += 1
            assert not lim.allow_wait(10**6)   # the next wait does not fit
            return ""
        lim.reward()
        return JD
    out = run([job(1), job(2), job(3), job(4)], fetch)
    assert out["saved"] == [job(1)["url"]]
    assert [j["url"] for j in out["queue"]] == [job(3)["url"], job(4)["url"], job(2)["url"]]
    # Only the job that was actually requested pays an attempt.
    assert [j["attempts"] for j in out["queue"]] == [0, 0, 1]
    assert all(j["deferred"] for j in out["queue"])      # the 7-day clock starts for all
    assert out["exit"] == 0
    assert "throttled" in out["push"]


def test_a_run_that_reads_a_little_of_a_long_queue_is_throttled_not_failed(run):
    """2 Jan 12:00 IST read 8 of 125 inside its wait budget and was marked failed."""
    def fetch(jid, lim):
        if jid.endswith("02"):
            assert not lim.allow_wait(10**6)
            return ""
        return JD
    out = run([job(n) for n in range(1, 41)], fetch)
    assert len(out["saved"]) == 1 and len(out["queue"]) == 39
    assert out["exit"] == 0 and "throttled" in out["push"]


def test_a_spent_budget_that_read_nothing_fails(run):
    def fetch(jid, lim):
        if jid.endswith("01"):                # the very first JD spends the budget
            lim.giveups += 1
            assert not lim.allow_wait(10**6)   # the next wait does not fit
            return ""
        return JD
    out = run([job(n) for n in range(1, 21)], fetch)
    assert out["saved"] is None or out["saved"] == []
    assert len(out["queue"]) == 20
    assert out["exit"] == 1
    assert "blocked" in out["push"]


def test_a_give_up_streak_fails_however_much_was_read(run):
    def fetch(jid, lim):
        n = int(jid[-2:])
        if n >= 9:                            # first 8 read, then refused outright
            lim.giveups += 1
            return ""
        lim.reward()
        return JD
    out = run([job(n) for n in range(1, 21)], fetch)
    assert len(out["saved"]) == 8
    assert out["exit"] == 1
    assert "blocked" in out["push"]


def test_run_outcome_rules():
    assert gv.run_outcome(340, 354, hard_blocked=False) == "partial"
    assert gv.run_outcome(8, 117, hard_blocked=False) == "partial"   # 2 Jan: progress, not a block
    assert gv.run_outcome(1, 600, hard_blocked=False) == "partial"
    assert gv.run_outcome(0, 134, hard_blocked=False) == "blocked"
    assert gv.run_outcome(500, 5, hard_blocked=True) == "blocked"
    assert gv.run_outcome(500, 0, hard_blocked=False) == "ok"
    assert gv.run_outcome(0, 0, hard_blocked=False) == "ok"
    assert gv.run_outcome(0, 0, hard_blocked=False, search_cut=True) == "partial"


def test_block_reason_names_the_real_cause():
    lim = core.RateLimiter()
    lim.start_phase(JD_PHASE_S, "JD phase")
    lim.record_giveup()
    lim.record_backoff(62 * 60)
    msg = lim.block_reason()
    assert "62 min" in msg and "60 min budget" in msg
    assert "in a row" not in msg and "blocked" not in msg
    for _ in range(core.LI_GIVEUP_LIMIT):
        lim.record_giveup()
    assert "in a row" in lim.block_reason() and "blocked" in lim.block_reason()


def test_a_single_429_give_up_is_queued_but_a_404_is_not(run):
    def fetch(jid, lim):
        if jid.endswith("1"):
            lim.giveups += 1                  # refused, breaker still closed
            return ""
        if jid.endswith("2"):
            return ""                         # 404 / no description: a real answer
        lim.reward()
        return JD
    out = run([job(1), job(2), job(3)], fetch)
    assert [j["url"] for j in out["queue"]] == [job(1)["url"]]
    assert out["exit"] == 0


def test_a_healthy_run_drains_the_queue(run):
    out = run([job(1)], lambda jid, lim: JD, pending=[job(9, attempts=1, deferred="2026-11-18")])
    assert out["saved"] == [job(9)["url"], job(1)["url"]]
    assert out["queue"] == [] and out["replace"] is True
    assert out["exit"] == 0


def test_a_healthy_run_with_no_queue_does_not_touch_the_tab(run):
    out = run([job(1)], lambda jid, lim: JD)
    assert out["queue"] is None


def test_an_unreadable_queue_is_appended_to_not_overwritten(run):
    def fetch(jid, lim):
        lim.giveups += 1
        return ""
    out = run([job(1)], fetch, pending_error=RuntimeError("503"))
    assert out["replace"] is False
    assert [j["url"] for j in out["queue"]] == [job(1)["url"]]


# ── RateLimiter phases (PM Eval still uses them; Global Visa has one run budget) ──

def test_a_new_phase_gets_a_fresh_backoff_budget():
    lim = core.RateLimiter()
    lim.record_backoff(core.LI_BACKOFF_BUDGET_S)
    assert lim.is_blocked()                       # search used up its 30 min
    lim.start_phase(JD_PHASE_S, "JD phase")
    assert not lim.is_blocked()                   # the JD phase starts clean
    lim.record_backoff(JD_PHASE_S - 1)
    assert not lim.is_blocked()
    lim.record_backoff(1)
    assert lim.is_blocked()
    assert lim.backoff_s == core.LI_BACKOFF_BUDGET_S + JD_PHASE_S  # total still reported


def test_a_hard_block_carries_across_phases():
    """The give-up streak is the real-block signal; a new phase must not hide it."""
    lim = core.RateLimiter()
    for _ in range(core.LI_GIVEUP_LIMIT):
        lim.record_giveup()
    lim.start_phase(JD_PHASE_S, "JD phase")
    assert lim.is_blocked()


def test_a_search_that_hit_the_run_budget_leaves_every_jd_untouched(run, monkeypatch):
    """The budget is shared: once the search has used it, no JD is requested, and no
    job pays an attempt for that."""
    fetched = []
    out = run([job(1)], lambda jid, lim: fetched.append(jid) or JD,
              pending=[job(7, attempts=3, deferred=datetime.now().strftime("%Y-%m-%d"))],
              search_backoff="spent")
    assert fetched == []
    assert [(j["url"], j["attempts"]) for j in out["queue"]] == [(job(7)["url"], 3), (job(1)["url"], 0)]


# ── pending-only catch-up run (2026-12-01) ─────────────────────────────────

def test_pending_only_skips_the_search_and_works_the_queue(run, monkeypatch):
    monkeypatch.setattr(gv, "PENDING_ONLY", True)
    out = run([job(1)], lambda jid, lim: (lim.reward(), JD)[1],
              pending=[job(7, attempts=1, deferred="2026-11-29"),
                       job(8, attempts=2, deferred="2026-11-28")])
    assert out["searched"] is False
    assert out["saved"] == [job(7)["url"], job(8)["url"]]   # job(1) was never searched for
    assert out["queue"] == [] and out["replace"] is True
    assert out["exit"] == 0


def test_pending_only_with_an_empty_queue_does_nothing(run, monkeypatch):
    monkeypatch.setattr(gv, "PENDING_ONLY", True)
    out = run([job(1)], lambda jid, lim: JD)
    assert out["searched"] is False
    assert out["saved"] is None and out["queue"] is None and out["exit"] == 0
