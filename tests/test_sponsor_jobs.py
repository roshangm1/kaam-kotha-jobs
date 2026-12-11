"""Extraction, dedupe and site-build tests for the licensed-sponsor feed."""
import json, sqlite3, sys, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import sponsor_extract as sx
import fetch_sponsor_jobs as fetch
import build_site

FIX = Path(__file__).resolve().parent / "fixtures"
NOW = "2026-12-11T05:00:00+00:00"


def _job(**kwargs):
    base = {
        "title": "Healthcare Assistant",
        "employer": "Example Care Ltd",
        "location": "Slough",
        "salary": "£14 per hour",
        "job_type": "full-time",
        "description": "We are looking for a healthcare assistant to support residents with personal care. "
                       "Job description: full-time, 37 hours a week. Apply now.",
        "apply_url": "https://example-care.example/jobs/hca-slough",
        "extraction": "heuristic",
        "sponsorship": "unknown",
        "sponsor_name": "Example Care Ltd",
        "sponsor_town": "Slough",
        "sector": "care",
        "first_seen": NOW,
        "last_seen": NOW,
    }
    base.update(kwargs)
    return base


class ExtractTests(unittest.TestCase):
    def test_jsonld_job_and_sponsorship_yes(self):
        raw = (FIX / "html" / "jobposting.html").read_text()
        jobs = sx.extract_jobs_from_html(raw, "https://example-care.example/jobs/healthcare-assistant-slough", "Example Care Ltd")
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job["title"], "Healthcare Assistant")
        self.assertEqual(job["location"], "Slough, SL1 1AA")
        self.assertEqual(job["extraction"], "jsonld")
        self.assertEqual(job["sponsorship"], "yes")
        self.assertIn("14", job["salary"])
        self.assertTrue(sx.is_indexable(job))

    def test_service_page_and_blog_are_not_jobs(self):
        service = (FIX / "html" / "service_page.html").read_text()
        blog = (FIX / "html" / "blog_page.html").read_text()
        self.assertEqual(sx.extract_jobs_from_html(service, "https://www.rollinghearts.co.uk/home-care-ealing", "Rolling Hearts"), [])
        self.assertEqual(sx.extract_jobs_from_html(blog, "https://hartfordcare.co.uk/a-day-in-the-life-of-a-carer/", "Hartford Care"), [])

    def test_heuristic_real_job(self):
        raw = (FIX / "html" / "real_job.html").read_text()
        jobs = sx.extract_jobs_from_html(raw, "https://ultimacare.co.uk/careers/live-in-carer-folkestone", "Ultima Care")
        self.assertEqual(len(jobs), 1)
        self.assertIn("Folkestone", jobs[0]["title"])
        self.assertEqual(jobs[0]["sponsorship"], "unknown")
        self.assertIn("850", jobs[0]["salary"])

    def test_sponsorship_only_explicit_wording(self):
        self.assertEqual(sx.sponsorship("Visa sponsorship is available for the right candidate."), "yes")
        self.assertEqual(sx.sponsorship("We are unable to offer visa sponsorship."), "no")
        self.assertEqual(sx.sponsorship("We are a licensed sponsor on the Home Office register."), "unknown")
        self.assertEqual(sx.sponsorship("Sponsor a place on our charity day."), "unknown")

    def test_aggregator_url_dropped(self):
        job = _job(apply_url="https://www.indeed.co.uk/viewjob?jk=abc", extraction="jsonld")
        self.assertFalse(sx.is_job_ad(job))

    def test_pay_floor_and_fees(self):
        self.assertEqual(sx.classify_pay("£14.00 to £17.00 per hour")["tag"], "meets_min")
        self.assertEqual(sx.classify_pay("£12.21 to 13 per hour")["tag"], "check")
        self.assertEqual(sx.classify_pay("£10 per hour")["tag"], "below")
        week = sx.classify_pay("£850.00 to £1100.00 per week")
        self.assertEqual(week["tag"], "meets_min")
        self.assertEqual(week["period"], "week")
        self.assertEqual(sx.classify_pay("GBP 31000 per year")["tag"], "meets_min")
        self.assertEqual(sx.classify_pay("£28/hr")["tag"], "meets_min")
        self.assertEqual(sx.classify_pay("", "no figure here")["tag"], "unknown")
        self.assertFalse(sx.passes_publish_checks(_job(salary="£10 per hour", description="£10 per hour. Apply now. " + "care " * 30))[0])
        fee = _job(description="Send a registration fee of £200 before we interview you. " + "care work " * 20)
        self.assertEqual(sx.passes_publish_checks(fee)[1], "fee")
        self.assertTrue(sx.passes_publish_checks(_job(description="No registration fee. We are looking for a carer. Apply now. " + "personal care " * 10))[0])

    def test_register_filter_and_domains(self):
        sponsors = fetch.read_sponsors((FIX / "register_sample.csv").read_bytes())
        names = {s["name"] for s in sponsors}
        self.assertIn("Rolling Hearts Care Ltd", names)
        self.assertIn("Barchester Healthcare Homes Limited", names)
        self.assertNotIn("Random IT Consulting Ltd", names)
        self.assertNotIn("Seasonal Berries Ltd", names)
        slough = next(s for s in sponsors if s["name"].startswith("Rolling"))
        self.assertEqual(slough["priority"], 0)
        self.assertEqual(slough["sector"], "care")
        barchester = next(s for s in sponsors if "Barchester" in s["name"])
        self.assertEqual(barchester["priority"], -1)
        guesses = sx.domain_candidates("PT Southern Services T/A Ultima Care")
        self.assertTrue(any("ultimacare.co.uk" in url for url in guesses))
        self.assertEqual(sx.known_employer("Care UK Care Services Ltd")["website"], "https://www.careuk.com/")

    def test_ats_adapters(self):
        self.assertEqual(sx.workable_slug("https://apply.workable.com/acme-care/j/ABC123"), "acme-care")
        jobs = sx.jobs_from_workable({
            "jobs": [
                {"title": "Care Assistant", "url": "https://apply.workable.com/acme-care/j/ABC", "location": {"city": "Slough"}, "employment_type": "full_time"},
                {"title": "Finance Director", "url": "https://apply.workable.com/acme-care/j/XYZ", "description": "x" * 200},
            ]
        }, "Acme Care")
        self.assertEqual([j["title"] for j in jobs], ["Care Assistant"])
        self.assertEqual(sx.recruitee_host("https://acme.recruitee.com/o/care-assistant"), "acme.recruitee.com")
        offers = sx.jobs_from_recruitee({
            "offers": [{"title": "Chef", "careers_url": "https://acme.recruitee.com/o/chef", "city": "Reading", "description": "We are hiring a chef."}]
        }, "Acme")
        self.assertEqual(offers[0]["location"], "Reading")

    def test_register_csv_link_parser(self):
        html = '<a href="https://assets.publishing.service.gov.uk/media/abc/SP_-_Worker_register.csv">csv</a>'
        self.assertTrue(fetch.register_csv_url(html).endswith(".csv"))

    def test_merge_dedupe_and_expiry(self):
        first = _job(apply_url="https://www.example.co.uk/jobs/hca?utm_source=google")
        second = _job(apply_url="https://example.co.uk/jobs/hca", title="Healthcare Assistant ")
        deduped = sx.dedupe_jobs([first, second])
        self.assertEqual(len(deduped), 1)
        fresh = [_job()]
        existing = [{**_job(), "id": sx.stable_id(_job()), "first_seen": "2026-12-01T00:00:00+00:00", "last_seen": "2026-12-01T00:00:00+00:00"}]
        merged = sx.merge_jobs(existing, fresh, ["Example Care Ltd"], NOW)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["first_seen"], "2026-12-01T00:00:00+00:00")
        self.assertEqual(merged[0]["last_seen"], NOW)
        stale = {**_job(title="Cleaner", apply_url="https://example.co.uk/jobs/cleaner"), "sponsor_name": "Example Care Ltd",
                 "id": "stale", "last_seen": "2026-11-01T00:00:00+00:00", "first_seen": "2026-11-01T00:00:00+00:00"}
        recent_miss = {**stale, "id": "recent", "title": "Porter", "apply_url": "https://example.co.uk/jobs/porter",
                       "last_seen": "2026-12-09T00:00:00+00:00"}
        unchecked = {**stale, "id": "other", "sponsor_name": "Other Ltd", "title": "Chef",
                     "apply_url": "https://other.example/jobs/chef", "last_seen": "2026-12-01T00:00:00+00:00"}
        ancient = {**unchecked, "id": "ancient", "title": "Driver", "apply_url": "https://other.example/jobs/driver",
                   "last_seen": "2026-10-01T00:00:00+00:00"}
        kept = sx.merge_jobs([stale, recent_miss, unchecked, ancient], [], ["Example Care Ltd"], NOW)
        ids = {j["id"] for j in kept}
        self.assertNotIn("stale", ids)
        self.assertIn("recent", ids)
        self.assertIn("other", ids)
        self.assertNotIn("ancient", ids)
        dead = sx.drop_dead_urls([_job(), _job(apply_url="https://example.co.uk/gone", title="Cook")],
                                 lambda url: "dead" if url.endswith("/gone") else "ok")
        self.assertEqual(len(dead), 1)


class BuildTests(unittest.TestCase):
    def _db(self, path):
        con = sqlite3.connect(path)
        con.executescript("""
        CREATE TABLE jobs (
          id TEXT PRIMARY KEY, country TEXT, title TEXT, company TEXT, location TEXT,
          industry TEXT, industries TEXT, area TEXT, areas TEXT,
          salary_min REAL, salary_max REAL, salary_is_predicted INTEGER,
          pay_period TEXT, hourly_min REAL, hourly_max REAL, pay_tag TEXT,
          contract_time TEXT, contract_type TEXT, student_friendly INTEGER,
          description TEXT, category TEXT, created TEXT, redirect_url TEXT,
          first_seen TEXT, last_seen TEXT);
        """)
        con.execute(
            "INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("adz1", "gb", "Kitchen Porter", "Adzuna Cafe", "Reading", "hospitality", "hospitality",
             "reading", "reading", 13, 14, 0, "hour", 13, 14, "meets_min", "full_time", None, 0,
             "Wash pots in a busy kitchen.", "Hospitality", "2026-12-01T00:00:00Z",
             "https://www.adzuna.co.uk/land/ad/1", NOW, NOW))
        con.commit()
        con.close()

    def test_build_from_sample_and_filters(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._db(tmp / "jobs.sqlite")
            sample = json.loads((FIX / "sponsor_jobs_sample.json").read_text())
            sample["jobs"].extend([
                _job(title="Care Assistant", location="Slough", salary="£13.50 per hour",
                     apply_url="https://example.co.uk/jobs/slough-1", description="We are looking for a care assistant in Slough. Apply now. " + "personal care " * 20,
                     sponsorship="yes", employer="Slough Care Co", sponsor_name="Slough Care Co"),
                _job(title="Senior Carer", location="Slough", salary="£15 per hour",
                     apply_url="https://example.co.uk/jobs/slough-2", description="Senior carer role in Slough, full-time. Job description covers medication and shifts. " + "care " * 20,
                     employer="Slough Care Co", sponsor_name="Slough Care Co"),
                _job(title="Support Worker", location="Slough", salary="£14 per hour",
                     apply_url="https://example.co.uk/jobs/slough-3", description="Support worker in Slough. We are hiring. Apply now for this full-time role. " + "support " * 20,
                     employer="Another Slough Care", sponsor_name="Another Slough Care"),
                _job(title="Care Assistant", location="Reading", salary="£14 per hour",
                     apply_url="https://example.co.uk/jobs/reading-1", description="Care assistant in Reading. Apply now. " + "care " * 30,
                     employer="Reading Care", sponsor_name="Reading Care"),
                _job(title="Care Assistant", location="Reading", salary="£14 per hour",
                     apply_url="https://example.co.uk/jobs/reading-2", description="Second care assistant in Reading. Apply now. " + "care " * 30,
                     employer="Reading Care", sponsor_name="Reading Care"),
                _job(title="Cleaner", location="Slough", salary="£10 per hour", sector="cleaning",
                     apply_url="https://example.co.uk/jobs/cheap", description="Cleaner at £10 per hour. Apply now. " + "cleaning " * 20),
                _job(title="Carer", location="Slough", salary="£14 per hour",
                     apply_url="https://example.co.uk/jobs/fee", description="Pay a registration fee of £300 to be considered. " + "care " * 20),
                _job(title="Carer", location="", salary="£14 per hour",
                     apply_url="https://example.co.uk/jobs/thin", description="Short advert."),
            ])
            sponsor_path = tmp / "sponsor_jobs.json"
            sponsor_path.write_text(json.dumps(sample))
            site = tmp / "site"
            site.mkdir()
            meta = build_site.build(tmp / "jobs.sqlite", sponsor_path, site, rewrite_sources=False)

            adzuna = (site / "jobs" / "adz1.html").read_text()
            self.assertIn('noindex', adzuna)
            self.assertNotIn("JobPosting", adzuna)
            self.assertIn("Jobs by", adzuna)

            cards = json.loads((site / "data" / "jobs.json").read_text())
            sponsor_cards = [j for j in cards["jobs"] if j.get("src") == "sponsor"]
            adzuna_cards = [j for j in cards["jobs"] if not j.get("src")]
            self.assertEqual(len(adzuna_cards), 1)
            self.assertNotIn("src", adzuna_cards[0])
            self.assertTrue(all(j["u"] != "https://example.co.uk/jobs/cheap" for j in sponsor_cards))
            self.assertTrue(all("registration fee" not in j["d"] for j in sponsor_cards))
            yes = [j for j in sponsor_cards if j["sp"] == "yes"]
            self.assertTrue(yes)
            self.assertTrue(all(j.get("sp") != "yes" or j.get("src") == "sponsor" for j in cards["jobs"]))

            indexable = list((site / "jobs" / "s").glob("*.html"))
            self.assertGreaterEqual(len(indexable), 3)
            page = indexable[0].read_text()
            self.assertIn("JobPosting", page)
            self.assertIn("Apply on employer site", page)
            self.assertNotIn("noindex", page)
            ld = json.loads(page.split('application/ld+json">')[1].split("</script>")[0])
            for key in ("title", "description", "datePosted", "validThrough", "hiringOrganization", "jobLocation"):
                self.assertIn(key, ld)
            self.assertIs(ld["directApply"], False)
            self.assertEqual(ld["hiringOrganization"]["@type"], "Organization")
            self.assertEqual(ld["jobLocation"]["address"]["addressCountry"], "GB")
            self.assertTrue(ld["jobLocation"]["address"]["addressLocality"])
            salaries = []
            for path in indexable:
                raw = path.read_text()
                doc = json.loads(raw.split('application/ld+json">')[1].split("</script>")[0])
                self.assertIs(doc["directApply"], False)
                self.assertTrue(doc["description"])
                self.assertTrue(doc["hiringOrganization"]["name"])
                if "baseSalary" in doc:
                    salaries.append(doc["baseSalary"])
                    self.assertEqual(doc["baseSalary"]["currency"], "GBP")
                    value = doc["baseSalary"]["value"]
                    self.assertIn(value["unitText"], ("HOUR", "DAY", "WEEK", "MONTH", "YEAR"))
                    self.assertTrue("value" in value or "minValue" in value)
            self.assertTrue(salaries)

            self.assertTrue((site / "sponsored-jobs" / "index.html").is_file())
            self.assertTrue((site / "sponsored-jobs" / "care" / "index.html").is_file())
            self.assertTrue((site / "sponsored-jobs" / "care" / "slough" / "index.html").is_file())
            self.assertFalse((site / "sponsored-jobs" / "care" / "reading").exists())
            slough = (site / "sponsored-jobs" / "care" / "slough" / "index.html").read_text()
            self.assertIn("Confirm that with the employer", slough)
            self.assertIn("licensed sponsor", slough.lower())

            paths = json.loads((site / "data" / "sitemap-paths.json").read_text())["paths"]
            locs = [p["loc"] if isinstance(p, dict) else p for p in paths]
            self.assertIn("/", locs)
            self.assertIn("/sponsored-jobs", locs)
            self.assertIn("/sponsored-jobs/care", locs)
            self.assertIn("/sponsored-jobs/care/slough", locs)
            self.assertNotIn("/sponsored-jobs/care/reading", locs)
            self.assertTrue(any(loc.startswith("/jobs/s/") for loc in locs))
            self.assertNotIn("/jobs/adz1", locs)
            self.assertGreater(meta["sponsor_indexable"], 0)
            self.assertGreater(meta["hidden_below_min"], 0)

    def test_build_without_sponsor_file(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._db(tmp / "jobs.sqlite")
            site = tmp / "site"
            site.mkdir()
            build_site.build(tmp / "jobs.sqlite", tmp / "missing.json", site, rewrite_sources=False)
            self.assertTrue((site / "jobs" / "adz1.html").is_file())
            self.assertTrue((site / "sponsored-jobs" / "index.html").is_file())
            text = (site / "sponsored-jobs" / "index.html").read_text()
            self.assertIn("noindex", text)
            data = json.loads((site / "data" / "jobs.json").read_text())
            self.assertEqual(len(data["jobs"]), 1)


class WorkflowTests(unittest.TestCase):
    def test_actions_runs_firecrawl_before_build(self):
        text = (ROOT / ".github" / "workflows" / "refresh-jobs.yml").read_text()
        self.assertIn("firecrawl-local serve --host 127.0.0.1 --port 3002", text)
        self.assertIn("FIRECRAWL_CLOUD", text)
        self.assertIn("fetch_sponsor_jobs.py", text)
        self.assertIn("sponsor_jobs.json", text)
        self.assertLess(text.index("fetch_sponsor_jobs.py"), text.index("build_site.py"))
        self.assertLess(text.index("fetch_sponsor_jobs.py"), text.index("fetch_jobs.py"))
        self.assertIn("continue-on-error: true", text)
        robots = (ROOT / "site" / "robots.txt").read_text()
        self.assertIn("Sitemap: https://jobs.kaamkotha.com/sitemap.xml", robots)
        worker = (ROOT / "site" / "_worker.js").read_text()
        self.assertIn("/jobs/s/", worker)
        self.assertIn("sitemap-paths.json", worker)


if __name__ == "__main__":
    unittest.main()
