# PM Job Hunt — Hosted Setup (GitHub Actions + Google Sheets + ntfy)

## What this runs
| Workflow | Script | Searches | Sheet secret |
|---|---|---|---|
| **PM Eval — India Jobs** | `pm_eval_hosted.py` | India PM jobs — LinkedIn + Naukri + Hirist + IIMJobs, last 24h | `PM_EVAL_SPREADSHEET_ID` |
| **Gulf PM Eval** | `gulf_eval_hosted.py` | PM jobs in UAE, Saudi Arabia, Qatar, Bahrain, Oman, Kuwait — LinkedIn, last 24h or last week | `GULF_SPREADSHEET_ID` |
| **Global Visa PM** | `global_visa_hosted.py` | PM jobs in 12 countries whose JD offers visa sponsorship, plus UK/NL licensed-sponsor flags — LinkedIn, last 24h | `GLOBAL_VISA_SPREADSHEET_ID` |
| **Freelance Eval** | `freelance_eval_hosted.py` | Freelance / part-time / contract roles of any kind in India — LinkedIn, 9 keyword searches, last 24h | `FREELANCE_SPREADSHEET_ID` |
| **FlexingIt** | `flexingit_hosted.py` | New consulting projects on flexingit.com (sitemap → project pages), no scoring | `FREELANCE_SPREADSHEET_ID` ("FlexingIt" tab) |
| **Chief of Staff / EIR** | `cos_eir_hosted.py` | Chief of Staff, EIR and Founder's Office roles in India — LinkedIn only, 3 keyword searches, no scoring, internships dropped | `COS_EIR_SPREADSHEET_ID` ("Listings" tab) |

All three are triggered externally by cron-job.org calling GitHub's `workflow_dispatch`
API (not GitHub's own built-in cron). PM Eval currently runs every 30 minutes.
Results → Google Sheets. Summary → ntfy push notification on your phone.

The Gulf feed replaces the old worldwide "LinkedIn Global" feed. GCC employers
sponsor the work visa as standard, so it doesn't check each job for visa
support — instead it skips roles restricted to local nationals
(Emiratisation/Saudization) or requiring Arabic.

**Global Visa PM** gives no Apply/Maybe/Skip judgment. It searches 12 countries —
US (split by state, since it always hits LinkedIn's ~1000-result cap), UK, Germany,
Canada, Spain, Netherlands, Australia, Ireland, Cyprus, France, Poland, Sweden —
reads each JD from LinkedIn's guest endpoint (no browser), and keeps a job only when
Claude Haiku confirms the employer offers visa sponsorship: `YES`, or `CONDITIONAL`
for "may be available". Relocation support alone doesn't qualify. Only the
visa-related lines of the JD are sent to Claude, so a run costs cents.

Two tabs: **Listings** (YES/CONDITIONAL) and **No Sponsorship** (everything Claude
read and rejected, with the quoted evidence). A separate **Sponsor licence** column
flags employers on the UK Register of Licensed Sponsors or the NL IND register — a
licence means the employer *can* sponsor, not that they will, so it never promotes a
job into Listings. UK/NL jobs whose JD never mentions visas appear as `NOT STATED`
with the licence recorded.

**Checked Jobs** remembers, by LinkedIn job ID, every job whose description was read
and never mentions a visa, so later runs skip downloading it again. Only successful
reads are recorded; throttled or failed downloads stay retryable. Rows older than 30
days are trimmed, since no search window reaches back that far. The run log shows
LinkedIn search and description requests separately (retries included) and how many
downloads the record prevented.

**Wait budget:** the whole run, search and descriptions together, may spend 10 minutes
waiting after LinkedIn rate limits. If the next wait wouldn't fit, it saves, queues
every unread job in **Pending JDs** and exits. Change it for one run with the
`wait_budget_min` input, or for every run with a `GLOBAL_VISA_WAIT_BUDGET_MIN` repo
variable. A queued job loses one of its 4 attempts only when its description was
actually requested; any job still unread after 7 days is dropped. The log lists the
countries that were partially searched or never reached.

A 24h sweep takes ~40 min: ~1,700 LinkedIn requests at the ~1 req/s ceiling.

**Freelance Eval** is not limited to PM: it is open to any role and judges
transferable fit against the same `CANDIDATE_PROFILE`. LinkedIn's guest search
ignores the job-type filter (`f_JT`), so every posting's JD is read and its
**Employment type** checked: Contract / Part-time / Temporary / Other pass, and
a Full-time posting passes only if its title or JD describes a freelance or contract
engagement. Plain full-time postings never reach Claude; they're logged to a
**Not Freelance** tab (no JD) for auditing and dedup. Claude's output then goes to
**Apply · Maybe · Gigs · Skip** (Gigs = paid micro-task work such as AI rating,
annotation, tutoring). Code forces Skip when a posting isn't open to India/Mumbai,
requires a language other than English/Hindi, is commission-only, or asks for
unpaid sample work. Titles that never fit (a specific tech stack, subject teaching,
language work, creative production, medicine/law/accounting, internships) are dropped
before their JD is fetched, except product/growth/ecommerce/marketing-manager/project titles.
Runs **twice a day** (07:00 and 19:00 IST): a 24h window finds ~550 postings to read, more
than one throttled run gets through, and the second run skips everything already in the Sheet.

---

## One-time setup

### Step 1 — ntfy app
1. Install **ntfy** on your phone (free, iOS + Android)
2. Subscribe to any topic name you choose — e.g. `parth-pm-jobs`
3. Save the topic name for the `NTFY_TOPIC` secret

### Step 2 — Google Cloud service account
1. Go to https://console.cloud.google.com/ → create or select a project
2. Search for **Google Sheets API** → Enable
3. **APIs & Services → Credentials → Create Credentials → Service Account** (no role needed)
4. Open the service account → **Keys** tab → **Add Key → JSON** — keep the file safe
5. Copy the `client_email` from the JSON (looks like `pm-job-bot@project.iam.gserviceaccount.com`)

### Step 3 — Google Sheets
1. Create one Google Sheet per feed, e.g. "PM Job Eval", "Gulf PM Eval" and "Global Visa PM"
2. Share each with the service account email → Editor access
3. Copy each Sheet's ID from its URL: `https://docs.google.com/spreadsheets/d/THIS_IS_THE_ID/edit`

The Apply / Maybe / Skip tabs and their headers are created automatically on the first run.

### Step 4 — GitHub secrets
Repo → **Settings → Secrets and variables → Actions → New repository secret**:

| Secret name                   | Value                                       |
|-------------------------------|---------------------------------------------|
| `ANTHROPIC_API_KEY`           | Your Claude API key                         |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Full contents of the downloaded JSON file   |
| `PM_EVAL_SPREADSHEET_ID`      | Sheet ID for "PM Job Eval"                  |
| `GULF_SPREADSHEET_ID`         | Sheet ID for "Gulf PM Eval"                 |
| `GLOBAL_VISA_SPREADSHEET_ID`  | Sheet ID for "Global Visa PM"               |
| `FREELANCE_SPREADSHEET_ID`    | Sheet ID for "Freelance Eval"               |
| `COS_EIR_SPREADSHEET_ID`      | Sheet ID for "Chief of Staff / EIR"         |
| `NTFY_TOPIC`                  | Your ntfy topic name (e.g. `parth-pm-jobs`) |

#### Keyless Claude access (recommended over `ANTHROPIC_API_KEY`)
Console API keys expire. Workload Identity Federation lets each run sign in with
GitHub's own identity token instead, so there is nothing to rotate:

1. Claude Console → **API keys → Workload identity → Connect workload → GitHub Actions**.
   Subject `repo:<owner>/pm-job-hunt:ref:refs/heads/master`, audience
   `https://api.anthropic.com`, scope `workspace:inference` (or `workspace:developer`).
2. Add three repo **variables** (Settings → Secrets and variables → Actions → Variables;
   these are IDs, not secrets): `ANTHROPIC_FEDERATION_RULE_ID` (`fdrl_…`),
   `ANTHROPIC_ORGANIZATION_ID` (Console → Settings → Organization) and
   `ANTHROPIC_WORKSPACE_ID` (`wrkspc_…`).
3. Run any feed. Its preflight error names the auth in use; a refused sign-in's reason
   is in the Console under Workload identity → authentication history.

When the variables are set they win over `ANTHROPIC_API_KEY`; when they're not, the key
is used as before.

---

## Running
- Repo → **Actions** → pick a workflow → **Run workflow**
- **Gulf PM Eval** has a **time_range** dropdown:
  - `24h` (default) — what scheduled runs use
  - `week` — one-off 7-day backfill; takes much longer (up to ~2 hours) because it
    evaluates every new listing from the past week
- Scheduled calls from cron-job.org don't pass inputs, so they get `24h`.

### Scheduling the other feeds on cron-job.org
Same headers as the PM Eval job (including the GitHub token), only the workflow file changes:
```
POST https://api.github.com/repos/parthsagar111-debug/pm-job-hunt/actions/workflows/gulf_eval.yml/dispatches
POST https://api.github.com/repos/parthsagar111-debug/pm-job-hunt/actions/workflows/global_visa.yml/dispatches
POST https://api.github.com/repos/parthsagar111-debug/pm-job-hunt/actions/workflows/freelance_eval.yml/dispatches
Body: {"ref": "master"}
```
(To schedule a week run instead, the body would be `{"ref": "master", "inputs": {"time_range": "week"}}`.)
Gulf: every few hours is plenty — far fewer PM roles than India.
Global Visa: once a day (currently 03:00 IST). A run takes ~45-60 minutes and only ~10 roles a day state visa support.
Freelance Eval: **disabled** on 2026-11-26 (low yield; LinkedIn throttling made runs ~100 min). Re-enable with `gh workflow enable freelance_eval.yml`.
FlexingIt: once a day. `POST …/actions/workflows/flexingit.yml/dispatches`, body `{"ref": "master"}`. Reads flexingit.com's sitemap (~7 new projects/day) and each new project page, ~10 requests, about a minute. Writes Title, Client, Category, Function, Skills, Location, Capacity, Duration, Experience, Posted, Apply By, URL and Description to the FlexingIt tab; ntfy sends the count of new projects. No Claude call.

---

## What you'll see
**ntfy** (after each run):
```
Gulf PM Eval — run complete
Apply: 3  |  Maybe: 11  |  Skip: 8
Check your Google Sheet for details.
```
High priority if there are any Apply results.

**Google Sheets** (3 tabs): Apply · Maybe · Skip.
Each row: Month, Date Found, Title, Company, Location, Source, Decision, Reason, Gap, URL, JD.

---

## Development
```bash
pip install -r requirements_hosted.txt -r requirements_dev.txt
python -m pytest tests -q
```
137 offline tests (no network, no API key) cover the title/location filters, dedup,
the Claude schema guard, the mandatory-Arabic override, the visa excerpt, LinkedIn
parsing/pagination, the sponsor-register matcher and the Sheets helpers. CI runs them on
every push to master. See TECHNICAL_BRIEF.md for the architecture and the
measured LinkedIn rate limits.

### Running locally on Windows / Ubuntu (dual-boot)
The same folder is used from both OSes (`E:\filesscripts` on Windows,
`/mnt/e/filesscripts` on Ubuntu). Nothing in the code hardcodes either path —
everything resolves relative to the script, and secrets come from env vars
(`ANTHROPIC_API_KEY`, `GOOGLE_SERVICE_ACCOUNT_FILE`, …) with a local `config.py` /
`service_account.json` fallback.

**Ubuntu** — the venv lives outside the repo (`~/.venvs/pm-job-hunt`, override with
`PM_JOB_HUNT_VENV`) so it never collides with a Windows venv:
```bash
./setup_venv.sh
./run_tests.sh            # extra args go to pytest, e.g. ./run_tests.sh -k sponsor
```

**Windows** — any venv you create inside the repo (`.venv/`, `venv/`, `env/`) is
git-ignored:
```bat
py -m venv .venv
.venv\Scripts\pip install -r requirements_hosted.txt -r requirements_dev.txt
.venv\Scripts\python -m pytest tests -q
```

`.gitattributes` keeps `*.sh` as LF and `*.bat` as CRLF whichever OS checks them out.
The only Windows-specific code (UTF-8 console fix in `core_eval_hosted.py`) is guarded
by `sys.platform == "win32"`.

**Scheduling is not on this laptop.** The feeds run on GitHub Actions; cron-job.org
triggers them via `workflow_dispatch` (see "Scheduling the other feeds" above), so
which OS the laptop is booted into doesn't matter.

## GitHub Actions minutes
The repo is public, so standard GitHub-hosted runners are free with no monthly
minute cap. If the repo is ever made private, the free tier is 2,000 min/month —
PM Eval at every 30 minutes (~4–5 min per run) alone uses ~7,000, so the
cron-job.org schedules would need widening.
