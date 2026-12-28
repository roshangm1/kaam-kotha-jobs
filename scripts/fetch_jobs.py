"""Fetch Kaam Kotha jobs from Adzuna and LinkedIn (via Treg) into SQLite.

Usage: python scripts/fetch_jobs.py [--max-calls N] [--treg-max-calls N] [--countries gb,au]
Credentials: ADZUNA_APP_ID, ADZUNA_APP_KEY and optional TREG_TOKEN from the environment.
"""
import argparse, datetime, json, re, sqlite3, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from adzuna_client import search, AdzunaError
from treg_linkedin_client import search_jobs as treg_search_jobs, token as treg_token
from treg_linkedin_client import TregError, TregQuotaError

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "config.json").read_text())
DB = ROOT / "data" / "jobs.sqlite"
RAW = ROOT / "data" / "raw"

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,            -- Adzuna id, or li_<LinkedIn id>
  country TEXT, title TEXT, company TEXT, location TEXT,
  industry TEXT,                  -- primary industry slug (first query that found it)
  industries TEXT,                -- comma list of all matching industry slugs
  area TEXT,                      -- primary area slug
  areas TEXT,                     -- comma list of all matching area slugs
  salary_min REAL, salary_max REAL, salary_is_predicted INTEGER,
  pay_period TEXT,                -- hour | day | year | unknown
  hourly_min REAL, hourly_max REAL,
  pay_tag TEXT,                   -- meets_min | check | below | unknown
  contract_time TEXT, contract_type TEXT, student_friendly INTEGER,
  description TEXT, category TEXT, created TEXT, redirect_url TEXT,
  first_seen TEXT, last_seen TEXT
);
CREATE TABLE IF NOT EXISTS fetch_runs (
  run_at TEXT, country TEXT, industry TEXT, area TEXT, status TEXT,
  returned INTEGER, new_jobs INTEGER, total_available INTEGER
);
"""

HOURLY_TEXT_RE = re.compile(
    r"(?:£|\$|A\$|AUD\s?)\s?(\d{1,2}(?:\.\d{1,2})?)\s*(?:-|–|to)?\s*(?:(?:£|\$|A\$)?\s?(\d{1,2}(?:\.\d{1,2})?))?\s*"
    r"(?:per hour|p/?h\b|/\s?hr\b|/\s?hour|an hour|ph\b|hourly)", re.I)
PART_TIME_RE = re.compile(r"\b(part[ -]?time|casual|weekend|evening|flexible hours|zero hours|pro[ -]?rata)\b", re.I)


def _tag(country, hmin, hmax, lenient_hmin=None):
    floor = CFG["min_wage_hourly"][country]
    if hmin > 4 * floor:  # implausible for these roles -> data error, do not show a badge
        return "unknown"
    if hmin >= floor - 0.005:
        return "meets_min"
    if hmax >= floor - 0.005 or (lenient_hmin is not None and lenient_hmin >= floor - 0.005):
        return "check"
    return "below"


def classify_pay(country, smin, smax, predicted, text, part_time):
    """Return (period, hourly_min, hourly_max, tag).

    Adzuna mixes hourly, daily and annual figures in salary_min/max, so the period is
    inferred from magnitude. Rules (deliberately cautious, never accuse an employer on a guess):
      * Adzuna-predicted salaries and placeholders (< 3) are treated as unknown.
      * Annual -> hourly uses standard full-time hours (40 h, Adzuna's annualisation convention) for 'meets_min';
        a job is only 'below' if it is still below at 35 h/week and is not part-time/pro-rata
        (part-time annual figures are often pro-rata, so those become 'check').
      * 1,000-9,999 (weekly/monthly ambiguity) -> unknown.
      * If no usable salary field, try an explicit hourly rate in the text ("£12.50 per hour").
    """
    m = HOURLY_TEXT_RE.search(text or "")
    if m:  # an explicit hourly rate in the advert beats Adzuna's annualised figure
        lo = float(m.group(1)); hi = max(lo, float(m.group(2) or lo))
        if 3 <= lo < 100:
            return "hour", lo, hi, _tag(country, lo, hi)
    vals = [v for v in (smin, smax) if v is not None and v >= 3]
    if vals and not predicted:
        lo, hi = min(vals), max(vals)
        hours = CFG["full_time_hours"][country]
        if hi < 100:
            return "hour", lo, hi, _tag(country, lo, hi)
        if hi < 1000:
            day = hours / 5
            return "day", round(lo / day, 2), round(hi / day, 2), _tag(country, lo / day, hi / day)
        if hi >= 10000:
            hmin, hmax = round(lo / (52 * hours), 2), round(hi / (52 * hours), 2)
            tag = _tag(country, hmin, hmax, lenient_hmin=lo / (52 * 35))
            if tag == "below" and part_time:
                tag = "check"
            if tag == "unknown":
                return "unknown", None, None, "unknown"
            return "year", hmin, hmax, tag
    return "unknown", None, None, "unknown"


TITLE_RE = {k: re.compile(v, re.I) for k, v in {
    "care": r"\b(care|carer|caring|support worker|hca|healthcare assistant|health care assistant|ain|pca|nursing assistant|disability|aged care|personal care|domiciliary|residential)\b",
    "hospitality": r"\b(chef|cook|kitchen|porter|barista|waiter|waitress|waiting|bartender|bar staff|front of house|foh|food|restaurant|cafe|café|catering|crew member|server|dishwasher)\b",
    "retail": r"\b(retail|customer assistant|sales assistant|store|shop|supermarket|cashier|checkout|team member|colleague|grocery|merchandis|night fill)",
    "cleaning": r"\b(clean|cleaner|cleaning|housekeep|janitor|domestic)",
    "warehouse": r"\b(warehouse|picker|packer|pick|pack|forklift|storeperson|storeman|operative|despatch|dispatch|loader|logistics assistant|production)",
    "security": r"\b(security|sia|door supervisor|cctv|guard|crowd control|patrol|concierge)",
    "delivery": r"\b(driver|courier|delivery|rider|van|multi[- ]?drop)",
    "hotels": r"\b(hotel|room attendant|housekeep|receptionist|night porter|concierge|guest services|front desk|night auditor)",
}.items()}
APPRENTICE_RE = re.compile(r"\b(apprentice|apprenticeship|trainee|under 21|16-17|school leaver)\b", re.I)
EXCLUDE_RE = re.compile(r"\b(architect|cyber|it support|manager|director|head of|consultant|engineer|registrar|analyst|executive|accountant|payroll|developer|lawyer|solicitor|surveyor|psychologist|physiotherapist|occupational therapist|nurse practitioner|doctor|gp|dentist|pharmacist|teacher|lecturer|coordinator|co-ordinator|specialist nurse|scientist|officer manager)\b", re.I)


def relevant_industry(title, queried):
    """Keep only entry-level roles whose *title* fits one of our industries.
    Prefer the industry we queried; otherwise reassign to the first matching one."""
    if EXCLUDE_RE.search(title):
        return None
    if TITLE_RE[queried].search(title):
        return queried
    for k, rx in TITLE_RE.items():
        if rx.search(title):
            return k
    return None


def upsert(con, country, ind, area, r, now):
    jid = str(r["id"])
    smin, smax = r.get("salary_min"), r.get("salary_max")
    predicted = str(r.get("salary_is_predicted", "0")) == "1"
    desc = r.get("description", "")
    title = r.get("title", "")
    ind = relevant_industry(title, ind)
    if ind is None:
        return None  # not an entry-level role in our target industries
    student = 1 if (r.get("contract_time") == "part_time" or PART_TIME_RE.search(desc + " " + title)) else 0
    period, hmin, hmax, tag = classify_pay(country, smin, smax, predicted, title + " " + desc, bool(student))
    if tag == "unknown":
        period, hmin, hmax = "unknown", None, None
    if tag == "below" and APPRENTICE_RE.search(title):
        tag = "check"  # apprentice / under-21 rates can lawfully be lower
    row = con.execute("SELECT industries, areas FROM jobs WHERE id=?", (jid,)).fetchone()
    if row:
        inds = set(row[0].split(",")) | {ind}
        areas = set(row[1].split(",")) | {area}
        con.execute("UPDATE jobs SET industries=?, areas=?, last_seen=? WHERE id=?",
                    (",".join(sorted(inds)), ",".join(sorted(areas)), now, jid))
        return False
    con.execute("""INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
        jid, country, r.get("title", "").strip(), (r.get("company") or {}).get("display_name", ""),
        (r.get("location") or {}).get("display_name", ""), ind, ind, area, area,
        smin, smax, int(predicted), period, hmin, hmax, tag,
        r.get("contract_time"), r.get("contract_type"), student, desc,
        (r.get("category") or {}).get("label", ""), r.get("created"), r.get("redirect_url"), now, now))
    return True


COUNTRY_LOCATION = {"gb": "United Kingdom", "au": "Australia"}


def is_linkedin_id(jid):
    return str(jid or "").startswith("li_")


def linkedin_job_id(raw_id):
    s = str(raw_id or "").strip()
    if not s:
        return ""
    return s if s.startswith("li_") else f"li_{s}"


def norm_text(value):
    return re.sub(r"\W+", " ", (value or "").lower()).strip()


def role_key(country, company, title):
    """Dedupe key: same country + employer + title is treated as one role."""
    return (country or "", norm_text(company), norm_text(title))


def adzuna_role_keys(con):
    keys = set()
    for country, company, title in con.execute(
            "SELECT country, company, title FROM jobs WHERE id NOT LIKE 'li_%'"):
        keys.add(role_key(country, company, title))
    return keys


def drop_linkedin_adzuna_duplicates(con):
    """Keep the Adzuna row (it has salary/description) when LinkedIn lists the same role."""
    keys = adzuna_role_keys(con)
    dropped = 0
    for jid, country, company, title in con.execute(
            "SELECT id, country, company, title FROM jobs WHERE id LIKE 'li_%'"):
        if role_key(country, company, title) in keys:
            con.execute("DELETE FROM jobs WHERE id=?", (jid,))
            dropped += 1
    return dropped


def linkedin_search_query(ind, country):
    words = ((ind.get("what_or") or {}).get(country) or ind.get("slug") or "").split()
    return " ".join(words[:4]) or ind.get("slug") or "jobs"


def linkedin_location(country, area):
    place = (area.get("where") or area.get("name") or "").strip()
    nation = COUNTRY_LOCATION.get(country, "")
    if place and nation and nation.lower() not in place.lower():
        return f"{place}, {nation}"
    return place or nation


def unwrap_linkedin_payload(payload):
    """Return the elements list from a Harvest/Treg JSON body."""
    if not isinstance(payload, dict):
        return []
    if isinstance(payload.get("elements"), list):
        return payload["elements"]
    for key in ("result", "data", "output", "body"):
        inner = payload.get(key)
        if isinstance(inner, dict) and isinstance(inner.get("elements"), list):
            return inner["elements"]
        if isinstance(inner, list):
            return inner
    if isinstance(payload.get("element"), dict):
        return [payload["element"]]
    return []


def parse_linkedin_element(el):
    """Normalise one Harvest LinkedIn job into the fields upsert_linkedin expects."""
    if not isinstance(el, dict):
        return None
    raw_id = el.get("id")
    title = (el.get("title") or "").strip()
    if not raw_id or not title:
        return None
    company = el.get("company") if isinstance(el.get("company"), dict) else {}
    location = el.get("location") if isinstance(el.get("location"), dict) else {}
    url = (el.get("url") or "").strip()
    if not url:
        url = f"https://www.linkedin.com/jobs/view/{raw_id}"
    posted = el.get("postedDate") or el.get("posted_date") or ""
    return {
        "id": linkedin_job_id(raw_id),
        "title": title,
        "company": (company.get("name") or "").strip(),
        "location": (location.get("linkedinText") or location.get("text") or "").strip(),
        "url": url,
        "posted": posted,
        "easy_apply": bool(el.get("easyApply")),
        "company_linkedin": (company.get("linkedinUrl") or "").strip(),
    }


def upsert_linkedin(con, country, ind, area, parsed, now, adzuna_keys=None):
    """Insert or refresh a LinkedIn job. Returns True if new, False if updated, None if dropped."""
    if not parsed:
        return None
    title = parsed["title"]
    matched = relevant_industry(title, ind)
    if matched is None:
        return None
    company = parsed.get("company") or ""
    if adzuna_keys is None:
        adzuna_keys = adzuna_role_keys(con)
    if role_key(country, company, title) in adzuna_keys:
        return None  # Adzuna already has this role, with salary/description
    jid = parsed["id"]
    student = 1 if PART_TIME_RE.search(title) else 0
    period, hmin, hmax, tag = classify_pay(country, None, None, False, title, bool(student))
    if tag == "unknown":
        period, hmin, hmax = "unknown", None, None
    if tag == "below" and APPRENTICE_RE.search(title):
        tag = "check"
    desc = ""
    created = parsed.get("posted") or now
    row = con.execute("SELECT industries, areas FROM jobs WHERE id=?", (jid,)).fetchone()
    if row:
        inds = set((row[0] or "").split(",")) | {matched}
        areas = set((row[1] or "").split(",")) | {area}
        con.execute("UPDATE jobs SET industries=?, areas=?, last_seen=? WHERE id=?",
                    (",".join(sorted(x for x in inds if x)), ",".join(sorted(x for x in areas if x)), now, jid))
        return False
    con.execute("""INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
        jid, country, title, company, parsed.get("location") or "", matched, matched, area, area,
        None, None, 0, period, hmin, hmax, tag,
        None, "easy_apply" if parsed.get("easy_apply") else None, student, desc,
        "LinkedIn", created, parsed.get("url"), now, now))
    return True


def fetch_linkedin(con, countries, max_calls, now, from_cache=False):
    """Fetch LinkedIn jobs. Missing token or quota errors skip cleanly. Returns call count."""
    if not from_cache and not treg_token():
        print("Warning: TREG_TOKEN is not set; skipping LinkedIn jobs")
        return 0
    calls = 0
    adzuna_keys = adzuna_role_keys(con)
    stopped = False
    for country in countries:
        if country not in CFG["areas"]:
            print(f"Warning: unknown country {country}; skipping")
            continue
        for area in CFG["areas"][country]:
            for ind in CFG["industries"]:
                if stopped:
                    break
                if calls >= max_calls:
                    print(f"Stopping LinkedIn fetch: reached --treg-max-calls {max_calls}")
                    stopped = True
                    break
                label = f"{ind['slug']}@{area['slug']}"
                raw = RAW / f"li_{country}_{label.replace('@', '_')}.json"
                if from_cache:
                    if not raw.exists():
                        continue
                    d = json.loads(raw.read_text())
                else:
                    query = linkedin_search_query(ind, country)
                    location = linkedin_location(country, area)
                    try:
                        d = treg_search_jobs(query, location, page=1, country=country, label=label)
                    except TregQuotaError as e:
                        calls += 1
                        print(f"Warning: Treg quota/rate-limit ({e}); skipping remaining LinkedIn calls")
                        con.execute("INSERT INTO fetch_runs VALUES (?,?,?,?,?,?,?,?)",
                                    (now, country, ind["slug"], area["slug"], f"treg-quota: {e}", 0, 0, 0))
                        stopped = True
                        break
                    except TregError as e:
                        calls += 1
                        print(f"Warning: LinkedIn [{country}] {label}: {e}")
                        con.execute("INSERT INTO fetch_runs VALUES (?,?,?,?,?,?,?,?)",
                                    (now, country, ind["slug"], area["slug"], f"treg-error: {e}", 0, 0, 0))
                        continue
                    calls += 1
                    raw.write_text(json.dumps(d))
                elements = unwrap_linkedin_payload(d)
                parsed = [parse_linkedin_element(el) for el in elements]
                outs = [upsert_linkedin(con, country, ind["slug"], area["slug"], p, now, adzuna_keys)
                        for p in parsed]
                new = sum(1 for o in outs if o)
                dropped = sum(1 for o in outs if o is None)
                status = "cached" if from_cache else "ok"
                if not from_cache:
                    con.execute("INSERT INTO fetch_runs VALUES (?,?,?,?,?,?,?,?)",
                                (now, country, ind["slug"], area["slug"], f"linkedin:{status}",
                                 len(elements), new, len(elements)))
                src = "cached" if from_cache else "returned"
                print(f"[li {country}] {label}: {len(elements)} {src}, {new} new, {dropped} filtered or duplicate")
                con.commit()
            if stopped:
                break
        if stopped:
            break
    dropped = drop_linkedin_adzuna_duplicates(con)
    if dropped:
        print(f"Dropped {dropped} LinkedIn jobs already listed on Adzuna")
    con.commit()
    return calls


def fetch_adzuna(con, countries, max_calls, now, from_cache=False):
    calls = 0
    stopped = False
    for country in countries:
        if country not in CFG["areas"]:
            print(f"Warning: unknown country {country}; skipping")
            continue
        for area in CFG["areas"][country]:
            for ind in CFG["industries"]:
                if calls >= max_calls:
                    print(f"Stopping: reached --max-calls {max_calls}")
                    stopped = True
                    break
                label = f"{ind['slug']}@{area['slug']}"
                raw = RAW / f"{country}_{label.replace('@', '_')}.json"
                if from_cache:
                    if not raw.exists():
                        continue
                    d = json.loads(raw.read_text())
                    res = d.get("results", [])
                    outs = [upsert(con, country, ind["slug"], area["slug"], r, now) for r in res]
                    new = sum(1 for o in outs if o); dropped = sum(1 for o in outs if o is None)
                    print(f"[{country}] {label}: {len(res)} cached, {new} new, {dropped} filtered out as off-target")
                    continue
                try:
                    d = search(country, ind["what_or"][country], area["where"], area["distance_km"],
                               results_per_page=CFG["results_per_page"], max_days_old=CFG["max_days_old"], label=label)
                except AdzunaError as e:
                    calls += 1
                    print(f"[{country}] {label}: ERROR {e}")
                    con.execute("INSERT INTO fetch_runs VALUES (?,?,?,?,?,?,?,?)", (now, country, ind["slug"], area["slug"], f"error: {e}", 0, 0, 0))
                    if "HTTP 401" in str(e) or "HTTP 403" in str(e) or "HTTP 429" in str(e):
                        con.commit(); sys.exit(1)
                    continue
                calls += 1
                raw.write_text(json.dumps(d))
                res = d.get("results", [])
                outs = [upsert(con, country, ind["slug"], area["slug"], r, now) for r in res]
                new = sum(1 for o in outs if o)
                con.execute("INSERT INTO fetch_runs VALUES (?,?,?,?,?,?,?,?)", (now, country, ind["slug"], area["slug"], "ok", len(res), new, d.get("count", 0)))
                print(f"[{country}] {label}: {len(res)} returned, {new} new (of {d.get('count')} available)")
                con.commit()
            if stopped:
                break
        if stopped:
            break
    return calls


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-calls", type=int, default=70,
                    help="hard stop for Adzuna API calls")
    ap.add_argument("--treg-max-calls", type=int, default=32,
                    help="hard stop for Treg LinkedIn calls (default 32, under the 50/hour free cap)")
    ap.add_argument("--countries", default="gb,au")
    ap.add_argument("--from-cache", action="store_true",
                    help="rebuild the DB from data/raw/*.json without calling the API")
    ap.add_argument("--skip-adzuna", action="store_true")
    ap.add_argument("--skip-linkedin", action="store_true")
    args = ap.parse_args()
    DB.parent.mkdir(exist_ok=True)
    RAW.mkdir(exist_ok=True)
    con = sqlite3.connect(DB)
    con.executescript(SCHEMA)
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    countries = [c.strip() for c in args.countries.split(",") if c.strip()]
    adzuna_calls = 0 if args.skip_adzuna else fetch_adzuna(
        con, countries, args.max_calls, now, from_cache=args.from_cache)
    treg_calls = 0 if args.skip_linkedin else fetch_linkedin(
        con, countries, args.treg_max_calls, now, from_cache=args.from_cache)
    # expire anything not seen for 7 days or older than 35 days
    con.execute("DELETE FROM jobs WHERE last_seen < datetime('now','-7 days') OR created < datetime('now','-35 days')")
    con.commit()
    print(f"Done. Adzuna calls this run: {adzuna_calls}. Treg calls this run: {treg_calls}")


if __name__ == "__main__":
    main()
