"""
cos_eir_hosted.py — Chief of Staff / EIR / Founder's Office job feed (GitHub Actions)
=====================================================================================
Brought back on 2026-12-29 (the first version ran 3–27 Aug 2026). LinkedIn only, by
choice: Naukri, Hirist and IIMJobs are left out.

No AI evaluation. The candidate profile and the decision rules are written for PM
roles, so this is a plain deduped list of matching listings for manual review.

Runs once and exits. Triggered externally (cron-job.org) via workflow_dispatch.

Output:  the "Listings" tab of the COS_EIR_SPREADSHEET_ID sheet, JD in column H.
         Rows whose JD couldn't be fetched (LinkedIn throttling) are filled in by a
         later run.
Notify:  ntfy push with the count

Environment:
  GOOGLE_SERVICE_ACCOUNT_JSON  — service account key (the sheet is shared with it)
  COS_EIR_SPREADSHEET_ID       — the sheet
  NTFY_TOPIC                   — ntfy topic
  TIME_RANGE                   — "24h" (default, scheduled runs) or "week" (backfill)
"""

import os
import re
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core_eval_hosted import LI_LIMITER, fetch_jd_guest, fetch_linkedin, sort_newest_first
from sheets_writer import (
    TAB_LISTINGS, load_listings_missing_jd, load_seen_urls, save_listing_jobs,
    write_listing_jds,
)
from ntfy_notify import push

FEED_NAME      = "Chief of Staff / EIR"
SPREADSHEET_ID = os.environ.get("COS_EIR_SPREADSHEET_ID", "")
TIME_RANGE     = os.environ.get("TIME_RANGE", "").strip() or "24h"

# LinkedIn searches these as phrases. A 2026-12-29 probe over one week in India
# found 18 / 6 / 27 matching titles for them, overlapping, so roughly 40–50 unique.
SEARCH_KEYWORDS = [
    "Chief of Staff",
    "Entrepreneur in Residence",
    "Founder's Office",
]

# A keyword search returns plenty of unrelated titles (246 listings scanned for 18
# Chief of Staff hits), so keep only titles that name the role. "EIR" must stand
# alone, or it would match inside other words.
_TITLE_PATTERN = re.compile(
    r"chief[\s-]+of[\s-]+staff"
    r"|entrepreneurs?[\s-]+in[\s-]+residence"
    r"|founders?['’]?s?[\s-]+office"
    r"|(?<![a-z])eir(?![a-z])",
    re.I,
)

# "Founder's Office" pulls in a lot of internships (4 of 10 hits on 2026-12-29's
# first run). Like the PM feeds' junior-title rule, they're dropped.
_INTERN_PATTERN = re.compile(r"(?<![a-z])intern(ship)?s?(?![a-z])", re.I)

# Rows already in the sheet with an empty JD are filled at most this many per run,
# so a big backlog can't spend the whole LinkedIn budget at once.
MAX_JD_FILLS = 50

# JD fetches get their own LinkedIn backoff budget, separate from the searches'.
JD_BACKOFF_BUDGET_S = 20 * 60

# Same cap as the other feeds: one company can't fill the sheet.
MAX_PER_COMPANY = 2


def is_cos_role(title: str) -> bool:
    return bool(_TITLE_PATTERN.search(title or "")) and not _INTERN_PATTERN.search(title or "")


def _clean(url: str) -> str:
    return (url or "").split("?")[0].strip()


def collect(seen: set[str], time_range: str = TIME_RANGE) -> list[dict]:
    """New matching LinkedIn jobs across every keyword: deduped by URL and against
    the sheet, newest first, at most MAX_PER_COMPANY per company."""
    found: dict[str, dict] = {}
    for kw in SEARCH_KEYWORDS:
        if LI_LIMITER.is_blocked():
            print(f"  ⚠️  {LI_LIMITER.block_reason()} — skipping the remaining searches")
            break
        print(f"\n🔵 [LinkedIn] {kw}")
        # paginate: the first page alone held 3 of a day's 9 hits in the probe,
        # because most of each page is unrelated titles.
        for job in fetch_linkedin(kw, time_range=time_range, paginate=True,
                                  title_ok=is_cos_role):
            url = _clean(job.get("url", ""))
            if url and url not in seen and url not in found:
                found[url] = {**job, "source": "LinkedIn"}

    per_company: dict[str, int] = {}
    jobs = []
    for job in sort_newest_first(list(found.values())):
        co = (job.get("company") or "").lower().strip()
        if per_company.get(co, 0) >= MAX_PER_COMPANY:
            continue
        per_company[co] = per_company.get(co, 0) + 1
        jobs.append(job)
    return jobs


def fetch_jds(jobs: list[dict]) -> int:
    """Add "jd" to each job from LinkedIn's guest endpoint. Stops fetching once
    LinkedIn blocks the runner; those rows are saved without a JD and filled later.
    Returns how many JDs were fetched."""
    n = 0
    for job in jobs:
        if LI_LIMITER.is_blocked():
            break
        job["jd"] = fetch_jd_guest(job.get("job_id") or job.get("url", ""))
        n += bool(job["jd"])
    return n


def fill_missing_jds(skip_urls: set[str]) -> int:
    """Fill the JD column for rows saved earlier without one (including the
    2026-12-29 backfill, which ran before JDs were fetched). Returns cells filled."""
    try:
        missing = [(row, url) for row, url in load_listings_missing_jd(SPREADSHEET_ID)
                   if _clean(url) not in skip_urls]
    except Exception as e:
        print(f"  ⚠️  Couldn't read rows missing a JD ({e}) — skipping the fill")
        return 0
    if not missing:
        return 0
    print(f"\n  Filling JDs for {min(len(missing), MAX_JD_FILLS)} of {len(missing)} "
          f"earlier row(s) without one")
    found = {}
    for row, url in missing[:MAX_JD_FILLS]:
        if LI_LIMITER.is_blocked():
            break
        found[row] = fetch_jd_guest(url)
    return write_listing_jds(SPREADSHEET_ID, found)


def main() -> None:
    print(f"\n{'=' * 55}")
    print(f"  {FEED_NAME.upper()} FEED — {TIME_RANGE}  [{datetime.now():%Y-%m-%d %H:%M:%S}]")
    print(f"  LinkedIn only · no AI evaluation")
    print(f"{'=' * 55}")

    if TIME_RANGE not in ("24h", "week"):
        print(f"  ERROR: TIME_RANGE must be '24h' or 'week', got {TIME_RANGE!r}.")
        sys.exit(1)
    if not SPREADSHEET_ID:
        print("  ERROR: COS_EIR_SPREADSHEET_ID env var not set.")
        sys.exit(1)

    try:
        seen = load_seen_urls(SPREADSHEET_ID, tabs=(TAB_LISTINGS,))
    except Exception as e:
        # Writing blind would duplicate every row already in the sheet.
        print(f"  ERROR: could not load dedup state from the Sheet ({e}). Aborting.")
        push(f"{FEED_NAME} — FAILED", "Couldn't read the Sheet. Check that it's shared "
             "with the service account.", "high")
        sys.exit(1)

    jobs = collect(seen)
    blocked = LI_LIMITER.is_blocked()
    print(f"\n  {len(jobs)} new listing(s)")

    LI_LIMITER.start_phase(JD_BACKOFF_BUDGET_S, "JD phase")
    n_jd = fetch_jds(jobs) if jobs else 0
    if jobs:
        print(f"  JDs: {n_jd} of {len(jobs)} fetched")
    n_new = save_listing_jobs(SPREADSHEET_ID, jobs) if jobs else 0
    n_filled = fill_missing_jds({_clean(j.get("url", "")) for j in jobs})
    blocked = blocked or LI_LIMITER.is_blocked()

    if blocked and not n_new:
        push(f"{FEED_NAME} — LinkedIn blocked the runner",
             f"{LI_LIMITER.block_reason()}. No new listings saved; the next run retries.",
             "high")
        sys.exit(1)
    push(f"{FEED_NAME} — run complete",
         f"{n_new} new listing(s)." + (" LinkedIn throttled part of the run." if blocked else ""),
         "high" if n_new else "default")
    print(f"\n  Done. {n_new} new listing(s) written, {n_filled} earlier JD(s) filled.")


if __name__ == "__main__":
    main()
