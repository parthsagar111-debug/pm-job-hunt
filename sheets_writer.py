"""
sheets_writer.py — Google Sheets output for pm_eval
"""

import os
import hashlib
import json
import re
import time
from datetime import datetime, timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))

def _now_ist():
    return datetime.now(IST)

import gspread
from google.oauth2.service_account import Credentials

def _with_retry(fn, *args, retries: int = 5, base_delay: float = 1.5, **kwargs):
    """Call fn with exponential backoff on transient Google API errors (429/500/502/503)."""
    last_err = None
    for attempt in range(retries):
        try:
            return fn(*args, **kwargs)
        except gspread.exceptions.APIError as e:
            status = None
            try:
                status = e.response.status_code
            except Exception:
                pass
            if status in (429, 500, 502, 503) and attempt < retries - 1:
                delay = base_delay * (2 ** attempt)
                print(f"  [sheets] Transient API error ({status}), retrying in {delay:.1f}s "
                      f"(attempt {attempt + 1}/{retries})...")
                time.sleep(delay)
                last_err = e
                continue
            raise
    if last_err:
        raise last_err

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

TAB_APPLY = "Apply"
TAB_MAYBE = "Maybe"
TAB_SKIP  = "Skip"

# Global visa feed: one plain listing tab, no Apply/Maybe/Skip fit judgment.
TAB_LISTINGS   = "Listings"
TAB_NO_SPONSOR = "No Sponsorship"
HEADERS_VISA   = [
    "Month", "Date Found", "Visa", "Evidence", "Title", "Company",
    "Location", "Posted", "Source", "URL", "JD",
    # Company-level signal from the UK/NL government sponsor registers. Deliberately
    # its own column and never a decision: a licence means the employer CAN sponsor,
    # not that they will for this role. Appended last so existing rows stay aligned.
    "Sponsor licence",
]
# Rejects skip the JD cell — they're for scanning, not for storing 45k-char cells.
HEADERS_VISA_NO = [h for h in HEADERS_VISA if h != "JD"]

# The columns THIS module writes. The Sheet carries more: Agent 1 owns "Resume Match
# Score" and "Resume Decision" after column K. So rows are positioned by header NAME
# at write time (_align_rows), never by this list's order — see that function for the
# bug that made the rule non-negotiable.
HEADERS_EVAL = [
    "Month", "Date Found", "Title", "Company", "Location",
    "Source", "Decision", "Reason", "Gap", "URL", "JD",
]

# Sheets caps cell contents at 50,000 chars — stay well under that.
JD_MAX_CHARS = 45000

def _jd_for_row(jd_text: str) -> str:
    """Write JD for every decision — Apply, Maybe, AND Skip alike — since the
    fetch already happened for every job regardless of outcome (evaluate_job
    calls fetch_jd_text before it even knows the decision). Previously Skip
    was excluded specifically because _load_seen_urls used to scan every
    cell on every tab on every run; that's fixed below (URL-column-only, not
    a full-grid scan) so storing JD on Skip no longer costs anything there.
    2026-08-2x, Parth's call: job-automation's Agent 1 no longer live-fetches
    JD for the PM Eval sheet at all (see agent1_hosted.py's _eval_jd_fetcher)
    — the scraper is now the ONLY place this ever gets fetched, so it has to
    actually capture it for every row, not just Apply/Maybe."""
    return jd_text[:JD_MAX_CHARS] if jd_text else ""

# What counts as a dedup-able URL cell. This is deliberately ANY http(s) URL and
# not a per-source allowlist.
#
# It used to be an allowlist of the hosts we scraped — linkedin, naukri, iimjobs,
# hirist, adzuna. Adding Wellfound on 2026-11-05 did not add it here, so every
# Wellfound URL already in the Sheet was discarded on the dedup read, which meant
# the source's whole backlog was re-classified at full API price and re-appended
# on every single run (FOXO 4451879 landed in Apply twice, 14:09 and 15:18).
#
# An allowlist is the wrong shape for this: forgetting an entry fails OPEN, costs
# money silently, and the only symptom is duplicate rows. A cell that is a URL but
# not a job link can at worst put an entry in `seen` that no scraped job ever
# equals — harmless. So match on "is a URL" and let the column header (we read only
# the one headed "URL") decide relevance.
_URL_PATTERN = re.compile(r'https?://\S+')

def _get_client() -> gspread.Client:
    sa_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if sa_json:
        info  = json.loads(sa_json)
        creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    else:
        path  = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE",
                               os.path.join(os.path.dirname(__file__), "service_account.json"))
        creds = Credentials.from_service_account_file(path, scopes=SCOPES)
    return gspread.authorize(creds)

def _ensure_tab(sh: gspread.Spreadsheet, name: str, headers: list) -> gspread.Worksheet:
    """Get or create tab. Writes headers only if row 1 is empty, and appends any
    header this code writes that the tab doesn't have yet — a new column added to
    the end would otherwise arrive as an unlabelled column on an existing sheet.
    Existing header cells are never reordered or overwritten, so old rows stay aligned."""
    try:
        ws = sh.worksheet(name)
        # Only fix headers if row 1 is empty — never overwrite on existing data tabs
        existing = [h.strip() for h in (_with_retry(ws.row_values, 1) or [])]
        if existing and any(h not in existing for h in headers):
            missing = [h for h in headers if h not in existing]
            start   = len(existing) + 1
            try:
                ws.update_cell(1, start, missing[0]) if len(missing) == 1 else ws.update(
                    f"{gspread.utils.rowcol_to_a1(1, start)}", [missing],
                    value_input_option="USER_ENTERED")
                print(f"  [sheets] {name}: added column header(s) {missing}")
            except Exception as e:
                print(f"  [sheets] Warning: couldn't add header(s) {missing} to {name}: {e}")
        first_cell = existing[0] if existing else ""
        if not first_cell.strip():
            ws.update("A1", [headers], value_input_option="USER_ENTERED")
            try:
                ws.format(f"A1:{chr(64 + len(headers))}1", {"textFormat": {"bold": True}})
            except Exception:
                pass
        return ws
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=name, rows=5000, cols=len(headers))
        ws.append_row(headers, value_input_option="USER_ENTERED")
        try:
            ws.format(f"A1:{chr(64 + len(headers))}1", {"textFormat": {"bold": True}})
        except Exception:
            pass
        return ws

def _clean_url(url: str) -> str:
    return url.split("?")[0].strip() if url else ""

def _live_headers(ws: gspread.Worksheet, fallback: list) -> list:
    """The tab's ACTUAL row 1, which is the only thing that says where a column is."""
    try:
        live = [h.strip() for h in (_with_retry(ws.row_values, 1) or [])]
    except Exception as e:
        print(f"  [sheets] Warning: couldn't read {ws.title} headers ({e}) — using this module's order")
        return list(fallback)
    return live or list(fallback)


def _align_rows(rows: list[dict], headers: list, tab: str) -> list[list]:
    """Position each row by header name, leaving columns this module doesn't own blank.

    append_rows writes by POSITION. On 2026-09-30 a 12th value was appended to a row
    whose sheet had 13 columns, and 166 content hashes landed in Agent 1's "Resume
    Match Score" column — silently, because the matching header couldn't be created
    (the grid was already at its last column). Names, not offsets, from here on.
    """
    unknown = sorted({k for row in rows for k in row} - set(headers))
    if unknown:
        print(f"  [sheets] Warning: {tab} has no column for {unknown} — those values were NOT written")
    return [[row.get(h, "") for h in headers] for row in rows]


def _load_seen_urls(sh: gspread.Spreadsheet, tabs: tuple = (TAB_APPLY, TAB_MAYBE, TAB_SKIP)) -> set[str]:
    """Reads only the URL column (found by header name) on each tab — not a
    full-grid scan. Skip carries JD text too (see _jd_for_row), up to 45,000
    chars per cell, and this runs on every single scraper invocation — a full
    get_all_values() over that would download and re-scan all of it for
    nothing this function reads. Still immune to column misalignment the way
    a full-cell scan was: the URL column is located by its header text each
    call, never a hardcoded position."""
    seen = set()
    for tab in tabs:
        try:
            ws = sh.worksheet(tab)
            headers = _with_retry(ws.row_values, 1)
            if "URL" not in headers:
                print(f"  [sheets] Warning: {tab} has no URL header — skipping dedup read for it.")
                continue
            url_col = headers.index("URL") + 1
            for cell in _with_retry(ws.col_values, url_col)[1:]:  # skip header row
                if cell and _URL_PATTERN.match(cell.strip()):
                    seen.add(_clean_url(cell.strip()))
        except gspread.WorksheetNotFound:
            pass
        except Exception as e:
            print(f"  [sheets] Warning: dedup read failed for {tab}: {e}")
    print(f"  [sheets] Dedup: {len(seen)} existing URLs loaded")
    return seen

def load_seen_urls(spreadsheet_id: str, tabs: tuple = (TAB_APPLY, TAB_MAYBE, TAB_SKIP)) -> set:
    """
    Public entry point: open the sheet and return the set of already-seen job URLs.

    Callers MUST use this to filter jobs BEFORE sending them to the Claude API for
    evaluation — not just at write time. Evaluating jobs that are already in the
    sheet burns API tokens for nothing, since save_eval_jobs() will just drop them
    again on write.

    Raises on failure (after retries) rather than returning an empty set, so a
    transient Sheets outage doesn't silently look like "nothing has ever been seen"
    and trigger a full-price re-evaluation of everything.
    """
    client = _get_client()
    sh     = _with_retry(client.open_by_key, spreadsheet_id)
    return _load_seen_urls(sh, tabs=tabs)


# Global visa feed: jobs a run found but couldn't read the JD for because LinkedIn
# was refusing the runner. Before 2026-11-19 they were dropped on the floor — 1,164
# of them across three runs on 16-19 Nov — and since each run only searches the last
# 24h, the next run never saw most of them again. This tab is the hand-off: whatever
# is here is fetched first on the next run, then the tab is rewritten with whatever
# is still outstanding. It's a queue, not a record — rows come and go.
TAB_PENDING     = "Pending JDs"
HEADERS_PENDING = ["Deferred", "Attempts", "Title", "Company", "Location", "Posted", "URL"]


def load_pending_jobs(spreadsheet_id: str) -> list[dict]:
    """Job dicts from the Pending JDs tab ([] if the tab doesn't exist). Raises on a
    Sheets failure so the caller can tell "empty queue" from "couldn't read it"."""
    client = _get_client()
    sh     = _with_retry(client.open_by_key, spreadsheet_id)
    try:
        ws = sh.worksheet(TAB_PENDING)
    except gspread.WorksheetNotFound:
        return []
    jobs = []
    for rec in _with_retry(ws.get_all_records):
        url = _clean_url(str(rec.get("URL", "")))
        m   = re.search(r"(\d{8,})", url)
        if not m:
            continue
        try:
            attempts = int(rec.get("Attempts") or 0)
        except (TypeError, ValueError):
            attempts = 0
        jobs.append({
            "source": "LinkedIn Global", "job_id": "li_" + m.group(1), "url": url,
            "title": str(rec.get("Title", "")), "company": str(rec.get("Company", "")),
            "location": str(rec.get("Location", "")), "posted": str(rec.get("Posted", "")),
            "deferred": str(rec.get("Deferred", "")), "attempts": attempts,
        })
    return jobs


def save_pending_jobs(spreadsheet_id: str, jobs: list[dict], replace: bool = True) -> int:
    """Write the outstanding queue. replace=True rewrites the tab (the normal case: the
    run loaded the old queue and `jobs` is everything still outstanding). replace=False
    only appends — used when the load failed, so rows we never read aren't wiped."""
    client = _get_client()
    sh     = _with_retry(client.open_by_key, spreadsheet_id)
    try:
        ws = sh.worksheet(TAB_PENDING)
    except gspread.WorksheetNotFound:
        if not jobs:
            return 0          # nothing queued and no tab: don't create an empty one
        ws = _ensure_tab(sh, TAB_PENDING, HEADERS_PENDING)
    rows = [[j.get("deferred", ""), j.get("attempts", 1), j.get("title", ""),
             j.get("company", ""), j.get("location", ""), j.get("posted", ""),
             _clean_url(j.get("url", ""))] for j in jobs]
    if replace:
        _with_retry(ws.clear)
        _with_retry(ws.update, values=[HEADERS_PENDING] + rows, range_name="A1",
                    value_input_option="RAW")
    elif rows:
        _with_retry(ws.append_rows, rows, value_input_option="RAW")
    return len(rows)


# ─────────────────────────────────────────────
# CHECKED JOBS — Global Visa: descriptions already read that say nothing about visas
# ─────────────────────────────────────────────
# Listings and No Sponsorship only hold jobs whose JD mentioned a visa term (plus
# licensed sponsors with a silent JD), so a silent JD was downloaded again whenever a
# later run's search returned it: overlapping 24h runs, week catch-ups. This tab
# remembers them by LinkedIn job ID so the download is skipped. Only successful reads
# go here; a throttled or failed fetch is never recorded, so it stays retryable.
#
# Rows are appended oldest-first, and rows older than CHECKED_KEEP_DAYS are trimmed
# from the top: no search window reaches back that far (week = 7 days, the pending
# queue drops jobs after 7), so older IDs can't come up again.
TAB_CHECKED       = "Checked Jobs"
HEADERS_CHECKED   = ["Checked", "Job ID", "Result", "Title", "Company", "Location", "URL"]
CHECKED_NO_VISA   = "No visa mention"
CHECKED_KEEP_DAYS = 30


def li_job_id(job: dict) -> str:
    """The numeric LinkedIn job ID from a job dict's job_id ("li_<id>") or URL; "" if none."""
    for field in ("job_id", "url"):
        m = re.search(r"(\d{8,})", str(job.get(field, "")))
        if m:
            return m.group(1)
    return ""


def load_checked_job_ids(spreadsheet_id: str) -> set[str]:
    """Job IDs on the Checked Jobs tab (empty set if the tab doesn't exist yet).
    Raises on a Sheets failure so the caller can carry on without the record."""
    sh = _with_retry(_get_client().open_by_key, spreadsheet_id)
    try:
        ws = sh.worksheet(TAB_CHECKED)
    except gspread.WorksheetNotFound:
        return set()
    col = HEADERS_CHECKED.index("Job ID") + 1
    return {v.strip() for v in _with_retry(ws.col_values, col)[1:] if v.strip()}


def save_checked_jobs(spreadsheet_id: str, jobs: list[dict], today: datetime) -> int:
    """Append silent-JD jobs as "No visa mention", then trim rows past the retention
    window. Returns rows appended."""
    rows = [[today.strftime("%Y-%m-%d"), li_job_id(j), CHECKED_NO_VISA, j.get("title", ""),
             j.get("company", ""), j.get("location", ""), _clean_url(j.get("url", ""))]
            for j in jobs if li_job_id(j)]
    sh = _with_retry(_get_client().open_by_key, spreadsheet_id)
    try:
        ws = sh.worksheet(TAB_CHECKED)
    except gspread.WorksheetNotFound:
        if not rows:
            return 0
        ws = _ensure_tab(sh, TAB_CHECKED, HEADERS_CHECKED)
    if rows:
        _with_retry(ws.append_rows, rows, value_input_option="RAW")
    cutoff = (today - timedelta(days=CHECKED_KEEP_DAYS)).strftime("%Y-%m-%d")
    n_old = 0
    for d in _with_retry(ws.col_values, 1)[1:]:
        if d and d < cutoff:
            n_old += 1
        else:
            break
    if n_old:
        _with_retry(ws.delete_rows, 2, n_old + 1)
        print(f"  [sheets] {TAB_CHECKED}: trimmed {n_old} row(s) older than {CHECKED_KEEP_DAYS} days")
    return len(rows)


ROW_HEIGHT_PX = 21   # Sheets' default single-line row height

def _compact_rows(sh: gspread.Spreadsheet, worksheets: list) -> None:
    """Keep every data row one line tall. The JD cell is multi-line text, and
    Sheets auto-grows a row to fit newlines — so clip wrapping and pin the row
    height on all data rows. Applied to the whole tab each run (one request),
    so it also fixes rows written before this existed. Cosmetic only: never
    fails the save."""
    try:
        meta = _with_retry(sh.fetch_sheet_metadata)   # appends can grow the grid past ws.row_count
        grid_rows = {s["properties"]["sheetId"]: s["properties"]["gridProperties"]["rowCount"]
                     for s in meta["sheets"]}
    except Exception as e:
        print(f"  [sheets] Warning: couldn't compact row heights ({e}) — rows saved fine.")
        return
    requests = []
    for ws in worksheets:
        n_rows = grid_rows.get(ws.id, ws.row_count)
        if n_rows <= 1:
            continue
        rows = {"sheetId": ws.id, "startRowIndex": 1, "endRowIndex": n_rows}
        requests.append({"repeatCell": {
            "range":  rows,
            "cell":   {"userEnteredFormat": {"wrapStrategy": "CLIP", "verticalAlignment": "TOP"}},
            "fields": "userEnteredFormat.wrapStrategy,userEnteredFormat.verticalAlignment",
        }})
        requests.append({"updateDimensionProperties": {
            "range":      {"sheetId": ws.id, "dimension": "ROWS",
                           "startIndex": 1, "endIndex": n_rows},
            "properties": {"pixelSize": ROW_HEIGHT_PX},
            "fields":     "pixelSize",
        }})
    if not requests:
        return
    try:
        _with_retry(sh.batch_update, {"requests": requests})
    except Exception as e:
        print(f"  [sheets] Warning: couldn't compact row heights ({e}) — rows saved fine.")

def save_visa_jobs(spreadsheet_id: str, jobs: list[dict],
                   rejected: list[dict] | None = None) -> tuple[int, int]:
    """Global visa feed. Sponsoring roles (YES/CONDITIONAL) go to Listings; the ones
    Claude read and rejected go to "No Sponsorship" with the quoted evidence, so the
    ~180 JDs a day that mention a visa word are inspectable instead of invisible.

    Rejects carry no JD text — the evidence quote is the point, and 180 rows a day
    of 45,000-char cells would bloat the sheet for nothing.

    Returns (listings written, rejects written)."""
    client = _get_client()
    sh     = _with_retry(client.open_by_key, spreadsheet_id)
    seen   = _load_seen_urls(sh, tabs=(TAB_LISTINGS, TAB_NO_SPONSOR))

    now       = _now_ist()
    month_str = now.strftime("%Y-%m")
    date_str  = now.strftime("%Y-%m-%d %H:%M")

    def build(job: dict, with_jd: bool) -> list | None:
        url = _clean_url(job.get("url", ""))
        if not url or url in seen:
            return None
        seen.add(url)
        head = [
            month_str, date_str,
            job.get("visa_verdict", ""), job.get("visa_evidence", ""),
            job.get("title", ""), job.get("company", ""),
            job.get("location", ""), job.get("posted", ""),
            job.get("source", ""), url,
        ]
        jd_cell = [_jd_for_row(job.get("jd", ""))] if with_jd else []
        return head + jd_cell + [job.get("sponsor_licence", "")]

    ws_listings = _ensure_tab(sh, TAB_LISTINGS, HEADERS_VISA)
    rows        = [r for r in (build(j, True) for j in jobs) if r]
    if rows:
        _with_retry(ws_listings.append_rows, rows, value_input_option="USER_ENTERED")

    sheets_touched = [ws_listings]
    no_rows        = []
    if rejected:
        ws_no   = _ensure_tab(sh, TAB_NO_SPONSOR, HEADERS_VISA_NO)
        no_rows = [r for r in (build(j, False) for j in rejected) if r]
        if no_rows:
            _with_retry(ws_no.append_rows, no_rows, value_input_option="USER_ENTERED")
        sheets_touched.append(ws_no)

    _compact_rows(sh, sheets_touched)

    print(f"  Sheets: +{len(rows)} listing(s), +{len(no_rows)} no-sponsorship row(s)")
    return len(rows), len(no_rows)


# Freelance feed (freelance_eval_hosted.py). Apply / Maybe / Skip like the PM feeds,
# plus Gigs (paid micro-task work: rating, annotation, tutoring) and Not Freelance
# (postings the job-type gate dropped as plain full-time, logged without a JD so the
# gate can be audited and the same posting isn't fetched again).
TAB_GIGS          = "Gigs"
TAB_NOT_FREELANCE = "Not Freelance"
FREELANCE_TABS    = (TAB_APPLY, TAB_MAYBE, TAB_GIGS, TAB_SKIP, TAB_NOT_FREELANCE)
HEADERS_FREELANCE = [
    "Month", "Date Found", "Title", "Company", "Location", "Decision", "Fit",
    "Reason", "Gap", "Eligible", "Pay", "Engagement", "Employment type",
    "Search", "Posted", "URL", "JD",
]
HEADERS_NOT_FREELANCE = [
    "Month", "Date Found", "Title", "Company", "Location", "Employment type",
    "Search", "Posted", "URL",
]


def save_freelance_jobs(spreadsheet_id: str, jobs: list[dict],
                        not_freelance: list[dict] | None = None) -> dict[str, int]:
    """Write classified jobs to the tab named by job["tab"] (Apply/Maybe/Gigs/Skip),
    and the gate's rejects to Not Freelance. Returns rows written per tab."""
    client = _get_client()
    sh     = _with_retry(client.open_by_key, spreadsheet_id)
    seen   = _load_seen_urls(sh, tabs=FREELANCE_TABS)

    now       = _now_ist()
    month_str = now.strftime("%Y-%m")
    date_str  = now.strftime("%Y-%m-%d %H:%M")

    by_tab: dict[str, list[dict]] = {t: [] for t in FREELANCE_TABS}
    for job in jobs + (not_freelance or []):
        url = _clean_url(job.get("url", ""))
        if not url or url in seen:
            continue
        seen.add(url)
        tab = job.get("tab", TAB_NOT_FREELANCE)
        row = {
            "Month": month_str, "Date Found": date_str,
            "Title": job.get("title", ""), "Company": job.get("company", ""),
            "Location": job.get("location", ""),
            "Employment type": job.get("employment_type", ""),
            "Search": job.get("searched", ""), "Posted": job.get("posted", ""),
            "URL": url,
        }
        if tab != TAB_NOT_FREELANCE:
            ev = job.get("evaluation", {})
            row.update({
                "Decision": ev.get("decision", ""), "Fit": ev.get("fit_score", ""),
                "Reason": ev.get("reason", ""), "Gap": ev.get("gap", ""),
                "Eligible": ev.get("eligible_display", ""), "Pay": ev.get("pay_display", ""),
                "Engagement": ev.get("engagement_display", ""),
                "JD": _jd_for_row(job.get("jd", "")),
            })
        by_tab[tab].append(row)

    touched = []
    for tab, rows in by_tab.items():
        headers = HEADERS_NOT_FREELANCE if tab == TAB_NOT_FREELANCE else HEADERS_FREELANCE
        if not rows and tab == TAB_NOT_FREELANCE:
            continue            # don't create the audit tab until there's something in it
        ws = _ensure_tab(sh, tab, headers)
        touched.append(ws)
        if rows:
            _with_retry(ws.append_rows, _align_rows(rows, _live_headers(ws, headers), tab),
                        value_input_option="USER_ENTERED")
    _compact_rows(sh, touched)

    counts = {t: len(r) for t, r in by_tab.items()}
    print("  Sheets: " + "  ".join(f"+{n} {t}" for t, n in counts.items()))
    return counts


# FlexingIt feed (flexingit_hosted.py): a plain listing, no decision columns. Lives as
# its own tab in the Freelance Eval sheet so it needs no new secret.
TAB_FLEXINGIT     = "FlexingIt"
HEADERS_FLEXINGIT = [
    "Month", "Date Found", "Posted", "Apply By", "Title", "Client", "Category", "Function",
    "Skills", "Location", "Capacity", "Duration", "Experience", "URL", "Description",
]


def save_flexingit_projects(spreadsheet_id: str, projects: list[dict]) -> int:
    """Append projects not already on the FlexingIt tab. Returns rows written."""
    client = _get_client()
    sh     = _with_retry(client.open_by_key, spreadsheet_id)
    seen   = _load_seen_urls(sh, tabs=(TAB_FLEXINGIT,))
    now    = _now_ist()
    rows   = []
    for p in projects:
        url = _clean_url(p.get("url", ""))
        if not url or url in seen:
            continue
        seen.add(url)
        rows.append({
            "Month": now.strftime("%Y-%m"), "Date Found": now.strftime("%Y-%m-%d %H:%M"),
            "Posted": p.get("posted", ""), "Apply By": p.get("apply_by", ""),
            "Title": p.get("title", ""), "Client": p.get("client", ""),
            "Category": p.get("category", ""), "Function": p.get("function", ""),
            "Skills": p.get("skills", ""), "Location": p.get("location", ""),
            "Capacity": p.get("capacity", ""), "Duration": p.get("duration", ""),
            "Experience": p.get("experience", ""), "URL": url,
            "Description": _jd_for_row(p.get("description", "")),
        })
    ws = _ensure_tab(sh, TAB_FLEXINGIT, HEADERS_FLEXINGIT)
    if rows:
        _with_retry(ws.append_rows,
                    _align_rows(rows, _live_headers(ws, HEADERS_FLEXINGIT), TAB_FLEXINGIT),
                    value_input_option="USER_ENTERED")
    _compact_rows(sh, [ws])
    print(f"  Sheets: +{len(rows)} {TAB_FLEXINGIT}")
    return len(rows)

# Chief of Staff / EIR feed: a plain deduped list for manual review, no scoring.
# Same eight columns as the existing sheet (A–H), JD in H.
HEADERS_LISTINGS = [
    "Month", "Date Found", "Title", "Company", "Location", "Source", "URL", "JD",
]


def save_listing_jobs(spreadsheet_id: str, jobs: list[dict]) -> int:
    """Append jobs not already on the Listings tab. Returns rows written."""
    client = _get_client()
    sh     = _with_retry(client.open_by_key, spreadsheet_id)
    seen   = _load_seen_urls(sh, tabs=(TAB_LISTINGS,))
    now    = _now_ist()
    rows   = []
    for job in jobs:
        url = _clean_url(job.get("url", ""))
        if not url or url in seen:
            continue
        seen.add(url)
        rows.append({
            "Month": now.strftime("%Y-%m"), "Date Found": now.strftime("%Y-%m-%d %H:%M"),
            "Title": job.get("title", ""), "Company": job.get("company", ""),
            "Location": job.get("location", ""), "Source": job.get("source", ""),
            "URL": url, "JD": _jd_for_row(job.get("jd", "")),
        })
    ws = _ensure_tab(sh, TAB_LISTINGS, HEADERS_LISTINGS)
    if rows:
        _with_retry(ws.append_rows,
                    _align_rows(rows, _live_headers(ws, HEADERS_LISTINGS), TAB_LISTINGS),
                    value_input_option="USER_ENTERED")
    print(f"  Sheets: +{len(rows)} {TAB_LISTINGS}")
    return len(rows)


def load_listings_missing_jd(spreadsheet_id: str) -> list[tuple[int, str]]:
    """(sheet row number, URL) for every Listings row that has a URL but no JD."""
    sh = _with_retry(_get_client().open_by_key, spreadsheet_id)
    ws = sh.worksheet(TAB_LISTINGS)
    headers = [h.strip() for h in _with_retry(ws.row_values, 1)]
    if "URL" not in headers or "JD" not in headers:
        print(f"  [sheets] {TAB_LISTINGS} has no URL or JD header — can't fill JDs")
        return []
    urls = _with_retry(ws.col_values, headers.index("URL") + 1)
    jds  = _with_retry(ws.col_values, headers.index("JD") + 1)
    out = []
    for i, url in enumerate(urls[1:], start=2):           # row 1 is the header
        jd = jds[i - 1] if i - 1 < len(jds) else ""
        if url.strip() and not jd.strip():
            out.append((i, url.strip()))
    return out


def write_listing_jds(spreadsheet_id: str, jds: dict[int, str]) -> int:
    """Write {sheet row: JD text} into the Listings JD column. Returns cells written."""
    jds = {row: text for row, text in jds.items() if text}
    if not jds:
        return 0
    sh = _with_retry(_get_client().open_by_key, spreadsheet_id)
    ws = sh.worksheet(TAB_LISTINGS)
    headers = [h.strip() for h in _with_retry(ws.row_values, 1)]
    col = gspread.utils.rowcol_to_a1(1, headers.index("JD") + 1).rstrip("1")
    _with_retry(ws.batch_update,
                [{"range": f"{col}{row}", "values": [[_jd_for_row(text)]]}
                 for row, text in sorted(jds.items())],
                value_input_option="RAW")
    print(f"  Sheets: filled {len(jds)} JD(s) on {TAB_LISTINGS}")
    return len(jds)


def save_eval_jobs(spreadsheet_id: str, jobs: list[dict]) -> tuple[int, int, int]:
    client = _get_client()
    sh     = _with_retry(client.open_by_key, spreadsheet_id)
    seen   = _load_seen_urls(sh)

    ws_apply = _ensure_tab(sh, TAB_APPLY, HEADERS_EVAL)
    ws_maybe = _ensure_tab(sh, TAB_MAYBE, HEADERS_EVAL)
    ws_skip  = _ensure_tab(sh, TAB_SKIP,  HEADERS_EVAL)

    now       = _now_ist()
    month_str = now.strftime("%Y-%m")
    date_str  = now.strftime("%Y-%m-%d %H:%M")

    rows_apply, rows_maybe, rows_skip = [], [], []

    for job in jobs:
        url = _clean_url(job.get("url", ""))
        if not url or url in seen:
            continue
        seen.add(url)
        ev  = job.get("evaluation", {})
        dec = ev.get("decision", "Skip")
        row = {
            "Month":      month_str,
            "Date Found": date_str,
            "Title":      job.get("title", ""),
            "Company":    job.get("company", ""),
            "Location":   job.get("location", ""),
            "Source":     job.get("source", ""),
            "Decision":   dec,
            "Reason":     ev.get("reason", ""),
            "Gap":        ev.get("gap", ""),
            "URL":        url,
            "JD":         _jd_for_row(ev.get("jd", "")),
        }
        if dec == "Apply":   rows_apply.append(row)
        elif dec == "Maybe": rows_maybe.append(row)
        else:                rows_skip.append(row)

    for ws, rows, tab in ((ws_apply, rows_apply, TAB_APPLY),
                          (ws_maybe, rows_maybe, TAB_MAYBE),
                          (ws_skip,  rows_skip,  TAB_SKIP)):
        if rows:
            _with_retry(ws.append_rows, _align_rows(rows, _live_headers(ws, HEADERS_EVAL), tab),
                        value_input_option="USER_ENTERED")

    _compact_rows(sh, [ws_apply, ws_maybe, ws_skip])

    print(f"  Sheets: +{len(rows_apply)} Apply  +{len(rows_maybe)} Maybe  +{len(rows_skip)} Skip")
    return len(rows_apply), len(rows_maybe), len(rows_skip)
