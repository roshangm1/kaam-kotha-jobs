"""Time the sponsor fetch on a local sample. Nothing leaves the machine.

    python3 scripts/bench_sponsor_fetch.py

Prints the serial HTTP loop against the parallel one, and a JSON-LD parse
against the browser wait the old scraper used (2.5s waitFor).
"""
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch_sponsor_jobs as fetch
import sponsor_extract as sx

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "tests" / "fixtures" / "html" / "jobposting.html").read_text()
PAGE = ("<html><body>" + ("Care assistant jobs and careers in Slough. " * 40) + "</body></html>").encode()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/jobs"):
            body = HTML.encode()
        else:
            body = PAGE
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


def serve():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def reset():
    fetch._last.clear()
    fetch._robots.clear()


def scrape_one(url, name):
    sponsor = {"name": name, "town": "Slough", "sector": "care", "priority": 0}
    cache = {name: {"website": url, "careers_url": url + "jobs"}}
    return fetch.scrape_sponsor(sponsor, cache, "http://127.0.0.1:9", 12.71, use_browser=False)


def main():
    servers = [serve() for _ in range(4)]
    urls = [f"http://127.0.0.1:{server.server_address[1]}/" for server in servers]
    try:
        reset()
        started = time.perf_counter()
        for url, name in zip(urls, ("A Care Ltd", "B Care Ltd", "C Care Ltd", "D Care Ltd")):
            scrape_one(url, name)
        serial = time.perf_counter() - started

        reset()
        queue = []
        cache = {}
        for url, name in zip(urls, ("A Care Ltd", "B Care Ltd", "C Care Ltd", "D Care Ltd")):
            cache[name] = {"website": url, "careers_url": url + "jobs"}
            queue.append({"name": name, "town": "Slough", "sector": "care", "priority": 0})
        started = time.perf_counter()
        fetch.run_queue(queue, cache, {}, "http://127.0.0.1:9", 12.71, False, 4, 0, started, None)
        parallel = time.perf_counter() - started

        reset()
        fetch.HOST_GAP = 0
        fetch.ROBOTS_GAP = 0
        started = time.perf_counter()
        jobs = scrape_one(urls[0], "A Care Ltd")
        http_parse = time.perf_counter() - started
        fetch.HOST_GAP = 1.0
        fetch.ROBOTS_GAP = 0.4

        started = time.perf_counter()
        for _ in range(100):
            sx.extract_jobs_from_html(HTML, urls[0] + "jobs", "A Care Ltd")
        parse_each = (time.perf_counter() - started) / 100

        started = time.perf_counter()
        time.sleep(2.5)
        parsed = sx.extract_jobs_from_html(HTML, urls[0] + "jobs", "A Care Ltd")
        browser = time.perf_counter() - started
    finally:
        for server in servers:
            server.shutdown()

    report = {
        "sample": "4 local hosts, cached careers URL, production 1.0s per-host gap plus robots.txt",
        "serial_http_s": round(serial, 3),
        "parallel_4_workers_s": round(parallel, 3),
        "speedup": round(serial / parallel, 2) if parallel else None,
        "jsonld_http_and_parse_s": round(http_parse, 3),
        "jsonld_parse_each_s": round(parse_each, 4),
        "jsonld_jobs": len(jobs),
        "simulated_browser_wait_s": round(browser, 3),
        "browser_jobs": len(parsed),
        "note": "The old scraper also installed Firecrawl (7m51s on run 48726277249) and rendered pages in one process before Adzuna.",
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
