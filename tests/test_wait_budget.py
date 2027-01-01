"""Global Visa: one wait budget for the whole run, and attempts only for real tries.

On 2027-01-01 a run spent 83 of its 85 minutes asleep after 429s, read 23 of 157 JDs,
and charged an attempt to 121 jobs it had never requested. These tests drive gv.main()
through the real search, retry and limiter code; only the HTTP call, sleep and the
Sheet are fakes.
"""

import os
import re
import sys
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core_eval_hosted as core
import global_visa_hosted as gv

ROOT   = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TODAY  = datetime.now().strftime("%Y-%m-%d")
SILENT = "A great product role building payments. " + "x" * 300


class Resp:
    def __init__(self, code=200, text="", retry_after=None):
        self.status_code, self.text = code, text
        self.headers = {} if retry_after is None else {"Retry-After": retry_after}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"{self.status_code} error")


def cards(*ids, loc="London"):
    return Resp(text="".join(
        f'<div class="base-card"><a class="base-card__full-link" '
        f'href="https://www.linkedin.com/jobs/view/{i}">x</a>'
        f'<h3 class="base-search-card__title">Product Manager {i}</h3>'
        f'<h4 class="base-search-card__subtitle">Co{i}</h4>'
        f'<span class="job-search-card__location">{loc}</span></div>' for i in ids))


def jd():
    return Resp(text=f'<div class="description__text">{SILENT}</div>')


def queued(n, attempts=1, deferred=TODAY):
    jid = 40000000 + n
    return {"source": "LinkedIn Global", "job_id": f"li_{jid}",
            "url": f"https://www.linkedin.com/jobs/view/{jid}", "title": "Product Manager",
            "company": f"Co{n}", "location": "London", "attempts": attempts, "deferred": deferred}


def jid_of(j):
    return int(j["url"].rsplit("/", 1)[1])


@pytest.fixture
def limiter(monkeypatch):
    lim = core.RateLimiter(rate=1000.0)
    monkeypatch.setattr(core, "LI_LIMITER", lim)
    monkeypatch.setattr(gv, "LI_LIMITER", lim)
    monkeypatch.setattr(core.random, "uniform", lambda a, b: a)   # waits: 30, 50, 70 s
    lim.slept = []
    # Pacing sleeps are tiny at this rate; only rate-limit waits are ≥ 30 s.
    monkeypatch.setattr(core.time, "sleep", lambda s: lim.slept.append(s) if s >= 30 else None)
    return lim


@pytest.fixture
def run(monkeypatch, limiter, capsys):
    """run(respond, countries=[...], pending=[...]) → what the run saved and printed.
    respond(url) returns the HTTP response for each request."""
    def go(respond, countries=(), pending=(), budget="10", pending_only=False):
        out = {"queue": None, "checked": [], "urls": [], "push": None, "exit": 0}

        def get(url, **kw):
            out["urls"].append(url)
            return respond(url)
        monkeypatch.setattr(core, "_LI_GET", get)
        for name, value in {
            "SPREADSHEET_ID": "sheet", "TIME_RANGE": "24h", "PENDING_ONLY": pending_only,
            "WAIT_BUDGET_MIN": budget, "COUNTRIES": list(countries),
            "_auth_headers": lambda: {}, "print_token_report": lambda n: None,
            "load_seen_urls": lambda *a, **k: set(), "load_checked_job_ids": lambda sid: set(),
            "load_pending_jobs": lambda sid: [dict(j) for j in pending],
            "save_checked_jobs": lambda sid, jobs, today: out["checked"].extend(jobs),
            "save_visa_jobs": lambda sid, k, r: (len(k), len(r)),
            "save_pending_jobs": lambda sid, jobs, replace=True:
                (out.__setitem__("queue", [dict(j) for j in jobs]), len(jobs))[1],
            "push": lambda t, m, p="default": out.__setitem__("push", t),
        }.items():
            monkeypatch.setattr(gv, name, value)

        class Reg:
            errors = []
            def lookup(self, *a): return ""
        monkeypatch.setattr(gv, "SponsorRegistry", Reg)
        try:
            gv.main()
        except SystemExit as e:
            out["exit"] = e.code
        out["log"] = capsys.readouterr().out
        return out
    return go


# ── attempts ───────────────────────────────────────────────────────────────

def test_only_the_job_that_was_tried_uses_an_attempt(run, limiter):
    # 2 min budget: job 1 waits 30 + 50 s, and its third wait (70 s) doesn't fit.
    out = run(lambda url: Resp(429), pending=[queued(1, 1), queued(2, 3), queued(3, 0)],
              budget="2", pending_only=True)
    assert [(jid_of(j), j["attempts"]) for j in out["queue"]] == \
        [(40000002, 3), (40000003, 0), (40000001, 2)]
    assert limiter.slept == [30, 50]
    assert len(out["urls"]) == 3 and all("40000001" in u for u in out["urls"])
    assert "1 tried and deferred" in out["log"] and "2 queued untouched" in out["log"]
    assert "1.3 of 2 min budget used" in out["log"]


def test_consecutive_blocked_runs_try_different_jobs(run, limiter):
    """Tried jobs go to the back of the queue, so the next run starts on untried ones."""
    queue, tried = [queued(n, 1) for n in (1, 2, 3)], []
    for _ in range(3):
        limiter._refused_wait_s = None                  # each run starts unblocked
        out = run(lambda url: Resp(429), pending=queue, budget="0", pending_only=True)
        tried += [re.search(r"\d{8}", u).group() for u in out["urls"]]
        queue = out["queue"]
    assert tried == ["40000001", "40000002", "40000003"]
    assert [j["attempts"] for j in queue] == [2, 2, 2]


def test_a_job_on_its_last_attempt_survives_runs_that_never_reach_it(run):
    out = run(lambda url: Resp(429), pending=[queued(1, 1), queued(2, 3)], budget="0",
              pending_only=True)
    assert (40000002, 3) in [(jid_of(j), j["attempts"]) for j in out["queue"]]


def test_a_fourth_real_try_still_drops_the_job(run):
    out = run(lambda url: Resp(429), pending=[queued(1, 3)], budget="0", pending_only=True)
    assert out["queue"] == []


def test_seven_day_expiry_applies_to_untouched_jobs_too(run):
    old  = (datetime.now() - timedelta(days=8)).strftime("%Y-%m-%d")
    edge = (datetime.now() - timedelta(days=6)).strftime("%Y-%m-%d")
    out = run(lambda url: Resp(429), budget="0", pending_only=True,
              pending=[queued(1), queued(2, 0, old), queued(3, 0, edge)])
    assert [jid_of(j) for j in out["queue"]] == [40000003, 40000001]
    assert out["queue"][0]["deferred"] == edge           # the clock isn't restarted


def test_the_runtime_limit_does_not_charge_attempts_either(run, monkeypatch):
    monkeypatch.setattr(gv, "MAX_RUNTIME_S", -1)
    out = run(lambda url: jd(), pending=[queued(1, 2)], pending_only=True)
    assert out["urls"] == [] and out["queue"][0]["attempts"] == 2


# ── the shared budget ──────────────────────────────────────────────────────

def test_search_and_descriptions_share_one_budget(run, limiter):
    """Search waits 80 s, the first JD 80 s: 160 s of the 180. The second JD's first
    wait (30 s) no longer fits, so it is refused without sleeping."""
    script = {"search": [429, 429, 200], "40000001": [429, 429, 200], "40000002": [429]}

    def respond(url):
        key = "search" if "search" in url else re.search(r"\d{8}", url).group()
        code = script[key].pop(0) if script.get(key) else 200
        if code != 200:
            return Resp(code)
        return cards(40000001, 40000002, 40000003) if key == "search" else jd()
    out = run(respond, countries=["Germany"], budget="3")
    assert limiter.slept == [30, 50, 30, 50]
    assert [jid_of(j) for j in out["checked"]] == [40000001]      # read before the stop: saved
    assert [(jid_of(j), j["attempts"]) for j in out["queue"]] == [(40000003, 0), (40000002, 1)]
    assert "2.7 of 3 min budget used" in out["log"]


def test_a_wait_that_exactly_fits_is_taken(limiter):
    limiter.set_run_budget(80)
    assert limiter.allow_wait(80) and not limiter.is_blocked()
    limiter.record_backoff(80)
    assert not limiter.is_blocked()          # still served: only the NEXT wait stops it
    assert not limiter.allow_wait(1) and limiter.is_blocked()


def test_discovered_jobs_are_queued_and_country_gaps_reported(run):
    """Germany reads fully, Spain loses page 2, and the rest is never requested."""
    def respond(url):
        if "location=Germany" in url:
            return cards(40000001) if "start=" not in url else Resp()
        if "location=Spain" in url:
            return cards(40000002, loc="Madrid") if "start=" not in url else Resp(429)
        raise AssertionError(f"should not be requested: {url}")
    out = run(respond, countries=["Germany", "Spain", "France", "Poland"], budget="0")
    assert [(jid_of(j), j["attempts"], j["deferred"]) for j in out["queue"]] == \
        [(40000001, 0, TODAY), (40000002, 0, TODAY)]
    assert "Countries fully searched: 1 of 4" in out["log"]
    assert "Only partially searched: Spain" in out["log"]
    assert "Never reached: France, Poland" in out["log"]


def test_a_country_refused_on_its_first_page_is_reported_as_tried(run):
    out = run(lambda url: Resp(429), countries=["Germany", "France"], budget="0")
    assert "Tried, but no results page could be read: Germany" in out["log"]
    assert "Never reached: France" in out["log"]
    assert "throttled" in out["push"]        # a cut-short sweep never reports as complete


def test_a_clean_run_reports_full_coverage_and_no_waiting(run):
    out = run(lambda url: (cards(40000001) if "start=" not in url else Resp()) if "search" in url
              else jd(), countries=["Germany"])
    assert "Countries fully searched: 1 of 1" in out["log"]
    assert "0.0 of 10 min budget used" in out["log"]
    assert "0 tried and deferred" in out["log"] and "0 queued untouched" in out["log"]
    assert out["push"] == "Global Visa PM — run complete" and out["exit"] == 0


def test_us_states_cut_short_make_the_us_partial(monkeypatch, limiter):
    limiter.set_run_budget(0)
    monkeypatch.setattr(gv, "COUNTRIES", ["United States"])
    monkeypatch.setattr(gv, "US_STATES", ["Ohio", "Texas"])

    def search(loc, time_range):
        if loc.startswith("Ohio"):
            limiter.allow_wait(1)
            return [], 0, 0, False
        assert not loc.startswith("Texas")
        return [], gv.CAP_NEAR, 30, True
    monkeypatch.setattr(gv, "search", search)
    coverage = {}
    gv.collect_jobs(set(), coverage)
    assert coverage == {"United States": gv.PARTIAL}


# ── Retry-After ────────────────────────────────────────────────────────────

URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/40000001"


def test_a_longer_retry_after_replaces_the_normal_wait(monkeypatch, limiter):
    limiter.set_run_budget(600)
    replies = [Resp(429, retry_after="120"), Resp(429, retry_after="5"), jd()]
    monkeypatch.setattr(core, "_LI_GET", lambda url, **k: replies.pop(0))
    assert core._li_get_with_retry(URL) is not None
    assert limiter.slept == [120, 50]        # never shorter than the existing delay


def test_a_retry_after_past_the_budget_stops_without_sleeping(monkeypatch, limiter):
    limiter.set_run_budget(600)
    monkeypatch.setattr(core, "_LI_GET", lambda url, **k: Resp(429, retry_after="3600"))
    assert core._li_get_with_retry(URL) is None
    assert limiter.slept == [] and limiter.is_blocked() and not limiter.hard_blocked


def test_retry_after_formats():
    later = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=90))
    past  = format_datetime(datetime.now(timezone.utc) - timedelta(seconds=90))
    assert core._retry_after_s(Resp(429, retry_after="90")) == 90
    assert 85 < core._retry_after_s(Resp(429, retry_after=later)) <= 90
    for raw in (past, "soon", "", None, "-5"):
        assert core._retry_after_s(Resp(429, retry_after=raw)) == 0


def test_feeds_without_a_run_budget_keep_their_old_waits(monkeypatch, limiter):
    replies = [Resp(429, retry_after="3600"), jd()]
    monkeypatch.setattr(core, "_LI_GET", lambda url, **k: replies.pop(0))
    assert core._li_get_with_retry(URL) is not None
    assert limiter.slept == [30]


def test_a_third_refusal_at_the_budget_still_counts_towards_a_hard_block(monkeypatch, limiter):
    limiter.set_run_budget(80)
    limiter.giveups = core.LI_GIVEUP_LIMIT - 1
    monkeypatch.setattr(core, "_LI_GET", lambda url, **k: Resp(429))
    core._li_get_with_retry(URL)
    assert limiter.hard_blocked


# ── configuration ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw", ["ten", "-1", "nan", "inf"])
def test_a_bad_budget_stops_before_any_request(run, raw):
    out = run(lambda url: jd(), countries=["Germany"], budget=raw)
    assert out["exit"] == 1 and out["urls"] == []


def test_budget_values():
    assert gv.wait_budget_s("10") == 600 and gv.wait_budget_s("2.5") == 150
    with open(os.path.join(ROOT, ".github/workflows/global_visa.yml"), encoding="utf-8") as fh:
        assert "inputs.wait_budget_min || vars.GLOBAL_VISA_WAIT_BUDGET_MIN || '10'" in fh.read()
