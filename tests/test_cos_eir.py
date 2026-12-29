"""Chief of Staff / EIR feed: title filter, collection, and the run's exits.

All offline — fetch_linkedin, the Sheet and ntfy are stubbed.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core_eval_hosted as core
import cos_eir_hosted as cos


# ── title filter
@pytest.mark.parametrize("title", [
    "Chief of Staff", "Chief Of Staff And Strategic PMO - S And T",
    "Manager Strategic Initiatives (Chief of Staff)", "Chief-of-Staff to CEO",
    "Entrepreneur in Residence - Flipp (F&B)", "EIR", "EIR - Consumer",
    "Founder's Office Associate", "Executive - Founders Office", "Director - Founder’s Office",
    "Founder Office Associate",
])
def test_cos_titles_are_kept(title):
    assert cos.is_cos_role(title)


@pytest.mark.parametrize("title", [
    "Product Manager", "Staff Product Manager", "Chief Product Officer",
    "Office Manager", "Theirs Analyst", "Weird Role", "",
    "Founder's Office - Intern", "Founder's Office & Growth Partnerships - Internship",
    "Chief of Staff Interns",
])
def test_other_titles_are_dropped(title):
    assert not cos.is_cos_role(title)


def test_the_pm_feeds_keep_their_default_filter():
    """fetch_linkedin's new title_ok must default to is_pm_role for every other feed."""
    html = ('<div class="base-card"><a class="base-card__full-link" '
            'href="https://www.linkedin.com/jobs/view/12345678"></a>'
            '<h3 class="base-search-card__title">Chief of Staff</h3></div>')
    hits, ids = core._parse_li_cards(html)
    assert ids == {"12345678"} and hits == []


# ── collect()
def _job(i, company="Co", posted="1 hour ago", title="Chief of Staff"):
    return {"title": title, "company": company, "posted": posted,
            "url": f"https://www.linkedin.com/jobs/view/{i}?trk=x"}


@pytest.fixture
def limiter(monkeypatch):
    lim = core.RateLimiter()
    monkeypatch.setattr(cos, "LI_LIMITER", lim)
    return lim


def test_collect_searches_every_keyword_with_the_cos_filter(monkeypatch, limiter):
    calls = []

    def fake(kw, time_range, paginate, title_ok):
        calls.append((kw, time_range, paginate, title_ok))
        return []

    monkeypatch.setattr(cos, "fetch_linkedin", fake)
    cos.collect(set(), "24h")
    assert [c[0] for c in calls] == cos.SEARCH_KEYWORDS
    assert all(c[1] == "24h" and c[2] is True and c[3] is cos.is_cos_role for c in calls)


def test_collect_dedupes_across_keywords_and_against_the_sheet(monkeypatch, limiter):
    results = {"Chief of Staff": [_job(1, "A"), _job(2, "B")],
               "Entrepreneur in Residence": [_job(2, "B"), _job(3, "C")],
               "Founder's Office": [_job(1, "A")]}
    monkeypatch.setattr(cos, "fetch_linkedin", lambda kw, **k: results[kw])
    jobs = cos.collect({"https://www.linkedin.com/jobs/view/3"}, "24h")
    assert sorted(j["url"] for j in jobs) == ["https://www.linkedin.com/jobs/view/1?trk=x",
                                              "https://www.linkedin.com/jobs/view/2?trk=x"]
    assert all(j["source"] == "LinkedIn" for j in jobs)


def test_collect_caps_each_company(monkeypatch, limiter):
    monkeypatch.setattr(cos, "fetch_linkedin",
                        lambda kw, **k: [_job(f"{kw[:3]}{i}", "Same") for i in range(3)])
    assert len(cos.collect(set(), "24h")) == cos.MAX_PER_COMPANY


def test_collect_stops_searching_once_linkedin_blocks(monkeypatch, limiter):
    seen_kws = []

    def fake(kw, **k):
        seen_kws.append(kw)
        limiter.giveups = core.LI_GIVEUP_LIMIT      # blocked after the first search
        return [_job(1)]

    monkeypatch.setattr(cos, "fetch_linkedin", fake)
    assert len(cos.collect(set(), "24h")) == 1
    assert seen_kws == ["Chief of Staff"]


# ── main()
@pytest.fixture
def run(monkeypatch, limiter):
    pushes, saved = [], []
    monkeypatch.setattr(cos, "SPREADSHEET_ID", "sheet")
    monkeypatch.setattr(cos, "TIME_RANGE", "24h")
    monkeypatch.setattr(cos, "load_seen_urls", lambda sid, tabs: set())
    monkeypatch.setattr(cos, "push", lambda title, msg, prio="default": pushes.append((title, msg)))
    monkeypatch.setattr(cos, "save_listing_jobs", lambda sid, jobs: saved.append(jobs) or len(jobs))
    monkeypatch.setattr(cos, "fetch_jd_guest", lambda ref: f"JD for {ref}")
    monkeypatch.setattr(cos, "load_listings_missing_jd", lambda sid: [])
    monkeypatch.setattr(cos, "write_listing_jds", lambda sid, jds: len(jds))
    return pushes, saved


def test_a_normal_run_saves_and_notifies_the_count(monkeypatch, run):
    pushes, saved = run
    monkeypatch.setattr(cos, "collect", lambda seen: [_job(1), _job(2, "B")])
    cos.main()
    assert len(saved[0]) == 2
    assert pushes == [("Chief of Staff / EIR — run complete", "2 new listing(s).")]


def test_nothing_new_still_notifies_and_exits_cleanly(monkeypatch, run):
    pushes, saved = run
    monkeypatch.setattr(cos, "collect", lambda seen: [])
    cos.main()
    assert saved == [] and pushes[0][1] == "0 new listing(s)."


def test_a_block_with_nothing_saved_fails_the_run(monkeypatch, run, limiter):
    pushes, _ = run

    def blocked(seen):
        limiter.giveups = core.LI_GIVEUP_LIMIT
        return []

    monkeypatch.setattr(cos, "collect", blocked)
    with pytest.raises(SystemExit) as e:
        cos.main()
    assert e.value.code == 1 and "LinkedIn blocked" in pushes[0][0]


def test_an_unreadable_sheet_aborts_before_searching(monkeypatch, run):
    pushes, _ = run
    monkeypatch.setattr(cos, "load_seen_urls",
                        lambda sid, tabs: (_ for _ in ()).throw(RuntimeError("403")))
    monkeypatch.setattr(cos, "collect", lambda seen: pytest.fail("searched anyway"))
    with pytest.raises(SystemExit):
        cos.main()
    assert "FAILED" in pushes[0][0]


def test_a_missing_sheet_id_exits(monkeypatch, run):
    monkeypatch.setattr(cos, "SPREADSHEET_ID", "")
    with pytest.raises(SystemExit):
        cos.main()


# ── JDs (column H)
def test_new_listings_are_saved_with_their_jd(monkeypatch, run):
    _, saved = run
    monkeypatch.setattr(cos, "collect", lambda seen: [_job(1)])
    cos.main()
    assert saved[0][0]["jd"] == "JD for https://www.linkedin.com/jobs/view/1?trk=x"


def test_jd_fetching_stops_when_linkedin_blocks_but_rows_are_still_saved(monkeypatch, run, limiter):
    _, saved = run
    calls = []

    def jd(ref):
        calls.append(ref)
        limiter.giveups = core.LI_GIVEUP_LIMIT
        return ""

    monkeypatch.setattr(cos, "fetch_jd_guest", jd)
    monkeypatch.setattr(cos, "collect", lambda seen: [_job(1), _job(2, "B")])
    cos.main()
    assert len(calls) == 1 and len(saved[0]) == 2
    assert "jd" not in saved[0][1]


def test_earlier_rows_without_a_jd_are_filled(monkeypatch, run):
    written = {}
    monkeypatch.setattr(cos, "collect", lambda seen: [])
    monkeypatch.setattr(cos, "load_listings_missing_jd", lambda sid: [
        (5, "https://www.linkedin.com/jobs/view/5"), (9, "https://www.linkedin.com/jobs/view/9")])
    monkeypatch.setattr(cos, "write_listing_jds", lambda sid, jds: written.update(jds) or len(jds))
    cos.main()
    assert written == {5: "JD for https://www.linkedin.com/jobs/view/5",
                       9: "JD for https://www.linkedin.com/jobs/view/9"}


def test_the_fill_is_capped_and_skips_this_runs_rows(monkeypatch, run):
    fetched = []
    monkeypatch.setattr(cos, "fetch_jd_guest", lambda ref: fetched.append(ref) or "jd")
    monkeypatch.setattr(cos, "collect", lambda seen: [_job(1)])
    monkeypatch.setattr(cos, "load_listings_missing_jd", lambda sid: [
        (2, "https://www.linkedin.com/jobs/view/1")] +
        [(i, f"https://www.linkedin.com/jobs/view/x{i}") for i in range(3, 3 + 80)])
    cos.main()
    # 1 for the new job + the cap; the new job's own row isn't fetched twice.
    assert len(fetched) == 1 + cos.MAX_JD_FILLS
    assert fetched.count("https://www.linkedin.com/jobs/view/1") == 0


def test_an_unreadable_jd_column_doesnt_fail_the_run(monkeypatch, run):
    pushes, _ = run
    monkeypatch.setattr(cos, "collect", lambda seen: [])
    monkeypatch.setattr(cos, "load_listings_missing_jd",
                        lambda sid: (_ for _ in ()).throw(RuntimeError("boom")))
    cos.main()
    assert "run complete" in pushes[0][0]


def test_the_listings_headers_match_the_existing_eight_columns():
    import sheets_writer as sw
    assert sw.HEADERS_LISTINGS == ["Month", "Date Found", "Title", "Company",
                                   "Location", "Source", "URL", "JD"]
