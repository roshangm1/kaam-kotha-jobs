"""Pure helpers for the licensed-sponsor jobs feed.

No network. Used by scripts/fetch_sponsor_jobs.py and scripts/build_site.py.
Sponsorship is yes / no / unknown from explicit wording in the advert only.
"""
import hashlib, html, json, re
from datetime import datetime, timedelta, timezone

# Job boards and aggregators. Never treat these as an employer's career site.
AGGREGATOR_RE = re.compile(
    r'(indeed\.|reed\.co\.uk|totaljobs|cv-library|linkedin\.com/jobs|glassdoor|monster\.|'
    r'jobsite\.co\.uk|caterer\.com|adzuna|neuvoo|talent\.com|gumtree|guardianjobs|'
    r'nhsjobs|jobs\.nhs|simplyhired|fish4\.co\.uk)',
    re.I)

ATS_RE = re.compile(
    r'(workable\.com|teamtailor\.com|recruitee\.com|greenhouse\.io|lever\.co|ashbyhq\.com|'
    r'bamboohr\.com|smartrecruiters\.com|jobvite\.com|icims\.com|myworkdayjobs\.com|'
    r'pinpointhq\.com|personio\.(de|com)|breezy\.hr)',
    re.I)

ROLE_RE = re.compile(
    r'\b(carer|care (assistant|worker)|support worker|healthcare assistant|hca|senior carer|'
    r'nurse|rgn|domiciliary|home care|live[- ]in|chef|cook|kitchen|porter|waiter|waitress|'
    r'front of house|bartender|barista|housekeep|cleaner|cleaning|room attendant|warehouse|'
    r'picker|packer|driver|hgv|van driver|courier|forklift|security officer|security guard|'
    r'door supervisor|sia|retail|sales assistant|cashier|team member|customer assistant|'
    r'food production|operative|activities coordinator|care coordinator|team leader|'
    r'deputy manager|registered manager|assistant|worker|officer|attendant|practitioner|'
    r'supervisor|nursery|childcare)\b',
    re.I)

SERVICE_TITLE_RE = re.compile(
    r'\b(a day in the life|our (services|approach|values|team|care)|about us|why (choose|join)|'
    r'what we (do|offer)|how we|meet the team|home leadership|who we are|'
    r'(compassionate|trusted|reliable|personalised|local|culturally respectful).{0,40}home care|'
    r'domiciliary care|live-in care and companionship|nurse-led complex care)\b',
    re.I)

SERVICE_URL_RE = re.compile(
    r'(/service/|/services/|/our-services|/personal-care(?:/|$)|/live-in-care(?:/|$)|'
    r'/home-care-[a-z]|/a-day-in-the-life|/blog/|/news/|/about(?:-us)?(?:/|$)|'
    r'/why-join|/our-values|/our-culture)',
    re.I)

SPONS_POS_RE = re.compile(
    r'(visa sponsorship (is )?(available|offered|provided|considered)|'
    r'sponsorship (is )?(available|offered|provided|considered)|'
    r'(we|will|can|able to) (offer|provide|consider) (visa )?sponsorship|'
    r'certificate of sponsorship|skilled worker visa sponsorship|'
    r'sponsorship for (overseas|international)|'
    r'sponsor (overseas|international) (candidates|applicants|workers)|'
    r'tier 2 sponsorship (available|offered))',
    re.I)

SPONS_NEG_RE = re.compile(
    r'(no (visa )?sponsorship|'
    r'(not|unable to|cannot|can\'?t|do not|don\'?t|does not) (offer|provide|support|consider)?\s*(visa )?sponsor|'
    r'sponsorship (is )?not (available|offered|provided)|'
    r'without (the )?need (for|of) (visa )?sponsorship|'
    r'not able to sponsor|we are not a licensed sponsor|'
    r'(sponsorship|visa sponsorship).{0,40}(not available|unavailable|not offered))',
    re.I)

SALARY_RE = re.compile(
    r'(?:£|gbp)\s*(\d+(?:,\d{3})*(?:\.\d+)?)(\s*[kK])?'
    r'(?:\s*(?:-|–|—|to)\s*(?:£|gbp)?\s*(\d+(?:,\d{3})*(?:\.\d+)?)(\s*[kK])?)?'
    r'(?:\s*(?:/|per|an|a)\s*(hour|hr|h|annum|year|yr|week|wk|day|month))?',
    re.I)

STRONG_SIGNAL_RE = re.compile(
    r'\b(apply now|apply today|job description|about the role|we are (looking|seeking|hiring)|'
    r'closing date|hours per week|full-time|part-time|permanent)\b',
    re.I)

FEE_RE = re.compile(
    r'(?<!\bno )(?<!\bwithout )'
    r'\b(registration|joining|application|placement|agency|admin(?:istration)?|processing)\s+(fees?|charges?)\b'
    r'|\bpay\s+(?:a\s+|an\s+)?(?:fee|deposit|upfront)\b'
    r'|\bupfront\s+(?:payment|fee)\b',
    re.I)

JOBTYPE_RE = re.compile(
    r'\b(full[- ]time|part[- ]time|permanent|temporary|fixed[- ]term|contract|zero[- ]hours?|'
    r'bank|casual|live[- ]in)\b',
    re.I)

SECTOR_KEYWORDS = {
    'care': re.compile(r'\b(care|caring|healthcare|nursing|domiciliary|residential home|home\s?care|live[- ]?in care)\b', re.I),
    'hospitality': re.compile(r'\b(hotel|restaurant|cafe|café|catering|hospitality|\bpub\b|\binn\b|bistro|brasserie)\b', re.I),
    'security': re.compile(r'\b(security|guarding)\b', re.I),
    'cleaning': re.compile(r'\b(cleaning|cleaner|janitorial|hygiene services)\b', re.I),
    'logistics': re.compile(r'\b(logistics|warehouse|haulage|freight|courier|distribution)\b', re.I),
    'food_production': re.compile(r'\b(food (production|processing|manufacturing)|bakery|butcher|poultry|dairy|brewery)\b', re.I),
    'retail': re.compile(r'\b(retail|supermarket|convenience|grocery|newsagent)\b', re.I),
}

# Towns with large Nepali communities. Matched against the register Town/City field.
NEPALI_HUB_TOWNS = {
    'slough', 'reading', 'hounslow', 'hayes', 'southall', 'oxford', 'swindon',
    'plymouth', 'aldershot', 'farnborough', 'ashford', 'woolwich', 'feltham',
    'greenwich', 'maidstone', 'basingstoke', 'wembley', 'harrow', 'ealing',
    'uxbridge', 'hillingdon', 'camberley', 'rushmoor',
}

KNOWN_EMPLOYERS = (
    (re.compile(r'\bbarchester\b', re.I), 'https://www.barchester.com/', 'https://www.barchester.com/careers'),
    # The group itself, not every employer whose name ends in "Care UK".
    (re.compile(r'^(?:the )?care uk\b', re.I), 'https://www.careuk.com/', 'https://www.careuk.com/careers'),
    (re.compile(r'\banchor hanover\b|\banchor trust\b', re.I), 'https://www.anchorhanover.org.uk/', 'https://www.anchorhanover.org.uk/careers'),
)

SECTOR_TO_INDUSTRY = {
    'care': 'care',
    'hospitality': 'hospitality',
    'logistics': 'warehouse',
    'security': 'security',
    'cleaning': 'cleaning',
    'retail': 'retail',
    'food_production': 'warehouse',
}

SECTOR_SLUG = {
    'care': 'care',
    'hospitality': 'hospitality',
    'logistics': 'logistics',
    'security': 'security',
    'cleaning': 'cleaning',
    'retail': 'retail',
    'food_production': 'food-production',
}

SECTOR_NAMES = {
    'care': 'Care & health',
    'hospitality': 'Hospitality',
    'logistics': 'Logistics & warehouse',
    'security': 'Security',
    'cleaning': 'Cleaning',
    'retail': 'Retail',
    'food_production': 'Food production',
}

FULL_TIME_HOURS = 40
KEEP_DAYS = 7
MAX_AGE_DAYS = 21


def clean_text(text):
    text = re.sub(r'<[^>]+>', ' ', text or '')
    return re.sub(r'\s+', ' ', html.unescape(text)).strip()


def is_aggregator(url):
    return bool(AGGREGATOR_RE.search(url or ''))


def sponsorship(text):
    """yes / no / unknown from explicit advert wording. The register itself is not evidence."""
    t = text or ''
    if SPONS_NEG_RE.search(t):
        return 'no'
    if SPONS_POS_RE.search(t):
        return 'yes'
    return 'unknown'


def _amount(num, kflag):
    val = float(num.replace(',', ''))
    if kflag and re.search(r'[kK]', kflag):
        val *= 1000
    return val


def _unit_norm(unit):
    if not unit:
        return None
    u = unit.lower()
    if u in ('hour', 'hr', 'h'):
        return 'hour'
    if u in ('year', 'yr', 'annum'):
        return 'year'
    if u in ('week', 'wk'):
        return 'week'
    if u == 'day':
        return 'day'
    if u == 'month':
        return 'month'
    return None


def classify_pay(salary, description='', floor=12.71):
    """Return a dict with period, hourly_min, hourly_max and tag.

    tag is meets_min, check, below or unknown. 'below' is only used when the
    unit is explicit (or the figure is clearly hourly). A guess never marks a
    job as below the minimum wage.
    """
    salary = salary or ''
    description = description or ''
    match = SALARY_RE.search(salary) or SALARY_RE.search(description)
    if not match:
        return {'period': 'unknown', 'hourly_min': None, 'hourly_max': None, 'tag': 'unknown', 'explicit_unit': False}
    lo = _amount(match.group(1), match.group(2))
    hi = _amount(match.group(3), match.group(4)) if match.group(3) else lo
    if hi < lo:
        lo, hi = hi, lo
    unit = _unit_norm(match.group(5))
    explicit = bool(unit)
    if not unit:
        # Do not scan the whole advert: "33 hours/week" is a rota, not the pay unit.
        # A bare £14 or £30-£32 in these roles is an hourly rate.
        if lo <= 80:
            unit, explicit = 'hour', True
        else:
            return {'period': 'unknown', 'hourly_min': None, 'hourly_max': None, 'tag': 'unknown', 'explicit_unit': False}
    hours = {
        'hour': 1,
        'day': FULL_TIME_HOURS / 5,
        'week': FULL_TIME_HOURS,
        'month': FULL_TIME_HOURS * 52 / 12,
        'year': FULL_TIME_HOURS * 52,
    }[unit]
    hmin, hmax = lo / hours, hi / hours
    if unit == 'hour' and hmin > floor * 4:
        return {'period': 'unknown', 'hourly_min': None, 'hourly_max': None, 'tag': 'unknown', 'explicit_unit': explicit}
    if hmax + 0.005 < floor:
        tag = 'below'
    elif hmin + 0.005 < floor:
        tag = 'check'
    else:
        tag = 'meets_min'
    return {
        'period': unit,
        'hourly_min': round(hmin, 2),
        'hourly_max': round(hmax, 2),
        'tag': tag,
        'explicit_unit': explicit,
    }


def fee_requested(job):
    blob = f"{job.get('title') or ''} {job.get('description') or ''}"
    return bool(FEE_RE.search(blob))


def role_title(title):
    return bool(ROLE_RE.search(title or ''))


def strong_job_signal(job):
    url = job.get('apply_url') or ''
    if ATS_RE.search(url):
        return True
    if re.search(r'(/apply\b|applytojob|application-form)', url, re.I):
        return True
    blob = ' '.join([
        job.get('salary') or '', job.get('description') or '', job.get('job_type') or '', url,
    ])
    if SALARY_RE.search(job.get('salary') or '') or SALARY_RE.search(job.get('description') or ''):
        return True
    return bool(STRONG_SIGNAL_RE.search(blob))


def is_job_ad(job):
    """Reject service pages and blog posts the pilot treated as jobs."""
    url = job.get('apply_url') or ''
    title = clean_text(job.get('title') or '')
    if is_aggregator(url):
        return False
    if len(title) < 4 or len(title) > 140:
        return False
    if SERVICE_TITLE_RE.search(title) or SERVICE_URL_RE.search(url):
        return False
    if not role_title(title):
        return False
    extraction = job.get('extraction') or 'heuristic'
    if extraction in ('jsonld', 'ats'):
        return True
    if len(clean_text(job.get('description') or '')) < 80:
        return False
    return strong_job_signal(job)


def jsonld_jobs(raw):
    """Yield JobPosting objects from JSON-LD script tags."""
    out = []
    for match in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', raw or '', re.S | re.I):
        blob = html.unescape(match.group(1)).strip()
        try:
            data = json.loads(blob)
        except json.JSONDecodeError:
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                types = node.get('@type')
                types = types if isinstance(types, list) else [types]
                if 'JobPosting' in types:
                    out.append(node)
                for key in ('@graph', 'itemListElement', 'item', 'mainEntity'):
                    if key in node:
                        stack.append(node[key])
    return out


def _location_from_ld(job):
    loc = job.get('jobLocation') or {}
    if isinstance(loc, list):
        loc = loc[0] if loc else {}
    addr = loc.get('address') if isinstance(loc, dict) else {}
    if isinstance(addr, str):
        return addr
    if not isinstance(addr, dict):
        return ''
    parts = [addr.get(k) for k in ('addressLocality', 'addressRegion', 'postalCode') if addr.get(k)]
    return ', '.join(str(p) for p in parts)


def _salary_from_ld(job):
    base = job.get('baseSalary') or {}
    if not isinstance(base, dict):
        return ''
    value = base.get('value') or {}
    currency = base.get('currency') or 'GBP'
    if isinstance(value, dict):
        lo = value.get('minValue', value.get('value'))
        hi = value.get('maxValue')
        unit = str(value.get('unitText') or '').lower()
        if lo is None:
            return ''
        span = f"{lo}-{hi}" if hi and hi != lo else str(lo)
        per = f" per {unit}" if unit else ''
        return f"{currency} {span}{per}"
    if value:
        return f"{currency} {value}"
    return ''


def from_jsonld(node, employer, url):
    hiring = node.get('hiringOrganization')
    if isinstance(hiring, dict):
        hiring = hiring.get('name') or employer
    employment = node.get('employmentType') or ''
    if isinstance(employment, list):
        employment = ', '.join(employment)
    description = clean_text(node.get('description') or '')
    return {
        'title': clean_text(node.get('title') or ''),
        'employer': clean_text(hiring or employer),
        'location': clean_text(_location_from_ld(node)),
        'salary': _salary_from_ld(node).strip(),
        'job_type': clean_text(employment),
        'posted_date': str(node.get('datePosted') or '')[:10],
        'valid_through': str(node.get('validThrough') or '')[:10],
        'description': description[:4000],
        'apply_url': node.get('url') or url,
        'extraction': 'jsonld',
    }


def _plain_from_html(raw):
    text = re.sub(r'(?is)<script[^>]*>.*?</script>', ' ', raw or '')
    text = re.sub(r'(?is)<style[^>]*>.*?</style>', ' ', text)
    return clean_text(text)


def heuristic_job(raw_html, url, employer, markdown=None):
    text = markdown if markdown else _plain_from_html(raw_html)
    heading = re.search(r'(?m)^#\s+(.+)$', text or '') or re.search(r'(?m)^##\s+(.+)$', text or '')
    if heading:
        title = heading.group(1).strip(' #*')
    else:
        m = re.search(r'(?is)<h1[^>]*>(.*?)</h1>', raw_html or '')
        title = clean_text(m.group(1)) if m else ''
    title = re.split(r'\s[|–-]\s', title)[0][:120]
    body = text or ''
    sal = SALARY_RE.search(body)
    types = sorted({t.lower() for t in JOBTYPE_RE.findall(body[:6000])})[:4]
    loc = re.search(r'(?:location|based in|located in)\s*[:\-]?\s*([A-Z][A-Za-z ,\'-]{2,60})', body)
    postcode = re.search(r'\b([A-Z]{1,2}\d[A-Z\d]?\s?\d[A-Z]{2})\b', body)
    location = (loc.group(1).strip() if loc else '')
    if postcode and postcode.group(1) not in location:
        location = (location + ' ' + postcode.group(1)).strip()
    salary = sal.group(0).strip() if sal else ''
    return {
        'title': title.strip(),
        'employer': employer,
        'location': location,
        'salary': salary,
        'job_type': ', '.join(types),
        'posted_date': '',
        'valid_through': '',
        'description': clean_text(body)[:4000],
        'apply_url': url,
        'extraction': 'heuristic',
    }


def extract_jobs_from_html(raw_html, url, employer, markdown=None):
    """Jobs from one page. JSON-LD wins; heuristics must pass is_job_ad."""
    if is_aggregator(url):
        return []
    found = []
    for node in jsonld_jobs(raw_html or ''):
        job = from_jsonld(node, employer, url)
        job['sponsorship'] = sponsorship(f"{job['title']} {job['description']}")
        if is_job_ad(job):
            found.append(job)
    if found:
        return found
    job = heuristic_job(raw_html or '', url, employer, markdown=markdown)
    job['sponsorship'] = sponsorship(f"{job['title']} {job['description']}")
    if is_job_ad(job):
        return [job]
    return []


def jobs_from_workable(payload, employer):
    out = []
    for item in (payload or {}).get('jobs') or []:
        city = ((item.get('location') or {}).get('city')) or ''
        region = ((item.get('location') or {}).get('region')) or ''
        loc = ', '.join(p for p in (city, region) if p)
        job = {
            'title': clean_text(item.get('title') or ''),
            'employer': employer,
            'location': loc,
            'salary': '',
            'job_type': clean_text(item.get('employment_type') or ''),
            'posted_date': str(item.get('published_on') or '')[:10],
            'valid_through': '',
            'description': clean_text(item.get('description') or item.get('title') or ''),
            'apply_url': item.get('url') or item.get('shortlink') or '',
            'extraction': 'ats',
        }
        job['sponsorship'] = sponsorship(f"{job['title']} {job['description']}")
        if job['apply_url'] and is_job_ad(job):
            out.append(job)
    return out


def jobs_from_recruitee(payload, employer):
    out = []
    offers = (payload or {}).get('offers') or []
    for item in offers:
        loc = item.get('location') or item.get('city') or ''
        if isinstance(loc, dict):
            loc = loc.get('city') or loc.get('name') or ''
        job = {
            'title': clean_text(item.get('title') or ''),
            'employer': employer,
            'location': clean_text(str(loc)),
            'salary': clean_text(str(item.get('salary') or '')),
            'job_type': clean_text(item.get('employment_type_code') or ''),
            'posted_date': str(item.get('published_at') or '')[:10],
            'valid_through': '',
            'description': clean_text(item.get('description') or ''),
            'apply_url': item.get('careers_url') or item.get('url') or '',
            'extraction': 'ats',
        }
        job['sponsorship'] = sponsorship(f"{job['title']} {job['description']}")
        if job['apply_url'] and is_job_ad(job):
            out.append(job)
    return out


def jobs_from_greenhouse(payload, employer, board):
    out = []
    for item in (payload or {}).get('jobs') or []:
        loc = item.get('location') or {}
        if isinstance(loc, dict):
            loc = loc.get('name') or ''
        url = item.get('absolute_url') or ''
        job = {
            'title': clean_text(item.get('title') or ''),
            'employer': employer,
            'location': clean_text(str(loc)),
            'salary': '',
            'job_type': '',
            'posted_date': str(item.get('updated_at') or '')[:10],
            'valid_through': '',
            'description': clean_text(item.get('content') or ''),
            'apply_url': url,
            'extraction': 'ats',
        }
        job['sponsorship'] = sponsorship(f"{job['title']} {job['description']}")
        if job['apply_url'] and is_job_ad(job):
            out.append(job)
    return out


def jobs_from_lever(payload, employer):
    out = []
    items = payload if isinstance(payload, list) else (payload or {}).get('postings') or []
    for item in items:
        cats = item.get('categories') or {}
        job = {
            'title': clean_text(item.get('text') or item.get('title') or ''),
            'employer': employer,
            'location': clean_text(cats.get('location') or ''),
            'salary': clean_text(item.get('salaryDescription') or ''),
            'job_type': clean_text(cats.get('commitment') or ''),
            'posted_date': '',
            'valid_through': '',
            'description': clean_text(item.get('descriptionPlain') or item.get('description') or ''),
            'apply_url': item.get('hostedUrl') or item.get('applyUrl') or '',
            'extraction': 'ats',
        }
        job['sponsorship'] = sponsorship(f"{job['title']} {job['description']}")
        if job['apply_url'] and is_job_ad(job):
            out.append(job)
    return out


def jobs_from_ashby(payload, employer):
    out = []
    for item in (payload or {}).get('jobs') or []:
        comp = item.get('compensation') or {}
        salary = ''
        if isinstance(comp, dict):
            salary = comp.get('compensationTierSummary') or comp.get('scrapeableCompensationSalarySummary') or ''
        job = {
            'title': clean_text(item.get('title') or ''),
            'employer': employer,
            'location': clean_text(item.get('location') or ''),
            'salary': clean_text(str(salary)),
            'job_type': clean_text(item.get('employmentType') or ''),
            'posted_date': str(item.get('publishedDate') or '')[:10],
            'valid_through': '',
            'description': clean_text(item.get('descriptionPlain') or item.get('descriptionHtml') or ''),
            'apply_url': item.get('jobUrl') or item.get('applyUrl') or '',
            'extraction': 'ats',
        }
        job['sponsorship'] = sponsorship(f"{job['title']} {job['description']}")
        if job['apply_url'] and is_job_ad(job):
            out.append(job)
    return out


def workable_slug(url):
    from urllib.parse import urlparse
    parsed = urlparse(url)
    host = parsed.netloc.lower().split(':')[0]
    if host.endswith('.workable.com') and host.split('.')[0] not in ('apply', 'www', 'jobs'):
        return host.split('.')[0]
    if 'workable.com' in host:
        parts = [p for p in parsed.path.split('/') if p]
        if parts and parts[0] not in ('j', 'jobs', 'api'):
            return parts[0]
    return None


def recruitee_host(url):
    from urllib.parse import urlparse
    host = urlparse(url).netloc.lower()
    if host.endswith('.recruitee.com'):
        return host
    return None


def greenhouse_board(url):
    from urllib.parse import urlparse
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if 'greenhouse.io' not in host:
        return None
    parts = [p for p in parsed.path.split('/') if p]
    if parts:
        return parts[0]
    return None


def lever_slug(url):
    from urllib.parse import urlparse
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if 'lever.co' not in host:
        return None
    parts = [p for p in parsed.path.split('/') if p]
    if host.startswith('jobs.'):
        return parts[0] if parts else None
    return host.split('.')[0] if host.endswith('.lever.co') else (parts[0] if parts else None)


def ashby_slug(url):
    from urllib.parse import urlparse
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if 'ashbyhq.com' not in host:
        return None
    parts = [p for p in parsed.path.split('/') if p]
    if host.startswith('jobs.'):
        return parts[0] if parts else None
    return parts[0] if parts else None


def teamtailor_origin(url):
    from urllib.parse import urlparse
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host.endswith('.teamtailor.com'):
        return f"{parsed.scheme or 'https'}://{parsed.netloc}"
    return None


def classify_org(name, town, type_rating, route):
    """Return a sponsor dict or None if this register row is out of scope."""
    route = (route or '').strip()
    rating = (type_rating or '').strip()
    if route != 'Skilled Worker':
        return None
    if not rating.startswith('Worker'):
        return None
    sector = None
    for key, pattern in SECTOR_KEYWORDS.items():
        if pattern.search(name or ''):
            sector = key
            break
    if not sector:
        return None
    town_l = (town or '').strip().lower()
    priority = 0 if town_l in NEPALI_HUB_TOWNS else 1
    for pattern, _site, _careers in KNOWN_EMPLOYERS:
        if pattern.search(name or ''):
            priority = -1
            break
    return {
        'name': (name or '').strip(),
        'town': (town or '').strip(),
        'sector': sector,
        'priority': priority,
    }


def known_employer(name):
    for pattern, site, careers in KNOWN_EMPLOYERS:
        if pattern.search(name or ''):
            return {'website': site, 'careers_url': careers}
    return None


_LEGAL = re.compile(r'\b(ltd|limited|plc|llp|uk|inc|corp)\b', re.I)


def domain_candidates(org_name):
    """Free website guesses. No search API."""
    names = []
    trading = re.search(r'\b(?:t/a|trading as)\s+(.+)$', org_name or '', re.I)
    if trading:
        names.append(trading.group(1))
    names.append(org_name or '')
    slugs = []
    for name in names:
        base = _LEGAL.sub(' ', name)
        base = re.sub(r'[^A-Za-z0-9]+', ' ', base).strip().lower()
        words = [w for w in base.split() if w not in ('the', 'and', 'of')]
        if not words:
            continue
        compact = ''.join(words)
        hyphen = '-'.join(words)
        for slug in (compact, hyphen):
            if len(slug) < 3 or slug in slugs:
                continue
            slugs.append(slug)
    urls = []
    for slug in slugs[:4]:
        for host in (f'www.{slug}.co.uk', f'{slug}.co.uk', f'www.{slug}.com', f'{slug}.com'):
            urls.append(f'https://{host}/')
    # de-dupe, cap
    seen, out = set(), []
    for url in urls:
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out[:8]


def normalise_apply_url(url):
    from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
    if not url:
        return ''
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower()
    if host.startswith('www.'):
        host = host[4:]
    query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
             if not k.lower().startswith('utm_') and k.lower() not in ('gh_src', 'lever-source')]
    path = parsed.path.rstrip('/')
    return urlunparse((parsed.scheme.lower() or 'https', host, path, '', urlencode(query), ''))


def stable_id(job):
    url = normalise_apply_url(job.get('apply_url') or '')
    if url:
        basis = url
    else:
        basis = '|'.join([
            (job.get('employer') or job.get('sponsor_name') or '').lower(),
            (job.get('title') or '').lower(),
            (job.get('location') or job.get('sponsor_town') or '').lower(),
        ])
    return hashlib.sha256(basis.encode()).hexdigest()[:16]


def _norm(value):
    return re.sub(r'\s+', ' ', (value or '').lower()).strip()


def dedupe_jobs(jobs):
    """Dedupe on normalised apply URL, then employer + title + town."""
    seen_url, seen_combo, out = set(), set(), []
    for job in jobs:
        url = normalise_apply_url(job.get('apply_url') or '')
        combo = (
            _norm(job.get('employer') or job.get('sponsor_name')),
            _norm(job.get('title'))[:80],
            _norm(job.get('location') or job.get('sponsor_town')),
        )
        if url and url in seen_url:
            continue
        if combo[0] and combo[1] and combo in seen_combo:
            continue
        if url:
            seen_url.add(url)
        if combo[0] and combo[1]:
            seen_combo.add(combo)
        out.append(job)
    return out


def _parse_iso(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None


def merge_jobs(existing, fresh, checked_sponsors, now_iso, keep_days=KEEP_DAYS, max_age_days=MAX_AGE_DAYS):
    """Merge this run into the stored feed.

    A job the scraper did not look for (its sponsor was not visited) stays until
    max_age_days. A job missing from a sponsor that was scraped drops after keep_days
    from the last time it was actually seen. first_seen is preserved.
    """
    now = _parse_iso(now_iso) or datetime.now(timezone.utc)
    existing_by_id = {j['id']: j for j in existing if j.get('id')}
    fresh_by_id = {}
    for job in dedupe_jobs(fresh):
        item = dict(job)
        item['id'] = stable_id(item)
        prev = existing_by_id.get(item['id'])
        item['first_seen'] = (prev or {}).get('first_seen') or now_iso
        item['last_seen'] = now_iso
        fresh_by_id[item['id']] = item
    kept = list(fresh_by_id.values())
    checked = set(checked_sponsors)
    for jid, old in existing_by_id.items():
        if jid in fresh_by_id:
            continue
        last = _parse_iso(old.get('last_seen')) or now
        age_days = (now - last).total_seconds() / 86400
        sponsor = old.get('sponsor_name') or ''
        if sponsor in checked:
            if age_days < keep_days:
                kept.append(old)
        elif age_days < max_age_days:
            kept.append(old)
    return dedupe_jobs(kept)


def drop_dead_urls(jobs, probe, limit=40):
    """Drop jobs whose apply URL probe returns 'dead'. 'unknown' keeps the job."""
    kept = []
    checks = 0
    for job in jobs:
        if checks >= limit:
            kept.append(job)
            continue
        url = job.get('apply_url') or ''
        if not url:
            continue
        status = probe(url)
        checks += 1
        if status == 'dead':
            continue
        kept.append(job)
    return kept


def is_indexable(job):
    title = clean_text(job.get('title') or '')
    location = clean_text(job.get('location') or '')
    description = clean_text(job.get('description') or '')
    if len(title) < 3:
        return False
    if len(location) < 2 or location.lower() in ('uk', 'united kingdom', 'england', 'gb'):
        return False
    return len(description) >= 80


def _iso_date(value):
    if not value:
        return None
    text = str(value)[:10]
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', text):
        return text
    return None


def _plus_days(iso_day, days):
    base = datetime.fromisoformat(iso_day).replace(tzinfo=timezone.utc)
    return (base + timedelta(days=days)).date().isoformat()


def town_label(job):
    """Town shown on the job. Sponsor town is not used as the workplace."""
    location = clean_text(job.get('location') or '')
    if not location:
        return ''
    first = location.split(',')[0].strip()
    if first.lower() in ('uk', 'united kingdom', 'england', 'gb'):
        return ''
    return first


def slugify(value):
    text = (value or '').lower().replace('&', ' and ')
    text = re.sub(r'[^a-z0-9]+', '-', text).strip('-')
    return text[:60]


def jobposting_document(job, today=None):
    """schema.org JobPosting for Google for Jobs. directApply is always false."""
    today = today or datetime.now(timezone.utc).date().isoformat()
    pay = classify_pay(job.get('salary') or '', job.get('description') or '')
    posted = _iso_date(job.get('posted_date')) or _iso_date(job.get('first_seen')) or today
    valid = _iso_date(job.get('valid_through')) or _plus_days(_iso_date(job.get('last_seen')) or posted, KEEP_DAYS)
    locality = town_label(job) or clean_text(job.get('location') or '')
    doc = {
        '@context': 'https://schema.org/',
        '@type': 'JobPosting',
        'title': clean_text(job.get('title') or ''),
        'description': clean_text(job.get('description') or '')[:4000],
        'datePosted': posted,
        'validThrough': valid,
        'directApply': False,
        'identifier': {
            '@type': 'PropertyValue',
            'name': 'Kaam Kotha Jobs',
            'value': job.get('id') or stable_id(job),
        },
        'hiringOrganization': {
            '@type': 'Organization',
            'name': clean_text(job.get('employer') or job.get('sponsor_name') or ''),
        },
        'jobLocation': {
            '@type': 'Place',
            'address': {
                '@type': 'PostalAddress',
                'addressLocality': locality,
                'addressCountry': 'GB',
            },
        },
    }
    postcode = re.search(r'\b([A-Z]{1,2}\d[A-Z\d]?\s?\d[A-Z]{2})\b', job.get('location') or '')
    if postcode:
        doc['jobLocation']['address']['postalCode'] = postcode.group(1)
    employment = _employment_types(job.get('job_type') or '')
    if employment:
        doc['employmentType'] = employment if len(employment) > 1 else employment[0]
    if pay['tag'] in ('meets_min', 'check') and pay['hourly_min'] is not None and pay['explicit_unit']:
        unit = {'hour': 'HOUR', 'day': 'DAY', 'week': 'WEEK', 'month': 'MONTH', 'year': 'YEAR'}[pay['period']]
        # Monetary amounts in the advert's own unit, not the derived hourly figure.
        value = {'@type': 'QuantitativeValue', 'unitText': unit}
        raw = SALARY_RE.search(job.get('salary') or '') or SALARY_RE.search(job.get('description') or '')
        if raw:
            lo = _amount(raw.group(1), raw.group(2))
            hi = _amount(raw.group(3), raw.group(4)) if raw.group(3) else lo
            if hi < lo:
                lo, hi = hi, lo
            if hi != lo:
                value['minValue'] = lo
                value['maxValue'] = hi
            else:
                value['value'] = lo
        doc['baseSalary'] = {'@type': 'MonetaryAmount', 'currency': 'GBP', 'value': value}
    return doc


def _employment_types(job_type):
    text = (job_type or '').lower().replace('_', ' ').replace('-', ' ')
    found = []
    if 'full time' in text or 'fulltime' in text:
        found.append('FULL_TIME')
    if 'part time' in text or 'parttime' in text:
        found.append('PART_TIME')
    if 'contract' in text:
        found.append('CONTRACTOR')
    if 'temp' in text:
        found.append('TEMPORARY')
    return found


def passes_publish_checks(job, floor=12.71):
    """Minimum-wage and no-fee gate. Returns (ok, reason, pay)."""
    if fee_requested(job):
        return False, 'fee', classify_pay(job.get('salary') or '', job.get('description') or '', floor)
    pay = classify_pay(job.get('salary') or '', job.get('description') or '', floor)
    if pay['tag'] == 'below':
        return False, 'below', pay
    return True, '', pay
