"""
global_visa_hosted.py — Worldwide PM jobs that offer visa sponsorship
=====================================================================
Third feed, after pm_eval_hosted.py (India) and gulf_eval_hosted.py (GCC).
No Apply/Maybe/Skip fit evaluation: a job is kept only if its JD says the
employer sponsors/supports a visa. Relocation support alone does NOT count.

Countries: everywhere except India and the Gulf — those two are covered by the
other feeds. The US is split by state when a country search hits LinkedIn's
~1000-result pagination cap.

Runs ONCE and exits. Triggered via workflow_dispatch (cron-job.org or manually).

Source:   LinkedIn (per-country search + guest JD endpoint, no browser)
Output:   Google Sheet — "Listings" (YES / CONDITIONAL) and "No Sponsorship"
          (the rejected ones, with the quoted evidence); "Checked Jobs" (LinkedIn job IDs
          whose description was read and never mentions a visa, so later runs skip
          the download)
Notify:   ntfy push notification after run

Required environment variables (set as GitHub Actions secrets):
  ANTHROPIC_API_KEY             — Claude API key
  GOOGLE_SERVICE_ACCOUNT_JSON   — full JSON contents of service account key
  GLOBAL_VISA_SPREADSHEET_ID    — Google Sheet ID for this script's output
  NTFY_TOPIC                    — your ntfy topic name
Optional:
  TIME_RANGE                    — "24h" (default) or "week"
  WAIT_BUDGET_MIN               — minutes the whole run may spend waiting after
                                  LinkedIn rate limits (default 10)

Sizing, from the 2026-09-17 probe of one 24h window (see git history, branch
probe/global-visa): 2,575 product roles worldwide → 426 JDs mentioning visa
terms → 11 YES + 6 CONDITIONAL. Runtime ~2h15m, Haiku cost $0.75 when whole
JDs were sent; this version sends only the visa lines, so ~$0.08/run.
"""

import math
import os
import random
import re
import sys
import time
import urllib.parse
from collections import Counter
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import requests

from core_eval_hosted import (
    _li_get_with_retry, _parse_li_cards, _LI_TPR, _auth_headers, claude_structured,
    fetch_jd_guest, JobCollector, LI_LIMITER, LI_SWEEP_RATE, print_token_report,
    LI_MAX_EXTRA_PAGES, LI_MIN_NEW_PER_PAGE,
)
from gulf_eval_hosted import is_gulf_location
from sponsor_registry import SponsorRegistry
from sheets_writer import (save_visa_jobs, load_seen_urls, load_pending_jobs, save_pending_jobs,
                           TAB_LISTINGS, TAB_NO_SPONSOR, TAB_CHECKED, li_job_id,
                           load_checked_job_ids, save_checked_jobs)
from ntfy_notify import push

SPREADSHEET_ID = os.environ.get("GLOBAL_VISA_SPREADSHEET_ID", "")
# Default 24h. Both feeds are on a twice-daily cron, and a 7-day window there would
# re-scrape the same week on every run — dedup discards it, but the LinkedIn
# requests are paid each time, which is what drove the throttling on 2026-11-02
# (295 of 1,366 requests refused, 281 minutes, zero new rows). Pass week explicitly
# for a manual backfill.
TIME_RANGE     = (os.environ.get("TIME_RANGE") or "24h").strip().lower()
# Manual catch-up: skip the country search and spend the run on the Pending JDs queue.
# On a throttled day the search alone costs ~30-40 min of 429 backoff and adds 150-600
# new jobs, so a normal run never gets far into the queue. With no search, the whole
# JD budget goes to what's already queued.
PENDING_ONLY   = (os.environ.get("PENDING_ONLY") or "").strip().lower() in ("1", "true", "yes")
# Minutes the whole run, search and JD fetches together, may spend asleep after rate
# limits. On 2027-01-01 a run waited 83 of its 85 minutes to read 23 JDs. Past the
# budget it saves and exits, and the Pending JDs queue carries the rest over.
WAIT_BUDGET_MIN = (os.environ.get("WAIT_BUDGET_MIN") or "10").strip()
MAX_RUNTIME_S  = 5 * 3600   # GitHub's job cap is 6h — stop early and still save
T0             = time.time()

# ─────────────────────────────────────────────
# COUNTRIES — LinkedIn location names. India + GCC excluded (other feeds cover them).
# ─────────────────────────────────────────────
# Cut from 128 countries to these 10 on 2026-09-17, Parth's call, on the evidence
# of two full worldwide sweeps (the probe and the first live run): EVERY sponsoring
# role found came from the US, UK, Germany, Spain, Canada or Cyprus, and 82 of the
# 128 countries returned no product roles at all. The zero-yield countries kept
# here (Netherlands, Ireland, Singapore, Australia) do sponsor Indians readily —
# their listings just don't say so yet, and they're cheap to keep. Dropping the
# rest took a run from ~115 min to ~70 without losing a single hit.
COUNTRIES = [
    "United States",    # 909 roles/day, 5 hits — split by state below, it always hits the cap
    "United Kingdom",   # 129 roles/day, 2 hits
    "Germany",          #  72 roles/day, 1-2 hits
    "Canada",           #  61 roles/day, 1 hit in the probe
    "Spain",            #  43 roles/day, 1 hit in the probe
    "Netherlands",      #  38 roles/day, 0 JD hits — but the IND sponsor register covers it
    "Australia",        #  18 roles/day, 0 hits so far
    "Ireland",          #  29 roles/day, 0 hits so far
    "Cyprus",           # tiny market, but 1 hit in both runs
    # Added 2026-09-18, replacing Singapore (2 full sweeps, 0 hits, no sponsor register):
    "France",           #  71-81 roles/day — highest volume of the countries not yet covered
    "Poland",           #  42 roles/day — IT sector that relocates routinely
    "Sweden",           #  24 roles/day — employer-led permits, English-first workplaces
]

US_STATES = [
    "Alabama", "Alaska", "Arizona", "Arkansas", "California", "Colorado", "Connecticut", "Delaware",
    "District of Columbia", "Florida", "Georgia", "Hawaii", "Idaho", "Illinois", "Indiana", "Iowa",
    "Kansas", "Kentucky", "Louisiana", "Maine", "Maryland", "Massachusetts", "Michigan", "Minnesota",
    "Mississippi", "Missouri", "Montana", "Nebraska", "Nevada", "New Hampshire", "New Jersey",
    "New Mexico", "New York", "North Carolina", "North Dakota", "Ohio", "Oklahoma", "Oregon",
    "Pennsylvania", "Rhode Island", "South Carolina", "South Dakota", "Tennessee", "Texas", "Utah",
    "Vermont", "Virginia", "Washington", "West Virginia", "Wisconsin", "Wyoming",
]

CAP_NEAR = 950   # scanned ≥ this → LinkedIn's ~1000 ceiling probably truncated the results

_INDIA = re.compile(r"\b(india|bengaluru|bangalore|mumbai|delhi|new delhi|gurugram|gurgaon|noida|"
                    r"hyderabad|pune|chennai|kolkata|ahmedabad)\b", re.I)

# ─────────────────────────────────────────────
# TITLE FILTER — product roles only, no junior, no design/engineering-of-product titles
# ─────────────────────────────────────────────
# core.is_pm_role is deliberately not used: it also admits BDM / category /
# growth / strategy titles, which balloon this feed's JD-fetch volume.
_PRODUCT_TITLE = re.compile(
    r"\bproduct\b.*\b(manager|owner|lead|head|director|management|officer)\b"
    r"|\b(head|director|vp|vice president|chief)\b.*\bproduct\b"
    r"|\bcpo\b|\b(group|senior|principal|staff) pm\b", re.I)
_JUNIOR = re.compile(r"\b(associate product|apm|intern\w*|graduate|junior|entry[- ]level|trainee"
                     r"|working student|apprentice)\b", re.I)
# "Director of Product Design" slipped through the probe — it's a design role, not PM.
_NOT_PM = re.compile(r"\bproduct (design\w*|engineer\w*|market\w* (analyst|specialist)|support"
                     r"|develop(er|ment engineer)|architect|data scientist)\b"
                     r"|\b(ux|ui|graphic|industrial) design\w*\b", re.I)

def is_product_role(title: str) -> bool:
    return bool(_PRODUCT_TITLE.search(title)) and not _JUNIOR.search(title) and not _NOT_PM.search(title)

# ─────────────────────────────────────────────
# SEARCH
# ─────────────────────────────────────────────
def search(location: str, keyword: str = "Product Manager",
           time_range: str = "24h") -> tuple[list[dict], int, int, bool]:
    """Returns (PM-titled jobs, listings scanned, pages, complete). Paginates to
    LinkedIn's cap. complete=False means a page couldn't be fetched, so results after
    it are missing; what was read before it is still returned."""
    q = (f"keywords={urllib.parse.quote(keyword)}&location={urllib.parse.quote(location)}"
         f"&f_TPR={_LI_TPR.get(time_range, 'r86400')}&sortBy=DD")
    r = _li_get_with_retry("https://www.linkedin.com/jobs/search/?" + q)
    if r is None:
        return [], 0, 0, False
    hits, ids = _parse_li_cards(r.text)
    pages = 1
    complete = True
    # Was `while pages < 101`, the only feed not bounded by LI_MAX_EXTRA_PAGES. On
    # 2026-10-14 that let Canada take 49 pages and Germany 40, against a cap of 25
    # everywhere else. Two bounds now: the shared page cap, and an early exit once a
    # page stops paying for itself.
    while pages <= LI_MAX_EXTRA_PAGES:
        r = _li_get_with_retry("https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
                               f"?{q}&start={len(ids)}")
        if r is None:
            complete = False
            break
        page_hits, page_ids = _parse_li_cards(r.text)
        new = page_ids - ids
        if not new:
            break
        ids |= page_ids
        hits.extend(page_hits)
        pages += 1
        if len(new) < LI_MIN_NEW_PER_PAGE:
            break
    return hits, len(ids), pages, complete


# How far each country's search got.
SEARCHED, PARTIAL, REFUSED, NOT_REACHED = "searched", "partial", "refused", "not reached"


def coverage_lines(coverage: dict[str, str]) -> list[str]:
    """One summary line per kind of gap in the country sweep."""
    done  = sum(v == SEARCHED for v in coverage.values())
    lines = [f"Countries fully searched: {done} of {len(coverage)}"]
    for status, label in ((PARTIAL, "Only partially searched"),
                          (REFUSED, "Tried, but no results page could be read"),
                          (NOT_REACHED, "Never reached")):
        names = [c for c, v in coverage.items() if v == status]
        if names:
            lines.append(f"{label}: {', '.join(names)}")
    return lines


def collect_jobs(seen: set[str], coverage: dict[str, str] | None = None) -> list[dict]:
    """One search per country (US by state if it hits the cap), keeping new product
    roles outside India/the Gulf. A role posted in several cities is kept once, with
    the other locations appended — Anthropic's PM Growth showed up in 3 US cities.

    `coverage`, if given, is filled with how far each country's search got."""
    coverage = {} if coverage is None else coverage
    coverage.update({c: NOT_REACHED for c in COUNTRIES})
    collector = JobCollector(
        seen_urls=seen,
        location_ok=lambda loc: not (_INDIA.search(loc) or is_gulf_location(loc)),
        title_ok=is_product_role,
        source="LinkedIn Global",
    )

    def run(label, location):
        hits, scanned, pages, complete = search(location, time_range=TIME_RANGE)
        before = collector.counts["kept"]
        for j in hits:
            collector.add(j, label=label)
        print(f"  {label:<34} scanned {scanned:>4} / {pages:>3} pages "
              f"→ +{collector.counts['kept'] - before}"
              + ("   ⚠️ near LinkedIn's 1000 cap" if scanned >= CAP_NEAR else ""), flush=True)
        return scanned, (SEARCHED if complete else PARTIAL if pages else REFUSED)

    for country in COUNTRIES:
        if time.time() - T0 > MAX_RUNTIME_S * 0.5:
            print(f"  ⏱ half the runtime budget used — stopping the country sweep at {country}", flush=True)
            break
        if LI_LIMITER.is_blocked():
            print(f"  ⚠️  Stopping the country sweep at {country} ({LI_LIMITER.block_reason()})", flush=True)
            break
        scanned, coverage[country] = run(country, country)
        if country == "United States" and scanned >= CAP_NEAR:
            print("  United States hit the cap — splitting by state", flush=True)
            coverage[country] = SEARCHED      # the states decide it from here
            for st in US_STATES:
                if LI_LIMITER.is_blocked():
                    coverage[country] = PARTIAL
                    break
                if run(f"US / {st}", f"{st}, United States")[1] != SEARCHED:
                    coverage[country] = PARTIAL

    # Adzuna was trialled here 2026-09-18 and removed the same day, Parth's call.
    # It added ~530 jobs a run for 16 seconds of API time, but produced zero
    # confirmed sponsors: its API returns a ~200-char description, so it can't show
    # what this feed looks for. Its only real contribution was feeding the UK/NL
    # licence lookup, which wasn't worth a second source and two more secrets.
    print(f"\n  Collected: {collector.summary()}")
    return collector.jobs

# ─────────────────────────────────────────────
# PENDING QUEUE — jobs whose JD LinkedIn wouldn't serve
# ─────────────────────────────────────────────
# A job only goes on the queue when its JD fetch failed BECAUSE of throttling (a
# give-up on 429s, or the circuit breaker already open). A plain miss — 404 for a
# pulled posting, a page with no description block — is a real answer and isn't
# retried. And the queue is bounded both ways, so a posting that's gone quiet
# can't ride along forever.
#
# The search and the JD fetches share one wait budget (WAIT_BUDGET_MIN), so on a
# throttled day the search can use all of it and leave every JD to the queue. A
# pending-only run skips the search and spends the budget on the queue instead.
# An attempt is only counted when a fetch was actually tried: on 2027-01-01 a blocked
# run charged 121 jobs an attempt without ever requesting them.
PENDING_MAX_ATTEMPTS = 4      # fetch tried and deferred this many times → drop it
PENDING_MAX_AGE_DAYS = 7      # first deferred longer ago than this → drop it


def merge_pending(found: list[dict], pending: list[dict], seen: set[str]) -> list[dict]:
    """Queued jobs first (they're older), then this run's finds. A queued job that's
    already in the Sheet or was found again by this run's search is not duplicated —
    but it keeps its attempt count and first-deferred date if it's re-found."""
    by_url = {j["url"]: j for j in found}
    first  = []
    for p in pending:
        url = p.get("url", "")
        if not url or url in seen:
            continue
        if url in by_url:
            by_url[url].setdefault("deferred", p.get("deferred", ""))
            by_url[url].setdefault("attempts", p.get("attempts", 0))
            continue
        first.append(p)
        by_url[url] = p        # also guards against the queue holding a URL twice
    return first + found


def prune_pending(jobs: list[dict], today: datetime) -> tuple[list[dict], int]:
    """(jobs still worth retrying, how many were dropped as too old / too tried)."""
    keep, dropped = [], 0
    for j in jobs:
        try:
            age = (today - datetime.strptime(j.get("deferred", ""), "%Y-%m-%d")).days
        except ValueError:
            age = 0
        if j.get("attempts", 0) >= PENDING_MAX_ATTEMPTS or age > PENDING_MAX_AGE_DAYS:
            dropped += 1
        else:
            keep.append(j)
    return keep, dropped


# Below this share of attempted JDs actually read, a deferring run counts as blocked
# even without a give-up streak. 19 Nov 10:12 read 13 of 615 (2%) — useless, should
# be red. 19 Nov 12:42 read 340 of 695 (49%) and queued the rest — a slow run that
# did its job, which the first version of this check marked failed anyway.
MIN_READ_SHARE = 0.10


def run_outcome(jd_ok: int, attempted: int, n_deferred: int, hard_blocked: bool,
                search_cut: bool = False) -> str:
    """"blocked" (exit 1), "partial" (throttled, queued the rest, still green) or "ok".

    Only a real block fails the run: LinkedIn refusing outright (the give-up streak),
    or a run that deferred work and read almost nothing. Running out of backoff
    budget on its own is not a failure — the queue exists to carry the rest over.
    search_cut: rate limits stopped the country sweep early, so even a run with nothing
    left to read isn't "ok".
    """
    if hard_blocked:
        return "blocked"
    if n_deferred:
        return "blocked" if jd_ok < MIN_READ_SHARE * attempted else "partial"
    return "partial" if search_cut else "ok"


def skip_checked(jobs: list[dict], checked: set[str]) -> tuple[list[dict], int]:
    """Drop jobs whose description was already read and had no visa terms. Returns
    (jobs still to fetch, unique job IDs skipped)."""
    keep, skipped = [], set()
    for j in jobs:
        jid = li_job_id(j)
        if jid and jid in checked:
            skipped.add(jid)
        else:
            keep.append(j)
    return keep, len(skipped)


def queue_untouched(job: dict, today: datetime) -> dict:
    """Queue a job this run never tried to fetch. Its attempt count stays as it was;
    the first-deferred date still starts the PENDING_MAX_AGE_DAYS clock."""
    if not job.get("deferred"):
        job["deferred"] = today.strftime("%Y-%m-%d")
    job["attempts"] = job.get("attempts", 0)
    return job


def defer(job: dict, today: datetime) -> dict:
    """Queue a job whose JD fetch was tried and refused: that costs one attempt."""
    queue_untouched(job, today)["attempts"] += 1
    return job


def wait_budget_s(minutes: str) -> float:
    """WAIT_BUDGET_MIN in seconds. Raises ValueError unless it's a number ≥ 0."""
    value = float(minutes)
    if not (math.isfinite(value) and value >= 0):
        raise ValueError(minutes)
    return value * 60

# JD fetch lives in core as fetch_jd_guest() — all three feeds share it now.

# "relocation" is deliberately absent: relocation alone doesn't qualify, so a JD
# that only offers relocation never reaches Claude.
_VISA_TERMS = re.compile(r"\b(visas?|sponsor\w*|work permits?|immigration|h-?1b|blue card|"
                         r"skilled worker|work authori[sz]ation|right to work|employment pass|"
                         r"green card)\b", re.I)

EXCERPT_CONTEXT_LINES = 2
EXCERPT_MAX_CHARS     = 3000

def visa_excerpt(jd: str) -> str:
    """The visa-relevant lines plus a little context — this is all Claude sees.
    The probe sent whole JDs and cost $0.75/run; excerpts cut that ~10x."""
    lines = [l.strip() for l in jd.split("\n")]
    wanted = set()
    for i, line in enumerate(lines):
        if _VISA_TERMS.search(line):
            wanted.update(range(max(0, i - EXCERPT_CONTEXT_LINES),
                                min(len(lines), i + EXCERPT_CONTEXT_LINES + 1)))
    if not wanted:
        return ""
    out, prev = [], None
    for i in sorted(wanted):
        if prev is not None and i > prev + 1:
            out.append("[...]")
        if lines[i]:
            out.append(lines[i])
        prev = i
    return "\n".join(out)[:EXCERPT_MAX_CHARS]

# ─────────────────────────────────────────────
# CLAUDE CLASSIFIER — visa support only, no fit judgment
# ─────────────────────────────────────────────
CLASSIFY_PROMPT = """You check job listings for one thing only: does the employer offer VISA sponsorship / visa support for this role?

You are shown only the visa-related lines of the job description, so ignore anything else about the role.

Answer YES only if the text states the employer sponsors, provides, supports or assists with a visa,
work permit, or immigration for this role (e.g. "visa sponsorship available", "we sponsor visas",
"relocation and visa support provided", "we will support your work permit application").
Answer CONDITIONAL if visa sponsorship is described as possible but not guaranteed
(e.g. "visa sponsorship may be available", "considered case by case", "sponsorship limited to certain roles").
Answer NO for everything else, including:
- no sponsorship / must already have the right to work / will not sponsor / citizens or green card holders only
- relocation support WITHOUT any visa or work-permit support mentioned (relocation alone is NO)
- "Visa" as a card brand, "sponsor" meaning retirement plans, events, or security clearance
- visa not really addressed

Record your answer with the record_visa tool: visa (YES / CONDITIONAL / NO) and
evidence (the shortest exact quote from the text supporting the answer, or "None")."""

VISA_TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "visa":     {"type": "string", "enum": ["YES", "CONDITIONAL", "NO"],
                     "description": "Does the employer offer visa sponsorship for this role?"},
        "evidence": {"type": "string",
                     "description": "Shortest exact quote supporting the answer, or 'None'."},
    },
    "required": ["visa", "evidence"],
}


def classify(job: dict, excerpt: str) -> tuple[str, str]:
    """Returns (YES|CONDITIONAL|NO|ERROR, evidence). ERROR is never written to the
    Sheet, so the job is retried on the next run rather than silently dropped."""
    context = (f"Job Title: {job['title']}\nCompany: {job['company']}\n"
               f"Location: {job['location']}\n\nVisa-related lines from the job description:\n{excerpt}")
    last_err = ""
    for attempt in range(3):
        try:
            payload, _usage = claude_structured(
                CLASSIFY_PROMPT + "\n\n" + context,
                tool_name="record_visa",
                tool_description="Record whether this listing offers visa sponsorship.",
                input_schema=VISA_TOOL_SCHEMA,
                max_tokens=200,
            )
            return payload["visa"], payload["evidence"]
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            time.sleep(5 * (attempt + 1))
    print(f"    ⚠️  classify failed: {last_err}")
    return "ERROR", last_err

# ─────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────
def main() -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"\n{'='*60}")
    print(f"  GLOBAL VISA PM FEED — {'pending queue only' if PENDING_ONLY else TIME_RANGE}")
    print(f"  [{now}]  {len(COUNTRIES)} countries, India + Gulf excluded")
    print(f"{'='*60}")

    if TIME_RANGE not in ("24h", "week"):
        print(f"  ERROR: TIME_RANGE must be '24h' or 'week', got {TIME_RANGE!r}. Exiting.")
        sys.exit(1)
    try:
        budget_s = wait_budget_s(WAIT_BUDGET_MIN)
    except ValueError:
        print(f"  ERROR: WAIT_BUDGET_MIN must be a number of minutes, 0 or more, got {WAIT_BUDGET_MIN!r}. Exiting.")
        sys.exit(1)
    if not SPREADSHEET_ID:
        print("  ERROR: GLOBAL_VISA_SPREADSHEET_ID env var not set. Exiting.")
        sys.exit(1)
    _auth_headers()   # fail fast if there is no usable credential (key or federation)

    # Only for a 7-day window. The 0.5 rate was measured on week sweeps — 907 requests
    # with 343 rate-limited — where the 429 penalties cost more than the pacing. A 24h
    # window is a fraction of that volume and sustained 1.0 fine: Global Visa's 24h runs
    # took ~40 minutes before this was applied unconditionally on 2026-10-14, and 1h32m+
    # after. Pacing every run for the worst case penalised the common one, and because
    # retarget() also lowers the ceiling, the limiter could no longer recover past 0.5.
    if TIME_RANGE == "week":
        LI_LIMITER.retarget(LI_SWEEP_RATE)
    LI_LIMITER.set_run_budget(budget_s)

    try:
        # Both tabs: a job already logged as "no sponsorship" shouldn't be
        # re-fetched and re-classified every day for the same answer.
        seen = load_seen_urls(SPREADSHEET_ID, tabs=(TAB_LISTINGS, TAB_NO_SPONSOR))
        print(f"  Dedup: {len(seen)} known URL(s) loaded from Sheet")
    except Exception as e:
        print(f"  ERROR: could not load dedup state from Sheet ({e}). Aborting.")
        sys.exit(1)

    # A failed read must not wipe the queue: pending_loaded=False makes the save at the
    # end append instead of rewrite.
    try:
        pending = load_pending_jobs(SPREADSHEET_ID)
        pending_loaded = True
    except Exception as e:
        print(f"  [sheets] Warning: couldn't read the Pending JDs tab ({e}) — continuing without it")
        pending, pending_loaded = [], False

    # Not fatal: without it the run just downloads silent JDs again, as before.
    try:
        checked = load_checked_job_ids(SPREADSHEET_ID)
        print(f"  {TAB_CHECKED}: {len(checked)} job ID(s) already read with no visa mention")
    except Exception as e:
        print(f"  [sheets] Warning: couldn't read the {TAB_CHECKED} tab ({e}) — continuing without it")
        checked = set()

    coverage: dict[str, str] = {}      # stays empty when there is no search
    if PENDING_ONLY:
        print("\n  [1/2] PENDING_ONLY — skipping the country search; working the queue only")
        if not pending:
            print("  Pending JDs queue is empty" + ("" if pending_loaded else " (or couldn't be read)")
                  + " — nothing to do.")
            return
        found = []
    else:
        print("\n  [1/2] Searching LinkedIn per country...")
        found = collect_jobs(seen, coverage)
        print(f"\n  {len(found)} new product role(s) after {(time.time()-T0)/60:.0f} min of searching")
    jobs = merge_pending(found, pending, seen)
    n_from_queue = len(jobs) - len(found)
    if pending:
        print(f"  + {n_from_queue} job(s) carried over from the Pending JDs queue "
              f"({len(pending) - n_from_queue} of the {len(pending)} queued already handled)")
    jobs, n_skipped_checked = skip_checked(jobs, checked)
    if n_skipped_checked:
        print(f"  {TAB_CHECKED}: skipping {n_skipped_checked} job(s) whose description was "
              f"already read (no visa mention)")

    print("\n  [2/2] Fetching JDs and checking visa support...")
    keepers, rejected, counts = [], [], Counter()
    registry = SponsorRegistry()
    today    = datetime.now()
    deferred:  list[dict] = []    # fetch tried and refused → costs an attempt
    untouched: list[dict] = []    # never tried → attempt count unchanged
    silent:   list[dict] = []     # read OK, no visa terms → Checked Jobs
    jd_ok = jd_fail = 0
    for i, job in enumerate(jobs, 1):
        if time.time() - T0 > MAX_RUNTIME_S:
            untouched = [queue_untouched(j, today) for j in jobs[i-1:]]
            print(f"  ⏱ runtime limit reached at {i}/{len(jobs)} — saving what's done; "
                  f"the other {len(jobs) - i + 1} go on the Pending JDs queue.", flush=True)
            break
        if LI_LIMITER.is_blocked():
            untouched = [queue_untouched(j, today) for j in jobs[i-1:]]
            print(f"  ⚠️  Stopping JD fetches at {i}/{len(jobs)} ({LI_LIMITER.block_reason()}); "
                  f"the other {len(jobs) - i + 1} go on the Pending JDs queue.", flush=True)
            break
        giveups_before = LI_LIMITER.giveups
        jd = fetch_jd_guest(job["job_id"])
        if len(jd) < 100:
            # Refused (give-up on 429s, or the breaker tripped on this very fetch) →
            # retry later. Anything else — 404, no description block — is an answer.
            if LI_LIMITER.giveups > giveups_before or LI_LIMITER.is_blocked():
                deferred.append(defer(job, today))
            else:
                jd_fail += 1
            continue
        jd_ok += 1
        excerpt = visa_excerpt(jd)
        if not excerpt:
            counts["no visa terms"] += 1
            silent.append(job)
            # The JD says nothing about visas — but if the employer holds a UK/NL
            # sponsor licence, that's exactly the case the registers exist for, and
            # the job is worth surfacing. Recorded as NOT STATED so the Visa column
            # never implies an offer that wasn't made.
            licence = registry.lookup(job.get("company", ""), job.get("location", ""))
            if licence:
                job["visa_verdict"]   = "NOT STATED"
                job["visa_evidence"]  = ""
                job["sponsor_licence"] = licence
                rejected.append(job)
                counts["licensed sponsor, JD silent"] += 1
            continue
        verdict, evidence = classify(job, excerpt)
        counts[verdict] += 1
        job["visa_verdict"]   = verdict
        job["visa_evidence"]  = evidence
        job["sponsor_licence"] = registry.lookup(job.get("company", ""), job.get("location", ""))
        if verdict in ("YES", "CONDITIONAL"):
            job["jd"] = jd
            keepers.append(job)
            print(f"  [{i}/{len(jobs)}] ✅ {verdict}: {job['title']} @ {job['company']} "
                  f"({job['location']}) — {evidence[:110]}", flush=True)
        elif verdict == "NO":
            # Logged to the "No Sponsorship" tab: these JDs DID mention a visa term,
            # so the evidence quote shows what Claude read it as — usually an explicit
            # refusal. ERROR is left out: it means we never got an answer, so the job
            # must stay un-recorded and be retried next run.
            rejected.append(job)
        if i % 200 == 0:
            print(f"  … {i}/{len(jobs)} JDs done, {len(keepers)} sponsoring so far", flush=True)

    n_licensed = sum(1 for j in keepers + rejected if j.get("sponsor_licence"))
    print(f"\n  Rate: {LI_LIMITER.summary()}")
    print(f"  LinkedIn requests (retries included): "
          f"{LI_LIMITER.by_kind['search']} search, {LI_LIMITER.by_kind['description']} description"
          + (f", {LI_LIMITER.by_kind['other']} other" if LI_LIMITER.by_kind['other'] else ""))
    print(f"  {TAB_CHECKED}: {n_skipped_checked} description download(s) prevented, "
          f"{len(silent)} new job(s) with no visa mention")
    print(f"  Sponsor registers: {n_licensed} job(s) at a licensed UK/NL sponsor, "
          f"{counts['licensed sponsor, JD silent']} of them with a JD that never mentions visas"
          + (f" | {'; '.join(registry.errors)}" if registry.errors else ""))
    print(f"  JDs: {jd_ok} fetched, {jd_fail} failed  |  "
          f"visa lines found: {sum(counts[k] for k in ('YES','CONDITIONAL','NO','ERROR'))}  |  "
          f"YES {counts['YES']}  CONDITIONAL {counts['CONDITIONAL']}  NO {counts['NO']}  "
          f"ERROR {counts['ERROR']}")
    print(f"  Not read: {len(deferred)} tried and deferred (one attempt used each), "
          f"{len(untouched)} queued untouched")
    print(f"  Waiting on rate limits: {LI_LIMITER.backoff_s/60:.1f} of {budget_s/60:g} min budget used"
          + (f" — stopped early: {LI_LIMITER.block_reason()}" if LI_LIMITER.is_blocked() else ""))
    for line in coverage_lines(coverage) if coverage else ():
        print(f"  {line}")
    print_token_report(jd_ok)

    n_new, n_no = ((0, 0) if not (keepers or rejected)
                   else save_visa_jobs(SPREADSHEET_ID, keepers, rejected))

    if silent:
        try:
            save_checked_jobs(SPREADSHEET_ID, silent, today)
        except Exception as e:
            print(f"  [sheets] Warning: couldn't save {len(silent)} job(s) to {TAB_CHECKED} ({e}) — "
                  f"their descriptions will be downloaded again next time")

    # Rewrite the queue: everything loaded from it was either handled above or is in
    # `deferred` (attempts+1) or `untouched` (attempts unchanged). Skipped entirely when there was no queue and
    # nothing to add, so a healthy run costs no extra Sheets writes.
    # Tried jobs go to the back: the next run starts from the front, so otherwise a few
    # blocked runs would spend all their attempts on the same jobs and drop them.
    queue, n_dropped = prune_pending(untouched + deferred, today)
    if n_dropped:
        print(f"  Pending JDs: dropped {n_dropped} job(s) tried {PENDING_MAX_ATTEMPTS}+ times "
              f"or queued for over {PENDING_MAX_AGE_DAYS} days")
    if pending or queue:
        try:
            n_q = save_pending_jobs(SPREADSHEET_ID, queue, replace=pending_loaded)
            print(f"  Pending JDs: {n_q} job(s) queued for the next run")
        except Exception as e:
            print(f"  [sheets] ERROR: couldn't save the Pending JDs queue ({e}) — "
                  f"{len(queue)} queued job(s) will be lost")

    n_unread = len(deferred) + len(untouched)
    outcome = run_outcome(jd_ok, jd_ok + jd_fail + n_unread, n_unread, LI_LIMITER.hard_blocked,
                          search_cut=LI_LIMITER.is_blocked()
                          and any(v != SEARCHED for v in coverage.values()))
    n_yes  = sum(1 for j in keepers if j["visa_verdict"] == "YES")
    n_cond = len(keepers) - n_yes
    if outcome == "blocked":
        push("Global Visa PM — LinkedIn blocked the runner",
             f"{n_new} new listing(s): {n_yes} sponsor, {n_cond} maybe.\n"
             f"Only {jd_ok} of {len(jobs)} JDs read; {len(queue)} queued for the next run.",
             "high")
    elif outcome == "partial":
        push("Global Visa PM — run complete (throttled)",
             f"{n_new} new listing(s): {n_yes} sponsor, {n_cond} maybe.\n"
             f"{jd_ok} of {len(jobs)} JDs read; {len(queue)} queued for the next run.",
             "high" if n_new else "default")
    else:
        push("Global Visa PM — run complete",
             f"{n_new} new listing(s): {n_yes} sponsor, {n_cond} maybe\nCheck your Google Sheet for details.",
             "high" if n_new else "default")

    print(f"\n{'='*60}")
    print(f"  Done in {(time.time()-T0)/60:.0f} min. New rows: {n_new} "
          f"({n_yes} YES, {n_cond} CONDITIONAL)")
    if outcome == "blocked":
        print(f"  NOTE: LinkedIn blocked this runner — {jd_ok} of {len(jobs)} JDs read, "
              f"{len(queue)} queued for the next run. Marking the run failed.")
    elif outcome == "partial":
        print(f"  NOTE: throttled — {jd_ok} of {len(jobs)} JDs read, {len(queue)} queued "
              f"for the next run.")
    print(f"{'='*60}\n")

    if outcome == "blocked":
        sys.exit(1)   # results above are saved; this only stops a blocked run looking green

if __name__ == "__main__":
    main()
