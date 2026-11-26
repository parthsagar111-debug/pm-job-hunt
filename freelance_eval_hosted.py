"""
freelance_eval_hosted.py — Freelance / part-time / contract roles in India
=========================================================================
Fourth feed, after PM Eval (India), Gulf and Global Visa. Not limited to PM:
the candidate is open to any freelance role, so there is no title filter, and
the classifier judges transferable fit against the same CANDIDATE_PROFILE.

Runs ONCE and exits. Triggered via workflow_dispatch (cron-job.org, once a day).

Source:   LinkedIn, location India, 9 freelance / part-time keyword searches
Output:   Google Sheet — Apply / Maybe / Gigs / Skip, plus "Not Freelance"
          (plain full-time postings the job-type gate dropped, no JD)
Notify:   ntfy push on the same NTFY_TOPIC as the other feeds

Why the job-type gate exists: LinkedIn's guest search ignores the f_JT job-type
filter (measured 2026-11-26 — f_JT=C and f_JT=P returned only Full-time postings),
and "freelance <keyword>" searches match loosely, so most results are ordinary
full-time jobs. Each posting's JD page carries an "Employment type" field; that,
plus freelance wording in the title or JD, decides whether Claude ever sees it.

Required environment variables (GitHub Actions secrets):
  ANTHROPIC_API_KEY, GOOGLE_SERVICE_ACCOUNT_JSON, CANDIDATE_PROFILE, NTFY_TOPIC,
  FREELANCE_SPREADSHEET_ID
Optional:
  TIME_RANGE        "24h" (default) or "week"
  MAX_JD_FETCHES    cap on JD requests per run (default 800)
  FREELANCE_DRY_RUN "1" → no Sheet reads/writes, no ntfy; results go to
                    freelance_dry_run.json. For local checks.
"""

import json
import os
import re
import sys
import time
import urllib.parse
from collections import Counter
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core_eval_hosted import (
    _li_get_with_retry, _parse_li_cards, _LI_TPR, claude_structured, preflight_api_check,
    fetch_jd_guest_detail, jd_for_prompt, JobCollector, LI_LIMITER, LI_SWEEP_RATE,
    LI_MAX_EXTRA_PAGES, LI_MIN_NEW_PER_PAGE, print_token_report, ClaudeEnumError,
)
from candidate_profile import load_candidate_profile
from sheets_writer import (
    save_freelance_jobs, load_seen_urls, FREELANCE_TABS,
    TAB_APPLY, TAB_MAYBE, TAB_SKIP, TAB_GIGS, TAB_NOT_FREELANCE,
)
from ntfy_notify import push

FEED_NAME      = "Freelance Eval"
SPREADSHEET_ID = os.environ.get("FREELANCE_SPREADSHEET_ID", "")
TIME_RANGE     = (os.environ.get("TIME_RANGE") or "24h").strip().lower()
DRY_RUN        = os.environ.get("FREELANCE_DRY_RUN", "").strip() == "1"
MAX_JD_FETCHES = int(os.environ.get("MAX_JD_FETCHES") or 800)
MAX_RUNTIME_S  = 100 * 60     # the workflow's timeout is 120 min; stop early and still save
T0             = time.time()

# ─────────────────────────────────────────────
# SEARCHES — all in India
# ─────────────────────────────────────────────
# Chosen from the 2026-11-26 sample (first page, 24h). India only: the Worldwide
# search ignores the remote filter (f_WT=2 returned on-site Cincinnati/Beijing
# jobs) and every outside-India JD read was blocked by location or language.
# Remote roles open to Indian candidates are usually posted under India anyway.
LOCATION = "India"
KEYWORDS = [
    "freelance",                  # the base search; mostly gigs, but the true freelance postings live here
    "freelance growth",
    "freelance ecommerce",
    "freelance product manager",
    "freelance marketing",
    "freelance consultant",
    "fractional",                 # low hit rate, but fractional CMO/growth/product is a strong fit
    "part time product manager",
    "part time marketing",
]
MAX_PER_COMPANY = 5   # gig platforms (TELUS, Alignerr, Turing…) post the same role in dozens of cities


def search(keyword: str, time_range: str = TIME_RANGE) -> tuple[list[dict], int, int]:
    """(every job card, listings scanned, pages) for one keyword. No title filter."""
    q = (f"keywords={urllib.parse.quote(keyword)}&location={urllib.parse.quote(LOCATION)}"
         f"&f_TPR={_LI_TPR.get(time_range, 'r86400')}&sortBy=DD")
    any_title = lambda t: True
    r = _li_get_with_retry("https://www.linkedin.com/jobs/search/?" + q)
    if r is None:
        return [], 0, 0
    hits, ids = _parse_li_cards(r.text, title_ok=any_title)
    pages = 1
    while pages <= LI_MAX_EXTRA_PAGES:
        r = _li_get_with_retry("https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
                               f"?{q}&start={len(ids)}")
        if r is None:
            break
        page_hits, page_ids = _parse_li_cards(r.text, title_ok=any_title)
        new = page_ids - ids
        if not new:
            break
        ids |= page_ids
        hits.extend(page_hits)
        pages += 1
        if len(new) < LI_MIN_NEW_PER_PAGE:
            break
    return hits, len(ids), pages


# ─────────────────────────────────────────────
# TITLE PRE-FILTER — free, before spending a LinkedIn request on the JD
# ─────────────────────────────────────────────
# The first live run (2026-11-26) found 790 postings and LinkedIn throttled it after
# 358 JDs. Titles that Claude skipped on every test run — a specific tech stack,
# subject teaching, language work, creative production, medicine/law/accounting,
# internships — are dropped here instead: ~30% of the India sample. Never applied to
# product / growth / ecommerce / marketing-manager / project titles, so
# "Salesforce Product Manager" still reaches Claude.
_TITLE_NO_FIT = re.compile(r"""
   (?<!business\s)\bdevelop(er|ers)\b|\b(programmer|devops|sre|full[- ]?stack|front[- ]?end|back[- ]?end
   |software\ engineer|data\ engineer|ml\ engineer|machine\ learning\ engineer|ai\ engineer
   |qa\ engineer|test\ engineer|tester|testing)\b
 | \b(sap|oracle|salesforce|servicenow|workday|dynamics\ 365|java|\.net|golang|react|angular
   |node\.?js|php|android|ios)\b
 | \b(teacher|tutor|faculty|lecturer|professor)\b
 | \b(translat\w*|transcri\w*|interpret\w*|subtitl\w*|dubbing|voice[- ]?over)\b
 | \b(video\ ?editor|videographer|photographer|motion\ graphic\w*|graphic\ designer|illustrator
   |animator|content\ creator|ugc\ creator|influencer)\b
 | \b(nurse|doctor|physician|cardiologist|dentist|pharmacist|psychologist|therapist|medical\ coder)\b
 | \b(chartered\ accountant|accountant|lawyer|advocate|paralegal|company\ secretary)\b
 | \b(intern|internship|werkstudent|working\ student|trainee|fresher)\b
 | \b(chemistry|biology|physics|mathematics|maths)\b
""", re.I | re.X)
_TITLE_ALWAYS_SCORE = re.compile(
    r"\bproduct\s+(manager|owner|lead|head|director|management)\b|\bgrowth\b|\be-?commerce\b"
    r"|\bmarketing\s+(manager|lead|head|director)\b|\b(project|program|programme)\s+manager\b"
    r"|\bfractional\b|\bcro\b|\bconversion\b|\bretention\b|\blifecycle\b", re.I)


# Influencer work is a "no" (Parth, 2026-11-26) even under a marketing-manager title,
# unless the title also carries ecommerce/growth/product scope.
_INFLUENCER = re.compile(r"\binfluencer", re.I)
_BROADER_SCOPE = re.compile(r"\be-?commerce\b|\bgrowth\b|\bproduct\b", re.I)


def title_worth_reading(title: str) -> bool:
    t = title or ""
    if _INFLUENCER.search(t) and not _BROADER_SCOPE.search(t):
        return False
    return bool(_TITLE_ALWAYS_SCORE.search(t)) or not _TITLE_NO_FIT.search(t)


def collect_jobs(seen: set[str]) -> list[dict]:
    collector = JobCollector(seen_urls=seen, max_per_company=MAX_PER_COMPANY,
                             title_ok=title_worth_reading, source="LinkedIn Freelance")
    for kw in KEYWORDS:
        hits, scanned, pages = search(kw)
        before = collector.counts["kept"]
        for j in hits:
            collector.add(j, label=kw)
        print(f"  {kw:<28} scanned {scanned:>4} / {pages:>2} pages "
              f"→ +{collector.counts['kept'] - before}", flush=True)
        if LI_LIMITER.is_blocked():
            print(f"  ⚠️  {LI_LIMITER.block_reason()} — stopping the search phase", flush=True)
            break
    print(f"\n  Collected: {collector.summary()}")
    return interleave_by_search(collector.jobs)


def interleave_by_search(jobs: list[dict]) -> list[dict]:
    """Round-robin across searches, keeping each search's newest-first order, so a
    MAX_JD_FETCHES cap samples every search instead of only the first one."""
    queues: dict[str, list[dict]] = {}
    for j in jobs:
        queues.setdefault(j.get("searched", ""), []).append(j)
    out, lists = [], list(queues.values())
    for i in range(max((len(q) for q in lists), default=0)):
        out.extend(q[i] for q in lists if i < len(q))
    return out

# ─────────────────────────────────────────────
# JOB-TYPE GATE — free, before any Claude call
# ─────────────────────────────────────────────
NON_FULLTIME_TYPES = {"contract", "part-time", "temporary", "other"}

# Freelance wording. "contract" alone is deliberately NOT here: full-time JDs say
# "contract management", "smart contracts", "contract manufacturing". It only counts
# in phrasings that describe the engagement itself.
_FREELANCE_SIGNAL = re.compile(
    r"\bfreelanc\w*"
    r"|\bpart[- ]time\b"
    r"|\bcontractual\b|\bindependent contractor\b|\bcontract[- ]to[- ]hire\b"
    r"|\b(on|via|through) (a )?contract\b"
    r"|\bcontract (role|position|basis|engagement|assignment|opportunity|job|work|period)\b"
    r"|\b\d+[- ]?(month|week)s?\)?[- ]contract\b|\bcontract\s*(duration|length|term)\b"
    r"|\bduration\s*[:\-]?\s*\d+\s*(month|week)s?\b"
    r"|\bhourly\b|\bper hour\b|/\s?(hr|hour)\b"
    r"|\bfractional\b|\bretainer\b|\bproject[- ]based\b|\bper project\b|\bconsultant basis\b"
    r"|\bgig\b",
    re.I,
)


def freelance_signal(text: str) -> str:
    """The first freelance-type phrase in text, or ""."""
    m = _FREELANCE_SIGNAL.search(text or "")
    return m.group(0) if m else ""


def passes_job_type_gate(employment_type: str, title: str, jd: str) -> tuple[bool, str]:
    """(keep?, why). Keep anything LinkedIn doesn't call Full-time/Internship, and any
    Full-time posting whose title or JD describes a freelance/contract engagement —
    LinkedIn's field is set by the poster and often left at the Full-time default."""
    et = (employment_type or "").strip().lower()
    if et in NON_FULLTIME_TYPES:
        return True, f"Employment type: {employment_type}"
    sig = freelance_signal(title) or freelance_signal(jd)
    if sig:
        return True, f'"{sig}" in {"title" if freelance_signal(title) else "JD"}'
    return False, f"Employment type: {employment_type or 'not stated'}, no freelance wording"

# ─────────────────────────────────────────────
# CLAUDE CLASSIFIER
# ─────────────────────────────────────────────
# No personal data here — this repo is public. The profile comes from the
# CANDIDATE_PROFILE secret and goes in the cached prefix.
INSTRUCTIONS = """You screen FREELANCE, PART-TIME and CONTRACT job postings for one candidate, whose profile is below.
The candidate lives in Mumbai, India, and is open to ANY kind of role — not only product management —
as long as their experience genuinely fits the work. Judge transferable fit from the profile's domains,
skills, tools and results, not from the job title.

Fill the record_freelance tool:

category
- "gig": paid micro-task or crowd work open to almost anyone: AI data rating/annotation/evaluation,
  search or ads assessment, transcription, translation/localisation validation, tutoring or teaching,
  content moderation, survey/testing panels, "AI trainer" for a subject.
- "role": everything else.

decision (for category "role")
- Apply: the candidate's experience covers the core of the work and nothing below rules it out.
  Product, growth, ecommerce, conversion, retention/lifecycle, analytics, project/program/delivery
  management and AI-automation contracts are in scope even when a level below the candidate's seniority.
- Maybe: partial fit — adjacent domain or one meaningful gap, worth a human look.
- Skip: the core work is outside the profile, or a hard blocker applies.
gig_doable (for category "gig"; false for roles): ignore seniority and over-qualification completely —
  the candidate WANTS to see paid side gigs. true if the gig needs no specialised degree, licence,
  subject expertise or language the profile lacks (general English-language search/ads rating,
  assessment or annotation qualifies). false for e.g. chemistry tutoring, Bengali translation,
  music production. For gigs, decision is ignored; set it to Maybe if gig_doable else Skip.

Calibration from the candidate's own verdicts:
- "Project Manager, remote, 3-month contract, creative agency (supports designers, client delivery)" → Apply.
- "Social Media & Influencer Marketing Manager (freelance): run Instagram/Facebook campaigns, negotiate
  with influencers, coordinate reels" → Skip. Hands-on social-media, content creation, reel/video editing
  and influencer outreach are NOT the candidate's work, even when titled "marketing".
- Commission-only sales/business-development "partner" roles → Skip.
- Engineering roles (full-stack, backend, ML engineer, SAP/Salesforce/Oracle consultant) → Skip unless
  the profile shows that exact stack.

Hard blockers — set the fields honestly; code applies the Skip:
- eligible is about WHERE the work is and WHO may be hired by location only — never about
  qualifications. "no" if the posting is limited to residents/citizens of another country or region,
  requires on-site or hybrid work outside India, or requires a local tax ID/entity outside India.
  "other_city" only if the JD text itself says the work is on-site, hybrid, in-office or WFO in an
  Indian city other than Mumbai/Navi Mumbai/Thane. The LinkedIn listing location alone is NOT
  evidence: crowd/gig work and remote roles are routinely listed under some city. Work-from-home or
  remote anywhere in India → "yes". The candidate will consider "other_city" roles, so judge
  decision and fit_score on the work alone, exactly as if it were in Mumbai; code handles the
  location. "yes" if remote from India or Mumbai-based. "unclear" otherwise.
- language_required: a language other than English or Hindi that the posting REQUIRES; "None" if none.
- pay_model "commission_only" when there is no fixed pay at all.
- unpaid_trial: true only if applicants must produce unpaid sample work (a reel, a design, a test project).

fit_score: 0-100, how well the candidate's experience matches the core work.
reason: one line, max 20 words, citing the specific match or mismatch.
gap: the biggest gap in one short phrase, or "None".
engagement / duration / pay_rate: as stated in the posting; "" when not stated."""

FREELANCE_SCHEMA = {
    "type": "object",
    "properties": {
        "category":             {"type": "string", "enum": ["role", "gig"]},
        "decision":             {"type": "string", "enum": ["Apply", "Maybe", "Skip"]},
        "fit_score":            {"type": "integer", "minimum": 0, "maximum": 100},
        "reason":               {"type": "string"},
        "gap":                  {"type": "string"},
        "eligible":             {"type": "string", "enum": ["yes", "no", "other_city", "unclear"]},
        "eligibility_evidence": {"type": "string", "description": "Shortest quote, or ''."},
        "language_required":    {"type": "string", "description": "Required non-English/Hindi language, or 'None'."},
        "pay_model":            {"type": "string", "enum": ["hourly", "fixed_project", "monthly",
                                                            "salary", "commission_only", "unpaid",
                                                            "not_stated"]},
        "pay_rate":             {"type": "string"},
        "unpaid_trial":         {"type": "boolean"},
        "gig_doable":           {"type": "boolean"},
        "engagement":           {"type": "string", "enum": ["freelance", "contract", "part_time",
                                                            "temporary", "full_time", "unclear"]},
        "duration":             {"type": "string"},
    },
    # The free-text details (evidence quote, pay rate, duration) are optional: Haiku
    # drops "duration" when a posting states none, and a required field it omits
    # fails the call three times and loses the job (2026-11-26, State Upgrades).
    "required": ["category", "decision", "fit_score", "reason", "gap", "eligible",
                 "language_required", "pay_model", "unpaid_trial", "gig_doable", "engagement"],
}


def cached_prefix() -> str:
    return INSTRUCTIONS + "\n\n=== CANDIDATE PROFILE ===\n" + load_candidate_profile()


def job_prompt(job: dict, jd: str) -> str:
    return (f"=== JOB POSTING ===\nTitle: {job.get('title','')}\nCompany: {job.get('company','')}\n"
            f"Location: {job.get('location','')}\n"
            f"LinkedIn employment type: {job.get('employment_type') or 'not stated'}\n\n"
            f"{jd_for_prompt(jd)}")


# Descriptive enums that only feed display or a soft rule. An off-list value here
# ("internship", "performance_based" in the first live run) is mapped to the neutral
# default instead of failing the job. decision is NOT here: it must be valid.
_SOFT_ENUM_DEFAULTS = {"engagement": "unclear", "pay_model": "not_stated",
                       "eligible": "unclear", "category": "role"}


def coerce_soft_enums(payload: dict) -> dict | None:
    """Payload with off-list soft-enum values replaced, or None if a hard field
    (decision, or anything required) is still invalid."""
    props = FREELANCE_SCHEMA["properties"]
    for field, default in _SOFT_ENUM_DEFAULTS.items():
        if payload.get(field) not in props[field]["enum"]:
            payload[field] = default
    if payload.get("decision") not in props["decision"]["enum"]:
        return None
    if any(f not in payload for f in FREELANCE_SCHEMA["required"]):
        return None
    return payload


def classify(job: dict, jd: str) -> dict | None:
    """The tool payload, or None after 3 failures (the job is then not written)."""
    last = ""
    for attempt in range(3):
        try:
            payload, _ = claude_structured(
                job_prompt(job, jd), tool_name="record_freelance",
                tool_description="Record the screening result for this posting.",
                input_schema=FREELANCE_SCHEMA, max_tokens=400, temperature=0,
                cached_prefix=cached_prefix())
            return payload
        except ClaudeEnumError as e:
            fixed = coerce_soft_enums(dict(e.payload))
            if fixed is not None:
                return fixed
            last = f"{type(e).__name__}: {e}"
            time.sleep(4 * (attempt + 1))
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
            time.sleep(4 * (attempt + 1))
    print(f"    ⚠️  classify failed: {last}")
    return None

# ─────────────────────────────────────────────
# HARD OVERRIDES + ROUTING
# ─────────────────────────────────────────────
# Haiku notes a blocker in the reason and still says Maybe (Gulf learned this with
# Arabic), so the blockers are fields and code applies them.
_OK_LANGUAGES = {"", "none", "n/a", "english", "hindi", "english, hindi", "english and hindi",
                 "hindi, english", "marathi"}


def apply_overrides(ev: dict) -> dict:
    """Mutates and returns ev: Skip on any hard blocker; Apply capped at Maybe for
    on-site roles in another Indian city."""
    lang = (ev.get("language_required") or "").strip().lower()
    blockers = []
    if ev.get("eligible") == "no":
        q = (ev.get("eligibility_evidence") or "").strip()
        blockers.append("Not open to India/Mumbai" + (f' — "{q[:80]}"' if q else ""))
    if lang not in _OK_LANGUAGES:
        blockers.append(f"Requires {ev['language_required']}")
    if ev.get("pay_model") == "commission_only":
        blockers.append("Commission-only, no fixed pay")
    if ev.get("pay_model") == "unpaid":
        blockers.append("Unpaid")
    if ev.get("unpaid_trial"):
        blockers.append("Unpaid sample work required to apply")
    other_city = ev.get("eligible") == "other_city"
    where = (ev.get("eligibility_evidence") or "").strip()[:80]
    if ev.get("category") == "gig" and not blockers:
        # Haiku skips paid gigs as "below the candidate's seniority" whatever the prompt
        # says (2026-11-26 dry runs, TELUS assessor twice), so the gig call is made here.
        # A gig marked other_city still goes to Gigs, flagged: the same TELUS posting,
        # work-from-home but listed under Kolkata, was once read as on-site.
        ev["decision"] = "Maybe" if ev.get("gig_doable") else "Skip"
        if other_city:
            ev["reason"] = "Check location" + (f' ("{where}")' if where else "") + f" — {ev.get('reason','')}"
        return ev
    if blockers and ev.get("decision") != "Skip":
        ev["model_decision"] = ev["decision"]
        ev["decision"] = "Skip"
        ev["reason"] = "; ".join(blockers) + f" (model said {ev['model_decision']}: {ev.get('reason','')})"
    elif blockers:
        ev["reason"] = "; ".join(blockers) + f" — {ev.get('reason','')}"
    elif other_city and ev.get("decision") != "Skip":
        # Parth's call, 2026-11-26: on-site/hybrid contracts elsewhere in India are
        # worth a look but never an automatic Apply. A fit-based Skip stays Skip.
        if ev["decision"] == "Apply":
            ev["model_decision"] = "Apply"
            ev["decision"] = "Maybe"
        ev["reason"] = "On-site/hybrid outside Mumbai" + (f' ("{where}")' if where else "") + \
                       f" — {ev.get('reason','')}"
    return ev


def route(ev: dict) -> str:
    if ev.get("decision") == "Skip":
        return TAB_SKIP
    if ev.get("category") == "gig":
        return TAB_GIGS
    return TAB_APPLY if ev["decision"] == "Apply" else TAB_MAYBE


def display_fields(ev: dict) -> dict:
    """Human-readable cells for the Sheet."""
    pay = ev.get("pay_model", "").replace("_", " ")
    if ev.get("pay_rate"):
        pay = f"{pay} · {ev['pay_rate']}" if pay and pay != "not stated" else ev["pay_rate"]
    eng = ev.get("engagement", "").replace("_", "-")
    if ev.get("duration"):
        eng = f"{eng} · {ev['duration']}"
    elig = ev.get("eligible", "")
    if ev.get("eligibility_evidence"):
        elig = f'{elig} — "{ev["eligibility_evidence"][:100]}"'
    return {"pay_display": pay, "engagement_display": eng, "eligible_display": elig}

# ─────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────
MIN_READ_SHARE = 0.10   # same rule as Global Visa: below this share of JDs read, call it blocked
# Consecutive jobs whose classification failed all 3 attempts. One is a bad reply;
# this many in a row is the API refusing us (2026-11-26: credit balance ran out
# mid-check). Each failure costs ~24s of retry sleeps, so stop instead of grinding.
MAX_CLASSIFY_FAILS_IN_A_ROW = 5


def main() -> None:
    print(f"\n{'='*60}")
    print(f"  FREELANCE EVAL — {LOCATION}, {TIME_RANGE}" + ("  [DRY RUN]" if DRY_RUN else ""))
    print(f"  [{datetime.now():%Y-%m-%d %H:%M:%S}]  {len(KEYWORDS)} searches")
    print(f"{'='*60}")

    if TIME_RANGE not in ("24h", "week"):
        print(f"  ERROR: TIME_RANGE must be '24h' or 'week', got {TIME_RANGE!r}."); sys.exit(1)
    if not SPREADSHEET_ID and not DRY_RUN:
        print("  ERROR: FREELANCE_SPREADSHEET_ID env var not set."); sys.exit(1)
    try:
        load_candidate_profile()
        print("  Candidate profile: loaded from CANDIDATE_PROFILE")
        preflight_api_check()
        print("  Anthropic API: reachable")
    except Exception as e:
        print(f"  ERROR: {e}\n  Aborting before scraping."); sys.exit(1)
    if TIME_RANGE == "week":
        LI_LIMITER.retarget(LI_SWEEP_RATE)

    seen: set[str] = set()
    if not DRY_RUN:
        try:
            seen = load_seen_urls(SPREADSHEET_ID, tabs=FREELANCE_TABS)
        except Exception as e:
            print(f"  ERROR: could not load dedup state from Sheet ({e}). Aborting."); sys.exit(1)

    print("\n  [1/2] Searching LinkedIn...")
    jobs = collect_jobs(seen)
    if len(jobs) > MAX_JD_FETCHES:
        print(f"  Capping at {MAX_JD_FETCHES} of {len(jobs)} (round-robin across searches)")
        jobs = jobs[:MAX_JD_FETCHES]

    print(f"\n  [2/2] Reading {len(jobs)} JD(s), gating on job type, classifying...")
    LI_LIMITER.start_phase(45 * 60, "JD phase")
    classified, not_freelance, counts = [], [], Counter()
    jd_ok = jd_fail = 0
    fails_in_a_row, api_down = 0, False
    for i, job in enumerate(jobs, 1):
        if time.time() - T0 > MAX_RUNTIME_S:
            counts["unread (runtime cap)"] = len(jobs) - i + 1
            print(f"  ⏱ runtime cap at {i}/{len(jobs)} — saving what's done", flush=True)
            break
        if LI_LIMITER.is_blocked():
            counts["unread (LinkedIn blocked)"] = len(jobs) - i + 1
            print(f"  ⚠️  {LI_LIMITER.block_reason()} — stopping at {i}/{len(jobs)}", flush=True)
            break
        jd, criteria = fetch_jd_guest_detail(job["job_id"])
        if len(jd) < 100:
            jd_fail += 1
            continue
        jd_ok += 1
        job["employment_type"] = criteria.get("Employment type", "")
        keep, why = passes_job_type_gate(job["employment_type"], job["title"], jd)
        if not keep:
            job["tab"] = TAB_NOT_FREELANCE
            not_freelance.append(job)
            counts["full-time, dropped"] += 1
            continue
        ev = classify(job, jd)
        if ev is None:
            counts["classify error"] += 1
            fails_in_a_row += 1
            if fails_in_a_row >= MAX_CLASSIFY_FAILS_IN_A_ROW:
                api_down = True
                counts["unread (Claude API failing)"] = len(jobs) - i
                print(f"  ⚠️  {fails_in_a_row} classifications failed in a row — stopping at "
                      f"{i}/{len(jobs)}; the Claude API is refusing calls", flush=True)
                break
            continue
        fails_in_a_row = 0
        apply_overrides(ev)
        ev.update(display_fields(ev))
        job.update(evaluation=ev, jd=jd, tab=route(ev), gate=why)
        counts[job["tab"]] += 1
        classified.append(job)
        if job["tab"] in (TAB_APPLY, TAB_MAYBE):
            print(f"  [{i}/{len(jobs)}] {job['tab']:<5} {ev['fit_score']:>3}  {job['title']} @ "
                  f"{job['company']} — {ev['reason'][:100]}", flush=True)
        if i % 100 == 0:
            print(f"  … {i}/{len(jobs)} read  |  {dict(counts)}", flush=True)

    print(f"\n  Rate: {LI_LIMITER.summary()}")
    print(f"  JDs: {jd_ok} read, {jd_fail} failed  |  {dict(counts)}")
    print_token_report(len(classified))

    if DRY_RUN:
        out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "freelance_dry_run.json")
        with open(out, "w", encoding="utf-8") as fh:
            json.dump({"classified": [{k: v for k, v in j.items() if k != "jd"} for j in classified],
                       "not_freelance": not_freelance}, fh, indent=1, ensure_ascii=False)
        print(f"  Dry run: results in {out} — nothing written to Sheets, no ntfy")
        return

    written = save_freelance_jobs(SPREADSHEET_ID, classified, not_freelance)
    n = {t: written.get(t, 0) for t in (TAB_APPLY, TAB_MAYBE, TAB_GIGS, TAB_SKIP)}
    attempted = jd_ok + jd_fail + counts["unread (LinkedIn blocked)"]
    blocked = LI_LIMITER.hard_blocked or (counts["unread (LinkedIn blocked)"]
                                          and jd_ok < MIN_READ_SHARE * attempted)
    body = (f"Apply: {n[TAB_APPLY]}  |  Maybe: {n[TAB_MAYBE]}  |  Gigs: {n[TAB_GIGS]}  |  "
            f"Skip: {n[TAB_SKIP]}\n{written.get(TAB_NOT_FREELANCE, 0)} full-time posting(s) filtered out.")
    if api_down:
        push(f"{FEED_NAME} — FAILED (Claude API refusing calls)",
             body + f"\nStopped after {MAX_CLASSIFY_FAILS_IN_A_ROW} failures in a row — "
                    f"check the Anthropic balance/key.", "high")
    elif blocked:
        push(f"{FEED_NAME} — LinkedIn blocked the runner",
             body + f"\nOnly {jd_ok} of {len(jobs)} JDs read.", "high")
    else:
        push(f"{FEED_NAME} — run complete", body + "\nCheck your Google Sheet for details.",
             "high" if n[TAB_APPLY] else "default")

    print(f"\n{'='*60}\n  Done in {(time.time()-T0)/60:.0f} min. {body.splitlines()[0]}\n{'='*60}\n")
    if blocked or api_down:
        sys.exit(1)


if __name__ == "__main__":
    main()
