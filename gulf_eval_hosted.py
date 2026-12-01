"""
gulf_eval_hosted.py — Gulf PM Jobs (hosted / GitHub Actions version)
====================================================================
Replaces the old worldwide LinkedIn Global feed. Only searches GCC countries
(UAE, Saudi Arabia, Qatar, Bahrain, Oman, Kuwait), where the employer sponsors
the work visa as a matter of course and Indian hires are routine — so there's
no per-job "do they sponsor visas?" check like the worldwide feed needed.

Runs ONCE and exits. Triggered via workflow_dispatch (cron-job.org or manually).

Source:   LinkedIn (per-country location search, paginated)
Output:   Google Sheet (Apply / Maybe / Skip tabs, same columns as PM Eval)
Notify:   ntfy push notification after run

Required environment variables (set as GitHub Actions secrets):
  ANTHROPIC_API_KEY             — Claude API key
  GOOGLE_SERVICE_ACCOUNT_JSON   — full JSON contents of service account key
  GULF_SPREADSHEET_ID           — Google Sheet ID for this script's output
  NTFY_TOPIC                    — your ntfy topic name
Optional:
  TIME_RANGE                    — "week" (default) or "24h"
"""

import sys
import os
import re
import time
import random

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core_eval_hosted import (
    fetch_linkedin, evaluate_batch, JobCollector, LI_LIMITER, LI_SWEEP_RATE,
    print_token_report,
    GULF_FEATURE_NOTE, preflight_api_check,
    batch_stop_note, batch_stop_label,
)
from candidate_profile import load_candidate_profile
from decision_rules import decide
from sheets_writer import save_eval_jobs, load_seen_urls
from ntfy_notify import run_summary
from datetime import datetime

SPREADSHEET_ID = os.environ.get("GULF_SPREADSHEET_ID", "")
# Default 24h. Both feeds are on a twice-daily cron, and a 7-day window there would
# re-scrape the same week on every run — dedup discards it, but the LinkedIn
# requests are paid each time, which is what drove the throttling on 2026-11-02
# (295 of 1,366 requests refused, 281 minutes, zero new rows). Pass week explicitly
# for a manual backfill.
TIME_RANGE     = (os.environ.get("TIME_RANGE") or "24h").strip().lower()

# ─────────────────────────────────────────────
# SEARCHES
# ─────────────────────────────────────────────
# Searches are paginated, so one broad "Product Manager" search already pulls
# Senior/Group/Principal PM listings — extra keywords only for the two big
# markets, to catch titles LinkedIn's matching doesn't fold in.
GULF_SEARCHES = [
    ("United Arab Emirates", ["Product Manager", "Product Owner", "Head of Product"]),
    ("Saudi Arabia",         ["Product Manager", "Product Owner", "Head of Product"]),
    ("Qatar",                ["Product Manager"]),
    ("Bahrain",              ["Product Manager"]),
    ("Oman",                 ["Product Manager"]),
    ("Kuwait",               ["Product Manager"]),
]

# LinkedIn's location search leaks the odd remote/elsewhere listing, and card
# locations are sometimes just a city or metro ("Riyadh Region", "Doha
# Metropolitan Area") — so match countries AND major cities, on word boundaries
# ("oman" must not match "Romania").
_GULF_LOCATION = re.compile(
    r"\b("
    r"united arab emirates|uae|dubai|abu dhabi|sharjah|ajman|ras al khaimah|fujairah|al ain|"
    r"saudi arabia|ksa|riyadh|jeddah|jiddah|dammam|khobar|al khobar|dhahran|neom|mecca|makkah|medina|"
    r"qatar|doha|lusail|al rayyan|"
    r"bahrain|manama|"
    r"oman|muscat|"
    r"kuwait"
    r")\b",
    re.I,
)

def is_gulf_location(location: str) -> bool:
    return bool(_GULF_LOCATION.search(location or ""))

MAX_PER_COMPANY = 3   # per run — stops one big hirer flooding a week-long backfill

# ─────────────────────────────────────────────
# MANDATORY-ARABIC CHECK
# ─────────────────────────────────────────────
# Haiku doesn't reliably Skip on Arabic even when told to — in the first week
# run it wrote "Arabic fluency is required" as the reason and still said Maybe.
# Real JDs rarely say "required" either: they just list "Fluency in English and
# Arabic" under the requirements. So this checks the JD text directly and
# overrides a non-Skip decision — but only on positive evidence: Arabic as a
# spoken/written skill, AND either the line itself says required/must or it
# sits under a requirements-type heading. The first version defaulted to
# "mandatory" when it found no heading and matched any "language" mention,
# which wrongly skipped Apparel Group ("multi-language storefront (including
# Arabic/RTL)"), Tabby ("Arabic language skills" under a "Bonus points"
# heading the page split into "B" / "onus points") and Imploy ("Arabic
# Language Processing" under "Recommended Skills").
_SKILL_WORDS = (r"(fluen\w*|speak\w*|spoken|written|native|proficien\w*|bilingual|verbal"
                r"|communication skills?|language skills?|language proficiency)")
_ARABIC_SKILL = re.compile(rf"\barabic\b.*\b{_SKILL_WORDS}\b|\b{_SKILL_WORDS}\b.*\barabic\b", re.I)
_NOT_A_SPEAKING_SKILL = re.compile(
    r"language processing|\bnlp\b|\brtl\b|right[- ]to[- ]left|locali[sz]\w*|storefront", re.I)
_OPTIONAL = re.compile(
    r"\b(prefer\w*|plus|advantage\w*|desirable|nice[- ]to[- ]have|bonus|asset|beneficial|ideally|optional"
    r"|recommend\w*|not (required|mandatory|necessary))\b",
    re.I,
)
_REQUIRED_IN_LINE = re.compile(r"\b(must|mandatory|required|essential)\b", re.I)

# Headings are short lines; bullets usually aren't. Checked walking back from the Arabic line.
_OPTIONAL_HEADING = re.compile(
    r"\b(prefer\w*|plus|advantage\w*|desirable|nice[- ]to[- ]have|bonus|optional|recommend\w*)\b|onus points", re.I)
_REQUIRED_HEADING = re.compile(
    r"\b(requir\w*|qualif\w*|what you(’|')?ll need|what you will need|you will need|must[- ]haves?|profile"
    r"|looking for|about you|who you are|what you bring|ideal candidate|to be successful)\b"
    r"|^(key )?(skills|experience)\b", re.I)
_OTHER_SECTION_HEADING = re.compile(
    r"\b(responsibilit\w*|what you(’|')?ll do|what you will do|about the role|the role|about us"
    r"|benefits|what we offer|duties|accountabilit\w*)\b", re.I)

def mandatory_arabic_line(jd: str) -> str:
    """Returns the JD line making Arabic mandatory, or "" if there isn't one."""
    lines = [l.strip() for l in (jd or "").split("\n")]
    for i, line in enumerate(lines):
        if (not _ARABIC_SKILL.search(line) or _NOT_A_SPEAKING_SKILL.search(line)
                or _OPTIONAL.search(line)):
            continue
        if _REQUIRED_IN_LINE.search(line):
            return line
        for prev in reversed(lines[max(0, i - 25):i]):
            if len(prev) > 60:
                continue   # bullet text, not a heading
            if _OPTIONAL_HEADING.search(prev) or _OTHER_SECTION_HEADING.search(prev):
                break
            if _REQUIRED_HEADING.search(prev):
                return line
    return ""

def apply_arabic_override(jobs: list[dict]) -> int:
    overridden = 0
    for job in jobs:
        ev = job.get("evaluation", {})
        if ev.get("decision") == "Skip":
            continue
        line = mandatory_arabic_line(ev.get("jd", ""))
        if not line:
            continue
        print(f"  ↳ {ev['decision']} → Skip (Arabic required): {job.get('title', '')} @ {job.get('company', '')}")
        ev["decision"] = "Skip"
        ev["reason"]   = f'Arabic required — JD: "{line[:90]}"'
        ev["gap"]      = "Arabic fluency"
        overridden += 1
    return overridden

# ─────────────────────────────────────────────
# CLAUDE PROMPT
# ─────────────────────────────────────────────
# GULF_EVAL_PROMPT was deleted on 2026-10-27. It asked the model for the decision
# itself and carried all three causes of the 17.6% misclassification rate that the
# India feed was overhauled to fix: a hardcoded candidate profile ("9+ years", a short
# domain list) that drifted from the resume, a distribution quota (~20/35/45), and two
# "when in doubt pick Maybe" lines. This feed now extracts features with the shared
# prompt — which reads the profile from the CANDIDATE_PROFILE secret — and decides with
# the same pure rule engine. Its Gulf-only policy lives in GULF_FEATURE_NOTE and in the
# two categorical blockers nationals_only_or_localisation and mandatory_arabic.

# ─────────────────────────────────────────────
# FETCH
# ─────────────────────────────────────────────
def fetch_gulf_jobs(time_range: str, seen: set[str]) -> list[dict]:
    """Search each GCC country and return the new roles. Filtering, dedup and the
    per-company cap live in core's JobCollector, shared with the global feed —
    including collapsing a regional role posted in several countries under
    different ids (Stryker's META PM appeared in both Dubai and Riyadh)."""
    collector = JobCollector(
        seen_urls=seen,
        location_ok=is_gulf_location,
        max_per_company=MAX_PER_COMPANY,
        source="LinkedIn Gulf",
    )

    for country, keywords in GULF_SEARCHES:
        print(f"\n🌴 [{country}]")
        for kw in keywords:
            print(f"    [{kw}]", end=" ", flush=True)
            before = collector.counts["kept"]
            for job in fetch_linkedin(kw, time_range, location=country, paginate=True, limit=1000):
                collector.add(job, label=country)
            print(f"    → {collector.counts['kept'] - before} new")
    print(f"\n  Collected: {collector.summary()}")
    return collector.jobs

# ─────────────────────────────────────────────
# MAIN — single run, then exit
# ─────────────────────────────────────────────
def main() -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"\n{'='*55}")
    print(f"  GULF PM EVAL (HOSTED) — {TIME_RANGE}")
    print(f"  [{now}]")
    print(f"  Countries: {' · '.join(c for c, _ in GULF_SEARCHES)}")
    print(f"{'='*55}")

    if TIME_RANGE not in ("24h", "week"):
        print(f"  ERROR: TIME_RANGE must be '24h' or 'week', got {TIME_RANGE!r}. Exiting.")
        sys.exit(1)
    if not SPREADSHEET_ID:
        print("  ERROR: GULF_SPREADSHEET_ID env var not set. Exiting.")
        sys.exit(1)

    # Fail here, not 77 jobs in: without the profile every job is scored against
    # nothing. Never printed — this repo is public.
    try:
        load_candidate_profile()
        print("  Candidate profile: loaded from CANDIDATE_PROFILE")
    except Exception as e:
        print(f"  ERROR: {e}")
        sys.exit(1)

    # A dead key or an empty balance should cost seconds, not the 70-minute scrape
    # this feed does before its first evaluation call.
    try:
        preflight_api_check()
        print("  Anthropic API: reachable")
    except Exception as e:
        print(f"  ERROR: {e}")
        print("  Aborting before scraping — nothing to evaluate with.")
        sys.exit(1)

    # Only for a 7-day window. The 0.5 rate was measured on week sweeps — 907 requests
    # with 343 rate-limited — where the 429 penalties cost more than the pacing. A 24h
    # window is a fraction of that volume and sustained 1.0 fine: Global Visa's 24h runs
    # took ~40 minutes before this was applied unconditionally on 2026-10-14, and 1h32m+
    # after. Pacing every run for the worst case penalised the common one, and because
    # retarget() also lowers the ceiling, the limiter could no longer recover past 0.5.
    if TIME_RANGE == "week":
        LI_LIMITER.retarget(LI_SWEEP_RATE)

    # Dedup before evaluation — evaluating already-seen jobs burns Claude API tokens.
    try:
        seen = load_seen_urls(SPREADSHEET_ID)
        print(f"  Dedup: {len(seen)} known URL(s) loaded from Sheet")
    except Exception as e:
        print(f"  ERROR: could not load dedup state from Sheet ({e}).")
        print("  Aborting run rather than risk re-evaluating everything at full API cost.")
        sys.exit(1)

    all_jobs = fetch_gulf_jobs(TIME_RANGE, seen)

    print(f"\n{'='*55}")
    print(f"  Total: {len(all_jobs)} jobs  |  Evaluating with Claude AI...")
    print(f"{'='*55}\n")

    if not all_jobs:
        print("  Nothing new this run.")
        print(f"  Rate: {LI_LIMITER.summary()}")
        run_summary("Gulf PM Eval", 0, 0, 0)
        return

    evaluated_jobs, aborted = evaluate_batch(all_jobs, decider=decide,
                                             region_note=GULF_FEATURE_NOTE)

    if not evaluated_jobs:
        print("\n  No jobs were successfully evaluated this run — " + (
            f"LinkedIn blocked this runner ({LI_LIMITER.block_reason()}) and every job left "
            f"was a LinkedIn one." if aborted == "linkedin" else
            "the Claude API kept failing." if aborted == "api" else
            "the Claude API failed on every job."))
        run_summary("Gulf PM Eval — FAILED", 0, 0, 0)
        sys.exit(1)

    n_arabic = apply_arabic_override(evaluated_jobs)
    if n_arabic:
        print(f"  {n_arabic} job(s) moved to Skip — Arabic listed as a requirement in the JD")

    n_apply, n_maybe, n_skip = save_eval_jobs(SPREADSHEET_ID, evaluated_jobs)

    label = batch_stop_label("Gulf PM Eval", aborted)
    run_summary(label, n_apply, n_maybe, n_skip)

    print(f"\n{'='*55}")
    print(f"  Done. Apply: {n_apply}  Maybe: {n_maybe}  Skip: {n_skip}")
    print(f"  Rate: {LI_LIMITER.summary()}")
    print_token_report(len(evaluated_jobs))
    if aborted:
        print(f"  NOTE: {batch_stop_note(aborted)}")
    print(f"{'='*55}\n")

    if aborted:
        sys.exit(1)  # surface as a failed run in GitHub Actions even though partial results were saved

if __name__ == "__main__":
    main()
