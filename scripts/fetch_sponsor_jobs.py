"""Fetch jobs from UK licensed visa sponsors for Kaam Kotha Jobs.

Runs in .github/workflows/sponsor-jobs.yml, four shards at once. refresh-jobs.yml
only reads the published JSON. Also runnable on its own:

    python scripts/fetch_sponsor_jobs.py --timeout 300 --concurrency 48
    python scripts/fetch_sponsor_jobs.py --csv path/to/register.csv --max-employers 20
    python scripts/fetch_sponsor_jobs.py --merge-shards shards/

No paid search APIs and no paid models. Websites are guessed from the employer
name and checked with plain HTTP. Public ATS JSON (Greenhouse, Lever, Ashby,
Workable, Recruitee, Teamtailor) and JSON-LD are read the same way. Pages that
only render in a browser are counted and skipped: Chrome is not used.

Up to 48 requests are in flight, and at most 2 to one host. Each request gives
up after 8 seconds, and each sponsor is stopped after 12 seconds. A sponsor
with no website is not retried for 90 days. A sponsor with no careers page is
not retried for 45 days. A careers page with no publishable jobs is not
retried for 30 days. --timeout stops the loop and still writes what was found.
"""
import argparse, asyncio, csv, hashlib, io, json, re, sys, time
import urllib.parse as up
import urllib.robotparser
from datetime import datetime, timezone
from pathlib import Path

import httpx
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sponsor_extract as sx

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / 'data'
REGISTER_PAGE = 'https://www.gov.uk/government/publications/register-of-licensed-sponsors-workers'
UA = 'KaamKothaJobsBot/1.0 (+https://jobs.kaamkotha.com; licensed-sponsor jobs)'
CAREER_RE = re.compile(
    r'(careers?|jobs?|vacanc(?:y|ies)|work[- ](?:for|with)[- ]us|join[- ](?:us|our[- ]team)|recruit)',
    re.I)
RESCRAPE_AFTER = 14 * 86400
FAILED_DOMAIN_AFTER = 90 * 86400
NO_CAREERS_AFTER = 45 * 86400
EMPTY_AFTER = 30 * 86400
TIMEOUT = 8.0
PROBE_TIMEOUT = 4.0
SPONSOR_BUDGET = 12.0
PER_HOST = 2
DEFAULT_IN_FLIGHT = 48
CAREER_PATHS = ('/careers', '/jobs', '/vacancies')

_robots = {}


def shard_index(name, shards):
    if shards <= 1:
        return 0
    digest = hashlib.sha1((name or '').encode('utf-8')).hexdigest()
    return int(digest, 16) % shards


def robots_allowed(url):
    """Synchronous robots check for the small apply-URL probe at merge time."""
    parsed = up.urlparse(url)
    base = f'{parsed.scheme}://{parsed.netloc}'
    if base not in _robots:
        parser = urllib.robotparser.RobotFileParser()
        try:
            response = requests.get(base + '/robots.txt', headers={'User-Agent': UA}, timeout=TIMEOUT)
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


def atomic_write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(text)
    tmp.replace(path)


def looks_like_site(response):
    if response is None or response.status_code != 200:
        return False
    body = response.text.lower()
    if len(body) < 500:
        return False
    if re.search(r'(this domain (is |may be )?for sale|domain.*parked|buy this domain|hugedomains|sedoparking)', body):
        return False
    return True


def visible_text(html):
    text = re.sub(r'(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>', ' ', html or '')
    text = re.sub(r'<[^>]+>', ' ', text)
    return re.sub(r'\s+', ' ', text).strip()


def needs_browser(html):
    """True when plain HTML has nothing a parser can use. Those pages are skipped."""
    if not html or not html.strip():
        return True
    if 'JobPosting' in html or sx.ATS_RE.search(html):
        return False
    return len(visible_text(html)) < 800


def _final_url(response, fallback):
    url = getattr(response, 'url', None) or fallback
    return str(url).split('#')[0]


def http_get(url, timeout=TIMEOUT):
    """One blocking GET. The batch scraper uses Client instead."""
    if not url or sx.is_aggregator(url) or not robots_allowed(url):
        return None
    try:
        response = requests.get(url, headers={'User-Agent': UA}, timeout=timeout, allow_redirects=True)
    except requests.RequestException:
        return None
    if response.status_code >= 400 and not _useful_error_page(response):
        return None
    if sx.is_aggregator(_final_url(response, url)):
        return None
    return response


def _useful_error_page(response):
    """Some career URLs 404 with a full page that still links to the job board."""
    if response is None or response.status_code != 404:
        return False
    return len(response.text or '') >= 500


class Client:
    """Shared async HTTP client. in_flight caps all requests; per_host caps one host."""

    def __init__(self, in_flight=DEFAULT_IN_FLIGHT, per_host=PER_HOST, timeout=TIMEOUT):
        self.in_flight = asyncio.Semaphore(max(1, int(in_flight)))
        self.per_host_n = max(1, int(per_host))
        self.timeout = timeout
        self.host_sems = {}
        self.robot_tasks = {}
        self.http = httpx.AsyncClient(
            headers={'User-Agent': UA},
            follow_redirects=True,
            timeout=httpx.Timeout(timeout, connect=min(4.0, timeout)),
            limits=httpx.Limits(max_connections=max(1, int(in_flight)), max_keepalive_connections=20),
        )

    async def close(self):
        await self.http.aclose()

    def _host_sem(self, host):
        sem = self.host_sems.get(host)
        if sem is None:
            sem = asyncio.Semaphore(self.per_host_n)
            self.host_sems[host] = sem
        return sem

    async def _raw_get(self, url, host, timeout=None):
        async with self.in_flight:
            async with self._host_sem(host):
                try:
                    return await self.http.get(url, timeout=timeout or self.timeout)
                except httpx.HTTPError:
                    return None

    async def _load_robots(self, base, host):
        parser = urllib.robotparser.RobotFileParser()
        response = await self._raw_get(base + '/robots.txt', host, PROBE_TIMEOUT)
        text = response.text if response is not None and response.status_code == 200 else ''
        parser.parse(text.splitlines())
        return parser

    async def robots_allowed(self, url):
        parsed = up.urlparse(url)
        base = f'{parsed.scheme}://{parsed.netloc}'
        task = self.robot_tasks.get(base)
        if task is None:
            task = asyncio.create_task(self._load_robots(base, parsed.netloc))
            self.robot_tasks[base] = task
        parser = await task
        return parser.can_fetch(UA, url) and parser.can_fetch('*', url)

    async def get(self, url, timeout=None):
        if not url or sx.is_aggregator(url):
            return None
        if not await self.robots_allowed(url):
            return None
        host = up.urlparse(url).netloc
        response = await self._raw_get(url, host, timeout)
        if response is None or (response.status_code >= 400 and not _useful_error_page(response)):
            return None
        if sx.is_aggregator(_final_url(response, url)):
            return None
        return response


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


def career_candidates(raw, base, site):
    domain = up.urlparse(site).netloc.lower().removeprefix('www.')
    candidates = []
    for href, label in _anchors(raw, base):
        if sx.is_aggregator(href):
            continue
        host = up.urlparse(href).netloc.lower()
        if sx.ATS_RE.search(href):
            candidates.append((0, href))
        elif domain in host.removeprefix('www.') and CAREER_RE.search(label) and not re.search(r'(blog|news|privacy|cookie)', href, re.I):
            candidates.append((1, href))
        elif domain in host.removeprefix('www.') and CAREER_RE.search(up.urlparse(href).path):
            candidates.append((2, href))
    return candidates


async def probe_domains(urls, get):
    """Return (best_url, misses). The earliest candidate that responds wins."""
    if not urls:
        return None, []
    pages = await asyncio.gather(*[get(url, PROBE_TIMEOUT) for url in urls])
    found = {}
    for index, page in enumerate(pages):
        if looks_like_site(page):
            found[index] = _final_url(page, urls[index])
    misses = [url for index, url in enumerate(urls) if index not in found]
    if not found:
        return None, misses
    return found[min(found)], misses


async def resolve_website(sponsor, cache, now_ts, get):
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
    dead = dict(cached.get('dead_hosts') or {})
    candidates = []
    for guess in sx.domain_candidates(name):
        tried = dead.get(guess) or 0
        if tried and now_ts - tried < FAILED_DOMAIN_AFTER:
            continue
        candidates.append(guess)
    found, misses = await probe_domains(candidates, get)
    for url in misses:
        dead[url] = now_ts
    if found:
        cache[name] = {**cached, 'website': found, 'failed_at': None, 'dead_hosts': dead}
        return found
    cache[name] = {**cached, 'website': None, 'failed_at': now_ts, 'dead_hosts': dead}
    return None


async def find_careers(site, cache_entry, get):
    if cache_entry.get('careers_url'):
        return cache_entry['careers_url']
    known = sx.known_employer(cache_entry.get('name') or '')
    if known and known.get('careers_url'):
        return known['careers_url']
    response = await get(site)
    html = response.text if response is not None else ''
    base = _final_url(response, site) if response is not None else site
    candidates = career_candidates(html, base, site) if html else []
    if not candidates:
        urls = [site.rstrip('/') + path for path in CAREER_PATHS]
        pages = await asyncio.gather(*[get(url, PROBE_TIMEOUT) for url in urls])
        for page in pages:
            if page is not None and CAREER_RE.search(page.text[:80000]):
                candidates.append((5, _final_url(page, site)))
                break
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], len(item[1])))
    return candidates[0][1]


async def ats_jobs(url, employer, get):
    """Public ATS JSON. None means this URL is not a known ATS."""
    try:
        if slug := sx.workable_slug(url):
            response = await get(f'https://apply.workable.com/api/v1/widget/accounts/{slug}')
            if response is not None and response.status_code < 400:
                return sx.jobs_from_workable(response.json(), employer)
            return []
        if host := sx.recruitee_host(url):
            response = await get(f'https://{host}/api/offers/')
            if response is not None and response.status_code < 400:
                return sx.jobs_from_recruitee(response.json(), employer)
            return []
        if board := sx.greenhouse_board(url):
            response = await get(f'https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true')
            if response is not None and response.status_code < 400:
                return sx.jobs_from_greenhouse(response.json(), employer, board)
            return []
        if slug := sx.lever_slug(url):
            response = await get(f'https://api.lever.co/v0/postings/{slug}?mode=json')
            if response is not None and response.status_code < 400:
                return sx.jobs_from_lever(response.json(), employer)
            return []
        if slug := sx.ashby_slug(url):
            response = await get(f'https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true')
            if response is not None and response.status_code < 400:
                return sx.jobs_from_ashby(response.json(), employer)
            return []
        if origin := sx.teamtailor_origin(url):
            found = await teamtailor_jobs(origin, employer, get)
            return found if found else None
    except (httpx.HTTPError, requests.RequestException, json.JSONDecodeError, ValueError) as exc:
        print(f'  ATS fetch failed {url}: {exc}', file=sys.stderr)
        return []
    return None


async def teamtailor_jobs(origin, employer, get):
    """Teamtailor has no keyless JSON API. Use RSS, then JSON-LD on /jobs."""
    for path in ('/jobs.rss', '/feed'):
        response = await get(origin.rstrip('/') + path)
        if response is None or '<item' not in response.text.lower():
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
    response = await get(origin.rstrip('/') + '/jobs')
    if response is None:
        return []
    return sx.extract_jobs_from_html(response.text, origin.rstrip('/') + '/jobs', employer)


def _job_board_host(host):
    return host.startswith(('jobs.', 'vacancies.', 'apply.', 'careers.'))


def job_link_rank(href):
    """Lower is a better page to open next. Listing and ATS pages beat 'why join us'."""
    parsed = up.urlparse(href)
    host = parsed.netloc.lower().removeprefix('www.')
    path = parsed.path.lower()
    if sx.ATS_RE.search(href):
        score = 0
    elif _job_board_host(host) or re.search(r'vacanc|job-portal|job-search|openings|current-jobs', path):
        score = 1
    elif re.search(r'/(jobs?|positions?)/[^/]{3,}', path):
        score = 2
    else:
        score = 3
    # An apply form is less useful than the advert that links to it.
    apply_form = 1 if re.search(r'/apply/?$', path) else 0
    return (score, apply_form)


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
        same = host in (base_host, site_host) or host.endswith('.' + site_host)
        looks = (
            _job_board_host(host)
            or re.search(r'/(jobs?|vacanc|positions?)/[^/?#]{3,}', href, re.I)
            or re.search(r'vacanc|job-portal|job-search|openings', href, re.I)
            or sx.ROLE_RE.search(label)
            or re.search(r'\b(apply|view job|view vacancy|see all jobs|view all)\b', label, re.I)
        )
        if (same or sx.ATS_RE.search(href) or _job_board_host(host)) and looks and href not in found:
            found.append(href)
    found.sort(key=job_link_rank)
    return found


def jobs_from_html_page(html, url, employer, markdown=None):
    return sx.extract_jobs_from_html(html or '', url, employer, markdown=markdown)


async def collect_jobs(careers, employer, site, get):
    """ATS JSON, then plain HTML / JSON-LD. A JavaScript shell contributes no jobs."""
    ats = await ats_jobs(careers, employer, get)
    if ats is not None:
        return ats, 'ats'
    response = await get(careers)
    if response is None:
        return [], 'miss'
    html = response.text or ''
    final = _final_url(response, careers)
    jobs = jobs_from_html_page(html, final, employer) if html else []
    if jobs:
        return jobs, 'http'
    if needs_browser(html):
        return [], 'shell'

    def pick(page_html, page_url, limit):
        return [href for href in job_links(page_html, page_url, site) if job_link_rank(href)[0] <= 2][:limit]

    saw_shell = False
    links = pick(html, final, 2)
    pages = await asyncio.gather(*[get(href) for href in links]) if links else []
    deeper = []
    for href, detail in zip(links, pages):
        if detail is None:
            continue
        page_url = _final_url(detail, href)
        if needs_browser(detail.text):
            saw_shell = True
            continue
        found = jobs_from_html_page(detail.text, page_url, employer)
        if found:
            jobs.extend(found)
        else:
            deeper.extend(pick(detail.text, page_url, 2))
    if not jobs and deeper:
        deeper = deeper[:2]
        extra = await asyncio.gather(*[get(href) for href in deeper])
        for href, detail in zip(deeper, extra):
            if detail is None:
                continue
            if needs_browser(detail.text):
                saw_shell = True
                continue
            jobs.extend(jobs_from_html_page(detail.text, _final_url(detail, href), employer))
    if jobs:
        return jobs, 'http'
    if saw_shell:
        return [], 'shell'
    return [], 'http'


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


async def _scrape_sponsor(sponsor, cache, floor, get):
    now_ts = time.time()
    site = await resolve_website(sponsor, cache, now_ts, get)
    if not site:
        print(f"  {sponsor['name'][:48]:48} no website")
        return [], 'no_site'
    entry = cache.setdefault(sponsor['name'], {})
    entry['name'] = sponsor['name']
    if entry.get('no_careers_at') and not entry.get('careers_url') and now_ts - entry['no_careers_at'] < NO_CAREERS_AFTER:
        print(f"  {sponsor['name'][:48]:48} careers miss cached")
        return [], 'cached'
    careers = await find_careers(site, entry, get)
    entry['careers_url'] = careers
    if not careers:
        entry['no_careers_at'] = now_ts
        print(f"  {sponsor['name'][:48]:48} no careers page")
        return [], 'no_careers'
    entry['no_careers_at'] = None
    if sx.is_aggregator(careers):
        print(f"  {sponsor['name'][:48]:48} careers URL is an aggregator, skipped")
        return [], 'aggregator'
    jobs, via = await collect_jobs(careers, sponsor['name'], site, get)
    kept = []
    for job in jobs:
        job = attach_sponsor(job, sponsor, site, careers)
        ok, _reason, _pay = sx.passes_publish_checks(job, floor)
        if not ok or not sx.is_job_ad(job):
            continue
        kept.append(job)
    if kept:
        entry['empty_at'] = None
    elif via in ('http', 'shell', 'ats'):
        entry['empty_at'] = now_ts
    print(f"  {sponsor['name'][:48]:48} {len(kept)} jobs via {via}")
    return kept, via


def scrape_sponsor(sponsor, cache, fc_url=None, floor=12.71, use_browser=False, get=None):
    """One sponsor, blocking. fc_url and use_browser are ignored: HTTP only."""
    getter = get or http_get

    async def adapt(url, timeout=TIMEOUT):
        result = getter(url, timeout)
        if asyncio.iscoroutine(result):
            return await result
        return result

    jobs, _via = asyncio.run(_scrape_sponsor(sponsor, cache, floor, adapt))
    return jobs


def probe_apply_url(url):
    if sx.is_aggregator(url) or not robots_allowed(url):
        return 'unknown'
    try:
        response = requests.get(url, headers={'User-Agent': UA}, timeout=TIMEOUT, allow_redirects=True, stream=True)
        status = response.status_code
        response.close()
    except requests.RequestException:
        return 'unknown'
    if status in (404, 410):
        return 'dead'
    return 'ok'


def select_queue(sponsors, processed, cache, now_ts, limit, shard=0, shards=1):
    queue = []
    for sponsor in sponsors:
        name = sponsor['name']
        if shard_index(name, shards) != shard:
            continue
        last = processed.get(name) or 0
        if last and now_ts - last < RESCRAPE_AFTER:
            continue
        entry = cache.get(name) or {}
        failed_at = entry.get('failed_at') or 0
        if failed_at and not entry.get('website') and now_ts - failed_at < FAILED_DOMAIN_AFTER:
            continue
        if entry.get('no_careers_at') and not entry.get('careers_url') and now_ts - entry['no_careers_at'] < NO_CAREERS_AFTER:
            continue
        empty_at = entry.get('empty_at') or 0
        if empty_at and now_ts - empty_at < EMPTY_AFTER:
            continue
        queue.append({**sponsor, 'last_processed': last})
    queue.sort(key=lambda item: (item['priority'], item['last_processed'], item['name']))
    if limit:
        queue = queue[:limit]
    return queue


def merge_shard_payloads(existing_jobs, domains, processed, shards, now_iso):
    """Fold shard deltas into the stored feed. Sponsors a shard did not visit stay put."""
    jobs = list(existing_jobs)
    domains = dict(domains)
    processed = dict(processed)
    for shard in shards:
        jobs = sx.merge_jobs(jobs, shard.get('fresh') or [], shard.get('checked') or [], now_iso)
        for name, entry in (shard.get('domains') or {}).items():
            domains[name] = entry
        for name, stamp in (shard.get('processed') or {}).items():
            processed[name] = max(processed.get(name) or 0, stamp)
    return jobs, domains, processed


def load_shard_payloads(path):
    root = Path(path)
    files = sorted(root.rglob('shard-*.json')) if root.is_dir() else [root]
    payloads = []
    for file in files:
        if not file.is_file():
            continue
        try:
            data = json.loads(file.read_text())
        except json.JSONDecodeError:
            print(f'Skipping unreadable shard file {file}', file=sys.stderr)
            continue
        if isinstance(data, dict):
            payloads.append(data)
    return payloads


def finish_jobs(existing, fresh, checked, now_iso, started, timeout, skip_probe):
    merged = sx.merge_jobs(existing, fresh, checked, now_iso)
    if skip_probe:
        return merged

    def _probe(url):
        if timeout and time.time() - started > timeout:
            return 'unknown'
        return probe_apply_url(url)

    fresh_ids = {sx.stable_id(job) for job in fresh}
    stale = [job for job in merged if job.get('id') not in fresh_ids]
    fresh_kept = [job for job in merged if job.get('id') in fresh_ids]
    return fresh_kept + sx.drop_dead_urls(stale, _probe, limit=25)


def write_feed(jobs_path, cache_path, jobs, cache, processed, meta):
    now_iso = meta['generated']
    atomic_write(jobs_path, json.dumps({
        'generated': now_iso,
        'sponsors_in_register': meta.get('sponsors_in_register', 0),
        'sponsors_scraped_this_run': meta.get('sponsors_scraped_this_run', 0),
        'yield': meta.get('yield') or {},
        'total': len(jobs),
        'jobs': jobs,
    }, indent=1, ensure_ascii=False) + '\n')
    atomic_write(cache_path, json.dumps({
        'domains': cache,
        'processed': processed,
        'last_updated': now_iso,
    }, indent=1, ensure_ascii=False) + '\n')


def write_shard(path, shard, fresh, checked, cache, processed, touched):
    atomic_write(path, json.dumps({
        'shard': shard,
        'checked': checked,
        'fresh': fresh,
        'domains': {name: cache[name] for name in touched if name in cache},
        'processed': {name: processed[name] for name in checked if name in processed},
    }, indent=1, ensure_ascii=False) + '\n')


async def _run_queue(queue, cache, processed, floor, concurrency, timeout, on_flush):
    client = Client(in_flight=concurrency, per_host=PER_HOST, timeout=TIMEOUT)
    fresh, checked, touched = [], [], set()
    stats = {
        'ats': 0, 'http': 0, 'shell': 0, 'miss': 0,
        'no_site': 0, 'no_careers': 0, 'cached': 0, 'jobs': 0,
    }

    async def one(sponsor):
        try:
            jobs, via = await asyncio.wait_for(
                _scrape_sponsor(sponsor, cache, floor, client.get), SPONSOR_BUDGET,
            )
        except TimeoutError:
            print(f"  {sponsor['name'][:48]:48} stopped after {SPONSOR_BUDGET:.0f}s")
            jobs, via = [], 'slow'
        except Exception as exc:  # one employer must not abort the run
            print(f"  ERROR {sponsor['name']}: {exc}", file=sys.stderr)
            jobs, via = [], 'error'
        fresh.extend(jobs)
        checked.append(sponsor['name'])
        processed[sponsor['name']] = time.time()
        touched.add(sponsor['name'])
        stats[via] = stats.get(via, 0) + 1
        stats['jobs'] += len(jobs)
        if on_flush and len(checked) % 8 == 0:
            on_flush(fresh, checked, touched)

    tasks = [asyncio.create_task(one(sponsor)) for sponsor in queue]
    try:
        try:
            if timeout:
                await asyncio.wait_for(asyncio.gather(*tasks), timeout)
            elif tasks:
                await asyncio.gather(*tasks)
        except TimeoutError:
            print(f'Time limit reached after {len(checked)} sponsors.')
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        await client.close()
        if on_flush:
            on_flush(fresh, checked, touched)
    return fresh, checked, touched, stats


def run_queue(queue, cache, processed, floor, concurrency, timeout, started, on_flush):
    del started  # the timeout is applied inside the event loop
    return asyncio.run(_run_queue(queue, cache, processed, floor, concurrency, timeout, on_flush))


def _feed_meta(path):
    if not path.exists():
        return 0
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError:
        return 0
    if isinstance(data, dict):
        return int(data.get('sponsors_in_register') or 0)
    return 0


def merge_command(args):
    started = time.time()
    jobs_path = Path(args.jobs_out)
    cache_path = Path(args.cache_out)
    cache, processed = load_cache(cache_path)
    existing = load_jobs(jobs_path)
    register_count = _feed_meta(jobs_path)
    old_ids = {job.get('id') for job in existing if job.get('id')}
    shards = []
    for item in args.merge_shards:
        shards.extend(load_shard_payloads(item))
    now_iso = datetime.now(timezone.utc).isoformat(timespec='seconds')
    checked = [name for shard in shards for name in (shard.get('checked') or [])]
    fresh = [job for shard in shards for job in (shard.get('fresh') or [])]
    if shards:
        jobs, cache, processed = merge_shard_payloads(existing, cache, processed, shards, now_iso)
        jobs = finish_jobs(jobs, fresh, checked, now_iso, started, args.timeout, args.skip_probe)
    else:
        jobs = existing
        print('No shard files to merge; keeping the previous feed')
    out_jobs = Path(args.merged_jobs_out or args.jobs_out)
    out_cache = Path(args.merged_cache_out or args.cache_out)
    write_feed(out_jobs, out_cache, jobs, cache, processed, {
        'generated': now_iso,
        'sponsors_in_register': register_count,
        'sponsors_scraped_this_run': len(set(checked)),
    })
    new_ids = {job.get('id') for job in jobs if job.get('id')}
    summary = {
        'old_total': len(existing),
        'new_total': len(jobs),
        'changed': bool(shards) and old_ids != new_ids,
        'shards': len(shards),
        'sponsors_scraped': len(set(checked)),
    }
    if args.summary_out:
        atomic_write(args.summary_out, json.dumps(summary) + '\n')
    print(
        f"Merged {len(shards)} shards: {summary['old_total']} -> {summary['new_total']} jobs"
        f" ({'changed' if summary['changed'] else 'unchanged'})"
    )
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--timeout', type=int, default=0, help='Stop after this many seconds (0 = no limit)')
    parser.add_argument('--max-employers', type=int, default=0, help='Cap sponsors visited this run')
    parser.add_argument('--csv', help='Use a local register CSV instead of downloading gov.uk')
    parser.add_argument('--jobs-out', default=str(DATA / 'sponsor_jobs.json'))
    parser.add_argument('--cache-out', default=str(DATA / 'sponsor_cache.json'))
    parser.add_argument('--floor', type=float, default=12.71, help='UK hourly minimum wage')
    parser.add_argument('--shard', type=int, default=0)
    parser.add_argument('--shards', type=int, default=1)
    parser.add_argument('--concurrency', type=int, default=DEFAULT_IN_FLIGHT, help='Requests in flight')
    parser.add_argument('--workers', type=int, default=0, help='Alias for --concurrency')
    parser.add_argument('--shard-out', help='Write this shard delta JSON as sponsors are finished')
    parser.add_argument('--skip-probe', action='store_true', help='Do not recheck apply URLs for 404')
    parser.add_argument('--merge-shards', nargs='+', help='Merge shard JSON files or directories and exit')
    parser.add_argument('--merged-jobs-out')
    parser.add_argument('--merged-cache-out')
    parser.add_argument('--summary-out')
    args = parser.parse_args()
    if args.merge_shards:
        return merge_command(args)

    started = time.time()
    jobs_path = Path(args.jobs_out)
    cache_path = Path(args.cache_out)
    jobs_path.parent.mkdir(parents=True, exist_ok=True)
    cache, processed = load_cache(cache_path)
    existing = load_jobs(jobs_path)
    concurrency = args.workers or args.concurrency

    if args.csv:
        csv_bytes = Path(args.csv).read_bytes()
    else:
        print('Downloading the Home Office register of licensed sponsors...')
        csv_bytes = download_register()
    sponsors = read_sponsors(csv_bytes)
    queue = select_queue(
        sponsors, processed, cache, time.time(), args.max_employers or None, args.shard, args.shards)
    print(
        f'{len(sponsors)} relevant sponsors, {len(queue)} due on shard {args.shard}/{args.shards}'
        f' ({concurrency} in flight, {PER_HOST} per host, {TIMEOUT:.0f}s timeout)'
    )

    def flush(fresh, checked, touched):
        if args.shard_out:
            write_shard(args.shard_out, args.shard, list(fresh), list(checked), cache, processed, set(touched))

    fresh, checked, touched, stats = run_queue(
        queue, cache, processed, args.floor, concurrency, args.timeout, started, flush,
    )
    now_iso = datetime.now(timezone.utc).isoformat(timespec='seconds')
    merged = finish_jobs(existing, fresh, checked, now_iso, started, args.timeout, args.skip_probe)
    write_feed(jobs_path, cache_path, merged, cache, processed, {
        'generated': now_iso,
        'sponsors_in_register': len(sponsors),
        'sponsors_scraped_this_run': len(checked),
        'yield': stats,
    })
    if args.shard_out:
        write_shard(args.shard_out, args.shard, fresh, checked, cache, processed, touched)
    elapsed = time.time() - started
    print(
        f"Wrote {len(merged)} jobs to {jobs_path} ({len(checked)} sponsors in {elapsed:.1f}s; "
        f"ats={stats.get('ats', 0)} http={stats.get('http', 0)} "
        f"shells={stats.get('shell', 0)} miss={stats.get('miss', 0)} "
        f"no_site={stats.get('no_site', 0)} no_careers={stats.get('no_careers', 0)} "
        f"jobs_kept={stats.get('jobs', 0)})"
    )
    return 0


if __name__ == '__main__':
    sys.exit(main())
