"""Time the sponsor fetch on a local sample. Nothing leaves the machine.

    python3 scripts/bench_sponsor_fetch.py

Prints a serial HTTP loop against the async client (48 in flight, 2 per host)
and a JSON-LD parse. No browser is started.
"""
import asyncio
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
DELAY = 0.05


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/slow"):
            time.sleep(DELAY)
        if self.path.startswith("/jobs") or self.path.startswith("/slow"):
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


def scrape_one(url, name):
    sponsor = {"name": name, "town": "Slough", "sector": "care", "priority": 0}
    cache = {name: {"website": url, "careers_url": url + "jobs"}}
    return fetch.scrape_sponsor(sponsor, cache, None, 12.71)


def main():
    servers = [serve() for _ in range(4)]
    slow = [serve() for _ in range(16)]
    urls = [f"http://127.0.0.1:{server.server_address[1]}/" for server in servers]
    try:
        fetch._robots.clear()
        started = time.perf_counter()
        for url, name in zip(urls, ("A Care Ltd", "B Care Ltd", "C Care Ltd", "D Care Ltd")):
            scrape_one(url, name)
        serial = time.perf_counter() - started

        fetch._robots.clear()
        queue = []
        cache = {}
        for url, name in zip(urls, ("A Care Ltd", "B Care Ltd", "C Care Ltd", "D Care Ltd")):
            cache[name] = {"website": url, "careers_url": url + "jobs"}
            queue.append({"name": name, "town": "Slough", "sector": "care", "priority": 0})
        started = time.perf_counter()
        fresh, _checked, _touched, stats = fetch.run_queue(
            queue, cache, {}, 12.71, 48, 0, started, None,
        )
        parallel = time.perf_counter() - started

        fetch._robots.clear()
        started = time.perf_counter()
        jobs = scrape_one(urls[0], "A Care Ltd")
        http_parse = time.perf_counter() - started

        started = time.perf_counter()
        for _ in range(100):
            sx.extract_jobs_from_html(HTML, urls[0] + "jobs", "A Care Ltd")
        parse_each = (time.perf_counter() - started) / 100

        slow_urls = [f"http://127.0.0.1:{server.server_address[1]}/slow" for server in slow]

        async def burst(in_flight, per_host, targets):
            client = fetch.Client(in_flight=in_flight, per_host=per_host, timeout=8)
            try:
                await asyncio.gather(*[client.get(url) for url in targets])
            finally:
                await client.close()

        started = time.perf_counter()
        for url in slow_urls:
            asyncio.run(burst(1, 1, [url]))
        slow_serial = time.perf_counter() - started
        started = time.perf_counter()
        asyncio.run(burst(48, 2, slow_urls))
        slow_parallel = time.perf_counter() - started
        one = slow_urls[0]
        started = time.perf_counter()
        asyncio.run(burst(48, 2, [one] * 8))
        per_host = time.perf_counter() - started
    finally:
        for server in servers + slow:
            server.shutdown()

    report = {
        "sample": "local hosts, cached careers URL, no per-request sleep, 8s client timeout",
        "serial_4_hosts_s": round(serial, 3),
        "async_4_hosts_s": round(parallel, 3),
        "speedup_4": round(serial / parallel, 2) if parallel else None,
        "async_jobs": len(fresh),
        "async_stats": stats,
        "jsonld_http_and_parse_s": round(http_parse, 3),
        "jsonld_parse_each_s": round(parse_each, 4),
        "jsonld_jobs": len(jobs),
        "slow_16_hosts_serial_s": round(slow_serial, 3),
        "slow_16_hosts_in_flight_48_s": round(slow_parallel, 3),
        "slow_speedup": round(slow_serial / slow_parallel, 2) if slow_parallel else None,
        "same_host_8_calls_per_host_2_s": round(per_host, 3),
        "handler_delay_s": DELAY,
        "note": "Each get reads robots.txt and then the page. Same-host calls are capped at 2.",
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
