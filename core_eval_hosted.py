"""
core_eval_hosted.py — scraping + Claude eval engine (hosted/GitHub Actions version)
=====================================================================================
Sources: the SOURCES registry below — not restated here, because a hand-written
         copy of that list went stale twice (see the banner in pm_eval_hosted.py).
Output:  Google Sheets (Apply / Maybe / Skip tabs)
Notify:  ntfy push notification after each run

Differences from local core_eval.py:
- No openpyxl / Excel output
- No plyer desktop notifications
- Expanded LinkedIn keyword list (Associate PM → VP of Product)
- LinkedIn JD via the logged-out guest endpoint (no browser)
- Selenium stays for Naukri, and for the IIMJobs/Hirist job LISTS; their JDs come
  from the Info Edge API (see fetch_jd_infoedge)
"""

import random
import re
from collections import Counter
from typing import Callable
import requests
import urllib.parse
import time
import os
import sys

# curl_cffi for LinkedIn search page fetches (TLS fingerprint)
try:
    from curl_cffi import requests as curl_requests
    _LI_GET = lambda url, **kw: curl_requests.get(url, impersonate="chrome", **kw)
except ImportError:
    _LI_GET = requests.get

# Windows console can't print emoji with the default codepage — force UTF-8
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from bs4 import BeautifulSoup
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from webdriver_manager.chrome import ChromeDriverManager

# ─────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────
TOP_N                  = 100
SEARCH_KEYWORD         = "Product Manager"
SEARCH_LOCATION        = "India"
BASE_DIR               = os.path.dirname(os.path.abspath(__file__))
CHECK_INTERVAL_MINUTES = 30   # unused on hosted but kept for import compat

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

# ─────────────────────────────────────────────
# PM ROLE FILTER
# ─────────────────────────────────────────────
PM_KEYWORDS = [
    "product manager", "product management",
    "senior pm", "associate pm", "apm", "group pm", "principal pm",
    "staff pm", "lead pm", "director of product", "vp of product",
    "head of product", "chief product", "product lead", "product owner",
    "growth pm", "technical pm", "platform pm", " pm -", " pm,", " pm ", "(pm)",
    "d2c manager", "growth manager", "head of growth", "growth marketing",
    "head of e-commerce", "ecommerce manager", "e-commerce manager",
    "category manager", "category head",
    "business development manager", "bdm",
    "product marketing manager", "pmm",
    "strategy manager", "head of strategy",
]

def is_pm_role(title: str) -> bool:
    """The ORIGINAL substring gate. Still used by _parse_li_cards, so the Gulf and
    Global feeds keep exactly the behaviour they were tuned against — Parth's call
    when the PM Eval gate was tightened. Do not narrow this one."""
    t = title.lower().strip()
    if any(kw in t for kw in PM_KEYWORDS): return True
    if t.startswith(("pm ", "pm-", "pm,", "pmm ", "bdm ")): return True
    if t in ("pm", "pmm", "bdm"): return True
    return False


# ── PM Eval only: word boundaries, and no sales/category titles.
# The substring version above matches "apm" inside ordinary words and admitted
# BDM/category roles that are not product jobs at all — each one cost a JD fetch
# and an API call before being thrown away. Junior titles still pass: decide()
# rule 4 skips them, so they stay visible as Skip rows rather than vanishing.
PM_EVAL_TITLE_KEYWORDS = [
    "product manager", "product management", "product owner", "product lead",
    "product head", "head of product", "chief product", "director of product",
    "vp of product", "product growth", "product strategy",
    "senior pm", "associate pm", "apm", "group pm", "principal pm",
    "staff pm", "lead pm", "growth pm", "technical pm", "platform pm", "pm",
]

# Every keyword here names a PRODUCT role. The list used to carry "growth manager",
# "head of growth", "growth marketing", "d2c manager", "strategy manager", "head of
# strategy", "ecommerce manager", "pmm" and "product marketing manager" as well, on
# the theory that the classifier would reject them — and it did, correctly, with
# is_pm_role=false. But they still cost a JD fetch and an API call each, and one of
# them reached Maybe when a later rule second-guessed that rejection ("Growth Manager
# @ FRND", core, fit 72). Across 1,705 classified jobs, dropping them removes 15 rows,
# all 15 of which the model had already called non-PM, and none of which was an Apply.
# "product growth"/"product strategy" stay so "Product Growth Manager" (Apply, fit 92)
# is still collected.
#
# Dropped earlier, for the same reason: "business development manager", "bdm",
# "category manager", "category head" — sales and merchandising titles.
_PM_EVAL_TITLE_RE = re.compile(
    r"(?<![a-z])(" + "|".join(re.escape(kw) for kw in PM_EVAL_TITLE_KEYWORDS) + r")(?![a-z])",
    re.I,
)

def is_pm_eval_role(title: str) -> bool:
    """Word-boundary title gate for the India PM Eval feed only."""
    return bool(_PM_EVAL_TITLE_RE.search((title or "").strip()))

# ─────────────────────────────────────────────
# TIME HELPERS
# ─────────────────────────────────────────────
def posted_to_minutes(posted: str) -> int:
    s = posted.lower().strip()
    if not s or s in ("n/a", "recent", "just now", "today", "within 24h"): return 0
    m = re.search(r"(\d+)\s*(min|hour|day|week|month)", s)
    if not m: return 9999
    n, unit = int(m.group(1)), m.group(2)
    return {"min": 1, "hour": 60, "day": 1440, "week": 10080, "month": 43200}[unit] * n

def _within_minutes(job: dict, minutes: int) -> bool:
    CUTOFF = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    dt_str = job.get("posted_dt", "")
    if dt_str:
        try:
            dt = datetime.fromisoformat(dt_str)
            if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
            return dt >= CUTOFF
        except: pass
    posted = re.sub(r"^posted\s*:?\s*", "", job.get("posted", "").lower().strip())
    if not posted or posted in ("n/a", "recent", "just now", "today", "within 24h"): return True
    m = re.search(r"(\d+)\s*(min|hour|day|week|month)", posted)
    if not m: return True
    n, unit = int(m.group(1)), m.group(2)
    return {"min": 1, "hour": 60, "day": 1440, "week": 10080, "month": 43200}[unit] * n <= minutes

def within_24hrs(job: dict) -> bool:
    return _within_minutes(job, 1440)

def within_week(job: dict) -> bool:
    return _within_minutes(job, 10080)

def sort_newest_first(jobs: list[dict]) -> list[dict]:
    def key(j):
        dt = j.get("posted_dt", "")
        if dt: return dt
        return str(9999 - posted_to_minutes(j.get("posted", ""))).zfill(6)
    return sorted(jobs, key=key, reverse=True)

def save_jobs_to_excel(jobs: list, sheet_override: str = None):
    """
    Stub — in the hosted version, saving is done by pm_eval_hosted.py
    calling sheets_writer.save_eval_jobs() directly after evaluation.
    This stub keeps import compatibility with pm_eval code unchanged.
    """
    pass

def load_seen_jobs() -> set:
    """
    UNUSED / DEPRECATED — do not call this.

    This used to return an empty set, on the assumption dedup only needed to
    happen at write time. That was wrong: it let evaluate_batch() send already-seen
    jobs to the Claude API every run, burning tokens on duplicates. pm_eval_hosted.py
    now calls sheets_writer.load_seen_urls(spreadsheet_id) directly, BEFORE
    evaluation, instead of this function. Kept only for backwards compatibility;
    left unused everywhere.
    """
    return set()

# ─────────────────────────────────────────────
# NOTIFICATIONS
# ─────────────────────────────────────────────
def notify(title: str, message: str, urgency: str = "normal"):
    """Stub — actual notifications sent via ntfy_notify.run_summary() in pm_eval_hosted.py"""
    print(f"  [notify] {title}: {message}")

def summary_notify(keyword: str, n_apply: int, n_maybe: int, n_skip: int):
    """Stub — actual notifications sent via ntfy_notify.run_summary() in pm_eval_hosted.py"""
    pass

# ─────────────────────────────────────────────
# SELENIUM DRIVER
# ─────────────────────────────────────────────
def make_driver() -> webdriver.Chrome:
    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--window-size=1920,1080")
    opts.add_argument(f"user-agent={HEADERS['User-Agent']}")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)
    svc    = Service(ChromeDriverManager().install())
    driver = webdriver.Chrome(service=svc, options=opts)
    driver.execute_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined})")
    return driver

# ─────────────────────────────────────────────
# SCRAPERS
# ─────────────────────────────────────────────
NAUKRI_DEBUG = os.path.join(BASE_DIR, "naukri_debug.html")
HIRIST_DEBUG  = os.path.join(BASE_DIR, "hirist_debug.html")

HIRIST_CATEGORY_MAP = {
    "product manager":              "product-management-jobs",
    "product marketing manager":    "product-management-jobs",
    "growth manager":               "product-management-jobs",
    "d2c manager":                  "sales-jobs",
    "head of e-commerce":           "sales-jobs",
    "category manager":             "sales-jobs",
    "business development manager": "business-development-jobs",
    "strategy manager":             "product-management-jobs",
}

_LI_TPR = {
    "24h":  "r86400",
    "week": "r604800",
}

def li_request_kind(url: str) -> str:
    """"description" for a job page / JD endpoint, "search" for a results page."""
    if "/jobPosting/" in url or "/jobs/view/" in url:
        return "description"
    if "search" in url:
        return "search"
    return "other"


def _retry_after_s(resp) -> float:
    """Seconds asked for by a Retry-After header (a number or an HTTP date); 0 if the
    header is absent, unreadable or already past."""
    raw = str((getattr(resp, "headers", None) or {}).get("Retry-After") or "").strip()
    if not raw:
        return 0.0
    if raw.isdecimal():
        return float(raw)
    try:
        when = parsedate_to_datetime(raw)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _li_get_with_retry(url: str):   # -> curl_cffi/requests Response | None
    """GET any LinkedIn URL through the shared rate limiter, retrying on 429/errors.
    Returns the response, or None. Every LinkedIn call in every feed goes through
    here, which is what makes one global request budget possible."""
    import urllib3; urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    # Already established that the IP is refused: fail instantly rather than spend
    # another 30-79s discovering it again. Callers already handle None.
    if LI_LIMITER.is_blocked():
        return None
    for attempt in range(3):
        try:
            LI_LIMITER.acquire()
            LI_LIMITER.by_kind[li_request_kind(url)] += 1
            r = _LI_GET(url, headers=HEADERS, timeout=15)
            # 999 is LinkedIn's own "go away" status, not a standard HTTP code.
            if r.status_code in (429, 999):
                LI_LIMITER.penalize()
                wait = 30 + random.uniform(0, 15) + (attempt * 20)
                # Only feeds with a run budget honour Retry-After: without that cap a
                # large value would put the run to sleep for as long as LinkedIn says.
                if LI_LIMITER.run_budget_s is not None:
                    wait = max(wait, _retry_after_s(r))
                    if not LI_LIMITER.allow_wait(wait):
                        if attempt == 2:
                            LI_LIMITER.record_giveup()   # refused on all three attempts
                        print(f"  [LinkedIn] {r.status_code} rate-limited (attempt {attempt+1}/3) — "
                              f"{LI_LIMITER.block_reason()}. Stopping LinkedIn requests.")
                        return None
                print(f"  [LinkedIn] {r.status_code} rate-limited — waiting {wait:.0f}s "
                      f"(attempt {attempt+1}/3)...")
                LI_LIMITER.record_backoff(wait)
                time.sleep(wait)
                continue
            r.raise_for_status()
            LI_LIMITER.reward()
            return r
        except Exception as e:
            # 404 = the posting is gone (expired/pulled). Retrying can't fix that,
            # and the old code spent ~2 minutes of backoff per dead listing.
            if "404" in str(e):
                return None
            if attempt == 2:
                print(f"  [LinkedIn] ERROR: {e}"); return None
            wait = 10 + random.uniform(0, 10)
            print(f"  [LinkedIn] error, retrying in {wait:.0f}s...")
            time.sleep(wait)
    LI_LIMITER.record_giveup()
    print(f"  [LinkedIn] ERROR: gave up after 3 attempts (rate limited)")
    if LI_LIMITER.is_blocked():
        print(f"  [LinkedIn] {LI_LIMITER.block_reason()}. Stopping LinkedIn requests.")
    return None

def _parse_li_cards(html: str, title_ok: Callable[[str], bool] | None = None,
                   ) -> tuple[list[dict], set[str]]:
    """Returns (jobs on the page passing title_ok, every job id on the page).

    title_ok defaults to is_pm_role, which every PM feed relies on. The freelance
    feed passes `lambda t: True`: it is open to any role and filters later."""
    title_ok = title_ok or is_pm_role
    soup = BeautifulSoup(html, "html.parser")
    hits, page_ids = [], set()
    for card in soup.find_all("div", class_="base-card", limit=200):
        try:
            raw_url  = card.find("a", class_="base-card__full-link")["href"]
            id_match = re.search(r"(\d{8,})", raw_url)
            num_id   = id_match.group(1) if id_match else raw_url.split("/")[-1]
            page_ids.add(num_id)
            title    = card.find("h3", class_="base-search-card__title").get_text(strip=True)
            if not title_ok(title): continue
            company  = card.find("h4", class_="base-search-card__subtitle").get_text(strip=True)
            location = card.find("span", class_="job-search-card__location").get_text(strip=True)
            time_tag = card.find("time")
            posted   = time_tag.get_text(strip=True) if time_tag else "N/A"
            posted_dt= time_tag.get("datetime", "") if time_tag else ""
            hits.append({
                "source": "LinkedIn", "job_id": "li_" + num_id,
                "title": title, "company": company, "location": location,
                "posted": posted, "posted_dt": posted_dt, "experience": "—",
                "url": f"https://www.linkedin.com/jobs/view/{num_id}",
            })
        except: continue
    return hits, page_ids

LI_MAX_EXTRA_PAGES = 25   # paginate=True only — LinkedIn serves 10 results per extra page

# Stop paginating a location once a page stops paying for itself. Measured on the
# 2026-10-14 global sweep: early pages returned ~8.8 new listings each, but Canada
# spent 49 pages for 251 listings and Germany 40 for 351 — the tail thins out while
# every page still costs a request through a 0.5 req/s limiter.
LI_MIN_NEW_PER_PAGE = 3

# Consecutive requests that exhausted all three attempts and were still refused. One
# is bad luck; this many in a row means LinkedIn is refusing this runner outright
# rather than pacing it, and no client-side backoff recovers from that.
#
# On 2026-10-27 a Global Visa run spent 2h45m in that state: every request 429ing,
# the limiter pinned at its 0.25 floor with nothing left to give, waits escalating
# 39s -> 64s -> 79s per request. The day before, the same feed did 3,355 requests
# with 2 rate-limited. The difference was the IP, not the pacing — so the run should
# stop in minutes and say so, not grind to the 5-hour cap.
LI_GIVEUP_LIMIT = 5

# A block does not always arrive as a clean streak, and counting refusals does not
# catch it either — they are too rare to form a meaningful rate. What separates a
# useless run from a slow one is the time spent waiting on 429s:
#
#   2026-11-02 Global   10 give-ups   208 min of backoff   281 min, zero rows
#   2026-10-27 Global    7 give-ups   120 min of backoff   cancelled, nothing saved
#   2026-11-01 PM Eval   1 give-up     12 min of backoff   finished, wrote 25 rows
#   2026-10-28 Global    0 give-ups     0 min of backoff   clean, 1,631 jobs
#
# So the budget is wall-clock, not a count. Past it the run is spending its life in
# sleep() and will not produce enough to justify the remaining hours. The useful run
# above sat at 12 minutes, the useless ones at 120 and 208, which is a wide gap to
# place a threshold in.
LI_BACKOFF_BUDGET_S = 30 * 60

# ─────────────────────────────────────────────
# RATE LIMITING
# ─────────────────────────────────────────────
# Measured against LinkedIn's guest endpoints on 2026-09-17/18, clean IP,
# 25-60 requests per data point:
#     0.7 req/s  →   0/25 rate-limited      (what production was doing)
#     1.0 req/s  →   0/38 rate-limited
#     1.5 req/s  →  27/60 rate-limited
#     2.5 req/s  →  46/60 rate-limited
#     ~9 req/s (4-8 concurrent, unpaced) → 25/40 and 19/40
# So the ceiling is roughly ONE REQUEST PER SECOND PER IP, and it is a rate
# limit, not a concurrency limit — parallel workers buy nothing, they just hit
# the same wall faster. Hence a token bucket instead of an async rewrite.
#
# The old code paid fixed sleeps at each call site (1.5s/page, 1s/JD, 5-9s
# between searches) AFTER each request returned, so a ~0.4s request became a
# ~1.9s cycle: an effective 0.36-0.55 req/s, roughly half the available budget.
# One global bucket across every LinkedIn call spends that budget evenly.
LI_TARGET_RATE = 1.0    # requests/second, the measured ceiling
LI_MIN_RATE    = 0.25   # floor when LinkedIn pushes back

# A feed that searches ONE location sustains the full rate: PM Eval logs 0-1 rate
# limits across 120-683 requests a run. The multi-location sweeps do not. On
# 2026-10-14 Gulf (10 locations) was throttled on 82 of 217 requests and Global Visa
# (12 countries) on 343 of 907, both pinned at the 0.25 floor and never recovering —
# and every 429 costs a retry wait of 30s or more. Global Visa spent roughly 2.9 of
# its 5 hours on those penalties and still classified only 412 of 1,080 jobs, losing
# France and Poland entirely to failed searches.
#
# Pacing slower from the start is far cheaper than earning the penalties: those same
# 907 requests at 0.5 req/s are about 30 minutes of pacing.
LI_SWEEP_RATE  = 0.5    # multi-location feeds: Gulf, Global Visa
LI_JITTER      = 0.15   # ± fraction, so the pattern isn't a metronome

class RateLimiter:
    """Token bucket with adaptive backoff, shared by every LinkedIn request.

    On a 429 the rate halves (down to LI_MIN_RATE); after 20 clean requests it
    creeps back up by 25% toward the target. That way a hot runner IP degrades
    gracefully instead of burning the run on repeated 45s backoffs, and a cool
    one gets the full budget.
    """

    def __init__(self, rate: float = LI_TARGET_RATE):
        self.target   = rate
        self.rate     = rate
        self._next    = 0.0
        self.requests = 0
        self.blocks   = 0
        self._clean   = 0
        self.giveups  = 0      # consecutive requests refused after all three attempts
        # Every HTTP attempt, retries included, by what it was for (li_request_kind).
        self.by_kind  = Counter()
        self.backoff_s = 0.0   # cumulative seconds slept waiting on 429s
        # The backoff budget is per PHASE: start_phase() moves the baseline, so a
        # search that used up its allowance doesn't leave the JD phase none.
        self.budget_s        = LI_BACKOFF_BUDGET_S
        self._phase_backoff0 = 0.0
        # Optional cap for the WHOLE run (set_run_budget), replacing the phase budgets.
        self.run_budget_s: float | None = None
        self._refused_wait_s: float | None = None   # the wait that didn't fit in it

    def acquire(self):
        now  = time.time()
        wait = self._next - now
        if wait > 0:
            time.sleep(wait)
            now = time.time()
        interval   = (1.0 / self.rate) * random.uniform(1 - LI_JITTER, 1 + LI_JITTER)
        self._next = now + interval
        self.requests += 1

    def retarget(self, rate: float) -> None:
        """Change the starting rate and the ceiling. Call before the first request:
        it is the pacing a whole run is held to, not a mid-run correction."""
        self.target = rate
        self.rate   = rate
        print(f"  [rate] pacing LinkedIn at {rate:.2f} req/s")

    def penalize(self):
        self.blocks += 1
        self._clean  = 0
        self.rate    = max(LI_MIN_RATE, self.rate / 2)
        print(f"  [rate] backing off to {self.rate:.2f} req/s after a 429")

    def record_giveup(self) -> None:
        """A request was refused after every attempt."""
        self.giveups += 1

    def record_backoff(self, seconds: float) -> None:
        """Time spent asleep waiting on a 429."""
        self.backoff_s += seconds

    def set_run_budget(self, budget_s: float) -> None:
        """One backoff allowance for the whole run, in place of the per-phase ones.
        Checked before each wait, so the run never sleeps past it."""
        self.run_budget_s = budget_s
        print(f"  [rate] {budget_s/60:g} min budget for waiting on rate limits, whole run")

    def allow_wait(self, seconds: float) -> bool:
        """Whether a wait fits in what's left of the run budget. A "no" is final: it
        stops LinkedIn requests for the rest of the run."""
        if self.run_budget_s is None or self.backoff_s + seconds <= self.run_budget_s:
            return True
        self._refused_wait_s = seconds
        return False

    def is_blocked(self) -> bool:
        """LinkedIn is refusing this runner, not merely pacing it.

        Either a streak of outright refusals — a hard block, caught in minutes — or a
        phase that has spent more than its budget asleep on 429s, which is the
        slow version of the same thing.
        """
        if self.run_budget_s is not None:
            return self.hard_blocked or self._refused_wait_s is not None
        return self.hard_blocked or self.phase_backoff_s >= self.budget_s

    @property
    def hard_blocked(self) -> bool:
        """LI_GIVEUP_LIMIT requests in a row refused after every attempt: the IP is
        refused outright. Distinct from a spent backoff budget, which means LinkedIn
        is still serving most requests, just too slowly to keep going."""
        return self.giveups >= LI_GIVEUP_LIMIT

    def block_reason(self) -> str:
        """Why is_blocked() is true, in words — the two causes need different reading.
        Before 2026-11-19 both printed "N refused in a row … IP is being blocked",
        which for a spent budget said "1 refused in a row" and claimed a block that
        wasn't one."""
        if self.hard_blocked:
            return (f"{self.giveups} requests in a row refused after every retry — "
                    f"this runner's IP is blocked")
        if self._refused_wait_s is not None:
            return (f"{self.backoff_s/60:.1f} min spent waiting on rate limits, and the next "
                    f"wait ({self._refused_wait_s:.0f}s) would pass the "
                    f"{self.run_budget_s/60:g} min budget")
        if self.run_budget_s is None and self.phase_backoff_s >= self.budget_s:
            return (f"{self.phase_backoff_s/60:.0f} min spent waiting on 429s, past the "
                    f"{self.budget_s/60:.0f} min budget — throttled too hard to continue")
        return "not blocked"

    @property
    def phase_backoff_s(self) -> float:
        """Backoff spent since the last start_phase() (or since the run began)."""
        return self.backoff_s - self._phase_backoff0

    def start_phase(self, budget_s: float, label: str) -> None:
        """Give the next phase of a run its own backoff allowance.

        The give-up streak is NOT reset: a hard block is a hard block whichever
        phase it straddles. Only the slow-throttling budget starts over.
        """
        self._phase_backoff0 = self.backoff_s
        self.budget_s        = budget_s
        print(f"  [rate] {label}: {budget_s/60:.0f} min backoff budget "
              f"({self.backoff_s/60:.0f} min spent so far)")

    def reward(self):
        self.giveups = 0       # a success means we are being served again
        self._clean += 1
        if self._clean >= 20 and self.rate < self.target:
            self.rate   = min(self.target, self.rate * 1.25)
            self._clean = 0
            print(f"  [rate] easing back up to {self.rate:.2f} req/s")

    def summary(self) -> str:
        return (f"{self.requests} LinkedIn request(s), {self.blocks} rate-limited, "
                f"{self.backoff_s/60:.0f} min in backoff, final rate {self.rate:.2f} req/s")

LI_LIMITER = RateLimiter()

def fetch_linkedin(keyword: str = SEARCH_KEYWORD, time_range: str = "24h",
                   location: str = SEARCH_LOCATION, paginate: bool = False,
                   limit: int = TOP_N,
                   title_ok: Callable[[str], bool] | None = None) -> list[dict]:
    """
    The main search page returns ~60 results max. With paginate=True, keeps
    pulling LinkedIn's guest "see more" endpoint until it runs dry — needed for
    week-long windows, where 60 is nowhere near everything.

    title_ok picks which titles are kept; it defaults to is_pm_role (see
    _parse_li_cards). The Chief of Staff feed passes its own.
    """
    tpr   = _LI_TPR.get(time_range, "r86400")
    query = (
        f"keywords={urllib.parse.quote(keyword)}"
        f"&location={urllib.parse.quote(location)}"
        f"&f_TPR={tpr}&sortBy=DD"
    )
    print(f"  [LinkedIn] fetching ({time_range})...")
    r = _li_get_with_retry(f"https://www.linkedin.com/jobs/search/?{query}")
    if r is None:
        return []
    hits, all_ids = _parse_li_cards(r.text, title_ok)
    pages = 1

    if paginate:
        for _ in range(LI_MAX_EXTRA_PAGES):
            r = _li_get_with_retry(
                "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
                f"?{query}&start={len(all_ids)}")
            if r is None:
                break
            page_hits, page_ids = _parse_li_cards(r.text, title_ok)
            if not page_ids - all_ids:   # empty page, or LinkedIn looping back
                break
            all_ids |= page_ids
            hits.extend(page_hits)
            pages += 1

    unique = list({j["job_id"]: j for j in hits}.values())   # pages can overlap
    jobs   = sort_newest_first(unique)[:limit]
    scanned = f" (scanned {len(all_ids)} listings over {pages} pages)" if paginate else ""
    print(f"  [LinkedIn] {len(unique)} found{scanned} → top {len(jobs)}")
    return jobs

# Naukri's card markup sometimes puts the experience range where the company name
# belongs ("6 - 12 yrs"), and the real company is lost. Left alone, the classifier
# is told the employer is "6 - 12 yrs" and the years range never reaches it.
_NAUKRI_EXPERIENCE_ONLY = re.compile(r"^\d+\s*-\s*\d+\s*yrs?\.?$", re.I)

def _split_naukri_company(company: str, card) -> tuple[str, str]:
    """(company, stated_experience) — recovers the company when the scrape put an
    experience range in its place. Returns "Unknown" if it can't be recovered, which
    is honest and visible in the sheet, rather than a range masquerading as a name."""
    text = (company or "").strip()
    if not _NAUKRI_EXPERIENCE_ONLY.match(text):
        return text or "N/A", ""

    recovered = ""
    try:
        # The company usually also appears as a subtitle/company link elsewhere on
        # the card; take the first candidate that isn't another experience range.
        for el in card.find_all(["a", "span", "div"]):
            cls = " ".join(el.get("class") or []).lower()
            if not any(k in cls for k in ("comp-name", "company", "subtitle", "org")):
                continue
            candidate = el.get_text(strip=True)
            if candidate and not _NAUKRI_EXPERIENCE_ONLY.match(candidate) and len(candidate) < 80:
                recovered = candidate
                break
    except Exception:
        pass

    return (recovered or "Unknown"), text


def fetch_naukri(keyword: str = SEARCH_KEYWORD, time_range: str = "24h") -> list[dict]:
    age_param = "1" if time_range == "24h" else "7"
    slug = keyword.lower().replace(" ", "-")
    url  = f"https://www.naukri.com/{slug}-jobs-in-india?jobAge={age_param}&sortBy=displayDate"
    print(f"  [Naukri] launching Chrome ({time_range})...")
    driver, hits = None, []
    try:
        driver = make_driver(); driver.get(url)
        try:
            WebDriverWait(driver, 20).until(EC.presence_of_element_located(
                (By.CSS_SELECTOR, "article.jobTuple,div.srp-jobtuple-wrapper")))
        except:
            with open(NAUKRI_DEBUG, "w", encoding="utf-8") as f: f.write(driver.page_source)
            print(f"  [Naukri] Timeout — debug saved to {NAUKRI_DEBUG}"); return []
        time.sleep(2)
        soup  = BeautifulSoup(driver.page_source, "html.parser")
        cards = soup.find_all("article", class_=lambda c: c and "jobTuple" in c, limit=TOP_N * 3)
        if not cards:
            cards = soup.find_all("div", class_=lambda c: c and "srp-jobtuple" in c, limit=TOP_N * 3)
        for card in cards:
            try:
                ta = (card.find("a", class_=lambda c: c and "title" in c.lower()) or
                      card.find("a", attrs={"data-ga-track": True}))
                if not ta: continue
                title = ta.get_text(strip=True)
                if not is_pm_role(title): continue
                job_url = ta.get("href", "")
                ct = (card.find("a", class_=lambda c: "comp-name" in (c or "").lower()) or
                      card.find("span", class_=lambda c: "comp-name" in (c or "").lower()))
                company = ct.get_text(strip=True) if ct else "N/A"
                lt = (card.find("span", class_=lambda c: "locWdth" in (c or "")) or
                      card.find("li", class_=lambda c: "location" in (c or "").lower()))
                location = lt.get_text(strip=True) if lt else "India"
                pt = (card.find("span", class_=lambda c: "job-post-day" in (c or "")) or
                      card.find("span", title=lambda t: t and "Posted" in (t or "")))
                posted = pt.get_text(strip=True) if pt else "Recent"
                company, stated_experience = _split_naukri_company(company, card)
                hits.append({
                    "source": "Naukri",
                    "job_id": "nk_" + job_url.rstrip("/").split("/")[-1].split("?")[0],
                    "title": title, "company": company, "location": location,
                    "posted": posted, "posted_dt": "", "experience": "—", "url": job_url,
                    "stated_experience": stated_experience,
                })
            except: continue
    except Exception as e: print(f"  [Naukri] ERROR: {e}")
    finally:
        if driver:
            try: driver.quit()
            except: pass
    jobs = sort_newest_first(hits)[:TOP_N]
    print(f"  [Naukri] {len(hits)} found → top {len(jobs)}")
    return jobs

def fetch_hirist(keyword: str = SEARCH_KEYWORD, time_range: str = "24h") -> list[dict]:
    kw_lo    = keyword.lower()
    category = HIRIST_CATEGORY_MAP.get(kw_lo, "product-management-jobs")
    url      = f"https://www.hirist.tech/c/{category}.html"
    print(f"  [Hirist] launching Chrome → {category} ({time_range})...")
    driver, hits, seen_run = None, [], set()
    try:
        driver = make_driver(); driver.get(url)
        try:
            WebDriverWait(driver, 25).until(
                EC.presence_of_element_located((By.XPATH, "//a[contains(@href,'/j/')]")))
        except:
            with open(HIRIST_DEBUG, "w", encoding="utf-8") as f: f.write(driver.page_source)
            print(f"  [Hirist] Timeout — debug saved to {HIRIST_DEBUG}"); return []
        time.sleep(3)
        soup = BeautifulSoup(driver.page_source, "html.parser")
        for link in soup.find_all("a", href=lambda h: h and h.startswith("/j/")):
            try:
                href   = link["href"]
                job_id = "hr_" + href.rstrip("/").split("/")[-1].split("?")[0]
                if job_id in seen_run: continue
                seen_run.add(job_id)
                heading = link.find(["h1", "h2", "h3", "h4"])
                title   = (heading.get_text(strip=True) if heading
                           else next((t.strip() for t in link.strings if t.strip()), ""))
                if not title: continue
                card = link.find_parent("li") or link.find_parent("div")
                company, location, posted = "N/A", "India", "Recent"
                if card:
                    dm = re.match(r"^(.+?)\s+-\s+", title)
                    if dm:
                        cand = dm.group(1).strip()
                        if cand.lower().split()[0] not in {"senior", "associate", "principal",
                                "group", "lead", "product", "manager", "pm"}:
                            company = cand
                    ct = card.get_text(" ", strip=True)
                    for chunk in ct.split():
                        if chunk in ("Bangalore", "Mumbai", "Delhi", "Hyderabad", "Pune",
                                     "Chennai", "Noida", "Gurgaon", "Gurugram", "Kolkata",
                                     "Remote", "India", "Bengaluru"):
                            location = chunk; break
                    dm2 = re.search(r"(\d+\s*(day|hour|min|week|month)s?\s*ago|Just now|Today)", ct, re.I)
                    if dm2: posted = dm2.group(0)
                hits.append({
                    "source": "Hirist/IIMJobs", "job_id": job_id,
                    "title": title, "company": company, "location": location,
                    "posted": posted, "posted_dt": "", "experience": "—",
                    "url": "https://www.hirist.tech" + href,
                })
            except: continue
    except Exception as e: print(f"  [Hirist] ERROR: {e}")
    finally:
        if driver:
            try: driver.quit()
            except: pass
    # For week mode keep all; for 24h filter
    if time_range == "24h":
        hits = [j for j in hits if within_24hrs(j)]
    jobs = sort_newest_first(hits)[:TOP_N]
    print(f"  [Hirist] {len(hits)} found → top {len(jobs)}")
    return jobs


def fetch_iimjobs(keyword: str = SEARCH_KEYWORD, time_range: str = "24h") -> list[dict]:
    """Scrape IIMJobs for PM roles — tries multiple category URLs with scroll."""
    urls_to_try = [
        "https://www.iimjobs.com/k/product-management-jobs",
        "https://www.iimjobs.com/k/it-product-management-jobs",
    ]
    print(f"  [IIMJobs] launching Chrome ({time_range})...")
    driver, hits, seen_run = None, [], set()
    try:
        driver = make_driver()
        for url in urls_to_try:
            print(f"  [IIMJobs] {url.split('/')[-1]}...")
            driver.get(url)
            time.sleep(5)
            for _ in range(6):
                driver.execute_script("window.scrollBy(0, 800)")
                time.sleep(1.2)
            time.sleep(2)

            soup = BeautifulSoup(driver.page_source, "html.parser")
            job_links = [
                a for a in soup.find_all("a", href=True)
                if "/j/" in a.get("href", "")
                and len(a.get("href", "").split("/j/")[-1]) > 5
            ]
            print(f"    {len(job_links)} /j/ links found")

            for link in job_links:
                try:
                    href = link.get("href", "")
                    if not href: continue
                    if not href.startswith("http"):
                        href = "https://www.iimjobs.com" + href
                    clean_href = href.split("?")[0].rstrip("/")
                    job_id = "iim_" + clean_href.split("/j/")[-1][:40]
                    if job_id in seen_run: continue
                    seen_run.add(job_id)

                    heading = link.find(["h2", "h3", "h4", "h1", "span"])
                    title   = heading.get_text(strip=True) if heading else link.get_text(strip=True)
                    title   = " ".join(title.split())
                    if not title or len(title) < 3: continue
                    if not is_pm_role(title): continue

                    card = (link.find_parent("article") or
                            link.find_parent("li") or
                            link.find_parent("div"))
                    company, location, posted = "N/A", "India", "Recent"

                    # IIMJobs title format: "CompanyName - Job Title"
                    if " - " in title:
                        parts = title.split(" - ", 1)
                        # Heuristic: if first part looks like a company (shorter, no PM keywords)
                        if len(parts[0]) < 40 and not is_pm_role(parts[0]):
                            company = parts[0].strip()
                            title   = parts[1].strip()

                    if card:
                        ct = card.get_text(" ", strip=True)
                        # Try to find company name in card text if not found in title
                        if company == "N/A":
                            # Look for text in strong/b tags or specific company elements
                            for tag in card.find_all(["strong", "b", "span", "p"]):
                                txt = tag.get_text(strip=True)
                                if 2 < len(txt) < 50 and txt not in (title,) and not is_pm_role(txt):
                                    company = txt; break
                        for chunk in ct.split():
                            if chunk in ("Bangalore","Mumbai","Delhi","Hyderabad","Pune",
                                         "Chennai","Noida","Gurgaon","Gurugram","Kolkata",
                                         "Remote","Bengaluru","Ahmedabad","Jaipur"):
                                location = chunk; break
                        dm = re.search(r"(\d+\s*(day|hour|min|week|month)s?\s*ago|Just now|Today)", ct, re.I)
                        if dm: posted = dm.group(0)

                    hits.append({
                        "source": "IIMJobs", "job_id": job_id,
                        "title": title, "company": company,
                        "location": location, "posted": posted,
                        "posted_dt": "", "experience": "—",
                        "url": clean_href,
                    })
                except: continue

        if not hits:
            debug_path = os.path.join(BASE_DIR, "iimjobs_debug.html")
            with open(debug_path, "w", encoding="utf-8") as f:
                f.write(driver.page_source)
            print(f"  [IIMJobs] 0 hits — debug saved to {debug_path}")

    except Exception as e:
        print(f"  [IIMJobs] ERROR: {e}")
    finally:
        if driver:
            try: driver.quit()
            except: pass

    if time_range == "24h":
        hits = [j for j in hits if within_24hrs(j)]
    jobs = sort_newest_first(hits)[:TOP_N]
    print(f"  [IIMJobs] {len(hits)} found → top {len(jobs)}")
    return jobs
# ─────────────────────────────────────────────
# SOURCES
# ─────────────────────────────────────────────
# Multiple LinkedIn keyword searches to get broader coverage
# LinkedIn caps at ~75 results per search — using different keywords
# pulls different slices of the job pool
LINKEDIN_KEYWORDS = [
    "Product Manager",
    "Senior Product Manager",
    "Associate Product Manager",
    "Product Owner",
    "Group Product Manager",
    "Principal Product Manager",
    "Director of Product",
    "VP of Product",
    "Head of Product",
]

def fetch_linkedin_multi(keyword: str = SEARCH_KEYWORD, time_range: str = "24h",
                         paginate: bool = False, limit: int = TOP_N) -> list[dict]:
    """Run every keyword in LINKEDIN_KEYWORDS and deduplicate. `keyword` is ignored.

    paginate=False (the scheduled 24h runs) returns the search page only, which
    LinkedIn caps at ~60 per keyword. That cap is invisible and lossy on a busy day,
    so a week-long backfill passes paginate=True and gets ~300 per keyword instead.
    """
    all_hits = []
    seen_ids = set()
    for kw in LINKEDIN_KEYWORDS:
        print(f"    🔵 LinkedIn [{kw}]...", end=" ", flush=True)
        try:
            jobs = fetch_linkedin(kw, time_range, paginate=paginate, limit=limit)
            new  = 0
            for job in jobs:
                if job["job_id"] not in seen_ids:
                    seen_ids.add(job["job_id"])
                    all_hits.append(job)
                    new += 1
            print(f"{new} new")
        except Exception as e:
            print(f"error: {e}")
    return all_hits


# ─────────────────────────────────────────────
# WELLFOUND (ex-AngelList Talent)
# ─────────────────────────────────────────────
# Measured 2026-11-05 across nine city pages: 185 unique listings, 82 passing the PM
# title gate, 10 posted within 7 days, 45 within 30. Median age 27 days, so this is a
# backlog plus a trickle rather than a daily source — see WELLFOUND_MAX_AGE_DAYS.
#
# Two things make it the best-behaved source here:
#   - The JD used to arrive inline with the listing. Since ~late Nov 2026 it doesn't,
#     and fetch_jd_wellfound reads it from each new job's page instead — still nothing
#     for LinkedIn's limiter to throttle.
#   - yearsExperienceMin/Max come through as numbers on roughly 60% of listings, which
#     is the field the classifier struggles hardest to read out of prose.
#
# The /role/l/<city> pages are server-rendered with the data in __NEXT_DATA__ and
# need no cookie.
#
# ACCEPTED LIMITATION (Parth's call, 2026-11-07): these pages lag the real index by
# roughly 1.4 days and carry NO same-day postings at any depth. Measured over 228
# listings: freshest 1.4d, zero under a day. A role Parth could see on the logged-in
# search that morning ("Founding Technical PM" at Xeliport, posted that day) was
# absent from every page of every city. It should appear here a couple of days later.
#
# Do not "fix" this by reaching further into these pages — it is not a pagination or
# sort problem, and it was checked:
#   - no sort parameter changes what they return (?sort=recent/newest, ?sortBy, ?order)
#   - /jobs unauthenticated DOES return 50 listings (under typename JobListing, not
#     JobListingSearchResult — which is why an earlier probe wrongly read it as
#     empty), but unfiltered: 2 of 50 were in India, ages ran 0.26d to 25d, and the
#     nodes carry no description, so every JD would cost a second request.
# The only route to same-day coverage is the authenticated search, which needs a live
# Wellfound session cookie stored as a secret. Declined: not worth holding a
# rotating credential for a source whose roles arrive here two days later anyway.
WELLFOUND_CITIES = [
    "india", "bangalore", "mumbai", "delhi", "gurgaon", "hyderabad", "pune", "noida",
]
# Chennai was dropped after the probe: 39 listings, every one already seen from another
# city page. The pages overlap heavily, so more cities buy very little.

WELLFOUND_MAX_AGE_DAYS = 30

# Each city page paginates, and page 1 is a small slice of what is there. Measured
# 2026-11-07 over india/bangalore/mumbai: of 35 unique India PM listings inside the
# 30-day window, only 11 were on page 1 — reading page 1 alone missed 69% of the
# source, the Daloopa pair among them.
#
# The ordering is NOT strictly newest-first either, so depth is not just backlog: a
# 1.4-day-old and a 2.1-day-old listing both sat on page 4. Five pages covers every
# city's 30-day window with room to spare; the loop stops earlier on its own when a
# page repeats what it has already seen.
WELLFOUND_MAX_PAGES = 5
_WELLFOUND_URL = "https://wellfound.com/role/l/product-manager/{city}"

# Wellfound's India pages leak listings from elsewhere — London, Seattle, New York and
# San Francisco all appeared among the freshest roles in the probe. locationNames is
# structured, so filter on it rather than on free text.
_WF_INDIA = re.compile(
    r"\b(india|bengaluru|bangalore|mumbai|delhi|ncr|gurugram|gurgaon|noida|pune|"
    r"hyderabad|chennai|kolkata|ahmedabad|jaipur|chandigarh|kochi|coimbatore|indore|"
    r"nagpur|thane|navi\s+mumbai|faridabad|ghaziabad|hsr\s+layout|andheri|whitefield|"
    r"koramangala|powai|viman\s+nagar|hinjewadi|remote)\b",
    re.I,
)


def _wellfound_company(apollo: dict, job_key: str) -> str:
    """Company name for a listing, from the StartupResult that references it.

    The job objects carry no company field; the link runs the other way, with each
    StartupResult listing the jobs it owns under highlightedJobListings.
    """
    for key, node in apollo.items():
        if not key.startswith("StartupResult:"):
            continue
        for ref in node.get("highlightedJobListings") or []:
            if isinstance(ref, dict) and ref.get("__ref") == job_key:
                return (node.get("name") or "").strip() or "Unknown"
    return "Unknown"


def fetch_wellfound(keyword: str = SEARCH_KEYWORD, time_range: str = "24h") -> list[dict]:
    """PM listings from Wellfound's public role pages.

    `keyword` is ignored — the city pages are already role-scoped. `time_range` is
    ignored too: a 24h window would return almost nothing (3 of 185 listings in the
    probe), so the age cut is WELLFOUND_MAX_AGE_DAYS and URL dedup does the rest.
    """
    import json

    hits, seen_ids = [], set()
    cutoff = time.time() - WELLFOUND_MAX_AGE_DAYS * 86400
    pages_read = 0

    for city in WELLFOUND_CITIES:
        city_ids, stale, off_region = set(), 0, 0
        before_city = len(hits)

        for page in range(1, WELLFOUND_MAX_PAGES + 1):
            url = _WELLFOUND_URL.format(city=city) + ("" if page == 1 else f"?page={page}")
            try:
                r = _LI_GET(url, timeout=25)
                if r.status_code != 200:
                    print(f"    wellfound [{city} p{page}]: HTTP {r.status_code}")
                    break
                tag = BeautifulSoup(r.text, "html.parser").find("script", id="__NEXT_DATA__")
                if tag is None:
                    print(f"    wellfound [{city} p{page}]: no __NEXT_DATA__ on the page")
                    break
                apollo = (json.loads(tag.string)["props"]["pageProps"]
                          .get("apolloState", {}).get("data", {}))
            except Exception as e:
                print(f"    wellfound [{city} p{page}]: {type(e).__name__}: {e}")
                break
            pages_read += 1

            listings = [(k, v) for k, v in apollo.items()
                        if k.startswith("JobListingSearchResult:")]
            if not listings:
                break

            # A page number past the end does NOT 404 — it silently serves page 1
            # again. Without this the loop would re-read page 1 to the page cap and
            # the counts would look healthy while covering nothing.
            page_ids = {str(v.get("id") or "") for _, v in listings} - {""}
            if page_ids and page_ids <= city_ids:
                break
            city_ids |= page_ids

            for key, j in listings:
                job_id = str(j.get("id") or "")
                if not job_id or job_id in seen_ids:
                    continue

                live = j.get("liveStartAt")
                if live and float(live) < cutoff:
                    stale += 1
                    continue

                where = ", ".join(j.get("locationNames") or []) or (
                    "Remote" if j.get("remote") else "")
                if not _WF_INDIA.search(where):
                    off_region += 1
                    continue

                seen_ids.add(job_id)
                slug = j.get("slug") or "job"
                age_days = (time.time() - float(live)) / 86400 if live else None
                hits.append({
                    "source": "Wellfound",
                    "job_id": "wf_" + job_id,
                    "title": (j.get("title") or "").strip(),
                    "company": _wellfound_company(apollo, key),
                    "location": where,
                    "posted": f"{age_days:.0f} days ago" if age_days is not None else "Recent",
                    "posted_dt": "",
                    "experience": "—",
                    "url": f"https://wellfound.com/jobs/{job_id}-{slug}",
                    # The JD travels with the listing; fetch_jd_text hands it straight
                    # back rather than making a second request.
                    "jd_inline": (j.get("description") or "").strip(),
                    "stated_experience": _wellfound_experience(j),
                })
            time.sleep(1)

        print(f"    wellfound [{city}]: +{len(hits) - before_city} across {len(city_ids)} listing(s) "
              f"({stale} older than {WELLFOUND_MAX_AGE_DAYS}d, {off_region} outside India)")

    print(f"  [Wellfound] {len(hits)} listing(s) across {pages_read} page(s)")
    return hits


def fetch_jd_wellfound(url: str) -> str:
    """JD text for a Wellfound job, from the JobPosting JSON-LD on its own page.

    The city pages stopped carrying `description` on their listing nodes: on 1 Dec
    2026 none of 86 listings across india/bangalore/mumbai had it, and 15 of the 19
    Wellfound jobs that day's PM Eval run evaluated were filed UNVERIFIED for want of
    a JD. The job pages still publish the full text as schema.org JobPosting for
    search engines (3,114 and 7,229 chars on the two checked), and they no longer
    ship __NEXT_DATA__, so JSON-LD is the one structured place left to read.

    One request per NEW Wellfound job (dedup runs before evaluation) and none of it
    through LinkedIn's limiter. Returns "" on any failure, saying why.
    """
    import json
    try:
        r = _LI_GET(url, timeout=25)
    except Exception as e:
        print(f"  ⚠️  JD fetch (Wellfound): {type(e).__name__}: {e} for {url}")
        return ""
    if r.status_code != 200:
        print(f"  ⚠️  JD fetch (Wellfound): HTTP {r.status_code} for {url}"
              + (" — listing pulled" if r.status_code == 404 else ""))
        return ""
    soup = BeautifulSoup(r.text, "html.parser")
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except ValueError:
            continue
        for item in (data if isinstance(data, list) else [data]):
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                desc = item.get("description") or ""
                text = BeautifulSoup(desc, "html.parser").get_text("\n", strip=True)
                if text:
                    return text
    print(f"  ⚠️  JD fetch (Wellfound): no JobPosting description on {url}")
    return ""


def _wellfound_experience(j: dict) -> str:
    """The structured years range as the string the prompt's "Stated Experience" expects.

    Worth passing through: the model reads years out of JD prose unreliably, and
    Wellfound states it as a number on roughly 60% of listings.
    """
    lo, hi = j.get("yearsExperienceMin"), j.get("yearsExperienceMax")
    if lo is None and hi is None:
        return ""
    if lo is not None and hi is not None:
        return f"{lo} - {hi} yrs"
    return f"{lo}+ yrs" if lo is not None else f"up to {hi} yrs"


SOURCES = [
    ("LinkedIn",       fetch_linkedin_multi),
    ("Naukri",         fetch_naukri),
    ("Hirist/IIMJobs", fetch_hirist),
    ("IIMJobs",        fetch_iimjobs),
    ("Wellfound",      fetch_wellfound),
]

SOURCE_ICONS = {
    "LinkedIn":       "🔵",
    "Naukri":         "🟠",
    "Hirist/IIMJobs": "🟣",
    "IIMJobs":        "🟤",
    "Wellfound":      "🟡",
    "LinkedIn Gulf":  "🌴",
}

# ─────────────────────────────────────────────
# FINGERPRINT — second dedup key, alongside URL
# ─────────────────────────────────────────────
# A re-posted role gets a fresh LinkedIn id and a fresh URL, so URL-only dedup
# pays Claude for it again. company|title|country catches that. Country (not
# city) because the same role is often posted per-city: Anthropic's PM Growth
# appeared in Seattle, SF and NY on one run.
_US_STATE_TOKENS = {
    "al", "ak", "az", "ar", "ca", "co", "ct", "de", "dc", "fl", "ga", "hi", "id", "il", "in",
    "ia", "ks", "ky", "la", "me", "md", "ma", "mi", "mn", "ms", "mo", "mt", "ne", "nv", "nh",
    "nj", "nm", "ny", "nc", "nd", "oh", "ok", "or", "pa", "ri", "sc", "sd", "tn", "tx", "ut",
    "vt", "va", "wa", "wv", "wi", "wy", "united states", "usa",
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut",
    "delaware", "district of columbia", "florida", "georgia", "hawaii", "idaho", "illinois",
    "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine", "maryland", "massachusetts",
    "michigan", "minnesota", "mississippi", "missouri", "montana", "nebraska", "nevada",
    "new hampshire", "new jersey", "new mexico", "new york", "north carolina", "north dakota",
    "ohio", "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina",
    "south dakota", "tennessee", "texas", "utah", "vermont", "virginia", "washington",
    "west virginia", "wisconsin", "wyoming",
}

def _norm(s: str) -> str:
    return " ".join(re.sub(r"[^\w]+", " ", (s or "").lower()).split())

# Different sources spell the same country differently: LinkedIn says "Cambridge,
# England, United Kingdom" while Adzuna says "London, UK" — and the sponsor-register
# lookup keys on the country, so an unmapped alias silently means "no licence check".
_COUNTRY_ALIASES = {
    "uk": "united kingdom", "u k": "united kingdom", "gb": "united kingdom",
    "great britain": "united kingdom", "england": "united kingdom",
    "scotland": "united kingdom", "wales": "united kingdom",
    "northern ireland": "united kingdom",
    "holland": "netherlands", "nederland": "netherlands",
    "noord holland": "netherlands", "zuid holland": "netherlands",
    "deutschland": "germany", "espana": "spain", "españa": "spain",
    "eire": "ireland", "republic of ireland": "ireland",
}

def location_country(location: str) -> str:
    """Coarse country token from a location string. US listings carry a state rather
    than a country ("Seattle, WA"), so those collapse to one token."""
    first = (location or "").split("/")[0]            # merged multi-city rows
    last  = _norm(first.split(",")[-1])
    if last in _US_STATE_TOKENS:
        return "united states"
    return _COUNTRY_ALIASES.get(last, last)

def job_fingerprint(company: str, title: str, location: str) -> str:
    return f"{_norm(company)}|{_norm(title)}|{location_country(location)}"


class JobCollector:
    """Shared filter-and-dedup bookkeeping for a run.

    The Gulf and global feeds drive their own search loops (one paginates per
    country and splits the US by state, the other pairs countries with keyword
    lists), but the per-job decisions were duplicated in both: skip ids already
    seen this run, apply a location filter, apply a title filter, drop anything
    already in the Sheet by URL or fingerprint, collapse the same role posted in
    several cities, and cap how many roles one company can contribute.

    Counters are exposed so each feed can log why jobs disappeared — a silent
    filter is how you end up wondering where all the listings went.
    """

    def __init__(self, seen_urls: set[str] | None = None, seen_keys: set[str] | None = None, *,
                 location_ok: Callable[[str], bool] | None = None,
                 title_ok: Callable[[str], bool] | None = None,
                 max_per_company: int = 0, source: str = ""):
        self.seen_urls       = seen_urls or set()
        self.seen_keys       = set(seen_keys or ())
        self.location_ok     = location_ok
        self.title_ok        = title_ok
        self.max_per_company = max_per_company
        self.source          = source

        self.jobs            = []
        self._ids            = set()
        self._by_key         = {}      # fingerprint -> kept job, or None if already in the Sheet
        self._company_counts = {}
        self.counts          = {"off_region": 0, "wrong_title": 0, "duplicate": 0,
                                "already_seen": 0, "company_cap": 0, "kept": 0}

    def add(self, job: dict, label: str = "") -> bool:
        """Returns True if the job was kept."""
        if job["job_id"] in self._ids:
            return False
        self._ids.add(job["job_id"])

        if self.location_ok and not self.location_ok(job.get("location", "")):
            self.counts["off_region"] += 1
            return False
        if self.title_ok and not self.title_ok(job.get("title", "")):
            self.counts["wrong_title"] += 1
            return False

        key = job_fingerprint(job.get("company", ""), job.get("title", ""), job.get("location", ""))
        if key in self.seen_keys:          # re-post of a role already judged
            self.counts["duplicate"] += 1
            return False
        if key in self._by_key:            # same role, another city/country, this run
            kept = self._by_key[key]
            if kept is not None and job.get("location", "") not in kept["location"]:
                kept["location"] += " / " + job["location"]
            self.counts["duplicate"] += 1
            return False

        if job.get("url", "").split("?")[0] in self.seen_urls:
            self._by_key[key] = None       # remember it, so another country's copy isn't "new"
            self.counts["already_seen"] += 1
            return False

        company = job.get("company", "").lower().strip()
        if self.max_per_company and self._company_counts.get(company, 0) >= self.max_per_company:
            self.counts["company_cap"] += 1
            return False
        self._company_counts[company] = self._company_counts.get(company, 0) + 1

        if self.source:
            job["source"] = self.source
        if label:
            job["searched"] = label
        self._by_key[key] = job
        self.jobs.append(job)
        self.counts["kept"] += 1
        return True

    def summary(self) -> str:
        dropped = ", ".join(f"{n} {name.replace('_', ' ')}"
                            for name, n in self.counts.items() if name != "kept" and n)
        return f"{self.counts['kept']} kept" + (f" ({dropped})" if dropped else "")


def fetch_jd_guest(job_id_or_url: str) -> str:
    """LinkedIn JD via the logged-out guest endpoint — no browser, no Playwright.

    Accepts a job dict's "li_<id>" job_id, a bare numeric id, or a /jobs/view/ URL.
    Returns "" on any failure; the caller decides what to do about it.
    """
    return fetch_jd_guest_detail(job_id_or_url)[0]


def parse_li_criteria(soup: BeautifulSoup) -> dict[str, str]:
    """The job-criteria block under a guest JD: {"Seniority level": ..., "Employment
    type": ..., "Job function": ..., "Industries": ...}. {} when the page has none."""
    out = {}
    for li in soup.select("li.description__job-criteria-item"):
        h, v = li.find("h3"), li.find("span")
        if h and v:
            out[h.get_text(strip=True)] = v.get_text(strip=True)
    return out


def fetch_jd_guest_detail(job_id_or_url: str) -> tuple[str, dict[str, str]]:
    """Same request as fetch_jd_guest, also returning the criteria block.

    The freelance feed needs "Employment type" because LinkedIn's guest search
    ignores the f_JT job-type filter: measured 2026-11-26, f_JT=C and f_JT=P both
    returned only Full-time postings. The type has to be read per posting.
    Returns ("", {}) on any failure.
    """
    m = re.search(r"(\d{8,})", job_id_or_url or "")
    if not m:
        return "", {}
    r = _li_get_with_retry(
        f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{m.group(1)}")
    if r is None:
        return "", {}
    soup = BeautifulSoup(r.text, "html.parser")
    el = soup.select_one("div.show-more-less-html__markup, div.description__text")
    return (el.get_text("\n", strip=True) if el else ""), parse_li_criteria(soup)


# IIMJobs and Hirist are one platform (Info Edge) behind one backend. Their job
# pages are Next.js shells: the description is not in the HTML at all, it is fetched
# client-side afterwards. Selecting on the rendered DOM is what made every one of the
# 39 IIMJobs/Hirist JDs garbage on 2026-09-30 — and the containers carry MUI hashed
# class names (mui-style-12ypbxt) that change on their next deploy, so no selector
# would have stayed fixed either. The endpoint the page calls needs no auth, no
# cookie and no browser, which also takes these JDs from ~8s each to well under one.
INFOEDGE_JD_API = {
    "hirist":  ("https://gladiator.hirist.tech/job/detail",  "https://www.hirist.tech/"),
    "iimjobs": ("https://gladiator.iimjobs.com/job/detail", "https://www.iimjobs.com/"),
}

# Every job URL on both sites ends in the numeric job code: /j/<slug>-1737122
_INFOEDGE_CODE_RE = re.compile(r"-(\d{5,})(?:\.html)?/?$")


def fetch_jd_infoedge(job: dict) -> str:
    """JD text for an IIMJobs or Hirist posting. Returns "" on any failure.

    Also repairs job["company"] from the same response. The listing cards only show
    the employer when the posting names it, so the scraper's fallbacks used to record
    the experience range instead — "Product Lead - FinTech @ 5 - 8 yrs". The API
    carries the real name, and for an anonymous posting it carries IIMJobs' own
    placeholder ("Good Co."), which is at least true.
    """
    url = job.get("url", "")
    m = _INFOEDGE_CODE_RE.search((url or "").split("?")[0])
    if not m:
        print(f"  ⚠️  JD fetch (Info Edge): no job code in {url!r}")
        return ""
    # Route by the URL's own site: the two have SEPARATE id spaces, and asking one
    # host for the other's job code returns a different job with a 200. Job 1676036 is
    # TELUS Digital on hirist and J.P. Morgan on iimjobs.
    site = "hirist" if "hirist" in url else "iimjobs"
    api, referer = INFOEDGE_JD_API[site]
    try:
        r = _LI_GET(f"{api}?jobcode={m.group(1)}", timeout=20,
                    headers={"Referer": referer})
        if r.status_code != 200:
            print(f"  ⚠️  JD fetch ({site}): API returned {r.status_code} for job {m.group(1)}")
            return ""
        data = (r.json() or {}).get("data") or {}
    except Exception as e:
        print(f"  ⚠️  JD fetch ({site}): {type(e).__name__}: {e}")
        return ""

    company = ((data.get("companyData") or {}).get("companyName") or "").strip()
    if company:
        job["company"] = company

    # introText is an HTML fragment (<p>, <b>, <br/>), not plain text.
    intro = data.get("introText") or data.get("jobJdContent") or ""
    if not intro:
        print(f"  ⚠️  JD fetch ({site}): no introText for job {m.group(1)}")
        return ""
    return BeautifulSoup(intro, "html.parser").get_text("\n", strip=True)[:4000]


# A JD shorter than this can't carry responsibilities and requirements — it's a
# stub, a paywall, or a fragment of chrome.
MIN_JD_CHARS = 300

# A JD at least this long is not "thin", whatever the model says — see extract_features.
THIN_JD_MAX_CHARS = 1_500

# Category navigation that IIMJobs/Hirist render on every page. When the old
# largest-<div> fallback fired, this is what it returned as the "job description".
_JD_MENU_SIGNATURES = (
    "banking & financefinance & accounts",
    "finance & accountsbanking",
    "it & systemssales & marketing",
    "sales & marketingit & systems",
)

def is_garbage_jd(text: str) -> bool:
    """True when the text isn't a job description.

    Deliberately NOT checking for sentence punctuation: plenty of real Naukri JDs
    are bullet lists with no full stops, and rejecting those would throw away good
    jobs (Parth's call, 2026-09-30). Length and the known menu signatures are enough.
    """
    stripped = (text or "").strip()
    if len(stripped) < MIN_JD_CHARS:
        return True
    squashed = re.sub(r"\s+", "", stripped).lower()
    return any(sig.replace(" ", "") in squashed for sig in _JD_MENU_SIGNATURES)


# Set by fetch_jd_text: True when its last "" was a passing failure (LinkedIn refusing
# every retry with a 429, Naukri serving a blank page) rather than a listing that has
# no readable JD. Read it through jd_fetch_was_transient().
_JD_FETCH_TRANSIENT = False


def jd_fetch_was_transient() -> bool:
    """Whether the last fetch_jd_text() that returned "" failed for a passing reason,
    so the same URL is worth fetching again on a later run."""
    return _JD_FETCH_TRANSIENT


def fetch_jd_text(job: dict) -> str:
    global _JD_FETCH_TRANSIENT
    _JD_FETCH_TRANSIENT = False
    return _fetch_jd_text(job)


def _fetch_jd_text(job: dict) -> str:
    """Fetch and extract the full job description text from the job URL.

    Never raises — every failure path prints WHY before returning "", so a
    run's logs show real fetch outcomes instead of a silent 0-vs-100% JD
    rate that looks identical either way. Ported from job-automation
    2026-08-2x alongside the JD-capture patch — this repo (pm-job-hunt) is
    the one actually running in production, so this is where the real
    fetch failures need to be visible."""
    global _JD_FETCH_TRANSIENT
    url    = job.get("url", "")
    source = job.get("source", "")
    if not url:
        print(f"  ⚠️  JD fetch ({source or 'unknown source'}): no URL on this row — cannot fetch.")
        return ""
    try:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

        if source.startswith("LinkedIn"):   # "LinkedIn" (India) and "LinkedIn Gulf"
            # Guest endpoint: no browser at all, and it fetched 2570 of 2575 JDs in
            # the global probe plus every JD in the first two live runs. Playwright
            # is gone — it cost a 300MB chromium install per workflow run and a
            # browser process for what is a plain HTTP GET.
            giveups0 = LI_LIMITER.giveups
            jd = fetch_jd_guest(job.get("job_id", "") or url)
            if not jd:
                print(f"  ⚠️  JD fetch ({source}): guest endpoint returned nothing for {url}")
                # Refused after every retry = throttled, not a JD-less listing.
                _JD_FETCH_TRANSIENT = LI_LIMITER.giveups > giveups0
            return jd

        elif source == "Wellfound":
            # Listings used to carry the JD inline; since ~late Nov 2026 they don't, so
            # fall back to the job's own page. Keep the inline path in case it returns.
            return job.get("jd_inline", "") or fetch_jd_wellfound(url)

        elif source in ("Hirist/IIMJobs", "IIMJobs"):
            return fetch_jd_infoedge(job)

        elif source == "Naukri":
            # Naukri blocks plain requests — use Selenium
            driver = None
            try:
                driver = make_driver()
            except Exception as e:
                print(f"  ⚠️  JD fetch ({source}): could not start Chrome/Selenium — {type(e).__name__}: {e}")
                return ""

            try:
                driver.get(url)
                time.sleep(4)
                soup = BeautifulSoup(driver.page_source, "html.parser")

                selectors = [
                    "div.styles_JDC__dang-inner-html__wyFgJ",
                    "div[class*='dang-inner-html']",
                    "div[class*='job-desc']",
                    "section[class*='job-desc']",
                    "div[class*='jd-']",
                    "div[class*='description']",
                ]

                for sel in selectors:
                    try:
                        el = soup.select_one(sel)
                        if el:
                            txt = el.get_text(separator="\n", strip=True)
                            if len(txt) > 100:
                                return txt[:4000]
                    except: pass

                # The largest-<div> fallback that used to live here is GONE (2026-09-30):
                # when no selector matched it returned the biggest text block on the page,
                # which is the category nav, and that was classified as the job description.
                # Returning nothing is honest — the caller routes a JD-less job down the
                # UNVERIFIED path instead of inventing a decision from a menu.
                page_title = (soup.title.string.strip() if soup.title and soup.title.string else "")
                # A page with no <title> at all is Naukri's bot wall, not the listing:
                # all 12 Naukri rows filed UNVERIFIED on 2026-12-02 were this.
                if not page_title:
                    _JD_FETCH_TRANSIENT = True
                print(f"  ⚠️  JD fetch ({source}): page loaded but no JD text matched — "
                      f"page title: {page_title!r}, landed at: {driver.current_url!r}")

            except Exception as e:
                print(f"  ⚠️  JD fetch ({source}): {type(e).__name__}: {e}")
            finally:
                if driver:
                    try: driver.quit()
                    except: pass

        else:
            print(f"  ⚠️  JD fetch: unrecognized source {source!r} — no fetch method wired up for it.")

    except Exception as e:
        print(f"  ⚠️  JD fetch ({source}): unexpected error before dispatch — {type(e).__name__}: {e}")

    return ""


# ─────────────────────────────────────────────
# CLAUDE AI EVALUATOR
# ─────────────────────────────────────────────
# The old EVAL_PROMPT asked the model for a decision, carried a hardcoded profile
# (which omitted most of Parth's experience, so the model invented gaps that were
# simply false), and shipped a ~20/35/45 distribution quota plus two "when in doubt
# pick Maybe" lines. An audit of 461 rows found 81 in the wrong tab.
#
# It now extracts FEATURES only. decision_rules.decide() applies the policy, so the
# same JD produces the same tab every time. The profile comes from the
# CANDIDATE_PROFILE secret — never hardcoded, never logged (this repo is public).
FEATURE_PROMPT_TEMPLATE = """You are extracting structured facts about a job listing for a
Senior Product Manager (10+ years) job-hunting in India. You do NOT decide whether to apply —
separate code does that from the fields you return. Report only what the listing supports.

CANDIDATE PROFILE
{profile}

DEFINITIONS

domain_class:
- core: consumer or B2B commerce, marketplaces, D2C, quick-commerce, payments/checkout,
  consumer fintech & lending, growth/CRO/retention/lifecycle roles in ANY consumer app,
  search/recs/personalization, health & wellness e-commerce, food-tech, consumer AI products.
- adjacent: general B2B SaaS, HR-tech, ed-tech, travel, adtech/martech, insurance, banking
  digital (non-ops), gaming, data/analytics platforms, internal tools.
- non_core: everything else.

hard_blockers — include one ONLY if the JD EXPLICITLY requires it. "Preferred", "nice to
have", "a plus" is never a blocker. Allowed values:
- mandatory_cs_or_engineering_degree (includes "IIT/NIT/BITS required")
- other_mandatory_degree (MBBS, B.Pharm, CA)
- deep_infra_security_networking
- clinical_or_payer_healthcare_ops
- post_trade_aml_compliance_accounting
- manufacturing_erp_industrial
- specialist_hardware (semiconductors, mining, energy/grid, medical devices, drones)
- pure_supply_chain_logistics_saas
- mandatory_platform_certification (hands-on SFMC, ServiceNow, Workday, SAP, Oracle HCM required)
A supply-chain or ops role INSIDE a consumer e-commerce company is NOT a blocker — that is adjacent.

years_min / years_max — fill ONLY from numbers explicitly stated in the JD text or the
"Stated Experience" field. If the listing states no numbers, return null for BOTH. Never infer
years from the title, from seniority wording, or from company stage. "5+ years" means
years_min 5 and years_max null. "3-6 years" means years_min 3 and years_max 6.

is_pm_role — false for product marketing (PMM), business analyst, scrum master, project or
program manager, category manager, business development, account management, engineering and
analyst titles, even when the listing calls them "product".

jd_quality — "garbage" if the text is a site navigation/category menu or is unrelated to the
role; "thin" if it has no responsibilities and no requirements; otherwise "ok".

fit_score — 0-100, how well the CANDIDATE PROFILE above matches this role, judged as if the
blockers did not exist (the code applies those separately).

gap — must name something genuinely absent from the candidate profile above. Never invent a
gap the profile already contradicts. "None" if there is no real gap.

EXAMPLES

Input: Snapmint — "Senior Product Manager - Search" | 5-8 yrs | e-commerce search relevance,
ranking, and BNPL checkout funnel.
Output: {{"is_pm_role": true, "title_level": "senior", "years_min": 5, "years_max": 8,
"domain_class": "core", "hard_blockers": [], "requires_managing_pms": null,
"jd_quality": "ok", "fit_score": 85,
"reason": "E-commerce search and BNPL checkout match directly", "gap": "None"}}

Input: Wrike — "Senior Product Manager (Platform & AI)" | 4+ years hands-on B2B SaaS platform
and AI features for enterprise collaboration.
Output: {{"is_pm_role": true, "title_level": "senior", "years_min": 4, "years_max": null,
"domain_class": "adjacent", "hard_blockers": [], "requires_managing_pms": null,
"jd_quality": "ok", "fit_score": 55,
"reason": "Strong PM craft, but enterprise B2B SaaS is unfamiliar", "gap": "Enterprise SaaS platform ownership"}}

Input: Cohesity — "Senior Product Manager" | enterprise storage, distributed filesystems,
backup infrastructure; CS degree required.
Output: {{"is_pm_role": true, "title_level": "senior", "years_min": null, "years_max": null,
"domain_class": "non_core", "hard_blockers": ["deep_infra_security_networking",
"mandatory_cs_or_engineering_degree"], "requires_managing_pms": null,
"jd_quality": "ok", "fit_score": 20,
"reason": "Storage infrastructure product, no consumer overlap", "gap": "Distributed systems depth"}}

Record your answer with the record_features tool."""

FEATURES_TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "is_pm_role":     {"type": "boolean",
                           "description": "True only for genuine product-manager roles."},
        "title_level":    {"type": "string",
                           "enum": ["intern", "apm", "pm", "senior", "lead_principal",
                                    "group_director", "vp_plus"]},
        "years_min":      {"type": ["integer", "null"],
                           "description": "Only if explicitly stated; else null."},
        "years_max":      {"type": ["integer", "null"],
                           "description": "Only if explicitly stated; else null."},
        "domain_class":   {"type": "string", "enum": ["core", "adjacent", "non_core"]},
        "hard_blockers":  {"type": "array", "items": {"type": "string"},
                           "description": "Only explicitly required blockers, never 'preferred'."},
        "requires_managing_pms": {"type": ["integer", "null"],
                                  "description": "Number of PMs to manage, if stated."},
        "jd_quality":     {"type": "string", "enum": ["ok", "thin", "garbage"]},
        "fit_score":      {"type": "integer", "description": "0-100 fit, ignoring blockers."},
        "reason":         {"type": "string", "description": "Max 10 words."},
        "gap":            {"type": "string", "description": "Max 6 words, or 'None'."},
    },
    # stated_max_ctc_lpa was dropped on 2026-10-27: it was non-null in 0 of 39 recent
    # jobs and ~3 of 1,191 over a week, so it cost output tokens on every call to feed
    # a rule that never fired.
    "required": ["is_pm_role", "title_level", "years_min", "years_max", "domain_class",
                 "hard_blockers", "requires_managing_pms",
                 "jd_quality", "fit_score", "reason", "gap"],
}

VALID_BLOCKERS = {
    "mandatory_cs_or_engineering_degree", "other_mandatory_degree",
    "deep_infra_security_networking", "clinical_or_payer_healthcare_ops",
    "post_trade_aml_compliance_accounting", "manufacturing_erp_industrial",
    "specialist_hardware", "pure_supply_chain_logistics_saas",
    "mandatory_platform_certification",
    # Gulf only. Both are absolute bars on a non-citizen applicant rather than
    # judgment calls, so decision_rules treats them as categorical.
    "nationals_only_or_localisation", "mandatory_arabic",
}

# Appended to the feature prompt for the Gulf feed. The India prompt says nothing about
# relocation or language, and without this the model scored "needs a work visa" as a
# gap on every Gulf role — which is the normal condition of the entire GCC job market.
GULF_FEATURE_NOTE = """

GULF CONTEXT (this listing is in the GCC)
The candidate is an Indian citizen, in India, ready to relocate to the UAE, Saudi
Arabia, Qatar, Bahrain, Oman or Kuwait on the employer-sponsored work visa that is
standard across the GCC. Needing that visa is NEVER a gap and never a blocker, unless
the listing explicitly rules out candidates who require sponsorship.

Two extra hard_blockers apply here, and only when the listing states them:
- nationals_only_or_localisation: restricted to local citizens — "UAE Nationals only",
  "Emiratisation", "Saudi nationals only", "Saudization", "Qatari/Kuwaiti/Omani/
  Bahraini nationals only".
- mandatory_arabic: Arabic listed among the requirements, including as part of a list
  ("Fluency in English and Arabic"). Arabic as "preferred", "a plus" or "a bonus" is
  NOT a blocker. A requirement to read or write Arabic counts; NLP, right-to-left
  rendering or localisation work does not.

A preference for candidates already in the country, or for immediate joiners, is not a
blocker — the candidate can relocate."""


# A posting whose own TITLE says associate/assistant/junior/trainee is aimed well
# below 9+ years, and that is not a judgment call — it is the words the employer
# published. The model's title_level is not used for this: on 2026-10-09 it labelled
# 41 jobs "apm", of which only 29 had a junior title; the other 12 were ordinary PM
# titles ("Product Manager @ Zepto", "Growth Manager @ FRND") where it had read an
# "Associate Product Manager" line out of the JD body.
#
# "Associate Director/VP/Principal/Partner" is senior and must not match, so a leading
# bare "Associate" excludes those. "Assistant Manager" is deliberately NOT here: in
# India that band runs well into mid-level.
_JUNIOR_TITLE_RE = re.compile(
    r"\b(?:associate|assistant)\s+(?:technical\s+)?product\b"
    r"|\bapm\b"
    r"|\b(?:junior|jr\.?|trainee|graduate|intern|internship|entry[-\s]level|fresher)\b"
    r"|^associate\b(?!\s*[-,]?\s*(?:director|vice|vp|principal|partner|general))",
    re.I)


def title_says_junior(title: str) -> bool:
    """True when the published title itself is an associate/junior/intern posting."""
    return bool(_JUNIOR_TITLE_RE.search(" ".join((title or "").split())))


def build_feature_prompt(region_note: str = "") -> str:
    """Profile + definitions + few-shots, plus any regional appendix.

    Never log the result — it embeds the profile. `region_note` is appended rather than
    interpolated so the cached prefix stays byte-identical within a feed (the whole
    block is one cache entry; a per-job difference would defeat the cache entirely).
    """
    from candidate_profile import load_candidate_profile
    return FEATURE_PROMPT_TEMPLATE.format(profile=load_candidate_profile()) + region_note


def _load_api_key() -> str:
    """Load Anthropic API key — env var first (GitHub Actions), then config.py (local)."""
    # GitHub Actions / hosted: key is in ANTHROPIC_API_KEY environment variable
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if key:
        return key
    # Local fallback: read from config.py in the same folder
    import importlib, sys as _sys
    base_dir = os.path.dirname(os.path.abspath(__file__))
    if base_dir not in _sys.path:
        _sys.path.insert(0, base_dir)
    try:
        cfg = importlib.import_module("config")
        key = getattr(cfg, "ANTHROPIC_API_KEY", "")
    except ImportError:
        pass
    if not key or key == "PASTE_YOUR_ANTHROPIC_KEY_HERE":
        raise RuntimeError("Set ANTHROPIC_API_KEY env var or add key to config.py")
    return key


# ── Workload Identity Federation (keyless auth from GitHub Actions)
# Console API keys expire (the 2026-11-19 keys died on 2026-12-19 and every run failed
# with 401 until a new one was pasted in). With federation the run proves who it is
# with GitHub's own OIDC token and trades it for a short-lived Anthropic token, so
# there is no stored key to expire. Set up in the Console under Workload identity;
# the three IDs below are repo variables, not secrets.
#
# Federation is used when ANTHROPIC_FEDERATION_RULE_ID and ANTHROPIC_ORGANIZATION_ID
# are both set (non-empty — the workflows pass `vars.X`, which is "" until the
# variable exists). Otherwise the API key path below is unchanged, so local runs and
# a workflow without the variables keep working.
WIF_TOKEN_URL = "https://api.anthropic.com/v1/oauth/token"
WIF_AUDIENCE  = "https://api.anthropic.com"
# Renew this long before expiry. GitHub's JWT lives ~5 min, which caps the Anthropic
# token at about 10, so a 3-hour PM Eval run renews many times.
WIF_REFRESH_MARGIN_S = 120

_wif_token = {"value": "", "expires_at": 0.0}


def wif_configured() -> bool:
    return bool(os.environ.get("ANTHROPIC_FEDERATION_RULE_ID", "").strip()
                and os.environ.get("ANTHROPIC_ORGANIZATION_ID", "").strip())


def _wif_assertion() -> str:
    """A fresh OIDC JWT from the identity provider.

    GitHub's JWTs carry a jti and Anthropic accepts each one only once, so this asks
    GitHub for a new one on every exchange instead of reusing the last."""
    literal = os.environ.get("ANTHROPIC_IDENTITY_TOKEN", "").strip()
    if literal:
        return literal
    path = os.environ.get("ANTHROPIC_IDENTITY_TOKEN_FILE", "").strip()
    if path:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    url   = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL", "")
    token = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")
    if not (url and token):
        raise ClaudeAPIError(
            "Federation is configured but there is no identity token: the workflow "
            "needs `permissions: id-token: write`")
    resp = requests.get(url, params={"audience": WIF_AUDIENCE},
                        headers={"Authorization": f"Bearer {token}"}, timeout=20)
    if resp.status_code != 200:
        raise ClaudeAPIError(f"HTTP {resp.status_code} asking GitHub for an OIDC token")
    value = (resp.json() or {}).get("value", "")
    if not value:
        raise ClaudeAPIError("GitHub returned no OIDC token")
    return value


def _wif_access_token() -> str:
    """The cached Anthropic access token, exchanged again when it is near expiry."""
    if _wif_token["value"] and time.time() < _wif_token["expires_at"] - WIF_REFRESH_MARGIN_S:
        return _wif_token["value"]
    body = {
        "grant_type":         "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion":          _wif_assertion(),
        "federation_rule_id": os.environ["ANTHROPIC_FEDERATION_RULE_ID"].strip(),
        "organization_id":    os.environ["ANTHROPIC_ORGANIZATION_ID"].strip(),
    }
    for env, field in (("ANTHROPIC_WORKSPACE_ID", "workspace_id"),
                       ("ANTHROPIC_SERVICE_ACCOUNT_ID", "service_account_id")):
        if os.environ.get(env, "").strip():
            body[field] = os.environ[env].strip()
    resp = requests.post(WIF_TOKEN_URL, json=body, timeout=20)
    if resp.status_code != 200:
        # The 401 is deliberately opaque; the Console says which check failed.
        raise ClaudeAPIError(
            f"HTTP {resp.status_code} from the federation token exchange — "
            f"{_api_error_detail(resp)}. See the Console's Workload identity → "
            f"authentication history for the reason.")
    data = resp.json() or {}
    _wif_token["value"] = data.get("access_token", "")
    _wif_token["expires_at"] = time.time() + int(data.get("expires_in") or 0)
    if not _wif_token["value"]:
        raise ClaudeAPIError("Federation token exchange returned no access token")
    return _wif_token["value"]


def _auth_headers() -> dict:
    """Credential header for a Messages API call: federated bearer token when
    configured, else the API key."""
    if wif_configured():
        return {"Authorization": f"Bearer {_wif_access_token()}"}
    return {"x-api-key": _load_api_key()}


def auth_mode() -> str:
    return "workload identity federation" if wif_configured() else "API key"


ANTHROPIC_MODEL = "claude-haiku-4-5-20251001"

# Haiku 4.5, USD per million tokens. Cache writes cost 1.25x base, reads 0.1x.
PRICE_PER_MTOK = {"input": 1.0, "output": 5.0, "cache_write": 1.25, "cache_read": 0.10}

# Accumulated across every claude_structured call in the process, so a run can be
# costed without every caller threading usage back up.
TOKEN_USAGE = Counter()

# Longest JD text sent to the model, in characters (~2,500 tokens). Only the extreme
# tail is cut: requirements and blockers sit near the top, and the sheet still stores
# the full JD. Sizes are logged per run so this can be tuned from data.
JD_PROMPT_MAX_CHARS = 4_000

# When a JD exceeds the cap, keep the head AND the tail rather than just the head.
# Requirements, the stated experience range and education lines sit at the END of most
# JDs, and those are precisely what years_min/years_max and hard_blockers are read
# from. At the old 10,000-char cap only 10 of 512 JDs were truncated at all, so a
# head-only slice cost nothing; at 4,000 it fires on most of them — the measured
# average is 4,549 and p90 is 7,706 — which makes the strategy matter.
#
# Widened from 1,400 on 2026-11-02. With the smaller tail, extraction of the two
# fields that come from the requirements block fell measurably in the first run after
# the cap dropped: years_min 84% -> 58% of jobs, years_max 58% -> 36%, while
# hard_blockers held at ~30%. Rules 6 and 7 read those numbers, so losing them pushes
# decisions onto fit alone. Blockers survived because they tend to appear earlier in
# the requirements list than the experience line does.
#
# The cap itself is unchanged, so this costs nothing — it only moves the boundary
# between the prose we drop and the requirements we keep. It stops at half the budget
# so the head stays at least as large: domain_class and fit_score are read from the
# opening, and rule 8 — the most common path to a decision — rests on both.
JD_PROMPT_TAIL_CHARS = 2_000
_JD_ELISION = "\n[... middle of the description omitted ...]\n"

JD_SENT_CHARS: list = []


def jd_for_prompt(jd_text: str) -> str:
    """The JD as the model sees it: whole when short, otherwise head + tail.

    The result is never longer than JD_PROMPT_MAX_CHARS.
    """
    jd_text = jd_text or ""
    if len(jd_text) <= JD_PROMPT_MAX_CHARS:
        return jd_text
    head = JD_PROMPT_MAX_CHARS - JD_PROMPT_TAIL_CHARS - len(_JD_ELISION)
    return jd_text[:head] + _JD_ELISION + jd_text[-JD_PROMPT_TAIL_CHARS:]


def usage_cost_usd(usage: Counter | dict | None = None) -> float:
    u = TOKEN_USAGE if usage is None else usage
    return (u.get("input_tokens", 0) * PRICE_PER_MTOK["input"]
            + u.get("output_tokens", 0) * PRICE_PER_MTOK["output"]
            + u.get("cache_creation_input_tokens", 0) * PRICE_PER_MTOK["cache_write"]
            + u.get("cache_read_input_tokens", 0) * PRICE_PER_MTOK["cache_read"]) / 1e6


def print_token_report(jobs_evaluated: int = 0) -> None:
    """Tokens and cost for the whole process. Counts only — never prompt text.

    Cache reads are the number to watch: the static prefix (profile + definitions +
    few-shots) is ~2.5k tokens on every job, so if reads stay at 0 the cache_control
    block isn't taking and we're paying full price for the same text 150 times a run.
    """
    u           = TOKEN_USAGE
    fresh       = u.get("input_tokens", 0)
    cache_write = u.get("cache_creation_input_tokens", 0)
    cache_read  = u.get("cache_read_input_tokens", 0)
    output      = u.get("output_tokens", 0)
    total_input = fresh + cache_write + cache_read

    print(f"  Tokens: {u.get('calls', 0)} call(s)  "
          f"in {total_input:,} (fresh {fresh:,}, cache write {cache_write:,}, "
          f"cache read {cache_read:,})  out {output:,}")
    if jobs_evaluated:
        print(f"          avg {total_input // jobs_evaluated:,} in / "
              f"{output // jobs_evaluated:,} out per job")
    if JD_SENT_CHARS:
        sizes = sorted(JD_SENT_CHARS)
        p90 = sizes[min(len(sizes) - 1, int(len(sizes) * 0.9))]
        cut = sum(1 for n in sizes if n > JD_PROMPT_MAX_CHARS)
        print(f"  JD chars: {len(sizes)} sent, avg {sum(sizes) // len(sizes):,}, "
              f"p90 {p90:,}, max {sizes[-1]:,}; {cut} cut at {JD_PROMPT_MAX_CHARS:,}")
    line = f"  Cost:   ${usage_cost_usd():.4f}"
    if cache_read or cache_write:
        uncached = (total_input * PRICE_PER_MTOK["input"]
                    + output * PRICE_PER_MTOK["output"]) / 1e6
        line += f"  (${uncached:.4f} without caching — saved ${uncached - usage_cost_usd():.4f})"
    print(line)


ANTHROPIC_URL   = "https://api.anthropic.com/v1/messages"

class ClaudeSchemaError(RuntimeError):
    """Claude replied, but not in the shape the caller demanded."""

class ClaudeAPIError(RuntimeError):
    """The Messages API refused the call. Carries the API's own error message."""


def _api_error_detail(resp) -> str:
    """The API's own reason for refusing, for the log.

    raise_for_status() reports only the status and URL, which is how a run of 519 jobs
    aborted at job 340 on 2026-10-09 with three consecutive "400 Bad Request" and
    nothing to act on; the cause was an exhausted credit balance. The error body names
    it, and it echoes no part of the prompt, so it is safe in a public log.
    """
    try:
        err = (resp.json() or {}).get("error") or {}
        if err.get("message"):
            return f"{err.get('type', 'error')}: {err['message']}"
    except ValueError:
        pass
    return (resp.text or "")[:300]


def preflight_api_check() -> None:
    """One minimal call before any scraping. Raises ClaudeAPIError if the API won't
    serve us.

    When the balance ran out on 2026-10-09 every scheduled run still searched
    LinkedIn and fetched JDs at 1 req/s for minutes before its first evaluation call
    failed — Actions minutes and LinkedIn traffic spent to discover something one
    request answers. max_tokens=1 on a one-word prompt, so this costs about $0.00002.
    """
    resp = requests.post(
        ANTHROPIC_URL,
        headers={"Content-Type": "application/json", **_auth_headers(),
                 "anthropic-version": "2023-06-01"},
        json={"model": ANTHROPIC_MODEL, "max_tokens": 1,
              "messages": [{"role": "user", "content": "ping"}]},
        timeout=20,
    )
    if not 200 <= resp.status_code < 300:
        raise ClaudeAPIError(
            f"HTTP {resp.status_code} from the Messages API ({auth_mode()}) — {_api_error_detail(resp)}")

class ClaudeEnumError(ClaudeSchemaError):
    """A required field held a value outside its enum. Carries the reply so a caller
    that can tolerate it (PM Eval) doesn't have to pay for the same failing call again."""
    def __init__(self, message: str, payload: dict, field: str):
        super().__init__(message)
        self.payload = payload
        self.field = field

# Cache lifetime for the static prompt block. PM Eval runs every 30 minutes, so the
# default 5-minute cache expired before every single run and the ~4,600-token block
# was re-written (1.25x) each time. One hour spans the gap: written once, read after.
CACHE_TTL = "1h"

def claude_structured(prompt: str, tool_name: str, tool_description: str,
                      input_schema: dict, max_tokens: int = 300,
                      timeout: int = 30,
                      temperature: float | None = None,
                      cached_prefix: str | None = None) -> tuple[dict, dict]:
    """
    Call Claude and get back a dict matching input_schema, via a forced tool call.

    Every failure — HTTP error, no tool_use block, missing required field, value
    outside its enum — raises. Callers must translate that into a retryable
    "Error", never into a real decision: string-prefix parsing used to fall back
    to Skip on a malformed reply, and since Skip is written to the Sheet and
    deduped forever, one bad response silently blackholed a job for good.

    temperature is only sent when given, so existing callers (Gulf, Global) keep the
    API default they were tuned against; the PM Eval feature call passes 0 so the
    same JD doesn't drift between tabs across runs.

    cached_prefix marks the static part of the prompt (profile + definitions +
    few-shots, ~3,300 tokens) with cache_control, so it is billed once per cache
    window instead of once per job; `prompt` then carries only the per-job text.
    Anything job-specific MUST stay in `prompt` — a JD inside the cached block would
    change the prefix on every call and defeat the cache entirely. Default 5-minute
    TTL. Haiku's minimum cacheable prefix is 2048 tokens, which the static block
    clears; a shorter prefix is simply not cached and costs nothing extra.

    Returns (tool input dict, usage dict). Usage is also accumulated into
    TOKEN_USAGE so a whole run can be costed without threading it through callers.
    """
    if cached_prefix:
        content = [
            {"type": "text", "text": cached_prefix,
             "cache_control": {"type": "ephemeral", "ttl": CACHE_TTL}},
            {"type": "text", "text": prompt},
        ]
    else:
        content = prompt

    body = {
        "model":       ANTHROPIC_MODEL,
        "max_tokens":  max_tokens,
        "messages":    [{"role": "user", "content": content}],
    }
    if temperature is not None:
        body["temperature"] = temperature

    def _post(req_body: dict):
        return requests.post(
            ANTHROPIC_URL,
            headers={"Content-Type": "application/json", **_auth_headers(),
                     "anthropic-version": "2023-06-01"},
            json={
                **req_body,
                "tools":       [{"name": tool_name, "description": tool_description,
                                 "input_schema": input_schema}],
                "tool_choice": {"type": "tool", "name": tool_name},
            },
            timeout=timeout,
        )

    resp = _post(body)
    if cached_prefix and resp.status_code == 400 and "ttl" in (resp.text or "").lower():
        # The API refused the 1-hour TTL: fall back to the default 5-minute cache for
        # this call (and say so) rather than failing every job in the run.
        print("    (1h cache TTL refused by the API; using the default 5-minute cache)")
        body["messages"][0]["content"][0]["cache_control"] = {"type": "ephemeral"}
        resp = _post(body)

    if not 200 <= resp.status_code < 300:
        raise ClaudeAPIError(
            f"HTTP {resp.status_code} from the Messages API — {_api_error_detail(resp)}")

    data = resp.json()

    usage = data.get("usage", {}) or {}
    TOKEN_USAGE["calls"] += 1
    for field in ("input_tokens", "output_tokens",
                  "cache_creation_input_tokens", "cache_read_input_tokens"):
        TOKEN_USAGE[field] += usage.get(field, 0) or 0

    block = next((b for b in data.get("content", [])
                  if b.get("type") == "tool_use" and b.get("name") == tool_name), None)
    if block is None:
        raise ClaudeSchemaError(f"no {tool_name} tool_use block in response "
                                f"(stop_reason={data.get('stop_reason')!r})")
    payload = block.get("input") or {}
    if not isinstance(payload, dict):
        raise ClaudeSchemaError(f"{tool_name} input was {type(payload).__name__}, not an object")

    props = input_schema.get("properties", {})
    for field in input_schema.get("required", []):
        if field not in payload:
            raise ClaudeSchemaError(f"{tool_name} input missing required field {field!r}")
        allowed = props.get(field, {}).get("enum")
        if allowed and payload[field] not in allowed:
            raise ClaudeEnumError(f"{field}={payload[field]!r} is not one of {allowed}",
                                  payload, field)
    return payload, data.get("usage", {})


EVAL_TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["Apply", "Maybe", "Skip"],
                     "description": "The recommendation for this candidate."},
        "reason":   {"type": "string", "description": "One line, max 15 words."},
        "gap":      {"type": "string", "description": "Biggest gap, or 'None'."},
    },
    "required": ["decision", "reason", "gap"],
}

def evaluate_job(job: dict, prompt_template: str) -> dict:
    """Fetch full JD then ask Claude for the decision directly. Returns decision/reason/gap/jd.

    This is the decision-style path, now used by the GULF feed only — it passes
    GULF_EVAL_PROMPT. The India PM Eval feed extracts features instead and decides in
    code (see evaluate_job_features / decision_rules.decide), which is why there is no
    default prompt here any more."""
    if not prompt_template:
        raise ValueError("evaluate_job needs an explicit prompt_template "
                         "(PM Eval uses evaluate_job_features instead)")
    title    = job.get("title", "")
    company  = job.get("company", "")
    location = job.get("location", "")
    source   = job.get("source", "")

    # Fetch the actual job description
    jd_text = fetch_jd_text(job)
    if jd_text:
        job_context = (
            "Job Title: " + title + "\n"
            + "Company: " + company + "\n"
            + "Location: " + location + "\n"
            + "Source: " + source + "\n\n"
            + "Full Job Description:\n" + jd_text
        )
    else:
        job_context = (
            "Job Title: " + title + "\n"
            + "Company: " + company + "\n"
            + "Location: " + location + "\n"
            + "Source: " + source + "\n"
            + "(Note: Full JD could not be fetched - evaluate on title/company only)"
        )

    prompt = (prompt_template or EVAL_PROMPT) + "\n\n" + job_context

    try:
        payload, _usage = claude_structured(
            prompt,
            tool_name="record_decision",
            tool_description="Record the Apply/Maybe/Skip decision for this job listing.",
            input_schema=EVAL_TOOL_SCHEMA,
        )
        return {"decision": payload["decision"], "reason": payload["reason"],
                "gap": payload["gap"], "jd": jd_text}

    except Exception as e:
        print(f"    ⚠️  Eval error: {type(e).__name__}: {e}")
        # IMPORTANT: this must NOT be "Skip". A "Skip" decision gets written to the
        # Sheet and permanently marked as seen (dedup is URL-presence based), so a
        # billing/auth/network/schema failure would silently and permanently blackhole
        # every job it touched — they'd never be evaluated again even after the API key
        # works again. "Error" is filtered out before writing, so these jobs get
        # retried on the next run instead. Since the decision now comes from a forced
        # tool call, a malformed reply raises instead of quietly reading as Skip.
        return {"decision": "Error", "reason": f"Evaluation failed: {e}", "gap": "—", "jd": jd_text}


def _validate_features(payload: dict) -> dict:
    """Coerce and sanity-check the extracted features. Raises ClaudeSchemaError on
    anything unusable, so the caller records an Error and retries next run rather
    than deciding from a half-parsed reply."""
    out = dict(payload)

    for field in ("years_min", "years_max", "requires_managing_pms"):
        value = out.get(field)
        if value in ("", "null", "None"):
            value = None
        if value is not None:
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise ClaudeSchemaError(f"{field}={out.get(field)!r} is not an integer or null")
            if value < 0 or value > 60:
                raise ClaudeSchemaError(f"{field}={value} is out of range")
        out[field] = value

    try:
        fit = int(out.get("fit_score"))
    except (TypeError, ValueError):
        raise ClaudeSchemaError(f"fit_score={out.get('fit_score')!r} is not an integer")
    if not 0 <= fit <= 100:
        raise ClaudeSchemaError(f"fit_score={fit} is outside 0-100")
    out["fit_score"] = fit

    if not isinstance(out.get("is_pm_role"), bool):
        raise ClaudeSchemaError(f"is_pm_role={out.get('is_pm_role')!r} is not a boolean")

    blockers = out.get("hard_blockers") or []
    if not isinstance(blockers, list):
        raise ClaudeSchemaError("hard_blockers is not a list")
    # An invented blocker would silently Skip a good job, so drop unknown values
    # rather than trusting them — and say so in the log.
    unknown = [b for b in blockers if b not in VALID_BLOCKERS]
    if unknown:
        print(f"      (ignoring unrecognised blocker(s): {unknown})")
    out["hard_blockers"] = [b for b in blockers if b in VALID_BLOCKERS]

    return out


def extract_features(job: dict, jd_text: str | None = None,
                     region_note: str = "") -> tuple[dict, str]:
    """(features, jd_text) for one job. Raises on any API/schema failure.

    Pass jd_text when it has already been fetched, so the JD isn't downloaded twice.

    The local is_garbage_jd() check overrides the model: if we can see the text is a
    category menu or a stub, that is not a judgment call.
    """
    if jd_text is None:
        jd_text = fetch_jd_text(job)
    stated_experience = job.get("stated_experience", "")

    context_lines = [
        f"Job Title: {job.get('title', '')}",
        f"Company: {job.get('company', '')}",
        f"Location: {job.get('location', '')}",
        f"Source: {job.get('source', '')}",
    ]
    if stated_experience:
        context_lines.append(f"Stated Experience: {stated_experience}")

    if jd_text and not is_garbage_jd(jd_text):
        JD_SENT_CHARS.append(len(jd_text))
        context_lines.append("\nFull Job Description:\n" + jd_for_prompt(jd_text))
    else:
        context_lines.append(
            "\n(No usable job description was retrieved — set jd_quality to "
            '"garbage" and judge nothing else from its absence.)'
        )

    unverified = False
    try:
        payload, _usage = claude_structured(
            "\n".join(context_lines),
            # Everything static (profile + definitions + few-shots) is cached; only the
            # per-job lines above vary, so the prefix stays byte-identical across jobs.
            cached_prefix=build_feature_prompt(region_note),
            tool_name="record_features",
            tool_description="Record the extracted facts about this job listing.",
            input_schema=FEATURES_TOOL_SCHEMA,
            max_tokens=400,
            temperature=0,
        )
    except ClaudeEnumError as e:
        # The model answered, but with a value outside an enum (e.g. domain_class
        # "<UNKNOWN>"). At temperature 0 it answers the same way next run, so raising
        # meant paying for this exact call every 30 minutes forever. Treat it as an
        # unreadable listing instead: the code-side rules turn that into a Maybe
        # flagged "UNVERIFIED JD" for a human to look at, never a Skip.
        print(f"    (unusable {e.field!r} in the reply; filing as UNVERIFIED instead of retrying)")
        payload = {**e.payload, "title_level": "pm", "domain_class": "non_core", "jd_quality": "garbage"}
        unverified = True
    features = _validate_features(payload)
    if unverified:
        features["jd_quality"] = "garbage"

    # Local evidence wins: the model can't talk us out of what we can measure.
    if not jd_text or is_garbage_jd(jd_text):
        features["jd_quality"] = "garbage"
    elif features.get("jd_quality") == "thin" and len(jd_text.strip()) >= THIN_JD_MAX_CHARS:
        # The model sees at most JD_PROMPT_MAX_CHARS (head + tail), so on a long JD the
        # responsibilities are often in the part it never saw. 63 of 84 THIN JD rows by
        # 2026-12-09 were over this length, some 15,000 characters.
        features["jd_quality"] = "ok"

    # Computed here, never asked of the model — the published title is a fact.
    features["title_is_junior"] = title_says_junior(job.get("title", ""))

    return features, jd_text


def evaluate_job_features(job: dict, decider, region_note: str = "") -> dict:
    """Feature extraction + the code-side decision, in the shape save_eval_jobs wants."""
    # An associate/junior/intern posting is rejected on its published title alone
    # (rule 0 in decide()), which needs neither the JD nor the model — so settle it
    # before spending a LinkedIn request and an API call on it. Worth ~5% of calls.
    #
    # The row is still WRITTEN as a Skip. Dropping it outright would leave its URL out
    # of the dedup set, and it would be re-collected and re-fetched every 30 minutes
    # for as long as the posting stayed up.
    if title_says_junior(job.get("title", "")):
        decision, prefix = decider({"title_is_junior": True})
        return {"decision": decision,
                "reason": (prefix + "Associate/junior posting, rejected on the title").strip(),
                "gap": "None", "jd": "",
                "features": {"title_is_junior": True}}

    jd_text = fetch_jd_text(job)
    if not jd_text and jd_fetch_was_transient():
        # Writing this row would mark the URL seen, so a JD that failed for a passing
        # reason would never be fetched again — 68 of 89 UNVERIFIED rows by 2026-12-09
        # were exactly that. Leave it unwritten and a later run collects it again.
        return {"decision": "Deferred", "reason": "JD fetch failed temporarily",
                "gap": "—", "jd": "", "features": {}}
    try:
        features, jd_text = extract_features(job, jd_text, region_note)
    except Exception as e:
        print(f"    ⚠️  Feature extraction failed: {type(e).__name__}: {e}")
        # Error, never Skip: an Error row is filtered out before writing and retried.
        return {"decision": "Error", "reason": f"Evaluation failed: {e}", "gap": "—",
                "jd": "", "features": {}}

    decision, prefix = decider(features)
    return {
        "decision": decision,
        "reason":   (prefix + (features.get("reason") or "")).strip(),
        "gap":      features.get("gap") or "None",
        "jd":       jd_text,
        "features": features,
    }


CONSECUTIVE_ERROR_LIMIT = 3  # abort early if the API is clearly down (bad key, no funds, outage)

def evaluate_batch(jobs: list[dict], prompt_template: str | None = None,
                   decider=None, region_note: str = "") -> tuple[list[dict], bool]:
    """
    Returns (evaluated_jobs, stop_reason). stop_reason is "" for a full batch,
    "linkedin" if LinkedIn jobs were skipped because LinkedIn is blocking the runner,
    or "api" if the batch was cut short by repeated evaluation failures. It's falsy
    only for a full batch, so `if aborted:` callers keep working.

    A LinkedIn block only skips LinkedIn jobs. Until 2026-12-01 it stopped the whole
    batch: that day's backfill collected 489 jobs and evaluated none, including 100
    from Naukri, Hirist, IIMJobs and Wellfound whose JDs never touch LinkedIn.

    evaluated_jobs only contains jobs that got a real decision — jobs whose API
    call failed (decision == "Error") are left out so they aren't written to the
    Sheet and aren't marked as seen; they'll simply be re-fetched and retried next
    run. If several calls in a row fail, we stop early instead of burning through
    the whole batch against a dead key/empty balance.

    Jobs whose JD fetch failed for a passing reason (decision == "Deferred") are left
    out the same way, without counting as failures.

    With `decider` (PM Eval), the model extracts features and that callable decides.
    Without it (Gulf), the model returns the decision itself, unchanged.
    """
    total = len(jobs)
    ok_jobs = []
    consecutive_errors = 0
    li_skipped = 0
    deferred = 0
    for i, job in enumerate(jobs, 1):
        if LI_LIMITER.is_blocked() and job.get("source", "").startswith("LinkedIn"):
            if not li_skipped:
                print(f"  ⚠️  LinkedIn is blocking this runner ({LI_LIMITER.block_reason()}) — "
                      f"skipping LinkedIn jobs from {i} of {total}; other sources continue. "
                      f"Skipped jobs aren't saved, so a later run picks them up again.")
            li_skipped += 1
            continue

        title   = job.get("title", "")
        company = job.get("company", "")
        icon    = SOURCE_ICONS.get(job.get("source", ""), "🔔")
        print(f"  [{i}/{total}] {icon} 📄 {title} @ {company}...", end=" ", flush=True)
        ev = (evaluate_job_features(job, decider, region_note) if decider
              else evaluate_job(job, prompt_template))
        job["evaluation"] = ev
        badge = {"Apply": "✅", "Maybe": "🤔", "Skip": "❌", "Error": "⚠️",
                 "Deferred": "⏸️"}.get(ev["decision"], "—")
        print(f"{badge} {ev['decision']}  |  {ev['reason']}")
        if ev.get("features"):
            # Per-job features are safe to log (no profile text) and make a wrong
            # tab traceable to the field that caused it.
            f = ev["features"]
            # ctc and mgmt are here because three separate audits of these logs could
            # not explain a Skip without them: they are the only two fields decide()
            # reads that the line used to omit, so any unexplained row had to be one
            # of them. jr is the code-computed title check, not the model's reading.
            print(f"      features: pm={f.get('is_pm_role')} level={f.get('title_level')} "
                  f"jr={f.get('title_is_junior')} "
                  f"yrs={f.get('years_min')}-{f.get('years_max')} domain={f.get('domain_class')} "
                  f"fit={f.get('fit_score')} jd={f.get('jd_quality')} "
                  f"mgmt={f.get('requires_managing_pms')} "
                  f"blockers={f.get('hard_blockers')}")

        if ev["decision"] == "Deferred":
            # Not an API failure, so it doesn't count toward the abort streak.
            deferred += 1
        elif ev["decision"] == "Error":
            consecutive_errors += 1
            if consecutive_errors >= CONSECUTIVE_ERROR_LIMIT:
                print(f"\n  ⚠️  {consecutive_errors} consecutive evaluation failures — "
                      f"aborting batch early ({total - i} job(s) not attempted). "
                      f"They'll be retried on the next run.")
                return ok_jobs, "api"
        else:
            consecutive_errors = 0
            ok_jobs.append(job)

        time.sleep(0.5)
    if deferred:
        print(f"  ⏸️  {deferred} job(s) deferred — JD fetch failed temporarily; not saved, "
              f"so a later run picks them up again.")
    if li_skipped:
        print(f"  ⚠️  {li_skipped} LinkedIn job(s) skipped — LinkedIn blocked this runner.")
        return ok_jobs, "linkedin"
    return ok_jobs, ""


def batch_stop_note(reason: str) -> str:
    """The end-of-run NOTE for evaluate_batch's stop_reason. Both feeds used to say
    "aborted early due to repeated API errors" whatever the cause — on 2026-12-01
    that was a LinkedIn block, with the Claude API never called once."""
    if reason == "linkedin":
        return ("LinkedIn blocked this runner — LinkedIn jobs were skipped and will be "
                "picked up by a later run; other sources were evaluated.")
    if reason == "api":
        return ("run was aborted early due to repeated Claude API errors — some jobs "
                "untouched, will retry next run.")
    return ""


def batch_stop_label(feed: str, reason: str) -> str:
    """ntfy title for the run summary."""
    return {"linkedin": f"{feed} — partial (LinkedIn blocked)",
            "api":      f"{feed} — partial (API errors)"}.get(reason, feed)
