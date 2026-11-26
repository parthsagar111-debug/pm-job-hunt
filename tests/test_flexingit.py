"""FlexingIt feed: sitemap filtering, project-page parsing, workflow. All offline.

The page fixture mirrors the real layout (2026-11-26): a JSON-LD JobPosting, the
main project's Skill Area/Location/Capacity/Duration block, then related projects
with their own Location/Duration lines that must not leak into the main record.
"""

import io
import json
import os
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import flexingit_hosted as fi
import sheets_writer as sw

SITEMAP = """<?xml version="1.0" encoding="UTF-8"?><urlset>
<url><loc>https://www.flexingit.com/</loc><lastmod>2026-11-26</lastmod></url>
<url><loc>https://www.flexingit.com/project/marketing/a-health-wellness-fmcg-brand/8dR8PU0A/</loc><lastmod>2026-11-24</lastmod></url>
<url><loc>https://www.flexingit.com/project/finance/a-global-management-consulting-firm/8dU8PHRa/</loc><lastmod>2026-11-26T10:00:00+05:30</lastmod></url>
<url><loc>https://www.flexingit.com/project/hr/old-co/7aaaaaaa/</loc><lastmod>2026-10-01</lastmod></url>
<url><loc>https://www.flexingit.com/project/hr/undated-co/6bbbbbbb/</loc></url>
<url><loc>https://www.flexingit.com/blog/some-post</loc><lastmod>2026-11-26</lastmod></url>
</urlset>"""


def test_sitemap_keeps_recent_dated_projects_newest_first():
    got = fi.project_urls(SITEMAP, since="2026-11-23")
    assert [m for _, m in got] == ["2026-11-26", "2026-11-24"]
    assert all("/project/" in u for u, _ in got)


def test_sitemap_skips_undated_and_old():
    urls = [u for u, _ in fi.project_urls(SITEMAP, since="2026-01-01")]
    assert not any("undated-co" in u for u in urls)
    assert any("old-co" in u for u in urls)
    assert not any("old-co" in u for u, _ in fi.project_urls(SITEMAP, since="2026-11-01"))


JD = ("&lt;p&gt;Our client, a leading health &amp;amp; wellness FMCG Brand, is looking for a "
      "Head of Content.&lt;/p&gt;&lt;p&gt;Lead the content strategy.&lt;/p&gt;")
LD = {"@context": "https://schema.org/", "@type": "JobPosting", "title": "Consultant – Head of Content",
      "description": JD, "datePosted": "2026-11-24T22:39:03+05:30", "identifier": "8dR8PU0A",
      "validThrough": "2027-02-22T22:44:12+05:30",
      "experienceRequirements": {"@type": "OccupationalExperienceRequirements", "monthsOfExperience": "144"}}


def page(closed=False, ld=True):
    return f"""<html><head><title>Consultant – Head of Content | Flexing It®</title>
{'<script type="application/ld+json">' + json.dumps(LD) + '</script>' if ld else ''}</head><body>
<div>Open Projects</div><div>Marketing</div>
<div>Skill Area/Function</div><div>Marketing</div><div>Media Management</div>
<div>Content Marketing</div><div>Content Marketing</div>
<div>Location</div><div>On-Site - Mumbai</div><div>Capacity</div><div>Full Time</div>
<div>Duration</div><div>8 months</div>
{'<div>This project is closed and is not accepting new applications.</div>' if closed else ''}
<div>Assignment Details</div><div>Lead the content strategy.</div>
<div>Consultant - Digital Marketing Specialist</div>
<div>Location</div><div>Remote - India</div><div>Duration</div><div>2 months</div>
</body></html>"""


URL = "https://www.flexingit.com/project/marketing/a-health-wellness-fmcg-brand/8dR8PU0A/"


def test_parse_main_project_fields():
    p = fi.parse_project(page(), URL)
    assert p["title"] == "Consultant – Head of Content"
    assert p["location"] == "On-Site - Mumbai"          # not the related project's "Remote - India"
    assert p["duration"] == "8 months"
    assert p["capacity"] == "Full Time"
    assert p["function"] == "Marketing"
    assert p["skills"] == "Media Management, Content Marketing"   # de-duplicated
    assert p["experience"] == "12+ yrs"
    assert p["posted"] == "2026-11-24" and p["apply_by"] == "2027-02-22"
    assert p["id"] == "8dR8PU0A"
    assert p["category"] == "Marketing"
    assert p["client"] == "A health wellness fmcg brand"


def test_description_is_unescaped_plain_text():
    d = fi.parse_project(page(), URL)["description"]
    assert "health & wellness" in d and "<p>" not in d and "&amp;" not in d


def test_closed_project_is_skipped():
    assert fi.parse_project(page(closed=True), URL) is None


def test_title_falls_back_to_page_title_without_json_ld():
    p = fi.parse_project(page(ld=False), URL)
    assert p["title"] == "Consultant – Head of Content" and p["experience"] == ""


def test_empty_page_is_unusable():
    assert fi.parse_project("", URL) is None


def test_notification_is_count_only(monkeypatch):
    sent = []
    class R:
        def __init__(self, text): self.text = text
    monkeypatch.setattr(fi, "_get", lambda url: R(SITEMAP) if url == fi.SITEMAP_URL else R(page()))
    monkeypatch.setattr(fi, "DRY_RUN", False)
    monkeypatch.setattr(fi, "SPREADSHEET_ID", "sheet")
    monkeypatch.setattr(fi, "LOOKBACK_DAYS", 10_000)
    monkeypatch.setattr(fi, "REQUEST_GAP_S", 0)
    monkeypatch.setattr(fi, "load_seen_urls", lambda *a, **k: set())
    monkeypatch.setattr(fi, "save_flexingit_projects", lambda sid, ps: len(ps))
    monkeypatch.setattr(fi, "push", lambda title, msg, prio: sent.append((title, msg)))
    fi.main()
    assert sent == [("FlexingIt — run complete", "New projects: 3\nCheck your Google Sheet for details.")]


def test_main_dry_run_end_to_end(monkeypatch, tmp_path):
    class R:
        def __init__(self, text): self.text = text
    def fake_get(url):
        return R(SITEMAP) if url == fi.SITEMAP_URL else R(page())
    monkeypatch.setattr(fi, "_get", fake_get)
    monkeypatch.setattr(fi, "DRY_RUN", True)
    monkeypatch.setattr(fi, "LOOKBACK_DAYS", 10_000)
    monkeypatch.setattr(fi, "REQUEST_GAP_S", 0)
    monkeypatch.setattr(fi.os.path, "dirname", lambda p: str(tmp_path))
    fi.main()
    out = json.load(open(tmp_path / "flexingit_dry_run.json"))
    assert len(out) == 3 and all(p["location"] == "On-Site - Mumbai" for p in out)


def test_sheet_headers():
    assert sw.TAB_FLEXINGIT == "FlexingIt"
    assert "URL" in sw.HEADERS_FLEXINGIT and "Decision" not in sw.HEADERS_FLEXINGIT


def test_workflow():
    with io.open(os.path.join(ROOT, ".github", "workflows", "flexingit.yml"), encoding="utf-8") as fh:
        d = yaml.safe_load(fh)
    on = d.get("on") or d.get(True)
    assert "workflow_dispatch" in on and "schedule" not in on
    step = next(s for s in d["jobs"]["run"]["steps"] if s.get("run") == "python flexingit_hosted.py")
    assert set(step["env"]) >= {"GOOGLE_SERVICE_ACCOUNT_JSON", "FREELANCE_SPREADSHEET_ID", "NTFY_TOPIC"}
    assert "ANTHROPIC_API_KEY" not in step["env"]          # no scoring


def test_escaped_title_is_unescaped():
    escaped = page().replace(json.dumps(LD["title"]), json.dumps("Supply Chain Excellence &amp; Improvement Lead"))
    assert fi.parse_project(escaped, URL)["title"] == "Supply Chain Excellence & Improvement Lead"
