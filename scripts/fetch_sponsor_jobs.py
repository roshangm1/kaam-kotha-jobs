"""Fetch jobs from UK licensed visa sponsors for Kaam Kotha Jobs.

Runs in .github/workflows/sponsor-jobs.yml, sharded across a matrix. refresh-jobs.yml
only reads the published JSON. Also runnable on its own:

    python scripts/fetch_sponsor_jobs.py --timeout 900 --workers 8
    python scripts/fetch_sponsor_jobs.py --csv path/to/register.csv --max-employers 20
    python scripts/fetch_sponsor_jobs.py --merge-shards shards/

No paid search APIs and no paid models. A website is guessed from the employer
name and checked with plain HTTP. Public ATS JSON (Greenhouse, Lever, Ashby,
Workable, Recruitee, Teamtailor) and JSON-LD are read with plain HTTP.
Firecrawl Local is started only when a page has no usable HTML.

Discovered domains and careers URLs are cached. A domain that does not resolve
is not retried for 90 days. Sponsors visited in the last 14 days are skipped.
--timeout stops the loop cleanly and still writes what was found.
"""
import argparse, atexit, csv, hashlib, io, json, os, re, shutil, subprocess, sys, threading, time
import urllib.parse as up
import urllib.robotparser
from concurrent.futures import ThreadPoolExecutor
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
FAILED_DOMAIN_AFTER = 90 * 86400
NO_CAREERS_AFTER = 21 * 86400
HOST_GAP = 1.0
ROBOTS_GAP = 0.4
DOMAIN_TIMEOUT = 5
PAGE_TIMEOUT = 12

_last = {}
_lock = threading.Lock()
_robots = {}
_fc_lock = threading.Lock()
_fc_proc = None
_fc_ready = None


def pace(host, gap=None):
    """Reserve the next request slot for this host. Other hosts are not blocked."""
    if gap is None:
        gap = HOST_GAP
    with _lock:
        now = time.time()
        previous = _last.get(host, 0)
        wait = max(0, previous + gap - now)
        _last[host] = now + wait
    if wait:
        time.sleep(wait)


def parallel_map(items, fn, workers):
    """Run fn over items. Order of results matches items. workers=1 stays serial."""
    if not items:
        return []
    workers = max(1, min(int(workers), len(items)))
    if workers == 1:
        return [fn(item) for item in items]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(fn, item) for item in items]
        return [future.result() for future in futures]


def shard_index(name, shards):
    if shards <= 1:
        return 0
    digest = hashlib.sha1((name or '').encode('utf-8')).hexdigest()
    return int(digest, 16) % shards


def robots_allowed(url):
    parsed = up.urlparse(url)
    base = f'{parsed.scheme}://{parsed.netloc}'
    if base not in _robots:
        parser = urllib.robotparser.RobotFileParser()
        try:
            pace(parsed.netloc, gap=ROBOTS_GAP)
            response = requests.get(base + '/robots.txt', headers={'User-Agent': UA}, timeout=8)
            parser.parse(response.text.splitlines() if response.status_code == 200 else [])
        except requests.RequestException:
            parser.parse([])
        with _lock:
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
    if response.status_code != 200:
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
    """True when plain HTML has nothing a parser can use, so the page is a JS shell."""
    if not html or not html.strip():
        return True
    if 'JobPosting' in html or sx.ATS_RE.search(html):
        return False
    return len(visible_text(html)) < 800


def http_get(url, timeout=PAGE_TIMEOUT):
    if not url or sx.is_aggregator(url) or not robots_allowed(url):
        return None
    host = up.urlparse(url).netloc
    pace(host)
    try:
        response = requests.get(url, headers={'User-Agent': UA}, timeout=timeout, allow_redirects=True)
    except requests.RequestException:
        return None
    if response.status_code >= 400:
        return None
    final = response.url.split('#')[0]
    if sx.is_aggregator(final):
        return None
    return response


def validate_domain(url):
    response = http_get(url, timeout=DOMAIN_TIMEOUT)
    if not response or not looks_like_site(response):
        return None
    return response.url.split('#')[0]


def probe_domains(urls, workers=4):
    """Return (best_url, misses). Lower candidate index wins. Misses failed."""
    if not urls:
        return None, []
    found = {}
    lock = threading.Lock()

    def check(pair):
        index, url = pair
        live = validate_domain(url)
        if live:
            with lock:
                found[index] = live
        return live

    parallel_map(list(enumerate(urls)), check, min(4, workers, len(urls)))
    misses = [url for index, url in enumerate(urls) if index not in found]
    if not found:
        return None, misses
    best = min(found)
    return found[best], misses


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
    dead = dict(cached.get('dead_hosts') or {})
    candidates = []
    for guess in sx.domain_candidates(name):
        tried = dead.get(guess) or 0
        if tried and now_ts - tried < FAILED_DOMAIN_AFTER:
            continue
        candidates.append(guess)
    found, misses = probe_domains(candidates)
    for url in misses:
        dead[url] = now_ts
    if found:
        cache[name] = {**cached, 'website': found, 'failed_at': None, 'dead_hosts': dead}
        return found
    cache[name] = {**cached, 'website': None, 'failed_at': now_ts, 'dead_hosts': dead}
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


def find_careers(site, cache_entry, fc_url, use_browser):
    if cache_entry.get('careers_url'):
        return cache_entry['careers_url']
    known = sx.known_employer(cache_entry.get('name') or '')
    if known and known.get('careers_url'):
        return known['careers_url']
    response = http_get(site)
    html = response.text if response else ''
    base = response.url if response else site
    candidates = career_candidates(html, base, site) if html else []
    if not candidates and (not html or needs_browser(html)) and use_browser:
        page = firecrawl_page(site, fc_url)
        if page and page.get('rawHtml'):
            html = page['rawHtml']
            candidates = career_candidates(html, site, site)
    if not candidates:
        for path in ('/careers', '/jobs', '/vacancies', '/work-for-us', '/join-us', '/recruitment'):
            url = site.rstrip('/') + path
            probed = http_get(url)
            if probed is not None and CAREER_RE.search(probed.text[:80000]):
                candidates.append((5, probed.url))
                break
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], len(item[1])))
    return candidates[0][1]


def _health(fc_url):
    try:
        response = requests.get(f'{fc_url.rstrip("/")}/health', timeout=2)
        return response.ok
    except requests.RequestException:
        return False


def _stop_firecrawl():
    global _fc_proc
    proc = _fc_proc
    if proc is not None and proc.poll() is None:
        proc.terminate()


atexit.register(_stop_firecrawl)


def ensure_firecrawl(fc_url):
    """Start Firecrawl Local once, if a binary is on the machine. Never raises."""
    global _fc_proc, _fc_ready
    if _fc_ready is not None:
        return _fc_ready
    with _fc_lock:
        if _fc_ready is not None:
            return _fc_ready
        if _health(fc_url):
            _fc_ready = True
            return True
        binary = os.environ.get('FIRECRAWL_BIN') or ''
        if not binary or not Path(binary).is_file():
            binary = shutil.which('firecrawl-local') or ''
        if not binary:
            print('Firecrawl Local is not installed; JS-only pages will be skipped', file=sys.stderr)
            _fc_ready = False
            return False
        parsed = up.urlparse(fc_url)
        host = parsed.hostname or '127.0.0.1'
        port = parsed.port or 3002
        env = os.environ.copy()
        env['FIRECRAWL_CLOUD'] = 'off'
        if not env.get('FIRECRAWL_CHROME_PATH'):
            for name in ('google-chrome', 'google-chrome-stable', 'chromium-browser', 'chromium'):
                chrome = shutil.which(name)
                if chrome:
                    env['FIRECRAWL_CHROME_PATH'] = chrome
                    break
        try:
            _fc_proc = subprocess.Popen(
                [binary, 'serve', '--host', host, '--port', str(port)],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            print(f'Could not start Firecrawl Local: {exc}', file=sys.stderr)
            _fc_ready = False
            return False
        for _ in range(45):
            if _health(fc_url):
                print('Firecrawl Local is ready')
                _fc_ready = True
                return True
            if _fc_proc.poll() is not None:
                break
            time.sleep(1)
        print('Firecrawl Local did not become healthy; JS-only pages will be skipped', file=sys.stderr)
        _fc_ready = False
        return False


def firecrawl_page(url, fc_url, wait=0, main=False):
    if not ensure_firecrawl(fc_url):
        return None
    if sx.is_aggregator(url) or not robots_allowed(url):
        return None
    pace(up.urlparse(url).netloc)
    payload = {'url': url, 'formats': ['rawHtml', 'markdown'], 'timeout': 25000}
    if wait:
        payload['waitFor'] = wait
    if main:
        payload['onlyMainContent'] = True
    try:
        response = requests.post(f'{fc_url.rstrip("/")}/v2/scrape', json=payload, timeout=40)
        body = response.json()
    except (requests.RequestException, json.JSONDecodeError) as exc:
        print(f'  scrape failed {url}: {exc}', file=sys.stderr)
        return None
    if body.get('success'):
        return body.get('data') or {}
    return None


def ats_jobs(url, employer):
    """Public ATS JSON. None means this URL is not a known ATS."""
    try:
        if slug := sx.workable_slug(url):
            pace('apply.workable.com')
            response = requests.get(
                f'https://apply.workable.com/api/v1/widget/accounts/{slug}',
                headers={'User-Agent': UA}, timeout=20)
            if response.ok:
                return sx.jobs_from_workable(response.json(), employer)
            return []
        if host := sx.recruitee_host(url):
            pace(host)
            response = requests.get(f'https://{host}/api/offers/', headers={'User-Agent': UA}, timeout=20)
            if response.ok:
                return sx.jobs_from_recruitee(response.json(), employer)
            return []
        if board := sx.greenhouse_board(url):
            pace('boards-api.greenhouse.io')
            response = requests.get(
                f'https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true',
                headers={'User-Agent': UA}, timeout=20)
            if response.ok:
                return sx.jobs_from_greenhouse(response.json(), employer, board)
            return []
        if slug := sx.lever_slug(url):
            pace('api.lever.co')
            response = requests.get(
                f'https://api.lever.co/v0/postings/{slug}?mode=json',
                headers={'User-Agent': UA}, timeout=20)
            if response.ok:
                return sx.jobs_from_lever(response.json(), employer)
            return []
        if slug := sx.ashby_slug(url):
            pace('api.ashbyhq.com')
            response = requests.get(
                f'https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true',
                headers={'User-Agent': UA}, timeout=20)
            if response.ok:
                return sx.jobs_from_ashby(response.json(), employer)
            return []
        if origin := sx.teamtailor_origin(url):
            # RSS and JSON-LD first. An empty result is not proof the board is
            # empty: the jobs page may be a JS shell, so the caller may render it.
            found = teamtailor_jobs(origin, employer)
            return found if found else None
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


def jobs_from_html_page(html, url, employer, markdown=None):
    return sx.extract_jobs_from_html(html or '', url, employer, markdown=markdown)


def collect_jobs(careers, employer, site, fc_url, use_browser):
    """ATS JSON, then plain HTML / JSON-LD, then Firecrawl only for a JS shell."""
    ats = ats_jobs(careers, employer)
    if ats is not None:
        return ats, 'ats'
    response = http_get(careers)
    html = response.text if response else ''
    final = response.url if response else careers
    jobs = jobs_from_html_page(html, final, employer) if html else []
    via = 'http'
    if jobs:
        return jobs, via
    if html and not needs_browser(html):
        links = job_links(html, final, site)[:6]
        for href in links:
            detail = http_get(href)
            if detail is None:
                continue
            jobs.extend(jobs_from_html_page(detail.text, detail.url, employer))
        return jobs, via
    if not use_browser:
        return jobs, via
    page = firecrawl_page(final, fc_url, wait=1500)
    if not page:
        return jobs, via
    via = 'browser'
    rendered = page.get('rawHtml') or ''
    jobs = jobs_from_html_page(rendered, final, employer, markdown=page.get('markdown'))
    if len(jobs) < 3:
        for href in job_links(rendered, final, site)[:6]:
            detail = http_get(href)
            if detail is not None and not needs_browser(detail.text):
                jobs.extend(jobs_from_html_page(detail.text, detail.url, employer))
                continue
            rendered_detail = firecrawl_page(href, fc_url, main=True)
            if not rendered_detail:
                continue
            jobs.extend(jobs_from_html_page(
                rendered_detail.get('rawHtml') or '', href, employer, markdown=rendered_detail.get('markdown')))
    return jobs, via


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


def scrape_sponsor(sponsor, cache, fc_url, floor, use_browser=True):
    now_ts = time.time()
    site = resolve_website(sponsor, cache, now_ts)
    if not site:
        print(f"  {sponsor['name'][:48]:48} no website")
        return []
    entry = cache.setdefault(sponsor['name'], {})
    entry['name'] = sponsor['name']
    if entry.get('no_careers_at') and not entry.get('careers_url') and now_ts - entry['no_careers_at'] < NO_CAREERS_AFTER:
        print(f"  {sponsor['name'][:48]:48} careers miss cached")
        return []
    careers = find_careers(site, entry, fc_url, use_browser)
    entry['careers_url'] = careers
    if not careers:
        entry['no_careers_at'] = now_ts
        print(f"  {sponsor['name'][:48]:48} no careers page")
        return []
    entry['no_careers_at'] = None
    if sx.is_aggregator(careers):
        print(f"  {sponsor['name'][:48]:48} careers URL is an aggregator, skipped")
        return []
    jobs, via = collect_jobs(careers, sponsor['name'], site, fc_url, use_browser)
    kept = []
    for job in jobs:
        job = attach_sponsor(job, sponsor, site, careers)
        ok, _reason, _pay = sx.passes_publish_checks(job, floor)
        if not ok or not sx.is_job_ad(job):
            continue
        kept.append(job)
    print(f"  {sponsor['name'][:48]:48} {len(kept)} jobs via {via}")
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


def run_queue(queue, cache, processed, fc_url, floor, use_browser, workers, timeout, started, on_flush):
    pending = list(queue)
    fresh, checked, touched = [], [], set()
    state = {'announced': False}
    lock = threading.Lock()

    def worker():
        while True:
            if timeout and time.time() - started > timeout:
                with lock:
                    if not state['announced']:
                        print(f'Time limit reached after {len(checked)} sponsors.')
                        state['announced'] = True
                return
            with lock:
                if not pending:
                    return
                sponsor = pending.pop(0)
            try:
                found = scrape_sponsor(sponsor, cache, fc_url, floor, use_browser=use_browser)
            except Exception as exc:  # one employer must not abort the run
                print(f"  ERROR {sponsor['name']}: {exc}", file=sys.stderr)
                found = []
            with lock:
                fresh.extend(found)
                checked.append(sponsor['name'])
                processed[sponsor['name']] = time.time()
                touched.add(sponsor['name'])
                if on_flush and len(checked) % 8 == 0:
                    on_flush(fresh, checked, touched)

    count = max(1, min(workers, len(pending))) if pending else 0
    threads = [threading.Thread(target=worker, name=f'sponsor-{i}') for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if on_flush:
        on_flush(fresh, checked, touched)
    return fresh, checked, touched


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
    parser.add_argument('--firecrawl-url', default=FC_DEFAULT)
    parser.add_argument('--timeout', type=int, default=0, help='Stop after this many seconds (0 = no limit)')
    parser.add_argument('--max-employers', type=int, default=0, help='Cap sponsors visited this run')
    parser.add_argument('--csv', help='Use a local register CSV instead of downloading gov.uk')
    parser.add_argument('--jobs-out', default=str(DATA / 'sponsor_jobs.json'))
    parser.add_argument('--cache-out', default=str(DATA / 'sponsor_cache.json'))
    parser.add_argument('--floor', type=float, default=12.71, help='UK hourly minimum wage')
    parser.add_argument('--shard', type=int, default=0)
    parser.add_argument('--shards', type=int, default=1)
    parser.add_argument('--workers', type=int, default=8, help='Sponsors fetched at once, on different hosts')
    parser.add_argument('--shard-out', help='Write this shard delta JSON as sponsors are finished')
    parser.add_argument('--skip-probe', action='store_true', help='Do not recheck apply URLs for 404')
    parser.add_argument('--no-firecrawl', action='store_true', help='Never start a browser')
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
    use_browser = not args.no_firecrawl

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
        f' with {args.workers} workers'
    )

    def flush(fresh, checked, touched):
        if args.shard_out:
            write_shard(args.shard_out, args.shard, list(fresh), list(checked), cache, processed, set(touched))

    fresh, checked, touched = run_queue(
        queue, cache, processed, args.firecrawl_url, args.floor, use_browser,
        args.workers, args.timeout, started, flush,
    )
    now_iso = datetime.now(timezone.utc).isoformat(timespec='seconds')
    merged = finish_jobs(existing, fresh, checked, now_iso, started, args.timeout, args.skip_probe)
    write_feed(jobs_path, cache_path, merged, cache, processed, {
        'generated': now_iso,
        'sponsors_in_register': len(sponsors),
        'sponsors_scraped_this_run': len(checked),
    })
    if args.shard_out:
        write_shard(args.shard_out, args.shard, fresh, checked, cache, processed, touched)
    print(f'Wrote {len(merged)} jobs to {jobs_path} ({len(checked)} sponsors scraped)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
