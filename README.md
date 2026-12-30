# Kaam Kotha Jobs

Live at **https://jobs.kaamkotha.com** (Cloudflare Pages project `kaam-kotha-jobs`).

A zero-cost job portal for Nepali communities in the UK and Australia. It combines four sources:

1. **Employer posts:** employers submit a job free at `/post-a-job`. Posts are stored in Cloudflare
   D1, checked by a person at `/admin`, and published for 30 days with a *Posted directly by employer*
   badge, ahead of aggregated jobs. Each approved post gets an indexable page at `/jobs/p/<id>` with
   schema.org `JobPosting` data.
2. **Aggregated jobs:** entry-level jobs (care, restaurants, retail, cleaning, warehouse, security,
   delivery, hotels) from the **Adzuna API** for key Nepali-community areas. Pay is tagged against the
   minimum wage and the jobs are published as static, `noindex` pages.
3. **LinkedIn jobs:** the same entry-level titles from Treg's free LinkedIn Jobs API
   (`harvestapi.linkedin.search.jobs:free`). Listings have no salary or full description unless the
   title states an hourly rate. They are stored with ids prefixed `li_`, deduplicated against Adzuna,
   and published as static, `noindex` pages. A missing `TREG_TOKEN` or a Treg quota refusal skips
   this source and still builds the Adzuna site.
4. **Licensed sponsor jobs:** vacancies read from the career sites of Skilled Worker sponsors.
   Pages with a title, a town and a description are indexable at `/jobs/s/<id>`.

It is built on the seeding plan in `/workspace/research/kaam-kotha-job-seeding-plan.md`, which
covers licensed feeds rather than scraping, Adzuna attribution, `noindex` on aggregated job pages
and minimum-wage tagging.

```
config.json                 areas, industries, keywords, wage floors
scripts/adzuna_client.py    tiny Adzuna client (reads the key from the environment; counts every call)
scripts/treg_linkedin_client.py  Treg LinkedIn Jobs client (always `:free`; reads TREG_TOKEN)
scripts/fetch_jobs.py       fetch -> relevance filter -> pay/student tags -> SQLite (Adzuna id or li_<id>)
scripts/sponsor_extract.py  sponsor-register filter, job extraction, pay/fee checks (no network)
scripts/fetch_sponsor_jobs.py   careers pages of licensed sponsors -> data/sponsor_jobs.json
scripts/build_site.py       SQLite + sponsor jobs -> site/data/jobs.json, aggregated pages, sponsor pages
site/                       front end (index.html, post-a-job.html, assets/, _headers, robots.txt)
site/_worker.js             Pages worker: /api/jobs, /admin, /jobs/p/<id>, /sitemap.xml
wrangler.toml               Pages config: D1 binding + public vars (no secrets)
migrations/0001_init.sql    D1 schema (posts, submit_log)
.github/workflows/refresh-jobs.yml    daily: Adzuna + LinkedIn fetch (one country), build, deploy
.github/workflows/sponsor-jobs.yml   daily: scrape sponsor careers, publish the sponsor-data branch
scripts/bench_sponsor_fetch.py  local timing sample for the sponsor scraper
tests/                      extraction fixtures and build tests
data/                       jobs.sqlite (Actions cache, git-ignored). Sponsor JSON lives on the sponsor-data branch.
screenshots/                screenshots of the prototype
```

## Run locally

Requirements: Python 3.10+.

```bash
git clone https://github.com/roshangm1/kaam-kotha-jobs.git && cd kaam-kotha-jobs
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export ADZUNA_APP_ID=...            # your Adzuna application ID
export ADZUNA_APP_KEY=...            # never commit this; it is only read from the environment (.env is git-ignored)
export TREG_TOKEN=...                # optional; LinkedIn fetch is skipped if this is unset
python scripts/fetch_jobs.py --max-calls 32 --treg-max-calls 32 --countries gb
python scripts/build_site.py
cd site && python -m http.server 8080       # static only: open http://localhost:8080
```

To run the full site locally, including the job-post API and a local D1 database:

```bash
printf 'TURNSTILE_SECRET=1x0000000000000000000000000000000AA\n' > .dev.vars   # Turnstile's always-pass test secret
# Optional local webhook secrets (never commit real values):
# printf 'NOTIFY_WEBHOOK_URL=https://example.invalid/webhook\nNOTIFY_WEBHOOK_KEY=replace-me\n' >> .dev.vars
npx wrangler d1 migrations apply kaam-kotha-jobs --local
npx wrangler pages dev                       # http://localhost:8788
```

`.dev.vars` and `.wrangler/` are git-ignored. The form's site key only works on the live domains, so
test locally with curl, or use Turnstile's test site key `1x00000000000000000000AA` in `assets/post.js`.

To rebuild the database from the cached raw responses in `data/raw/` without using any API calls:

```bash
rm -f data/jobs.sqlite && python scripts/fetch_jobs.py --from-cache && python scripts/build_site.py
```

You can link straight to a filtered view, for example
`/?country=gb&industry=care&area=reading&pay=meets_min&student=1&direct=1&q=night`.

## Employer job posts

| Route | What it does |
|---|---|
| `GET /post-a-job` | Multi-section form with inline validation, a live preview card and Cloudflare Turnstile |
| `POST /api/jobs` | Validates, rate-limits (10 attempts an hour per hashed IP), verifies Turnstile, stores as `pending` |
| `GET /api/jobs` | Approved, unexpired posts (no private fields); the homepage merges these first |
| `GET /jobs/p/<id>` | Indexable job page with `JobPosting` JSON-LD; 404 if pending or rejected, 410 once expired |
| `GET /sitemap.xml` | Home, post-a-job, sponsor landing pages, indexable sponsor jobs, and every live employer post |
| `GET /admin` | Moderation UI (Cloudflare Access) |
| `GET /api/admin/jobs?status=pending\|approved\|rejected\|expired\|all` | List posts, including the private contact email |
| `POST /api/admin/jobs` | Admin-created post (e.g. a job taken by phone). Same validation, no Turnstile |
| `POST /api/admin/jobs/<id>/approve\|reject\|expire` | Approve (live for 30 days), reject (optional `{"note": ...}`) or expire now |
| `DELETE /api/admin/jobs/<id>` | Delete permanently |
| `POST /api/admin/notify-test` | Admin-only webhook check. Sends `{"event":"test"}` and reports whether delivery worked |

**Server-side rules** (`validate()` in `site/_worker.js`):

- Required fields and length limits. UK or Australian postcode format. Apply method is an email
  address, a phone number or an `https://` URL.
- **Minimum wage:** the hourly equivalent is the pay ÷ hours a week (weekly pay) or ÷ (52 × hours a
  week) (annual pay). It must be at least UK £12.71 or AU A$26.44, otherwise the post is rejected with
  a message that explains the calculation.
- **Open to everyone:** requirements about nationality, ethnicity, religion, age or gender are
  rejected, for example "Nepali only", "female preferred", "age 18-30", "must be under 30" or
  "नेपाली मात्र". Language skills ("Nepali or Hindi speaking a plus"), "fluent English required" and
  "must be over 18" are allowed.
- Candidate fees ("registration fee", "pay a deposit") are rejected.
- Validation runs before the Turnstile check, so the employer sees field errors straight away.
- The contact email is private. It appears only in the admin view, never in `/api/jobs` or on the
  public page. Only the chosen apply method is shown publicly.
- No emails are sent. The employer sees an on-screen confirmation with a reference number.
- After a public `POST /api/jobs` is saved as `pending`, the worker POSTs a webhook if
  `NOTIFY_WEBHOOK_URL` and `NOTIFY_WEBHOOK_KEY` are set. Rejected submissions and admin-created
  posts do not notify. Delivery runs in the background (`waitUntil`) so a slow or failed webhook
  never delays or fails the employer's submission.

**Moderating (for Roshan):** open **https://jobs.kaamkotha.com/admin**. Cloudflare Access asks for
your email and sends a one-time PIN. Only `roshan@kaamkotha.com` and `roosan.gm@gmail.com` are
allowed. Sessions last 24 hours. The worker also verifies the Access JWT (signature, audience, issuer,
expiry and email allowlist), so `/admin` on `*.pages.dev` refuses access.

### Setting it up from scratch (all on the free tier)

1. **D1:** `npx wrangler d1 create kaam-kotha-jobs`. Put the id in `wrangler.toml`, then run
   `npx wrangler d1 migrations apply kaam-kotha-jobs --remote`. In the Pages project, bind it as `DB`
   for production and preview (**Settings → Bindings**).
2. **Turnstile:** in the dashboard go to **Turnstile → Add widget**. Choose mode *Managed* and add
   the domains `jobs.kaamkotha.com` and `kaam-kotha-jobs.pages.dev`. Put the site key in
   `wrangler.toml` (`TURNSTILE_SITEKEY`) and `site/assets/post.js`. Store the secret only as a Pages
   secret: `npx wrangler pages secret put TURNSTILE_SECRET --project-name kaam-kotha-jobs`.
3. **Cloudflare Access** (Zero Trust, free for up to 50 users):
   - Go to **Access → Applications → Add → Self-hosted**.
   - Add the destinations `jobs.kaamkotha.com/admin` and `jobs.kaamkotha.com/api/admin`.
   - Set the identity provider to *One-time PIN*.
   - Add an Allow policy that includes the two admin emails.
   - Copy the application's **AUD tag** into `ACCESS_AUD` and your team domain into
     `ACCESS_TEAM_DOMAIN`, both in `wrangler.toml`.
4. **New-post webhook (optional):** create a Grok Bot / Cursor automation webhook and store its
   URL and key as Pages secrets. Never commit the values.
   ```bash
   npx wrangler pages secret put NOTIFY_WEBHOOK_URL --project-name kaam-kotha-jobs
   npx wrangler pages secret put NOTIFY_WEBHOOK_KEY --project-name kaam-kotha-jobs
   ```
   `NOTIFY_WEBHOOK_KEY` may be the bare key, `Bearer <key>`, or a pasted
   `Authorization: Bearer <key>` header. The worker always sends `Authorization: Bearer <key>`
   and `Content-Type: application/json`. If either secret is unset, notifications are skipped.
   The JSON body for a new pending post is `event` (`job_post.created`), `id`, `title`, `employer`,
   `industry`, `town`, `country`, `pay_amount`, `pay_period`, `contract_type` and `created_at`.
   It never includes `contact_email`, `apply_value`, `description`, `ip_hash` or `user_agent`.
   After setting or changing the secrets, redeploy by running **Actions → refresh-jobs → Run workflow**
   (or `npx wrangler pages deploy`). Then open `/admin` and use **Test webhook**, which sends
   `{"event":"test"}` without creating a job post.
   Worker tests: `node --test tests/notify_webhook.test.mjs`.
5. Deploy: `npx wrangler pages deploy` (it reads `wrangler.toml`), or let the workflow do it.

`wrangler.toml` is the source of truth for bindings and public variables on every
`wrangler pages deploy`. Secrets live only in Cloudflare.

## Licensed UK visa sponsor jobs

A third source, alongside employer posts and Adzuna: jobs taken from the **career sites of Skilled Worker sponsors** on the Home Office register. Adzuna pages stay `noindex` and have no `JobPosting` markup. Sponsor jobs that have a title, a real town and a description are published at `/jobs/s/<id>` with `JobPosting` JSON-LD (`directApply: false`) and a short snippet. The apply button always leaves the site.

**What a listing means.** The employer is on the register, so they are allowed to sponsor some roles. The badge is "Licensed UK visa sponsor". "Sponsorship mentioned" is added only when the advert itself says sponsorship is available. The register is not treated as a promise, and neither is a sentence on the company's general careers page.

`scripts/fetch_sponsor_jobs.py` does this with no paid search API and no paid model:

1. Downloads the latest workers CSV linked from gov.uk.
2. Keeps Skilled Worker sponsors whose name looks like care, hospitality, logistics, security, cleaning, retail or food production.
3. Visits Nepali-community towns first (Slough, Reading, Hounslow, Hayes, Southall, Oxford, Swindon, Plymouth, Aldershot, Farnborough, Ashford, Woolwich and nearby towns), then everyone else. Barchester, the Care UK group (names that start with "Care UK", not every "… Care UK Ltd") and Anchor Hanover are pinned to the front of the queue.
4. Guesses a website from the company name (and a "trading as" name) and checks it with plain HTTP. A hit is kept. A miss, including each failed hostname, is not tried again for 90 days.
5. Finds a careers link with plain HTTP. Public JSON is used for Workable, Recruitee, Greenhouse, Lever, Ashby and Teamtailor (RSS, then JSON-LD). Other pages are parsed as HTML. JSON-LD `JobPosting` wins. Heuristics need a job-like title plus a salary, an apply link or an ATS URL, so service pages and "day in the life" posts are dropped.
6. A page with no `JobPosting`, no ATS link and almost no visible text is a JavaScript shell. It is counted and skipped. The scraper does not start a browser.
7. Respects `robots.txt`. Up to 48 requests are in flight, and at most 2 go to one host. Each request gives up after 8 seconds. Indeed, Reed, Totaljobs, CV-Library, Adzuna and the other boards are refused.
8. Drops adverts below the UK hourly floor (£12.71) or that ask the candidate for a fee.
9. Writes `data/sponsor_jobs.json` (stable id from the apply URL, `first_seen` / `last_seen`) and `data/sponsor_cache.json`.

A run is incremental. Sponsors scraped in the last 14 days are skipped. A sponsor with no website is skipped for 90 days, and a sponsor with no careers page is skipped for 45 days, including after that 14-day window. A careers page that returned no publishable jobs is skipped for 30 days. Each sponsor is given 12 seconds, so one slow host cannot hold the shard. In CI the register is split across 4 shards (`--shard` / `--shards`). Each shard stops after 5 minutes and still writes what it finished. Jobs whose sponsor was not visited stay in the file for up to 21 days. If a sponsor was scraped and the job was missing, it drops after 7 days unseen.

```bash
python3 scripts/fetch_sponsor_jobs.py --timeout 300 --concurrency 48
python3 scripts/fetch_sponsor_jobs.py --csv tests/fixtures/register_sample.csv --max-employers 5
python3 scripts/bench_sponsor_fetch.py
python3 -m unittest tests.test_sponsor_jobs
```

The build reads `data/sponsor_jobs.json` if it is there and still builds the Adzuna site if it is missing or invalid. Publishable sponsor jobs are merged into `site/data/jobs.json` with the sponsor badge. Landing pages:

| Page | When it is generated |
|---|---|
| `/sponsored-jobs/` | Always (noindex until there is at least one job) |
| `/sponsored-jobs/<sector>/` | At least 3 live jobs in that sector |
| `/sponsored-jobs/<sector>/<town>/` | At least 3 live jobs in that sector and town |

Each landing page states the count, names employers that appear most often, gives a pay range taken from the adverts, and says that sponsorship has to be confirmed with the employer. The homepage nav links to `/sponsored-jobs/`.

`scripts/build_site.py` writes `site/data/sitemap-paths.json` (home, post-a-job, landing pages, indexable `/jobs/s/<id>`). `site/_worker.js` serves `/sitemap.xml` from that list plus approved employer posts in D1 (`/jobs/p/<id>`). Adzuna URLs are not included. `site/robots.txt` points at the sitemap. `/jobs/s/` does not get the `X-Robots-Tag: noindex` header that covers other `/jobs/` pages.

### How the GitHub Actions runs do it

The scrape has its own workflow so a slow careers crawl cannot hold up the Adzuna fetch or the deploy.

`sponsor-jobs.yml` runs daily at 03:30 UTC (and on **Run workflow**):

1. Four jobs share the register (`shard` 0–3) and start immediately. Setup is checkout plus `pip` (cached from `requirements.txt`). There is no Rust toolchain and no browser.
2. Each shard pulls the current `sponsor-data` branch, scrapes its slice for at most 5 minutes (`--timeout 300`, `--concurrency 48`), and uploads a delta. The job itself is limited to 7 minutes. One sponsor failing does not cancel the others. Sponsors with no website (90 days) or no careers page (45 days) are not fetched again.
3. A publish job, limited to 2 minutes, merges the deltas, keeps jobs from sponsors that were not visited, and commits `data/sponsor_jobs.json` and `data/sponsor_cache.json` to the `sponsor-data` branch. That job is the only one with `contents: write`. It also has `actions: write` so it can start `refresh-jobs` when the set of job ids changed. The deploy stays in `refresh-jobs.yml`.

Wall clock for one `sponsor-jobs` run is the slowest shard plus publish, capped at 7 + 2 minutes.

`refresh-jobs.yml` runs daily at 05:15 UTC and alternates `gb` and `au` so each run stays at 32 Adzuna calls and 32 Treg calls. It does not scrape career sites. It checks the Adzuna secrets (the step fails only when one is missing), warns if optional `TREG_TOKEN` is unset, restores `data/jobs.sqlite`, copies the two sponsor files off `sponsor-data` when that branch exists, then fetches Adzuna and LinkedIn, builds and deploys. A missing sponsor branch is a warning, and the Adzuna build still runs. A missing Treg token or a 402/429 from Treg skips LinkedIn only. Its permission is `contents: read`. The job ceiling is 8 minutes.

On run [48726277249](https://github.com/roshangm1/kaam-kotha-jobs/actions/runs/48726277249) the Adzuna secret check was **skipped**. That skip was the old condition `if: HAS_ADZUNA != 'true'`: the step ran only when a secret was empty, so skipped meant both secrets were set. The check now runs every time and prints that the secrets are set. The same run spent 7m51s installing Firecrawl (06:11:05–06:18:56) and 25m02s in the sponsor fetch (06:18:56–06:43:58) before Adzuna even started. That path is gone. The previous refresh, with no sponsor scrape, finished in 4m33s ([run 48379272956](https://github.com/roshangm1/kaam-kotha-jobs/actions/runs/48379272956), 18:53:24–18:57:57 on 9 Dec 2026).

Measured on this machine with `python3 scripts/bench_sponsor_fetch.py` (local sites only, no browser):

| Sample | Time |
|---|---|
| 4 instant hosts, one after another, including `robots.txt` | 0.012s |
| The same 4 hosts, one async client | 0.061s (startup costs more than four instant responses) |
| 16 hosts whose handler waits 50ms, one after another | 1.088s |
| The same 16 hosts, 48 in flight and 2 per host | 0.108s (10.0×) |
| 8 calls to one host, capped at 2 | 0.231s |
| One JSON-LD careers page, HTTP and parse | 0.002s |
| Parsing that fixture, each | 0.0001s |

A live slice of the Home Office register (10 Dec 2026 CSV, 13,274 relevant sponsors), plain HTTP, 48 in flight, no browser:

| Sample | Time | Result |
|---|---|---|
| Download the register | 2.17s | 13,274 sponsors |
| 36 sponsors, cold cache | 14.8s | 1 job kept, 20 with no website, 4 with no careers page, 4 JavaScript shells, 8 other HTML pages |
| Read that CSV and skip all 13,274 cached misses | 0.72s read + 0.003s select | 0 sponsors due |

The one job was a Care UK vacancy read from HTML. Barchester's board (`jobs.barchester.com`) is a JavaScript shell and contributed nothing, as did 3 other shells in the slice. A browser could only add jobs for those shells. It would not help the 24 sponsors with no website or no careers page. The previous in-workflow browser install took 7m51s before a single page was fetched, so the shell pages are skipped. `refresh-jobs` stays on the path that previously finished in 4m33s, with a ceiling of 8 minutes and no careers scrape. `sponsor-jobs` cannot exceed about 9 minutes. A later run whose cache already records the misses does no fetching.

## What the pipeline does

1. **Fetch:** one Adzuna `search` call per country × area × industry: page 1, 50 results, ads
   no older than 30 days, using the `what_or` keywords and a radius around the area (`config.json`).
   The same matrix is then queried on Treg's free LinkedIn Jobs endpoint (`postedLimit=week`,
   `sortBy=date`, page 1). Daily runs fetch one country (32 calls each).
2. **Relevance filter:** the job *title* must match one of the eight industry patterns, and senior or
   off-target titles (manager, director, engineer, consultant, etc.) are dropped. Jobs can be reassigned
   to the industry their title actually matches.
3. **Dedupe:** by Adzuna id, or by `li_<LinkedIn id>`, in SQLite. A job found by several queries keeps a list of all the
   matching industries and areas. LinkedIn rows that match an Adzuna job on normalised country +
   company + title are dropped so the Adzuna advert (with salary and description) is kept. The site
   build also collapses near-duplicates (the same title, employer and description listed under several
   ids or locations).
4. **Pay tag:** the minimum-wage floors are UK £12.71/hr (National Living Wage, 21+, April 2026)
   and AU A$26.44/hr (National Minimum Wage, 1 July 2026).
   - An explicit hourly rate in the advert ("£12.71 per hour") is used first.
   - Otherwise the Adzuna salary is used: under 100 is hourly; 100 to 999 is daily; 10,000 or more
     is annual, converted at 40 h/week, which is Adzuna's own annualisation convention.
     Figures from 1,000 to 9,999 are ambiguous, so they become `unknown`.
   - Adzuna-*predicted* salaries and placeholders (£0 or £1) are `unknown`.
   - LinkedIn search results have no salary or description, so `pay_tag` stays `unknown` unless the
     title itself states an hourly rate.
   - The tags are:
     - `meets_min`
     - `check`: part of the range is below the floor, the figure is pro-rata or part-time, or it is an
       apprentice rate.
     - `below`: never published.
     - `unknown`
5. **Student-friendly:** Adzuna `contract_time=part_time`, or the text mentions part-time, casual,
   weekend, evening, flexible, zero-hours or pro-rata work.
6. **Expiry:** jobs not seen for 7 days, or created more than 35 days ago, are deleted on each run.

## Adzuna terms built into the front end

- Every displayed advert carries a **"Jobs by Adzuna"** label (minimum 124×28 px) in which the word
  *Adzuna* links to adzuna.co.uk (UK) or adzuna.com.au (AU), as Adzuna's terms require.
- **Apply** buttons always use Adzuna's `redirect_url`.
- Adzuna job pages (`/jobs/<id>`) carry `<meta name="robots" content="noindex, follow">` and an
  `X-Robots-Tag: noindex` header, set by `site/_worker.js`. They have no JobPosting schema, because
  Google doesn't allow incomplete descriptions. The dynamic `sitemap.xml` lists the home page,
  post-a-job, sponsor landing pages, indexable sponsor jobs (`/jobs/s/<id>`) and approved employer
  posts (`/jobs/p/<id>`). Adzuna URLs are left out.
- Before going live, replace the CSS text label with Adzuna's official logo image, from the
  press page linked in their API terms.
- Adzuna's terms allow publishing listings with attribution, but they mention a 14-day trial for
  "other commercial use". Get written confirmation from Adzuna that Kaam Kotha counts as a publisher
  (seeding plan, risk 1).

## API-limit budget

The Adzuna defaults are 25 calls a minute, 250 a day, 1,000 a week and 2,500 a month.
Treg's free LinkedIn Jobs endpoint allows 200 calls/day, and the team has 350 free calls/day and
**50 free calls/hour**.

| Item | Calls |
|---|---|
| One scheduled refresh (1 country × 4 areas × 8 industries) | 32 Adzuna + 32 Treg |
| Full two-country matrix | 64 Adzuna + 64 Treg (use only with raised `--max-calls` / `--treg-max-calls`) |
| Adzuna client pacing | 2.6 s between calls (about 23 a minute) |
| Treg client pacing | 1.2 s between calls |
| GitHub Actions schedule: daily, alternating `gb` and `au` | about 30 × 32 ≈ **960 Adzuna calls a month** |
| Adding a 5th area per country | +8 per run |

Every Adzuna or Treg call is appended to `data/api_calls.log` (timestamp, source, country, query and
HTTP status, never the key or token). `--max-calls` is a hard stop for Adzuna. `--treg-max-calls`
(default 32) is a hard stop for LinkedIn. An Adzuna 401, 403 or 429 aborts the run. A missing
`TREG_TOKEN`, or a Treg 402/429, logs a warning and skips the rest of the LinkedIn fetch. The paid
Treg endpoint is never called.

## Configure areas and industries

Edit `config.json`:

- `areas.gb` / `areas.au`: `slug`, display `name`, the Adzuna `where` text and `distance_km`.
- `industries`: `slug`, `name` and the per-country `what_or` keywords. Adzuna returns jobs matching
  *any* of the words. To change what counts as relevant, edit `TITLE_RE` and `EXCLUDE_RE` in
  `scripts/fetch_jobs.py`.
- `min_wage_hourly`: update every April (UK) and every July (AU).

Calls per run = (number of areas) × (number of industries), added up for each country.

## Deploy for free (GitHub Actions + Cloudflare Pages)

This repository is **public**, so it contains code only. The job database, raw API responses, call
logs and the generated site (`site/jobs/`, `site/data/`) are git-ignored, and the
workflow **never commits data back**. It rebuilds the site on each run and keeps the SQLite DB between
runs with `actions/cache`.

### 1. Add the Adzuna repository secrets (required) and the optional Treg token

In GitHub, go to **Settings → Secrets and variables → Actions → New repository secret** and add:

| Name | Value |
|---|---|
| `ADZUNA_APP_ID` | your Adzuna application ID |
| `ADZUNA_APP_KEY` | your Adzuna application key |
| `TREG_TOKEN` | optional Treg team token for `harvestapi.linkedin.search.jobs:free` |

Secrets aren't exposed to workflows triggered from forks, and the key is never printed or logged.
If either Adzuna secret is missing, `refresh-jobs` stops at the "Check Adzuna secrets" step and makes no API calls.
If `TREG_TOKEN` is missing, the workflow warns and builds without LinkedIn jobs.

### 2. Free Cloudflare Pages deploy (optional; until then the site is uploaded as an artifact)

1. The Pages project **`kaam-kotha-jobs`** already exists (Direct Upload) with the D1 binding,
   variables and Turnstile secret described above. For a fresh account, create it under
   **Workers & Pages → Create → Pages → Direct Upload**.
2. Create an API token (**My Profile → API Tokens → Create Token → Custom token**) with the
   permissions **Account · Cloudflare Pages · Edit** and **Account · D1 · Edit** (needed for the D1
   binding in `wrangler.toml`). Copy your **Account ID** from the dashboard sidebar.
3. Add two more repository secrets: `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID`.
4. Run **Actions → refresh-jobs → Run workflow**. It also runs daily at 05:15 UTC. Optional inputs:
   `max_calls`, `treg_max_calls` and `countries` (`gb`, `au`, or `gb,au`).
   `wrangler pages deploy site` uploads the static files and `site/_worker.js`, and keeps the D1
   binding from `wrangler.toml`. Sponsor pages appear after **Actions → sponsor-jobs** has published
   the `sponsor-data` branch (daily at 03:30 UTC, or **Run workflow**). A changed job set starts
   `refresh-jobs` on its own.
5. Custom domain: **https://jobs.kaamkotha.com** is connected and live (proxied CNAME
   `jobs → kaam-kotha-jobs.pages.dev`, Google-issued certificate). It also works at
   `https://kaam-kotha-jobs.pages.dev`, except for `/admin`, which is only available on the custom
   domain because Access protects it there.

If the Cloudflare secrets aren't set, the deploy step is skipped. The built `site/` is then uploaded
as the workflow artifact `kaam-kotha-jobs-site` and kept for 3 days, so you can download and preview it.

**Caching:** `scripts/build_site.py` adds `?v=<content hash>` to every `/assets/*` reference in
`index.html`, `post-a-job.html`, `_worker.js` and the generated job pages, rewriting them in place.
This lets `/assets/*` be cached for a year (`immutable`): a changed file gets a new URL on the next
build, so deploys never serve stale CSS or JS. HTML keeps the Pages default (`max-age=0,
must-revalidate`).

**Brand and sharing:** the header logo is `site/assets/kk-logo-160.webp`, made from the Kaam Kotha
KK monogram. The favicons (`favicon.ico`, `favicon-32.png`, `apple-touch-icon.png`,
`icon-192/512.png`, `site.webmanifest`) are generated from the same logo. The homepage and
post-a-job carry Open Graph and Twitter tags pointing at `/og-image.png` (1200×630 launch image).

**Analytics:** Cloudflare Web Analytics has its own site for `jobs.kaamkotha.com` (site tag
`8a405173ed44439c8428f28fff38684c`, manual snippet). The beacon (its token is public by design) is
in `index.html`, `post-a-job.html`, the Adzuna job page template (`build_site.py`) and the
worker-rendered employer job and message pages. It is not on the `/admin` moderation UI. View it in
the Cloudflare dashboard under **Analytics & Logs → Web Analytics → jobs.kaamkotha.com**. The site
has no Content-Security-Policy; if you add one, allow `static.cloudflareinsights.com` (script-src)
and `cloudflareinsights.com` (connect-src).

`site/_headers` sets security and caching headers for static files. The worker adds
`X-Robots-Tag: noindex` to Adzuna job pages and `/data/*`.

### Cost and limits

- **GitHub Actions:** free for public repositories. GitHub disables scheduled workflows in a public
  repo after **60 days without repository activity**. If that happens, re-enable the workflow from
  the Actions tab, or push any commit.
- **Cloudflare Pages:** the free plan allows 500 builds a month and 20,000 files per site. This site
  uses about 1,500 files per deploy and about 15 deploys a month.
- **Adzuna:** about 960 of the 2,500 free calls a month (see the budget above).
- **Treg LinkedIn Jobs (`:free`):** 32 calls a day, inside 200/day for this endpoint and 50 free calls/hour.
- **Workers/Pages Functions:** free plan, 100,000 requests a day. Only `/api/*`, `/admin`,
  `/jobs/p/*` and `/sitemap.xml` do real work; sponsor pages, landing pages and the rest are static files.
- **D1:** free plan, 5 GB storage, 5 million rows read and 100,000 rows written a day.
- **Turnstile and Access:** free (Access is free for up to 50 users).
- **Running cost: £0 a month.**

## Known limitations (prototype)

- Only page 1 is fetched per query. Adzuna reports thousands more per query in
  London, Reading and Sydney. LinkedIn search returns about 25 jobs per page and no description or salary.
- LinkedIn jobs are refreshed for one country per day, so a listing can be a day older than the Adzuna
  set for the other country. Jobs unseen for 7 days are still removed.
- Most Australian Adzuna ads carry no salary, so about 84% of AU jobs show *Pay not stated*.
- The relevance and pay rules are heuristics. Annual figures are converted at 40 h/week, so the
  "≈ £x/hr" shown is approximate.
- The *Get the app* button links to `link.kaamkotha.com/go?utm_source=jobs-kk`.
- No emails are sent to employers on approval or rejection. Admins can receive a webhook when a
  public post is saved as pending, if `NOTIFY_WEBHOOK_URL` and `NOTIFY_WEBHOOK_KEY` are set.
  Otherwise check `/admin` regularly.
- Expiry happens when the data is read, on `/api/jobs`, `/admin` and job pages, because Pages has no
  cron triggers.
- Employer posts aren't tied to a community area yet, so the *area* filter hides them.
- The fair-hiring filter is keyword-based. It catches the common phrasings, not every one, so human
  moderation is still the final check.
- Aggregated Adzuna and LinkedIn jobs still come from `site/data/jobs.json` rather than D1.
- The Kaam Kotha logo is a placeholder (the "का" mark).
