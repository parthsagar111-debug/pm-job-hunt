"""
flexingit_hosted.py — daily FlexingIt project scrape, no scoring
================================================================
FlexingIt (flexingit.com) is an Indian marketplace for independent consultants:
multi-month projects for Indian companies, mostly in strategy, marketing, HR,
supply chain and finance. It publishes every live project in its sitemap with a
lastmod date (~7 new a day, measured 2026-11-26), and each project page carries a
schema.org JobPosting block plus Location / Capacity / Duration fields.

This feed lists them; it does not judge them. No Claude call, no profile.

Runs ONCE and exits. Triggered daily via workflow_dispatch from cron-job.org.

Source:   https://www.flexingit.com/sitemap.xml → each new /project/ page
Output:   "FlexingIt" tab of the Freelance Eval Google Sheet
Notify:   ntfy push on the shared NTFY_TOPIC, listing the new titles

Required environment variables (GitHub Actions secrets):
  GOOGLE_SERVICE_ACCOUNT_JSON, FREELANCE_SPREADSHEET_ID, NTFY_TOPIC
Optional:
  LOOKBACK_DAYS       sitemap lastmod window (default 3; dedup makes overlap free)
  FLEXINGIT_DRY_RUN   "1" → print instead of writing to the Sheet / sending ntfy
"""

import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from bs4 import BeautifulSoup
from curl_cffi import requests as cr

from sheets_writer import save_flexingit_projects, load_seen_urls, TAB_FLEXINGIT
from ntfy_notify import push

FEED_NAME      = "FlexingIt"
SPREADSHEET_ID = os.environ.get("FREELANCE_SPREADSHEET_ID", "")
LOOKBACK_DAYS  = int(os.environ.get("LOOKBACK_DAYS") or 3)
DRY_RUN        = os.environ.get("FLEXINGIT_DRY_RUN", "").strip() == "1"
SITEMAP_URL    = "https://www.flexingit.com/sitemap.xml"
REQUEST_GAP_S  = 1.5     # a polite pace; a day is ~10 requests, nowhere near any limit
MAX_PAGES      = 150     # safety cap per run (a 3-day window is ~25)
IST            = timezone(timedelta(hours=5, minutes=30))


def _get(url: str):
    """GET with two retries. Returns the response or None."""
    for attempt in range(3):
        try:
            r = cr.get(url, impersonate="chrome", timeout=25)
            if r.status_code == 200:
                return r
            print(f"  [flexingit] HTTP {r.status_code} for {url}")
            if r.status_code == 404:
                return None
        except Exception as e:
            print(f"  [flexingit] {type(e).__name__}: {e}")
        time.sleep(5 * (attempt + 1))
    return None

# ─────────────────────────────────────────────
# SITEMAP
# ─────────────────────────────────────────────
_URL_ENTRY = re.compile(r"<url>\s*<loc>\s*(.*?)\s*</loc>(?:\s*<lastmod>\s*(.*?)\s*</lastmod>)?", re.S)


def project_urls(sitemap_xml: str, since: str) -> list[tuple[str, str]]:
    """[(url, lastmod)] for /project/ entries with lastmod >= since (YYYY-MM-DD),
    newest first. Entries without a lastmod are skipped: they are the old,
    undated part of the sitemap."""
    out = [(u, m[:10]) for u, m in _URL_ENTRY.findall(sitemap_xml or "")
           if "/project/" in u and m and m[:10] >= since]
    return sorted(out, key=lambda x: x[1], reverse=True)

# ─────────────────────────────────────────────
# PROJECT PAGE
# ─────────────────────────────────────────────
def _job_posting(soup: BeautifulSoup) -> dict:
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            d = json.loads(s.get_text())
        except (ValueError, TypeError):
            continue
        if isinstance(d, dict) and d.get("@type") == "JobPosting":
            return d
    return {}


def _plain(text: str) -> str:
    """The JSON-LD description is HTML escaped twice ("&lt;p&gt;… &amp;amp;")."""
    s = html.unescape(html.unescape(text or ""))
    s = BeautifulSoup(s, "html.parser").get_text("\n", strip=True)
    return re.sub(r"\n{3,}", "\n\n", s)


def _field_after(lines: list[str], label: str, start: int = 0) -> tuple[str, int]:
    """Value on the line after the first `label` line at or after `start`."""
    for i in range(start, len(lines) - 1):
        if lines[i] == label:
            return lines[i + 1], i
    return "", -1


def parse_project(page_html: str, url: str) -> dict | None:
    """Fields for one project page, or None if it isn't a usable open project.

    The page also lists related projects below the main one, each with its own
    Location/Duration/Skill lines — so every text field is read from the FIRST
    "Skill Area/Function" block onward, which is always the main project."""
    soup = BeautifulSoup(page_html or "", "html.parser")
    jp   = _job_posting(soup)
    lines = soup.get_text("\n", strip=True).split("\n")
    text  = "\n".join(lines)
    if "project is closed" in text:
        return None

    # FlexingIt HTML-escapes the JSON-LD title ("Supply Chain Excellence &amp; …"),
    # which landed in the Sheet verbatim on the first run (2026-11-27).
    title = html.unescape(html.unescape(jp.get("title") or "")).strip()
    if not title and soup.title:
        title = soup.title.get_text(strip=True).replace(" | Flexing It®", "").strip()
    if not title:
        return None

    _, area_i = _field_after(lines, "Skill Area/Function")
    start = max(area_i, 0)
    location, loc_i = _field_after(lines, "Location", start)
    capacity, _     = _field_after(lines, "Capacity", start)
    duration, _     = _field_after(lines, "Duration", start)
    skills = lines[area_i + 1:loc_i] if 0 <= area_i < loc_i else []
    # De-duplicate while keeping order ("Change Management" can appear twice).
    skills = list(dict.fromkeys(s for s in skills if s))

    try:
        months = int(((jp.get("experienceRequirements") or {}).get("monthsOfExperience")) or 0)
    except (TypeError, ValueError):
        months = 0

    parts   = url.rstrip("/").split("/project/")[-1].split("/")
    category = parts[0].replace("-", " ").title() if parts else ""
    client   = parts[1].replace("-", " ") if len(parts) > 1 else ""
    client   = client[:1].upper() + client[1:]

    return {
        "url":        url.split("?")[0],
        "id":         jp.get("identifier", "") or (parts[2] if len(parts) > 2 else ""),
        "title":      title,
        "client":     client,
        "category":   category,
        "function":   skills[0] if skills else "",
        "skills":     ", ".join(skills[1:]),
        "location":   location,
        "capacity":   capacity,
        "duration":   duration,
        "experience": f"{months // 12}+ yrs" if months else "",
        "posted":     (jp.get("datePosted") or "")[:10],
        "apply_by":   (jp.get("validThrough") or "")[:10],
        "description": _plain(jp.get("description", "")),
    }

# ─────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────
def notify_text(projects: list[dict], limit: int = 10) -> str:
    lines = [f"• {p['title']} — {p['location'] or '?'}, {p['duration'] or '?'}" for p in projects[:limit]]
    if len(projects) > limit:
        lines.append(f"… and {len(projects) - limit} more")
    return "\n".join(lines)


def main() -> None:
    since = (datetime.now(IST) - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    print(f"\n{'='*60}\n  FLEXINGIT — projects updated since {since}"
          + ("  [DRY RUN]" if DRY_RUN else "") + f"\n{'='*60}")
    if not SPREADSHEET_ID and not DRY_RUN:
        print("  ERROR: FREELANCE_SPREADSHEET_ID env var not set."); sys.exit(1)

    seen: set[str] = set()
    if not DRY_RUN:
        try:
            seen = load_seen_urls(SPREADSHEET_ID, tabs=(TAB_FLEXINGIT,))
        except Exception as e:
            print(f"  ERROR: could not load dedup state from Sheet ({e})."); sys.exit(1)

    r = _get(SITEMAP_URL)
    if r is None:
        push(f"{FEED_NAME} — FAILED", "Couldn't fetch flexingit.com/sitemap.xml.", "high")
        sys.exit(1)
    entries = project_urls(r.text, since)
    new = [(u, m) for u, m in entries if u.split("?")[0] not in seen][:MAX_PAGES]
    print(f"  Sitemap: {len(entries)} project(s) updated since {since}, {len(new)} not in the Sheet")

    projects, closed, failed = [], 0, 0
    for u, _m in new:
        time.sleep(REQUEST_GAP_S)
        page = _get(u)
        if page is None:
            failed += 1
            continue
        p = parse_project(page.text, u)
        if p is None:
            closed += 1
            continue
        projects.append(p)
        print(f"  + {p['title']}  |  {p['location']}  |  {p['capacity']}  |  {p['duration']}")
    print(f"  Pages: {len(projects)} open, {closed} closed/unusable, {failed} failed")

    if DRY_RUN:
        out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "flexingit_dry_run.json")
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(projects, fh, indent=1, ensure_ascii=False)
        print(f"  Dry run: {len(projects)} project(s) in {out} — nothing written, no ntfy")
        return

    n = save_flexingit_projects(SPREADSHEET_ID, projects) if projects else 0
    if n:
        push(f"{FEED_NAME} — {n} new project(s)", notify_text(projects), "default")
    print(f"\n  Done. {n} new row(s) on the {TAB_FLEXINGIT} tab.")
    if failed and not projects and not closed:
        sys.exit(1)   # every page fetch failed: surface it as a red run


if __name__ == "__main__":
    main()
