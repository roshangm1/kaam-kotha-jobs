"""LinkedIn (Treg) parsing, filtering, dedupe, quota skips, and site rendering."""
import json, os, sqlite3, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import fetch_jobs
import treg_linkedin_client as treg
import build_site

FIX = Path(__file__).resolve().parent / "fixtures"
NOW = "2026-12-22T05:00:00+00:00"
SAMPLE = json.loads((FIX / "linkedin_jobs_sample.json").read_text())


def _con():
    con = sqlite3.connect(":memory:")
    con.executescript(fetch_jobs.SCHEMA)
    return con


def _insert_adzuna(con, **kwargs):
    row = {
        "id": "adz1", "country": "gb", "title": "Kitchen Porter", "company": "Adzuna Cafe",
        "location": "Reading", "industry": "hospitality", "industries": "hospitality",
        "area": "reading", "areas": "reading", "salary_min": 13, "salary_max": 14,
        "salary_is_predicted": 0, "pay_period": "hour", "hourly_min": 13, "hourly_max": 14,
        "pay_tag": "meets_min", "contract_time": "full_time", "contract_type": None,
        "student_friendly": 0, "description": "Wash pots in a busy kitchen.",
        "category": "Hospitality", "created": "2026-12-01T00:00:00Z",
        "redirect_url": "https://www.adzuna.co.uk/land/ad/1",
        "first_seen": NOW, "last_seen": NOW,
    }
    row.update(kwargs)
    con.execute(
        "INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        tuple(row[k] for k in (
            "id", "country", "title", "company", "location", "industry", "industries",
            "area", "areas", "salary_min", "salary_max", "salary_is_predicted",
            "pay_period", "hourly_min", "hourly_max", "pay_tag", "contract_time",
            "contract_type", "student_friendly", "description", "category", "created",
            "redirect_url", "first_seen", "last_seen")))
    con.commit()


class ParseTests(unittest.TestCase):
    def test_unwrap_elements(self):
        self.assertEqual(len(fetch_jobs.unwrap_linkedin_payload(SAMPLE)), 4)
        wrapped = {"result": {"elements": SAMPLE["elements"][:1]}}
        self.assertEqual(fetch_jobs.unwrap_linkedin_payload(wrapped)[0]["id"], "4123456789")
        self.assertEqual(fetch_jobs.unwrap_linkedin_payload({"element": SAMPLE["elements"][0]})[0]["title"],
                         "Kitchen Porter")
        self.assertEqual(fetch_jobs.unwrap_linkedin_payload("nope"), [])

    def test_parse_element_fields(self):
        parsed = fetch_jobs.parse_linkedin_element(SAMPLE["elements"][0])
        self.assertEqual(parsed["id"], "li_4123456789")
        self.assertEqual(parsed["title"], "Kitchen Porter")
        self.assertEqual(parsed["company"], "Riverside Kitchen")
        self.assertEqual(parsed["location"], "Reading, England, United Kingdom")
        self.assertTrue(parsed["url"].startswith("https://www.linkedin.com/jobs/view/"))
        self.assertTrue(parsed["easy_apply"])
        self.assertIsNone(fetch_jobs.parse_linkedin_element({"title": "No id"}))
        missing_url = fetch_jobs.parse_linkedin_element({"id": "99", "title": "Cleaner"})
        self.assertEqual(missing_url["url"], "https://www.linkedin.com/jobs/view/99")

    def test_ids_are_prefixed(self):
        self.assertEqual(fetch_jobs.linkedin_job_id("123"), "li_123")
        self.assertEqual(fetch_jobs.linkedin_job_id("li_123"), "li_123")
        self.assertTrue(fetch_jobs.is_linkedin_id("li_123"))
        self.assertFalse(fetch_jobs.is_linkedin_id("123"))


class FilterAndPayTests(unittest.TestCase):
    def test_relevant_industry_keeps_entry_level_and_drops_senior(self):
        self.assertEqual(fetch_jobs.relevant_industry("Kitchen Porter", "hospitality"), "hospitality")
        self.assertIsNone(fetch_jobs.relevant_industry("Senior Software Engineer", "hospitality"))
        self.assertIsNone(fetch_jobs.relevant_industry("Restaurant Manager", "hospitality"))

    def test_pay_unknown_unless_hourly_in_title(self):
        con = _con()
        porter = fetch_jobs.parse_linkedin_element(SAMPLE["elements"][0])
        carer = fetch_jobs.parse_linkedin_element(SAMPLE["elements"][1])
        self.assertTrue(fetch_jobs.upsert_linkedin(con, "gb", "hospitality", "reading", porter, NOW, set()))
        self.assertTrue(fetch_jobs.upsert_linkedin(con, "gb", "care", "hounslow", carer, NOW, set()))
        tags = dict(con.execute("SELECT id, pay_tag FROM jobs"))
        self.assertEqual(tags["li_4123456789"], "unknown")
        self.assertEqual(tags["li_4123456790"], "meets_min")
        hourly = con.execute("SELECT hourly_min FROM jobs WHERE id='li_4123456790'").fetchone()[0]
        self.assertAlmostEqual(hourly, 13.50)

    def test_off_target_title_is_not_stored(self):
        con = _con()
        parsed = fetch_jobs.parse_linkedin_element(SAMPLE["elements"][2])
        self.assertIsNone(fetch_jobs.upsert_linkedin(con, "gb", "hospitality", "reading", parsed, NOW, set()))
        self.assertEqual(con.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)


class DedupeTests(unittest.TestCase):
    def test_skips_role_already_on_adzuna(self):
        con = _con()
        _insert_adzuna(con)
        keys = fetch_jobs.adzuna_role_keys(con)
        parsed = fetch_jobs.parse_linkedin_element(SAMPLE["elements"][3])  # Kitchen Porter at Adzuna Cafe
        self.assertIsNone(fetch_jobs.upsert_linkedin(con, "gb", "hospitality", "reading", parsed, NOW, keys))
        ids = [r[0] for r in con.execute("SELECT id FROM jobs")]
        self.assertEqual(ids, ["adz1"])

    def test_normalised_company_and_title_match(self):
        self.assertEqual(
            fetch_jobs.role_key("gb", "Adzuna Cafe!", "Kitchen  Porter"),
            fetch_jobs.role_key("gb", "adzuna cafe", "kitchen porter"))

    def test_drop_linkedin_when_adzuna_arrives_later(self):
        con = _con()
        parsed = fetch_jobs.parse_linkedin_element(SAMPLE["elements"][3])
        self.assertTrue(fetch_jobs.upsert_linkedin(con, "gb", "hospitality", "reading", parsed, NOW, set()))
        _insert_adzuna(con)
        dropped = fetch_jobs.drop_linkedin_adzuna_duplicates(con)
        self.assertEqual(dropped, 1)
        ids = [r[0] for r in con.execute("SELECT id FROM jobs")]
        self.assertEqual(ids, ["adz1"])

    def test_same_linkedin_id_updates_areas(self):
        con = _con()
        parsed = fetch_jobs.parse_linkedin_element(SAMPLE["elements"][0])
        self.assertTrue(fetch_jobs.upsert_linkedin(con, "gb", "hospitality", "reading", parsed, NOW, set()))
        self.assertFalse(fetch_jobs.upsert_linkedin(con, "gb", "hospitality", "hounslow", parsed, NOW, set()))
        areas = con.execute("SELECT areas FROM jobs WHERE id='li_4123456789'").fetchone()[0]
        self.assertEqual(set(areas.split(",")), {"reading", "hounslow"})


class ClientSkipTests(unittest.TestCase):
    def test_endpoint_is_always_free(self):
        self.assertTrue(treg.ENDPOINT.endswith("harvestapi.linkedin.search.jobs:free"))
        self.assertNotIn("harvestapi.linkedin.search.jobs?", treg.ENDPOINT)
        self.assertEqual(treg.ENDPOINT, "https://treg.to/call/harvestapi.linkedin.search.jobs:free")

    def test_missing_token_skips_without_http(self):
        con = _con()
        with patch.dict(os.environ, {"TREG_TOKEN": ""}, clear=False), \
             patch.object(treg, "search_jobs") as mocked:
            os.environ.pop("TREG_TOKEN", None)
            calls = fetch_jobs.fetch_linkedin(con, ["gb"], 32, NOW)
        self.assertEqual(calls, 0)
        mocked.assert_not_called()

    def test_quota_error_stops_linkedin_and_does_not_raise(self):
        con = _con()
        with patch.object(fetch_jobs, "treg_token", return_value="test-token"), \
             patch.object(fetch_jobs, "treg_search_jobs", side_effect=treg.TregQuotaError("HTTP 429: slow down")):
            calls = fetch_jobs.fetch_linkedin(con, ["gb"], 32, NOW)
        self.assertEqual(calls, 1)
        self.assertEqual(con.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)

    def test_402_is_quota(self):
        resp = Mock()
        resp.status_code = 402
        resp.text = "daily free used up"
        resp.json.return_value = {}
        with patch.dict(os.environ, {"TREG_TOKEN": "secret-token"}), \
             patch("treg_linkedin_client.requests.get", return_value=resp) as get, \
             patch("treg_linkedin_client.time.sleep"):
            with self.assertRaises(treg.TregQuotaError):
                treg.search_jobs("carer", "Reading, United Kingdom", country="gb", label="care@reading")
        args, kwargs = get.call_args
        self.assertEqual(args[0], treg.ENDPOINT)
        self.assertTrue(args[0].endswith(":free"))
        self.assertEqual(kwargs["headers"]["X-Treg-Token"], "secret-token")
        self.assertEqual(kwargs["params"]["postedLimit"], "week")
        self.assertEqual(kwargs["params"]["sortBy"], "date")
        self.assertEqual(kwargs["params"]["page"], 1)

    def test_search_sends_free_endpoint_and_query(self):
        resp = Mock()
        resp.status_code = 200
        resp.text = "{}"
        resp.json.return_value = SAMPLE
        with patch.dict(os.environ, {"TREG_TOKEN": "secret-token"}), \
             patch("treg_linkedin_client.requests.get", return_value=resp) as get, \
             patch("treg_linkedin_client.time.sleep"):
            data = treg.search_jobs("kitchen porter", "Reading, United Kingdom")
        self.assertEqual(data["elements"][0]["id"], "4123456789")
        self.assertIn(":free", get.call_args[0][0])
        self.assertNotEqual(get.call_args[0][0], "https://treg.to/call/harvestapi.linkedin.search.jobs")

    def test_from_cache_inserts_filtered_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            raw = tmp / "raw"
            raw.mkdir()
            (raw / "li_gb_hospitality_reading.json").write_text(json.dumps(SAMPLE))
            con = _con()
            _insert_adzuna(con)
            with patch.object(fetch_jobs, "RAW", raw):
                fetch_jobs.fetch_linkedin(con, ["gb"], 32, NOW, from_cache=True)
            ids = {r[0] for r in con.execute("SELECT id FROM jobs")}
            self.assertIn("adz1", ids)
            self.assertIn("li_4123456789", ids)
            self.assertNotIn("li_4123456791", ids)  # senior engineer filtered
            self.assertNotIn("li_4123456792", ids)  # duplicate of Adzuna Cafe Kitchen Porter


class BuildLinkedInTests(unittest.TestCase):
    def _db(self, path):
        con = sqlite3.connect(path)
        con.executescript(fetch_jobs.SCHEMA)
        _insert_adzuna(con)
        parsed = fetch_jobs.parse_linkedin_element(SAMPLE["elements"][0])
        fetch_jobs.upsert_linkedin(con, "gb", "hospitality", "reading", parsed, NOW, set())
        dupe = fetch_jobs.parse_linkedin_element(SAMPLE["elements"][3])
        fetch_jobs.upsert_linkedin(con, "gb", "hospitality", "reading", dupe, NOW,
                                   fetch_jobs.adzuna_role_keys(con))
        con.commit()
        con.close()

    def test_build_renders_linkedin_without_adzuna_badge(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._db(tmp / "jobs.sqlite")
            site = tmp / "site"
            site.mkdir()
            meta = build_site.build(tmp / "jobs.sqlite", tmp / "missing.json", site, rewrite_sources=False)
            page = (site / "jobs" / "li_4123456789.html").read_text()
            self.assertIn("noindex", page)
            self.assertIn("View on LinkedIn", page)
            self.assertIn("Jobs on", page)
            self.assertNotIn("Jobs by", page)
            self.assertNotIn("Adzuna", page)
            self.assertTrue((site / "jobs" / "adz1.html").is_file())
            adzuna_page = (site / "jobs" / "adz1.html").read_text()
            self.assertIn("Jobs by", adzuna_page)
            cards = json.loads((site / "data" / "jobs.json").read_text())["jobs"]
            linkedin = [j for j in cards if j.get("src") == "linkedin"]
            adzuna = [j for j in cards if not j.get("src")]
            self.assertEqual(len(linkedin), 1)
            self.assertEqual(linkedin[0]["id"], "li_4123456789")
            self.assertEqual(len(adzuna), 1)
            self.assertEqual(meta["linkedin_jobs"], 1)
            self.assertFalse((site / "jobs" / "li_4123456792.html").exists())
            paths = json.loads((site / "data" / "sitemap-paths.json").read_text())["paths"]
            locs = [p["loc"] if isinstance(p, dict) else p for p in paths]
            self.assertNotIn("/jobs/li_4123456789", locs)
            self.assertNotIn("/jobs/adz1", locs)


class WorkflowLinkedInTests(unittest.TestCase):
    def test_refresh_workflow_documents_treg_and_daily_budget(self):
        refresh = (ROOT / ".github" / "workflows" / "refresh-jobs.yml").read_text()
        self.assertIn("TREG_TOKEN", refresh)
        self.assertIn("cron: \"15 5 * * *\"", refresh)
        self.assertIn("treg_max_calls", refresh)
        self.assertIn("countries", refresh)
        self.assertIn("--treg-max-calls", refresh)
        self.assertIn("harvestapi.linkedin.search.jobs:free", refresh)
        self.assertLess(refresh.index("fetch_jobs.py"), refresh.index("build_site.py"))
        readme = (ROOT / "README.md").read_text()
        self.assertIn("TREG_TOKEN", readme)
        self.assertIn("harvestapi.linkedin.search.jobs:free", readme)


if __name__ == "__main__":
    unittest.main()
