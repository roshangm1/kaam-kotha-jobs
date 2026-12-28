"""Treg LinkedIn Jobs client. Always calls the free endpoint.

Reads TREG_TOKEN from the environment only; never logs or prints the token.
Every call is counted in data/api_calls.log. The paid endpoint is never used.
"""
import datetime, os, time
from pathlib import Path
import requests

# Daily-free route only. Do not drop the :free suffix.
ENDPOINT = "https://treg.to/call/harvestapi.linkedin.search.jobs:free"
ROOT = Path(__file__).resolve().parent.parent
CALL_LOG = ROOT / "data" / "api_calls.log"
PACE_SECONDS = 1.2  # 32 calls/run stays well under 50 free calls/hour


class TregError(Exception):
    pass


class TregQuotaError(TregError):
    """Rate-limit or quota refusal (HTTP 402/429). Caller should skip LinkedIn."""
    pass


def token():
    return (os.environ.get("TREG_TOKEN") or "").strip()


def _redact(text, secret):
    return text.replace(secret, "***") if secret else text


def _log(country, label, status):
    CALL_LOG.parent.mkdir(exist_ok=True)
    ts = datetime.datetime.now().isoformat(timespec="seconds")
    with CALL_LOG.open("a") as f:
        f.write(f"{ts}\ttreg\t{country}\t{label}\t{status}\n")


def search_jobs(search, location, page=1, country="", label="", pace=True):
    """GET the free LinkedIn job search. Raises TregQuotaError on 402/429."""
    tok = token()
    if not tok:
        raise TregError("TREG_TOKEN must be set in the environment")
    if ":free" not in ENDPOINT:
        raise TregError("refusing to call a paid LinkedIn jobs endpoint")
    params = {
        "search": search,
        "location": location,
        "postedLimit": "week",
        "sortBy": "date",
        "page": page,
    }
    try:
        r = requests.get(
            ENDPOINT, params=params, headers={"X-Treg-Token": tok}, timeout=30)
    except requests.RequestException as e:
        _log(country, label, "ERROR")
        raise TregError(_redact(str(e), tok)) from None
    _log(country, label, r.status_code)
    if r.status_code in (402, 429):
        raise TregQuotaError(f"HTTP {r.status_code}: {_redact(r.text[:300], tok)}")
    if r.status_code != 200:
        raise TregError(f"HTTP {r.status_code}: {_redact(r.text[:300], tok)}")
    if pace:
        time.sleep(PACE_SECONDS)
    try:
        return r.json()
    except ValueError:
        raise TregError("Treg returned a non-JSON body") from None
