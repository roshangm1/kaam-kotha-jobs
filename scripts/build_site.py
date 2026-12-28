"""Generate the static Kaam Kotha Jobs site from data/jobs.sqlite + sponsor jobs into site/.

Output:
  site/index.html, site/post-a-job.html, site/assets/*   (hand-written, kept in repo)
  site/data/jobs.json                                    (all publishable jobs, Adzuna + LinkedIn + sponsors)
  site/jobs/<id>.html                                    (one noindex page per Adzuna or LinkedIn job)
  site/jobs/s/<id>.html                                  (indexable sponsor job pages)
  site/sponsored-jobs/index.html                         (sponsor jobs landing)
  site/sponsored-jobs/<sector>/index.html                (sector landing pages)
  site/sponsored-jobs/<sector>/<town>/index.html         (sector+town landing pages)
  (sitemap.xml is served dynamically by site/_worker.js)
Jobs tagged pay 'below' are never published (see seeding plan §4.6).
"""
import hashlib, html, json, re, shutil, sqlite3, sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sponsor_extract as sx

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "config.json").read_text())
SITE = ROOT / "site"
DB = ROOT / "data" / "jobs.sqlite"
SPONSOR_JOBS_FILE = ROOT / "data" / "sponsor_jobs.json"
BASE_URL = "https://jobs.kaamkotha.com"   # change when deployed

# Cache busting: every /assets/*.css|js|webp|png|svg reference gets ?v=<content hash>, so assets can be cached
# for a year (site/_headers) and each deploy that changes a file changes its URL.
ASSET_REF = re.compile(r'(/assets/([\w.-]+\.(?:css|js|webp|png|svg)))(?:\?v=[0-9a-f]+)?')
VERSIONED_SOURCES = ["index.html", "post-a-job.html", "_worker.js"]


def asset_hash(name):
    return hashlib.sha256((SITE / "assets" / name).read_bytes()).hexdigest()[:10]


def version_refs(text):
    return ASSET_REF.sub(lambda m: f"{m.group(1)}?v={asset_hash(m.group(2))}"
                         if (SITE / "assets" / m.group(2)).exists() else m.group(0), text)


def version_sources():
    """Rewrite asset references in the hand-written pages and the worker in place (idempotent)."""
    for name in VERSIONED_SOURCES:
        f = SITE / name
        old = f.read_text()
        new = version_refs(old)
        if new != old:
            f.write_text(new)


PAY_LABEL = {"meets_min": "Pays minimum wage or more", "check": "Check pay",
             "unknown": "Pay not stated"}


def clean(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def pay_text(j):
    cur = CFG["currency"][j["country"]]
    if j["pay_period"] == "unknown" or j["hourly_min"] is None:
        return ""
    if j["pay_period"] == "year":
        lo, hi = j["salary_min"] or j["salary_max"], j["salary_max"] or j["salary_min"]
        s = f"{cur}{lo:,.0f}" + (f"–{cur}{hi:,.0f}" if hi and hi != lo else "") + " a year"
        return s + f" (≈ {cur}{j['hourly_min']:.2f}/hr at full-time hours)"
    lo, hi = j["hourly_min"], j["hourly_max"]
    return f"{cur}{lo:.2f}" + (f"–{cur}{hi:.2f}" if hi and hi != lo else "") + " an hour"


HEAD_LINKS = (
    '<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
    '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap">'
    '<link rel="stylesheet" href="/assets/app.css">'
    '<link rel="icon" type="image/png" sizes="32x32" href="/favicon-32.png"><link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png"><link rel="manifest" href="/site.webmanifest">')
ICON = {"care": "🩺", "hospitality": "🍳", "retail": "🛒", "cleaning": "🧽", "warehouse": "📦",
        "security": "🛡️", "delivery": "🚚", "hotels": "🏨"}
# Cloudflare Web Analytics beacon for the jobs.kaamkotha.com site (the token is public by design)
CF_BEACON = ('<script defer src="https://static.cloudflareinsights.com/beacon.min.js" '
             'data-cf-beacon=\'{"token": "081f3b1f7ad047579730db5b6f170fa8"}\'></script>')
PAY_PILL = {"meets_min": ("ok", "✓ Min. wage+"), "check": ("warn", "Check pay"), "unknown": ("", "Pay not stated")}
LINKEDIN_HOME = "https://www.linkedin.com/jobs/"
LINKEDIN_SNIPPET = "This listing is on LinkedIn. Open the advert for the full description and to apply."


def is_linkedin_job(j):
    return str(j.get("id") or "").startswith("li_") or (j.get("category") or "") == "LinkedIn"


def job_snippet(j):
    text = clean(j.get("description") or "")
    if text:
        return text[:220]
    if is_linkedin_job(j):
        return LINKEDIN_SNIPPET
    return ""


def job_page(j, area_names, ind_names):
    """Aggregated (Adzuna) job page: noindex, Adzuna attribution, apply via redirect_url."""
    e = html.escape
    dom = CFG["adzuna_domain"][j["country"]]
    floor = CFG["min_wage_hourly"][j["country"]]
    cur = CFG["currency"][j["country"]]
    cls, label = PAY_PILL[j["pay_tag"]]
    ind = ind_names.get(j["industry"], j["industry"])
    pt = pay_text(j)
    country = "United Kingdom" if j["country"] == "gb" else "Australia"
    return f"""<!doctype html>
<html lang="en-GB"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex, follow"><meta name="theme-color" content="#0b1f4d">
<title>{e(j['title'])} – {e(j['location'])} | Kaam Kotha Jobs</title>
{HEAD_LINKS}
</head><body>
<header class="nav"><div class="wrap"><a class="brand" href="/?country={j['country']}"><img class="logo" src="/assets/kk-logo-160.webp" alt="" width="50" height="40"><span>Kaam Kotha Jobs<small>Real jobs, paid properly</small></span></a>
<div class="nav-actions">{NAV_SPONSOR}<a class="btn btn-ghost" href="https://link.kaamkotha.com/go?utm_source=jobs-kk">Get the app</a><a class="btn btn-primary" href="/post-a-job">Post a job free</a></div></div></header>
<main class="wrap narrow detail">
  <a class="crumb" href="/?country={j['country']}">← All {country} jobs</a>
  <article class="detail-card">
    <div class="job-top"><div class="avatar" aria-hidden="true">{ICON.get(j['industry'], '💼')}</div>
      <div class="pills" style="margin:0;align-self:center"><span class="pill {cls}">{label}</span>{'<span class="pill info">🎓 Student-friendly</span>' if j['student_friendly'] else ''}<span class="pill">{e(ind)}</span></div></div>
    <h1>{e(j['title'])}</h1>
    <div class="sub muted">{e(j['company'] or 'Employer not named')} · {e(j['location'])}</div>
    <div class="facts">
      <div class="fact"><span>Pay</span><b>{e(pt) if pt else 'Not stated'}</b></div>
      <div class="fact"><span>Industry</span><b>{ICON.get(j['industry'], '')} {e(ind)}</b></div>
      <div class="fact"><span>Posted</span><b>{e((j['created'] or '')[:10])}</b></div>
    </div>
    <h2 style="font-size:18px">Summary</h2>
    <div class="prose">{e(clean(j['description']))}</div>
    <div class="apply-box">
      <a class="btn btn-primary btn-lg" href="{e(j['redirect_url'])}" rel="nofollow noopener" target="_blank">Read full advert &amp; apply</a>
      <a class="adzuna" href="{dom}" rel="noopener" target="_blank" title="Jobs by Adzuna">Jobs by <b>Adzuna</b></a>
    </div>
    <p class="note" style="margin-top:16px">Minimum-wage check uses {cur}{floor:.2f}/hr ({'UK National Living Wage, 21+' if j['country']=='gb' else 'Australian National Minimum Wage'}); awards, age and apprentice rates can differ. Always check the full advert. Never pay anyone to get a job.</p>
  </article>
  <div class="panel app-panel" style="margin-top:16px"><h3>Get job alerts in the Kaam Kotha app</h3><p>New {e(ind.lower())} jobs near {e(area_names.get(j['area'], 'you'))}, straight to your phone.</p><a class="btn btn-primary" href="https://link.kaamkotha.com/go?utm_source=jobs-kk">Get the app</a></div>
</main>
<nav class="bottom-bar" aria-label="Apply"><a class="btn btn-primary" href="{e(j['redirect_url'])}" rel="nofollow noopener" target="_blank">Apply</a><a class="adzuna" href="{dom}" rel="noopener" target="_blank">Jobs by <b>Adzuna</b></a></nav>
<footer class="footer"><div class="wrap"><span>Job listing provided by <a class="adzuna" href="{dom}" rel="noopener" target="_blank">Jobs by <b>Adzuna</b></a></span><span><a href="/">All jobs</a></span></div></footer>
{CF_BEACON}
</body></html>"""


def linkedin_job_page(j, area_names, ind_names):
    """Aggregated LinkedIn job page: noindex, LinkedIn apply URL, no Adzuna badge."""
    e = html.escape
    floor = CFG["min_wage_hourly"][j["country"]]
    cur = CFG["currency"][j["country"]]
    cls, label = PAY_PILL[j["pay_tag"]]
    ind = ind_names.get(j["industry"], j["industry"])
    pt = pay_text(j)
    country = "United Kingdom" if j["country"] == "gb" else "Australia"
    summary = clean(j.get("description") or "") or LINKEDIN_SNIPPET
    apply = j.get("redirect_url") or LINKEDIN_HOME
    return f"""<!doctype html>
<html lang="en-GB"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex, follow"><meta name="theme-color" content="#0b1f4d">
<title>{e(j['title'])} – {e(j['location'])} | Kaam Kotha Jobs</title>
{HEAD_LINKS}
</head><body>
<header class="nav"><div class="wrap"><a class="brand" href="/?country={j['country']}"><img class="logo" src="/assets/kk-logo-160.webp" alt="" width="50" height="40"><span>Kaam Kotha Jobs<small>Real jobs, paid properly</small></span></a>
<div class="nav-actions">{NAV_SPONSOR}<a class="btn btn-ghost" href="https://link.kaamkotha.com/go?utm_source=jobs-kk">Get the app</a><a class="btn btn-primary" href="/post-a-job">Post a job free</a></div></div></header>
<main class="wrap narrow detail">
  <a class="crumb" href="/?country={j['country']}">← All {country} jobs</a>
  <article class="detail-card">
    <div class="job-top"><div class="avatar" aria-hidden="true">{ICON.get(j['industry'], '💼')}</div>
      <div class="pills" style="margin:0;align-self:center"><span class="pill {cls}">{label}</span>{'<span class="pill info">🎓 Student-friendly</span>' if j['student_friendly'] else ''}<span class="pill">{e(ind)}</span><span class="pill">LinkedIn</span></div></div>
    <h1>{e(j['title'])}</h1>
    <div class="sub muted">{e(j['company'] or 'Employer not named')} · {e(j['location'])}</div>
    <div class="facts">
      <div class="fact"><span>Pay</span><b>{e(pt) if pt else 'Not stated'}</b></div>
      <div class="fact"><span>Industry</span><b>{ICON.get(j['industry'], '')} {e(ind)}</b></div>
      <div class="fact"><span>Posted</span><b>{e((j['created'] or '')[:10])}</b></div>
    </div>
    <h2 style="font-size:18px">Summary</h2>
    <div class="prose">{e(summary)}</div>
    <div class="apply-box">
      <a class="btn btn-primary btn-lg" href="{e(apply)}" rel="nofollow noopener" target="_blank">View on LinkedIn &amp; apply</a>
      <a class="linkedin" href="{LINKEDIN_HOME}" rel="noopener" target="_blank" title="Jobs on LinkedIn">Jobs on <b>LinkedIn</b></a>
    </div>
    <p class="note" style="margin-top:16px">Minimum-wage check uses {cur}{floor:.2f}/hr ({'UK National Living Wage, 21+' if j['country']=='gb' else 'Australian National Minimum Wage'}); awards, age and apprentice rates can differ. LinkedIn search results do not include salary or the full advert, so pay is shown only when the title states an hourly rate. Always check the full advert. Never pay anyone to get a job.</p>
  </article>
  <div class="panel app-panel" style="margin-top:16px"><h3>Get job alerts in the Kaam Kotha app</h3><p>New {e(ind.lower())} jobs near {e(area_names.get(j['area'], 'you'))}, straight to your phone.</p><a class="btn btn-primary" href="https://link.kaamkotha.com/go?utm_source=jobs-kk">Get the app</a></div>
</main>
<nav class="bottom-bar" aria-label="Apply"><a class="btn btn-primary" href="{e(apply)}" rel="nofollow noopener" target="_blank">Apply</a><a class="linkedin" href="{LINKEDIN_HOME}" rel="noopener" target="_blank">Jobs on <b>LinkedIn</b></a></nav>
<footer class="footer"><div class="wrap"><span>Job listing from <a class="linkedin" href="{LINKEDIN_HOME}" rel="noopener" target="_blank">LinkedIn</a></span><span><a href="/">All jobs</a></span></div></footer>
{CF_BEACON}
</body></html>"""


NAV_SPONSOR = '<a class="btn btn-ghost" href="/sponsored-jobs">Sponsor jobs</a>'
SPONSOR_NOTE = (
    'A licensed sponsor is on the Home Office register of licensed sponsors (Skilled Worker). '
    'That means the employer is allowed to sponsor visas for some roles. It does not mean this '
    'job offers sponsorship. Confirm that with the employer before you apply. Never pay a fee to get a job.'
)


def load_sponsor_jobs(path):
    """Publishable sponsor jobs, plus counts of those dropped for pay or fees.

    Missing or unreadable files yield an empty list so the Adzuna build still runs.
    """
    path = Path(path)
    if not path.exists():
        print(f'No sponsor jobs file at {path}; building Adzuna pages only')
        return [], 0, 0
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        print(f'Warning: could not read {path} ({exc}); building Adzuna pages only')
        return [], 0, 0
    raw = data.get('jobs') if isinstance(data, dict) else data
    if not isinstance(raw, list):
        print(f'Warning: {path} has no jobs list; building Adzuna pages only')
        return [], 0, 0
    floor = CFG['min_wage_hourly']['gb']
    kept, below, fees = [], 0, 0
    for job in raw:
        if not isinstance(job, dict) or not job.get('title'):
            continue
        ok, reason, pay = sx.passes_publish_checks(job, floor)
        if not ok and reason == 'fee':
            fees += 1
            continue
        if not ok and reason == 'below':
            below += 1
            continue
        item = dict(job)
        item['id'] = item.get('id') or sx.stable_id(item)
        item['_pay'] = pay
        if item.get('sponsorship') not in ('yes', 'no', 'unknown'):
            item['sponsorship'] = 'unknown'
        kept.append(item)
    return kept, below, fees


def sponsor_areas(job):
    blob = f"{job.get('location') or ''} {job.get('sponsor_town') or ''}".lower()
    slugs = []
    for area in CFG['areas']['gb']:
        if area['slug'] in blob or area['where'].lower() in blob:
            slugs.append(area['slug'])
    return slugs


def studentish(job):
    blob = f"{job.get('job_type') or ''} {job.get('description') or ''}"
    return bool(re.search(r'\b(part[- ]time|casual|zero[- ]hours?|weekend|evening)\b', blob, re.I))


def sponsor_card(job):
    pay = job.get('_pay') or {}
    tag = pay.get('tag') if pay.get('tag') in PAY_PILL else 'unknown'
    industry = sx.SECTOR_TO_INDUSTRY.get(job.get('sector'), job.get('sector') or 'care')
    return {
        'id': job['id'], 'c': 'gb', 't': job.get('title') or '', 'co': job.get('employer') or job.get('sponsor_name') or '',
        'l': job.get('location') or job.get('sponsor_town') or 'United Kingdom',
        'i': industry, 'is': [industry], 'a': sponsor_areas(job),
        'p': tag, 'pt': job.get('salary') or '', 's': 1 if studentish(job) else 0,
        'd': clean(job.get('description') or '')[:220],
        'dt': (job.get('posted_date') or job.get('first_seen') or '')[:10],
        'u': job.get('apply_url') or '',
        'src': 'sponsor', 'sp': 'yes' if job.get('sponsorship') == 'yes' else 'unknown',
        'idx': 1 if sx.is_indexable(job) else 0,
        'sec': job.get('sector') or '',
    }


def sponsor_job_page(job):
    """Indexable sponsor job page. Snippet on the page; full stored text in JobPosting."""
    e = html.escape
    doc = sx.jobposting_document(job)
    ld_json = json.dumps(doc, ensure_ascii=False).replace('<', '\\u003c')
    url = f"{BASE_URL}/jobs/s/{job['id']}"
    sector_name = sx.SECTOR_NAMES.get(job.get('sector'), job.get('sector') or 'Work')
    snippet = clean(job.get('description') or '')[:500]
    spons = '<span class="pill brand">Sponsorship mentioned</span>' if job.get('sponsorship') == 'yes' else ''
    meta = f"{job.get('title')} at {job.get('employer')}, {job.get('location')}. Licensed UK visa sponsor. {snippet[:120]}"
    icon = ICON.get(sx.SECTOR_TO_INDUSTRY.get(job.get('sector'), ''), '💼')
    salary = f'<div class="fact"><span>Pay</span><b>{e(job["salary"])}</b></div>' if job.get('salary') else ''
    kind = f'<div class="fact"><span>Type</span><b>{e(job["job_type"])}</b></div>' if job.get('job_type') else ''
    posted = (job.get('posted_date') or job.get('first_seen') or '')[:10]
    posted_html = f'<div class="fact"><span>Posted</span><b>{e(posted)}</b></div>' if posted else ''
    return f"""<!doctype html>
<html lang="en-GB"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="index, follow"><meta name="theme-color" content="#0b1f4d">
<title>{e(job.get('title') or '')} – {e(job.get('employer') or '')} | Licensed UK visa sponsor | Kaam Kotha Jobs</title>
<meta name="description" content="{e(meta[:300])}"><link rel="canonical" href="{url}">
<meta property="og:title" content="{e(job.get('title') or '')} – {e(job.get('employer') or '')}">
<meta property="og:description" content="{e(meta[:200])}">
<meta property="og:url" content="{url}"><meta property="og:type" content="website">
<script type="application/ld+json">{ld_json}</script>
{HEAD_LINKS}
</head><body>
<header class="nav"><div class="wrap"><a class="brand" href="/"><img class="logo" src="/assets/kk-logo-160.webp" alt="" width="50" height="40"><span>Kaam Kotha Jobs<small>Real jobs, paid properly</small></span></a>
<div class="nav-actions">{NAV_SPONSOR}<a class="btn btn-ghost" href="https://link.kaamkotha.com/go?utm_source=jobs-kk">Get the app</a><a class="btn btn-primary" href="/post-a-job">Post a job free</a></div></div></header>
<main class="wrap narrow detail">
  <a class="crumb" href="/sponsored-jobs">← Licensed sponsor jobs</a>
  <article class="detail-card">
    <div class="job-top"><div class="avatar" aria-hidden="true">{icon}</div>
      <div class="pills" style="margin:0;align-self:center"><span class="pill brand">✓ Licensed UK visa sponsor</span>{spons}<span class="pill">{e(sector_name)}</span></div></div>
    <h1>{e(job.get('title') or '')}</h1>
    <div class="sub muted">{e(job.get('employer') or '')} · {e(job.get('location') or '')}</div>
    <div class="facts">
      {salary}
      {kind}
      <div class="fact"><span>Sector</span><b>{e(sector_name)}</b></div>
      {posted_html}
    </div>
    <h2 style="font-size:18px">About the job</h2>
    <div class="prose">{e(snippet)}</div>
    <div class="apply-box">
      <a class="btn btn-primary btn-lg" href="{e(job.get('apply_url') or '')}" rel="nofollow noopener" target="_blank">Apply on employer site</a>
    </div>
    <p class="note" style="margin-top:16px">{SPONSOR_NOTE}</p>
  </article>
</main>
<nav class="bottom-bar" aria-label="Apply"><a class="btn btn-primary" href="{e(job.get('apply_url') or '')}" rel="nofollow noopener" target="_blank">Apply on employer site</a></nav>
<footer class="footer"><div class="wrap"><span><a href="/">All jobs</a> · <a href="/sponsored-jobs">Licensed sponsor jobs</a></span></div></footer>
{CF_BEACON}
</body></html>"""


def _pay_phrase(jobs):
    hourly = []
    for job in jobs:
        pay = job.get('_pay') or {}
        if pay.get('hourly_min'):
            hourly.append(pay['hourly_min'])
        if pay.get('hourly_max'):
            hourly.append(pay['hourly_max'])
    if len(hourly) >= 2:
        return f"Where an advert states pay, the range in this list runs from about £{min(hourly):.2f} to £{max(hourly):.2f} an hour."
    if hourly:
        return f"One advert states about £{hourly[0]:.2f} an hour. The others do not give a figure."
    return 'These adverts do not state a pay figure. Check the employer page before you apply.'


def _employer_phrase(jobs):
    names = [job.get('employer') or job.get('sponsor_name') for job in jobs]
    top = [name for name, _n in Counter(names).most_common(3) if name]
    if not top:
        return 'several licensed sponsors'
    if len(top) == 1:
        return top[0]
    if len(top) == 2:
        return f'{top[0]} and {top[1]}'
    return f'{top[0]}, {top[1]} and {top[2]}'


def _shell(title, description, canonical, body, index=True):
    robots = 'index, follow' if index else 'noindex, follow'
    return f"""<!doctype html>
<html lang="en-GB"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="{robots}"><meta name="theme-color" content="#0b1f4d">
<title>{html.escape(title)}</title>
<meta name="description" content="{html.escape(description[:300])}"><link rel="canonical" href="{canonical}">
{HEAD_LINKS}
</head><body>
<header class="nav"><div class="wrap"><a class="brand" href="/"><img class="logo" src="/assets/kk-logo-160.webp" alt="" width="50" height="40"><span>Kaam Kotha Jobs<small>Real jobs, paid properly</small></span></a>
<div class="nav-actions">{NAV_SPONSOR}<a class="btn btn-ghost" href="https://link.kaamkotha.com/go?utm_source=jobs-kk">Get the app</a><a class="btn btn-primary" href="/post-a-job">Post a job free</a></div></div></header>
{body}
<footer class="footer"><div class="wrap"><span>Kaam Kotha Jobs · <span lang="ne">काम कोठा</span></span><span><a href="/">All jobs</a> · <a href="/sponsored-jobs">Licensed sponsor jobs</a></span></div></footer>
{CF_BEACON}
</body></html>"""


def _job_list(jobs):
    items = []
    for job in jobs:
        href = f"/jobs/s/{job['id']}" if sx.is_indexable(job) else (job.get('apply_url') or '/sponsored-jobs')
        external = '' if sx.is_indexable(job) else ' rel="nofollow noopener" target="_blank"'
        place = job.get('location') or 'UK'
        pay = f" · {html.escape(job['salary'])}" if job.get('salary') else ''
        badge = ' · Sponsorship mentioned' if job.get('sponsorship') == 'yes' else ''
        items.append(
            f'<li class="job"><h3><a href="{html.escape(href)}"{external}>{html.escape(job.get("title") or "")}</a></h3>'
            f'<div class="sub">{html.escape(job.get("employer") or "")} · {html.escape(place)}{pay}{html.escape(badge)}</div></li>'
        )
    return '<ol class="list">' + ''.join(items) + '</ol>'


def _group_towns(jobs):
    groups = defaultdict(list)
    for job in jobs:
        label = sx.town_label(job)
        if label:
            groups[label].append(job)
    return groups


def write_sponsor_landings(site_dir, jobs):
    """Write /sponsored-jobs/ and sector/town pages. Town and sector pages need 3 jobs."""
    root = Path(site_dir) / 'sponsored-jobs'
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    paths = []
    by_sector = defaultdict(list)
    for job in jobs:
        by_sector[job.get('sector') or 'care'].append(job)

    sector_links = []
    for sector, sector_jobs in sorted(by_sector.items(), key=lambda item: -len(item[1])):
        if len(sector_jobs) < 3:
            continue
        slug = sx.SECTOR_SLUG.get(sector, sx.slugify(sector))
        name = sx.SECTOR_NAMES.get(sector, sector)
        sector_links.append((f'/sponsored-jobs/{slug}', f'{name} ({len(sector_jobs)})'))

    count = len(jobs)
    if count:
        employers = _employer_phrase(jobs)
        intro = (
            f'{count} {"job" if count == 1 else "jobs"} from employers on the UK register of licensed sponsors'
            f'{" are" if count != 1 else " is"} listed here, including roles at {employers}. '
            f'{_pay_phrase(jobs)} {SPONSOR_NOTE}'
        )
    else:
        intro = (
            'Jobs from licensed UK visa sponsors will appear here after the next refresh. '
            'They are taken from employers\' own career sites, not from job boards. ' + SPONSOR_NOTE
        )
    link_html = ''.join(f'<a class="pill" href="{html.escape(href)}">{html.escape(label)}</a>' for href, label in sector_links)
    body = f'''<main class="wrap detail">
  <a class="crumb" href="/">← All jobs</a>
  <h1>Jobs at licensed UK visa sponsors</h1>
  <p class="prose">{html.escape(intro)}</p>
  <div class="pills">{link_html}</div>
  {_job_list(jobs) if jobs else '<p class="muted">No sponsor jobs in this build yet.</p>'}
</main>'''
    (root / 'index.html').write_text(version_refs(_shell(
        'Jobs at licensed UK visa sponsors | Kaam Kotha Jobs',
        intro, f'{BASE_URL}/sponsored-jobs', body, index=count > 0)))
    if count:
        paths.append('/sponsored-jobs')

    for sector, sector_jobs in by_sector.items():
        if len(sector_jobs) < 3:
            continue
        slug = sx.SECTOR_SLUG.get(sector, sx.slugify(sector))
        name = sx.SECTOR_NAMES.get(sector, sector)
        towns = _group_towns(sector_jobs)
        town_links = []
        for town, town_jobs in sorted(towns.items(), key=lambda item: (-len(item[1]), item[0])):
            if len(town_jobs) < 3:
                continue
            town_slug = sx.slugify(town)
            town_links.append((town, town_slug, len(town_jobs), town_jobs))
        town_html = ''.join(
            f'<a class="pill" href="/sponsored-jobs/{slug}/{html.escape(town_slug)}">{html.escape(town)} ({n})</a>'
            for town, town_slug, n, _jobs in town_links
        )
        other = ''.join(
            f'<a href="{html.escape(href)}">{html.escape(label)}</a>'
            for href, label in sector_links if not href.endswith('/' + slug)
        )
        intro = (
            f'{len(sector_jobs)} {name.lower()} jobs at licensed UK visa sponsors, including { _employer_phrase(sector_jobs) }. '
            f'{_pay_phrase(sector_jobs)} {SPONSOR_NOTE}'
        )
        body = f'''<main class="wrap detail">
  <a class="crumb" href="/sponsored-jobs">← All licensed sponsor jobs</a>
  <h1>{html.escape(name)} jobs at licensed UK visa sponsors</h1>
  <p class="prose">{html.escape(intro)}</p>
  <div class="pills">{town_html}</div>
  <p class="muted">{other}</p>
  {_job_list(sector_jobs)}
</main>'''
        sector_dir = root / slug
        sector_dir.mkdir(parents=True, exist_ok=True)
        (sector_dir / 'index.html').write_text(version_refs(_shell(
            f'{name} jobs at licensed UK visa sponsors | Kaam Kotha Jobs',
            intro, f'{BASE_URL}/sponsored-jobs/{slug}', body, index=True)))
        paths.append(f'/sponsored-jobs/{slug}')
        for town, town_slug, n, town_jobs in town_links:
            town_intro = (
                f'{n} {name.lower()} jobs in {town} from licensed UK visa sponsors, including {_employer_phrase(town_jobs)}. '
                f'{_pay_phrase(town_jobs)} {SPONSOR_NOTE}'
            )
            town_body = f'''<main class="wrap detail">
  <a class="crumb" href="/sponsored-jobs/{slug}">← {html.escape(name)} sponsor jobs</a>
  <h1>{html.escape(name)} jobs in {html.escape(town)} at licensed UK visa sponsors</h1>
  <p class="prose">{html.escape(town_intro)}</p>
  <p><a href="/sponsored-jobs">All licensed sponsor jobs</a></p>
  {_job_list(town_jobs)}
</main>'''
            town_dir = sector_dir / town_slug
            town_dir.mkdir(parents=True, exist_ok=True)
            (town_dir / 'index.html').write_text(version_refs(_shell(
                f'{name} jobs in {town} at licensed UK visa sponsors | Kaam Kotha Jobs',
                town_intro, f'{BASE_URL}/sponsored-jobs/{slug}/{town_slug}', town_body, index=True)))
            paths.append(f'/sponsored-jobs/{slug}/{town_slug}')
    return paths


def build(db_path=None, sponsor_path=None, site_dir=None, rewrite_sources=None):
    """Build Adzuna pages plus sponsor pages. Missing sponsor data is not an error."""
    db_path = Path(db_path or DB)
    sponsor_path = Path(sponsor_path or SPONSOR_JOBS_FILE)
    site_dir = Path(site_dir or SITE)
    if rewrite_sources is None:
        rewrite_sources = site_dir == SITE

    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute(
        "SELECT * FROM jobs WHERE pay_tag != 'below' ORDER BY created DESC")]
    hidden = con.execute("SELECT count(*) FROM jobs WHERE pay_tag='below'").fetchone()[0]
    area_names = {a["slug"]: a["name"] for c in CFG["areas"].values() for a in c}
    ind_names = {i["slug"]: i["name"] for i in CFG["industries"]}

    jobs_dir = site_dir / "jobs"
    shutil.rmtree(jobs_dir, ignore_errors=True)
    jobs_dir.mkdir(parents=True)
    (site_dir / "data").mkdir(exist_ok=True)

    # Prefer Adzuna over LinkedIn when both list the same country + employer + title.
    # Keep the SQL created-DESC order so newer adverts still appear first.
    adzuna_roles = {
        (j["country"], re.sub(r"\W+", " ", (j["title"] or "").lower()).strip(),
         (j["company"] or "").lower().strip())
        for j in rows if not is_linkedin_job(j)
    }
    kept = []
    linkedin_dupes = 0
    for j in rows:
        if is_linkedin_job(j):
            role = (j["country"], re.sub(r"\W+", " ", (j["title"] or "").lower()).strip(),
                    (j["company"] or "").lower().strip())
            if role in adzuna_roles:
                linkedin_dupes += 1
                continue
        kept.append(j)
    rows = kept

    # Secondary dedupe: Adzuna sometimes lists the same advert under several ids/locations.
    seen, uniq = {}, []
    for j in rows:
        key = (j["country"], re.sub(r"\W+", " ", j["title"].lower()).strip(),
               (j["company"] or "").lower().strip(),
               clean(j["description"])[:120].lower())
        if key in seen:
            first = seen[key]
            first["industries"] = ",".join(sorted(set(first["industries"].split(",")) | set(j["industries"].split(","))))
            first["areas"] = ",".join(sorted(set(first["areas"].split(",")) | set(j["areas"].split(","))))
            continue
        seen[key] = j
        uniq.append(j)
    collapsed = len(rows) - len(uniq) + linkedin_dupes
    rows = uniq

    aggregated = []
    linkedin_count = 0
    adzuna_count = 0
    for j in rows:
        page = linkedin_job_page(j, area_names, ind_names) if is_linkedin_job(j) else job_page(j, area_names, ind_names)
        (jobs_dir / f"{j['id']}.html").write_text(version_refs(page))
        card = {
            "id": j["id"], "c": j["country"], "t": j["title"], "co": j["company"], "l": j["location"],
            "i": j["industry"], "is": j["industries"].split(","), "a": j["areas"].split(","),
            "p": j["pay_tag"], "pt": pay_text(j), "s": j["student_friendly"],
            "d": job_snippet(j), "dt": (j["created"] or "")[:10],
            "u": j["redirect_url"],
        }
        if is_linkedin_job(j):
            card["src"] = "linkedin"
            linkedin_count += 1
        else:
            adzuna_count += 1
        aggregated.append(card)

    sponsor_jobs, sponsor_below, sponsor_fees = load_sponsor_jobs(sponsor_path)
    hidden += sponsor_below
    sponsor_dir = jobs_dir / "s"
    sponsor_dir.mkdir(parents=True, exist_ok=True)
    sponsor_cards = []
    indexable_paths = []
    for job in sponsor_jobs:
        sponsor_cards.append(sponsor_card(job))
        if sx.is_indexable(job):
            (sponsor_dir / f"{job['id']}.html").write_text(version_refs(sponsor_job_page(job)))
            indexable_paths.append({
                "loc": f"/jobs/s/{job['id']}",
                "lastmod": (job.get("last_seen") or job.get("first_seen") or "")[:10],
            })
    landing_paths = write_sponsor_landings(site_dir, sponsor_jobs)

    out = sponsor_cards + aggregated
    meta = {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "areas": CFG["areas"], "industries": [{"slug": i["slug"], "name": i["name"]} for i in CFG["industries"]],
        "min_wage": CFG["min_wage_hourly"], "currency": CFG["currency"], "adzuna": CFG["adzuna_domain"],
        "hidden_below_min": hidden, "hidden_fees": sponsor_fees, "collapsed_duplicates": collapsed,
        "sponsor_jobs": len(sponsor_cards),
        "sponsor_indexable": len(indexable_paths),
        "linkedin_jobs": linkedin_count,
        "adzuna_jobs": adzuna_count,
    }
    (site_dir / "data" / "jobs.json").write_text(json.dumps({"meta": meta, "jobs": out}, ensure_ascii=False, separators=(",", ":")))
    sitemap_paths = [{"loc": "/", "lastmod": meta["generated"][:10]}, {"loc": "/post-a-job"}]
    sitemap_paths.extend({"loc": path} for path in landing_paths)
    sitemap_paths.extend(indexable_paths)
    (site_dir / "data" / "sitemap-paths.json").write_text(json.dumps({"paths": sitemap_paths}, ensure_ascii=False))
    if rewrite_sources:
        version_sources()
    (site_dir / "sitemap.xml").unlink(missing_ok=True)
    print(
        f"Built {adzuna_count} Adzuna pages, {linkedin_count} LinkedIn pages and "
        f"{len(indexable_paths)} indexable sponsor pages "
        f"({len(sponsor_cards)} sponsor jobs in the list, {hidden} below-minimum hidden, "
        f"{sponsor_fees} fee adverts hidden, {collapsed} near-duplicates collapsed) -> {site_dir}"
    )
    return meta


def main():
    build()


if __name__ == "__main__":
    main()
