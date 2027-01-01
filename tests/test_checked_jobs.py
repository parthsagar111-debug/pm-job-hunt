"""Global Visa: the Checked Jobs record and the search/description request counters.

Listings and No Sponsorship only hold jobs whose JD mentioned a visa term, so a JD that
never mentions one was downloaded again every time a later search returned it. Checked
Jobs remembers those by LinkedIn job ID. Only successful reads are recorded: a throttled
or failed fetch must stay retryable.
"""

import os
import sys
from datetime import datetime

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core_eval_hosted as core
import global_visa_hosted as gv
import sheets_writer as sw


def job(n: int, **kw) -> dict:
    jid = 40000000 + n
    return {"source": "LinkedIn Global", "job_id": f"li_{jid}",
            "url": f"https://www.linkedin.com/jobs/view/{jid}",
            "title": f"Product Manager {n}", "company": f"Co{n}", "location": "London", **kw}


SILENT = "A great product role building payments.\n" + "x" * 300
VISA   = "We sponsor visas for this role.\n" + "x" * 300


@pytest.fixture
def sheet(monkeypatch):
    """A fake Global Visa sheet that persists between gv.main() calls, like the real one."""
    state = {"checked": set(), "checked_rows": [], "listings": [], "rejected": [],
             "queue": [], "fetches": [], "load_checked_error": None}
    monkeypatch.setattr(gv, "SPREADSHEET_ID", "sheet")
    monkeypatch.setattr(gv, "TIME_RANGE", "24h")
    monkeypatch.setattr(gv, "PENDING_ONLY", False)
    monkeypatch.setattr(gv, "_auth_headers", lambda: {"x-api-key": "k"})
    monkeypatch.setattr(gv, "classify", lambda j, e: ("YES", "We sponsor visas"))
    monkeypatch.setattr(gv, "print_token_report", lambda n: None)
    monkeypatch.setattr(gv, "push", lambda *a, **k: None)
    monkeypatch.setattr(gv, "load_seen_urls",
                        lambda *a, **k: {j["url"] for j in state["listings"] + state["rejected"]})
    monkeypatch.setattr(gv, "load_pending_jobs", lambda sid: [dict(j) for j in state["queue"]])

    def save_q(sid, jobs, replace=True):
        state["queue"] = [dict(j) for j in jobs]
        return len(jobs)
    monkeypatch.setattr(gv, "save_pending_jobs", save_q)

    def save_visa(sid, keep, rej):
        state["listings"] += keep
        state["rejected"] += rej
        return len(keep), len(rej)
    monkeypatch.setattr(gv, "save_visa_jobs", save_visa)

    def load_checked(sid):
        if state["load_checked_error"]:
            raise state["load_checked_error"]
        return set(state["checked"])
    monkeypatch.setattr(gv, "load_checked_job_ids", load_checked)

    def save_checked(sid, jobs, today):
        for j in jobs:
            state["checked"].add(sw.li_job_id(j))
            state["checked_rows"].append(j)
        return len(jobs)
    monkeypatch.setattr(gv, "save_checked_jobs", save_checked)

    class Reg:
        errors = []
        licensed = set()
        def lookup(self, company, location):
            return "UK Skilled Worker" if company in Reg.licensed else ""
    monkeypatch.setattr(gv, "SponsorRegistry", Reg)
    state["registry"] = Reg

    def run(found, fetch):
        lim = core.RateLimiter()
        monkeypatch.setattr(gv, "LI_LIMITER", lim)
        monkeypatch.setattr(gv, "collect_jobs", lambda seen, coverage=None: [dict(j) for j in found])

        def fetch_jd(jid):
            state["fetches"].append(jid)
            return fetch(jid, lim)
        monkeypatch.setattr(gv, "fetch_jd_guest", fetch_jd)
        try:
            gv.main()
            state["exit"] = 0
        except SystemExit as e:
            state["exit"] = e.code
        state["lim"] = lim
        return state
    state["run"] = run
    return state


def test_a_silent_job_is_downloaded_once_across_two_runs(sheet, capsys):
    sheet["run"]([job(1)], lambda jid, lim: SILENT)
    assert sheet["fetches"] == [job(1)["job_id"]]
    assert sheet["checked"] == {"40000001"}
    assert sheet["listings"] == [] and sheet["rejected"] == []

    capsys.readouterr()
    sheet["run"]([job(1)], lambda jid, lim: SILENT)      # the next run's search finds it again
    assert sheet["fetches"] == [job(1)["job_id"]]       # no second download
    out = capsys.readouterr().out
    assert "1 description download(s) prevented" in out
    assert len(sheet["checked_rows"]) == 1               # not recorded twice


def test_a_throttled_fetch_is_not_recorded_and_is_retried_next_run(sheet):
    def refused(jid, lim):
        lim.giveups += 1
        return ""
    sheet["run"]([job(1)], refused)
    assert sheet["checked"] == set()
    assert [j["url"] for j in sheet["queue"]] == [job(1)["url"]]

    sheet["run"]([], lambda jid, lim: SILENT)             # picked up from the pending queue
    assert sheet["fetches"] == [job(1)["job_id"]] * 2
    assert sheet["checked"] == {"40000001"}


def test_a_plain_failed_fetch_is_not_recorded_so_a_later_run_tries_again(sheet):
    sheet["run"]([job(1)], lambda jid, lim: "")           # 404 / no description block
    assert sheet["checked"] == set() and sheet["queue"] == []
    sheet["run"]([job(1)], lambda jid, lim: SILENT)
    assert sheet["fetches"] == [job(1)["job_id"]] * 2


def test_jobs_whose_jd_mentions_a_visa_never_go_on_the_checked_record(sheet):
    sheet["run"]([job(1), job(2)], lambda jid, lim: VISA if jid.endswith("1") else SILENT)
    assert [j["url"] for j in sheet["listings"]] == [job(1)["url"]]
    assert sheet["checked"] == {"40000002"}


def test_a_licensed_sponsor_with_a_silent_jd_keeps_its_not_stated_row(sheet):
    sheet["registry"].licensed = {"Co1"}
    sheet["run"]([job(1)], lambda jid, lim: SILENT)
    assert [(j["visa_verdict"], j["sponsor_licence"]) for j in sheet["rejected"]] == \
        [("NOT STATED", "UK Skilled Worker")]
    assert sheet["listings"] == []
    assert sheet["checked"] == {"40000001"}


def test_an_unreadable_checked_tab_does_not_stop_the_run(sheet):
    sheet["checked"] = {"40000001"}
    sheet["load_checked_error"] = RuntimeError("quota")
    sheet["run"]([job(1)], lambda jid, lim: SILENT)
    assert sheet["fetches"] == [job(1)["job_id"]]         # downloaded, as before this change
    assert sheet["exit"] == 0


def test_skipped_ids_are_counted_once_even_if_listed_more_than_once():
    jobs = [job(1), dict(job(1), url=job(1)["url"] + "?trk=a"), dict(job(1), job_id=""), job(2)]
    keep, n = gv.skip_checked(jobs, {"40000001"})
    assert n == 1
    assert [j["job_id"] for j in keep] == [job(2)["job_id"]]


def test_li_job_id_reads_the_id_from_job_id_or_url():
    assert sw.li_job_id({"job_id": "li_4412345678"}) == "4412345678"
    assert sw.li_job_id({"url": "https://www.linkedin.com/jobs/view/4412345678?x=1"}) == "4412345678"
    assert sw.li_job_id({"job_id": "", "url": ""}) == ""


# ── request counters ───────────────────────────────────────────────────────

class _Resp:
    def __init__(self, code):
        self.status_code, self.text = code, ""
    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"{self.status_code} error")


@pytest.fixture
def http(monkeypatch):
    lim = core.RateLimiter(rate=1000.0)
    monkeypatch.setattr(core, "LI_LIMITER", lim)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)
    script = []
    monkeypatch.setattr(core, "_LI_GET", lambda url, **k: _Resp(script.pop(0)))
    return lim, script


SEARCH = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?keywords=pm&start=25"
FIRST  = "https://www.linkedin.com/jobs/search/?keywords=pm&location=Germany"
JD_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/4412345678"


def test_retries_are_counted_against_the_kind_of_request_that_was_retried(http):
    lim, script = http
    script += [429, 200]                  # search: one 429, then served
    assert core._li_get_with_retry(SEARCH) is not None
    script += [200]
    assert core._li_get_with_retry(FIRST) is not None
    script += [429, 429, 429]             # description: refused three times, gave up
    assert core._li_get_with_retry(JD_URL) is None
    assert lim.by_kind == {"search": 3, "description": 3}
    assert lim.requests == 6


def test_an_error_retry_is_counted_too(http):
    lim, script = http
    script += [500, 200]
    assert core._li_get_with_retry(JD_URL) is not None
    assert lim.by_kind["description"] == 2


def test_a_blocked_limiter_sends_and_counts_nothing(http):
    lim, script = http
    lim.giveups = core.LI_GIVEUP_LIMIT
    assert core._li_get_with_retry(JD_URL) is None
    assert sum(lim.by_kind.values()) == 0


def test_request_kinds():
    assert core.li_request_kind(JD_URL) == "description"
    assert core.li_request_kind("https://www.linkedin.com/jobs/view/4412345678") == "description"
    assert core.li_request_kind(SEARCH) == core.li_request_kind(FIRST) == "search"


# ── the Sheet helper trims rows past the retention window ──────────────────

class _WS:
    def __init__(self, rows):
        self.rows = [list(sw.HEADERS_CHECKED)] + rows
    def append_rows(self, rows, value_input_option=None):
        self.rows += rows
    def col_values(self, n):
        return [r[n - 1] for r in self.rows]
    def delete_rows(self, start, end):
        del self.rows[start - 1:end]


def test_save_checked_jobs_appends_and_trims_old_rows(monkeypatch):
    ws = _WS([["2026-11-01", "40000009", "No visa mention", "", "", "", ""],
              ["2026-12-20", "40000008", "No visa mention", "", "", "", ""]])

    class SH:
        def worksheet(self, name):
            assert name == sw.TAB_CHECKED
            return ws
    class Client:
        def open_by_key(self, sid): return SH()
    monkeypatch.setattr(sw, "_get_client", lambda: Client())
    n = sw.save_checked_jobs("sheet", [job(1), {"title": "no id"}], datetime(2027, 1, 1))
    assert n == 1
    assert [r[1] for r in ws.rows[1:]] == ["40000008", "40000001"]
    assert ws.rows[-1][:3] == ["2027-01-01", "40000001", "No visa mention"]
