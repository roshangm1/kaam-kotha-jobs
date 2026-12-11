"""Fetch jobs from UK licensed visa sponsors for Kaam Kotha Jobs.

Runs inside .github/workflows/refresh-jobs.yml (Firecrawl Local on 127.0.0.1:3002).
Also runnable on its own:

    python scripts/fetch_sponsor_jobs.py --timeout 1500
    python scripts/fetch_sponsor_jobs.py --csv path/to/register.csv --max-employers 20

Environment:
    FIRECRAWL_API_URL   Firecrawl-compatible v2 API (default http://127.0.0.1:3002)

No paid search APIs and no paid LLMs. Websites are guessed from the employer name
and checked with a plain HTTP request. Discovered domains, careers URLs and the
jobs feed are written under data/ and carried between GitHub Actions runs by
actions/cache, the same way as data/jobs.sqlite.

The run is incremental: Nepali-community towns and a few large care groups come
first, then everyone else, oldest scrape first. --timeout stops the loop cleanly
and still writes what was found. Sponsors that were not visited keep their jobs.
"""
import argparse, csv, io, json, os, re, sys, threading, time
import urllib.parse as up
import urllib.robotparser
from datetime import datetime, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sponsor_extract as sx

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / 'data'
REGISTER_PAGE = 'https://www.gov.uk/government/publications/register-of-licensed-sponsors-workers'
UA = 'KaamKothaJobsBot/1.0 (+https://jobs.kaamkotha.com; licensed-sponsor jobs)'
FC_DEFAULT = os.getenv('FIRECRAWL_API_URL', 'http://127.0.0.1:3002')
CAREER_RE = re.compile(
    r'(careers?|jobs?|vacanc(?:y|ies)|work[- ](?:for|with)[- ]us|join[- ](?:us|our[- ]team)|recruit)',
    re.I)
RESCRAPE_AFTER = 14 * 86400
FAILED_DOMAIN_AFTER = 30 * 86400

_last = {}
_lock = threading.Lock()
_robots = {}


def pace(host, gap=1.5):
    with _lock:
        previous = _last.get(host, 0)
        wait = max(0, previous + gap - time.time())
        _last[host] = time.time() + wait
    if wait:
        time.sleep(wait)


def robots_allowed(url):
    parsed = up.urlparse(url)
    base = f'{parsed.scheme}://{parsed.netloc}'
    if base not in _robots:
        parser = urllib.robotparser.RobotFileParser()
        try:
            pace(parsed.netloc, gap=0.5)
            response = requests.get(base + '/robots.txt', headers={'User-Agent': UA}, timeout=8)
            parser.parse(response.text.splitlines() if response.status_code == 200 else [])
        except requests.RequestException:
            parser.parse([])
        _robots[base] = parser
    return _robots[base].can_fetch(UA, url) and _robots[base].can_fetch('*', url)


def register_csv_url(page_html):
    links = re.findall(r'href="(https://assets\.publishing\.service\.gov\.uk/[^"]+\.csv)"', page_html or '', re.I)
    for link in links:
        if 'worker' in link.lower():
            return link
    return links[0] if links else None


def download_register(timeout=60):
    page = requests.get(REGISTER_PAGE, headers={'User-Agent': UA}, timeout=timeout)
    page.raise_for_status()
    url = register_csv_url(page.text)
    if not url:
        raise RuntimeError('Could not find the sponsor register CSV on gov.uk')
    print(f'Register CSV: {url}')
    data = requests.get(url, headers={'User-Agent': UA}, timeout=timeout)
    data.raise_for_status()
    return data.content


def read_sponsors(csv_bytes):
    text = csv_bytes.decode('utf-8-sig', errors='replace')
    sponsors, seen = [], set()
    for row in csv.DictReader(io.StringIO(text)):
        item = sx.classify_org(
            row.get('Organisation Name') or row.get('Organisation name') or '',
            row.get('Town/City') or '',
            row.get('Type & Rating') or row.get('Type and Rating') or '',
            row.get('Route') or '',
        )
        if item and item['name'] and item['name'] not in seen:
            seen.add(item['name'])
            sponsors.append(item)
    return sponsors


def load_cache(path):
    if not path.exists():
        return {}, {}
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError:
        return {}, {}
    if isinstance(data, dict) and ('domains' in data or 'processed' in data):
        return data.get('domains') or {}, data.get('processed') or {}
    if isinstance(data, dict):
        return data, {}
    return {}, {}


def load_jobs(path):
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        return list(data.get('jobs') or [])
    if isinstance(data, list):
        return data
    return []


def looks_like_site(response):
    if response.status_code != 200:
        return False
    body = response.text.lower()
    if len(body) < 500:
        return False
    if re.search(r'(this domain (is |may be )?for sale|domain.*parked|buy this domain|hugedomains|sedoparking)', body):
        return False
    return True


def validate_domain(url):
    if sx.is_aggregator(url) or not robots_allowed(url):
        return None
    host = up.urlparse(url).netloc
    try:
        pace(host)
        response = requests.get(url, headers={'User-Agent': UA}, timeout=8, allow_redirects=True)
    except requests.RequestException:
        return None
    if not looks_like_site(response):
        return None
    final = response.url.split('#')[0]
    if sx.is_aggregator(final):
        return None
    return final


def resolve_website(sponsor, cache, now_ts):
    name = sponsor['name']
    known = sx.known_employer(name)
    if known:
        cache[name] = {**cache.get(name, {}), 'website': known['website'], 'careers_url': known['careers_url'], 'via': 'known'}
        return known['website']
    cached = cache.get(name) or {}
    if cached.get('website'):
        return cached['website']
    failed_at = cached.get('failed_at') or 0
    if failed_at and now_ts - failed_at < FAILED_DOMAIN_AFTER:
        return None
    for guess in sx.domain_candidates(name):
        found = validate_domain(guess)
        if found:
            cache[name] = {**cached, 'website': found, 'failed_at': None}
            return found
    cache[name] = {**cached, 'website': None, 'failed_at': now_ts}
    return None


def _anchors(raw, base):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(raw or '', 'html.parser')
    out = []
    for anchor in soup.find_all('a', href=True):
        href = up.urljoin(base, anchor['href'].strip()).split('#')[0]
        if href.startswith('http'):
            label = ' '.join(anchor.get_text(' ').split())[:120]
            out.append((href, label))
    return out


def find_careers(site, cache_entry, fc_url):
    if cache_entry.get('careers_url'):
        return cache_entry['careers_url']
    known = sx.known_employer(cache_entry.get('name') or '')
    if known and known.get('careers_url'):
        return known['careers_url']
    domain = up.urlparse(site).netloc.lower().removeprefix('www.')
    home = scrape(site, fc_url)
    candidates = []
    if home:
        for href, label in _anchors(home.get('rawHtml') or '', site):
            if sx.is_aggregator(href):
                continue
            host = up.urlparse(href).netloc.lower()
            if sx.ATS_RE.search(href):
                candidates.append((0, href))
            elif domain in host.removeprefix('www.') and CAREER_RE.search(label) and not re.search(r'(blog|news|privacy|cookie)', href, re.I):
                candidates.append((1, href))
            elif domain in host.removeprefix('www.') and CAREER_RE.search(up.urlparse(href).path):
                candidates.append((2, href))
    if not candidates:
        for path in ('/careers', '/jobs', '/vacancies', '/work-for-us', '/join-us', '/recruitment'):
            url = site.rstrip('/') + path
            if sx.is_aggregator(url) or not robots_allowed(url):
                continue
            try:
                pace(up.urlparse(url).netloc)
                response = requests.get(url, headers={'User-Agent': UA}, timeout=8, allow_redirects=True)
            except requests.RequestException:
                continue
            if response.status_code == 200 and CAREER_RE.search(response.text[:80000]):
                candidates.append((5, response.url))
                break
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], len(item[1])))
    return candidates[0][1]


def scrape(url, fc_url, wait=0, main=False):
    if sx.is_aggregator(url) or not robots_allowed(url):
        return None
    pace(up.urlparse(url).netloc)
    payload = {'url': url, 'formats': ['rawHtml', 'markdown'], 'timeout': 45000}
    if wait:
        payload['waitFor'] = wait
    if main:
        payload['onlyMainContent'] = True
    try:
        response = requests.post(f'{fc_url.rstrip("/")}/v2/scrape', json=payload, timeout=90)
        body = response.json()
    except (requests.RequestException, json.JSONDecodeError) as exc:
        print(f'  scrape failed {url}: {exc}', file=sys.stderr)
        return None
    if body.get('success'):
        return body.get('data') or {}
    return None


def ats_jobs(url, employer):
    """Cheap public ATS JSON. Returns a list, or None if this URL is not a known ATS."""
    try:
        if slug := sx.workable_slug(url):
            pace('apply.workable.com')
            response = requests.get(
                f'https://apply.workable.com/api/v1/widget/accounts/{slug}',
                headers={'User-Agent': UA}, timeout=20)
            if response.ok:
                return sx.jobs_from_workable(response.json(), employer)
            return None
        if host := sx.recruitee_host(url):
            pace(host)
            response = requests.get(f'https://{host}/api/offers/', headers={'User-Agent': UA}, timeout=20)
            if response.ok:
                return sx.jobs_from_recruitee(response.json(), employer)
            return None
        if board := sx.greenhouse_board(url):
            pace('boards-api.greenhouse.io')
            response = requests.get(
                f'https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true',
                headers={'User-Agent': UA}, timeout=20)
            if response.ok:
                return sx.jobs_from_greenhouse(response.json(), employer, board)
            return None
        if slug := sx.lever_slug(url):
            pace('api.lever.co')
            response = requests.get(
                f'https://api.lever.co/v0/postings/{slug}?mode=json',
                headers={'User-Agent': UA}, timeout=20)
            if response.ok:
                return sx.jobs_from_lever(response.json(), employer)
            return None
        if slug := sx.ashby_slug(url):
            pace('api.ashbyhq.com')
            response = requests.get(
                f'https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true',
                headers={'User-Agent': UA}, timeout=20)
            if response.ok:
                return sx.jobs_from_ashby(response.json(), employer)
            return None
        if origin := sx.teamtailor_origin(url):
            found = teamtailor_jobs(origin, employer)
            return found or None
    except (requests.RequestException, json.JSONDecodeError) as exc:
        print(f'  ATS fetch failed {url}: {exc}', file=sys.stderr)
        return []
    return None


def teamtailor_jobs(origin, employer):
    """Teamtailor has no keyless JSON API. Use RSS, then JSON-LD on /jobs."""
    host = up.urlparse(origin).netloc
    for path in ('/jobs.rss', '/feed'):
        try:
            pace(host)
            response = requests.get(origin.rstrip('/') + path, headers={'User-Agent': UA}, timeout=15)
        except requests.RequestException:
            continue
        if not response.ok or '<item' not in response.text.lower():
            continue
        jobs = []
        for block in re.findall(r'(?is)<item>(.*?)</item>', response.text):
            title = re.search(r'(?is)<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>', block)
            link = re.search(r'(?is)<link>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</link>', block)
            desc = re.search(r'(?is)<description>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</description>', block)
            if not title or not link:
                continue
            job = {
                'title': sx.clean_text(title.group(1)),
                'employer': employer,
                'location': '',
                'salary': '',
                'job_type': '',
                'posted_date': '',
                'valid_through': '',
                'description': sx.clean_text(desc.group(1) if desc else ''),
                'apply_url': sx.clean_text(link.group(1)),
                'extraction': 'ats',
            }
            loc = re.search(r'(?is)<tt:location>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</tt:location>', block)
            if loc:
                job['location'] = sx.clean_text(loc.group(1))
            job['sponsorship'] = sx.sponsorship(f"{job['title']} {job['description']}")
            if sx.is_job_ad(job):
                jobs.append(job)
        if jobs:
            return jobs
    page = None
    try:
        pace(host)
        response = requests.get(origin.rstrip('/') + '/jobs', headers={'User-Agent': UA}, timeout=15)
        if response.ok:
            page = response.text
    except requests.RequestException:
        page = None
    if not page:
        return []
    return sx.extract_jobs_from_html(page, origin.rstrip('/') + '/jobs', employer)


def job_links(raw, base, site):
    site_host = up.urlparse(site).netloc.lower().removeprefix('www.')
    base_host = up.urlparse(base).netloc.lower().removeprefix('www.')
    found = []
    for href, label in _anchors(raw, base):
        if sx.is_aggregator(href) or href.rstrip('/') == base.rstrip('/'):
            continue
        if sx.SERVICE_URL_RE.search(href):
            continue
        host = up.urlparse(href).netloc.lower().removeprefix('www.')
        same = host in (base_host, site_host)
        looks = (
            re.search(r'/(jobs?|vacanc|careers?|positions?|o|j)/[^/?#]{3,}', href, re.I)
            or sx.ROLE_RE.search(label)
            or re.search(r'\b(apply|view job|view vacancy)\b', label, re.I)
        )
        if (same or sx.ATS_RE.search(href)) and looks and href not in found:
            found.append(href)
    return found


def attach_sponsor(job, sponsor, site, careers):
    job = dict(job)
    job['sponsor_name'] = sponsor['name']
    job['sponsor_town'] = sponsor['town']
    job['sector'] = sponsor['sector']
    job['source_site'] = site
    job['careers_url'] = careers or ''
    if not job.get('employer'):
        job['employer'] = sponsor['name']
    # Sponsorship comes only from this advert, never from the register or the careers landing page.
    job['sponsorship'] = sx.sponsorship(f"{job.get('title') or ''} {job.get('description') or ''}")
    if job['sponsorship'] not in ('yes', 'no', 'unknown'):
        job['sponsorship'] = 'unknown'
    return job


def scrape_sponsor(sponsor, cache, fc_url, floor):
    now_ts = time.time()
    site = resolve_website(sponsor, cache, now_ts)
    if not site:
        print(f"  {sponsor['name'][:48]:48} no website")
        return []
    entry = cache.setdefault(sponsor['name'], {})
    entry['name'] = sponsor['name']
    careers = find_careers(site, entry, fc_url)
    entry['careers_url'] = careers
    if not careers:
        print(f"  {sponsor['name'][:48]:48} no careers page")
        return []
    if sx.is_aggregator(careers):
        print(f"  {sponsor['name'][:48]:48} careers URL is an aggregator, skipped")
        return []
    ats = ats_jobs(careers, sponsor['name'])
    jobs = ats if ats is not None else []
    if ats is None:
        page = scrape(careers, fc_url)
        if page and not job_links(page.get('rawHtml') or '', careers, site) and len(page.get('markdown') or '') < 2500:
            waited = scrape(careers, fc_url, wait=2500)
            if waited:
                page = waited
        if page:
            jobs.extend(sx.extract_jobs_from_html(
                page.get('rawHtml') or '', careers, sponsor['name'], markdown=page.get('markdown')))
            if len(jobs) < 3:
                for href in job_links(page.get('rawHtml') or '', careers, site)[:8]:
                    detail = scrape(href, fc_url, main=True)
                    if not detail:
                        continue
                    jobs.extend(sx.extract_jobs_from_html(
                        detail.get('rawHtml') or '', href, sponsor['name'], markdown=detail.get('markdown')))
    kept = []
    for job in jobs:
        job = attach_sponsor(job, sponsor, site, careers)
        ok, reason, _pay = sx.passes_publish_checks(job, floor)
        if not ok:
            continue
        if not sx.is_job_ad(job):
            continue
        kept.append(job)
    print(f"  {sponsor['name'][:48]:48} {len(kept)} jobs")
    return kept


def probe_apply_url(url):
    if sx.is_aggregator(url) or not robots_allowed(url):
        return 'unknown'
    try:
        pace(up.urlparse(url).netloc, gap=0.4)
        response = requests.get(url, headers={'User-Agent': UA}, timeout=8, allow_redirects=True, stream=True)
        status = response.status_code
        response.close()
    except requests.RequestException:
        return 'unknown'
    if status in (404, 410):
        return 'dead'
    return 'ok'


def select_queue(sponsors, processed, cache, now_ts, limit):
    queue = []
    for sponsor in sponsors:
        name = sponsor['name']
        last = processed.get(name) or 0
        if last and now_ts - last < RESCRAPE_AFTER:
            continue
        failed_at = (cache.get(name) or {}).get('failed_at') or 0
        if failed_at and not (cache.get(name) or {}).get('website') and now_ts - failed_at < FAILED_DOMAIN_AFTER:
            continue
        queue.append({**sponsor, 'last_processed': last})
    queue.sort(key=lambda item: (item['priority'], item['last_processed'], item['name']))
    if limit:
        queue = queue[:limit]
    return queue


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--firecrawl-url', default=FC_DEFAULT)
    parser.add_argument('--timeout', type=int, default=0, help='Stop after this many seconds (0 = no limit)')
    parser.add_argument('--max-employers', type=int, default=0, help='Cap sponsors visited this run')
    parser.add_argument('--csv', help='Use a local register CSV instead of downloading gov.uk')
    parser.add_argument('--jobs-out', default=str(DATA / 'sponsor_jobs.json'))
    parser.add_argument('--cache-out', default=str(DATA / 'sponsor_cache.json'))
    parser.add_argument('--floor', type=float, default=12.71, help='UK hourly minimum wage')
    args = parser.parse_args()

    started = time.time()
    jobs_path = Path(args.jobs_out)
    cache_path = Path(args.cache_out)
    jobs_path.parent.mkdir(parents=True, exist_ok=True)
    cache, processed = load_cache(cache_path)
    existing = load_jobs(jobs_path)

    if args.csv:
        csv_bytes = Path(args.csv).read_bytes()
    else:
        print('Downloading the Home Office register of licensed sponsors...')
        csv_bytes = download_register()
    sponsors = read_sponsors(csv_bytes)
    queue = select_queue(sponsors, processed, cache, time.time(), args.max_employers or None)
    print(f'{len(sponsors)} relevant sponsors, {len(queue)} due this run')

    fresh = []
    checked = []
    for sponsor in queue:
        if args.timeout and time.time() - started > args.timeout:
            print(f'Time limit reached after {len(checked)} sponsors.')
            break
        try:
            found = scrape_sponsor(sponsor, cache, args.firecrawl_url, args.floor)
        except Exception as exc:  # one employer must not abort the run
            print(f"  ERROR {sponsor['name']}: {exc}", file=sys.stderr)
            found = []
        fresh.extend(found)
        checked.append(sponsor['name'])
        processed[sponsor['name']] = time.time()

    now_iso = datetime.now(timezone.utc).isoformat(timespec='seconds')
    merged = sx.merge_jobs(existing, fresh, checked, now_iso)

    def _probe(url):
        if args.timeout and time.time() - started > args.timeout:
            return 'unknown'
        return probe_apply_url(url)

    # Only probe jobs that were not refreshed just now; a new apply URL was live enough to scrape.
    fresh_ids = {sx.stable_id(job) for job in fresh}
    stale = [job for job in merged if job.get('id') not in fresh_ids]
    fresh_kept = [job for job in merged if job.get('id') in fresh_ids]
    merged = fresh_kept + sx.drop_dead_urls(stale, _probe, limit=25)

    payload = {
        'generated': now_iso,
        'sponsors_in_register': len(sponsors),
        'sponsors_scraped_this_run': len(checked),
        'total': len(merged),
        'jobs': merged,
    }
    jobs_path.write_text(json.dumps(payload, indent=1, ensure_ascii=False) + '\n')
    cache_path.write_text(json.dumps({
        'domains': cache,
        'processed': processed,
        'last_updated': now_iso,
    }, indent=1, ensure_ascii=False) + '\n')
    print(f'Wrote {len(merged)} jobs to {jobs_path} ({len(checked)} sponsors scraped)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
