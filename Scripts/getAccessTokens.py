#!/usr/bin/env python3
"""
Export all Splunk Observability Cloud org access tokens (including secret values).

Uses the Org Token API:  GET https://api.<REALM>.observability.splunkcloud.com/v2/token
Docs: https://dev.splunk.com/observability/reference/api/org_tokens/latest

Requirements
  * A *user session* API token (Settings > your profile > Show User API Access Token)
    for a user with the **admin** or **power** role. An org token with API scope only
    returns itself, so it won't list the whole org.
  * Python 3.7+, standard library only (works inside Splunk's bundled Python).

Auth token is read from the SFX_TOKEN environment variable, or prompted for if unset,
so it never appears in shell history or `ps` output.

Examples
  export SFX_TOKEN=xxxxxxxx
  ./export_o11y_tokens.py --realm us1                       # -> o11y_tokens_us1.json
  ./export_o11y_tokens.py --realm eu0 --format csv -o tokens.csv
  ./export_o11y_tokens.py --realm us1 --format jsonl -o -   # one JSON event per line on stdout
                                                            # (for a Splunk scripted/modular input)
"""

import argparse
import csv
import getpass
import io
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

API_MAX_RESULTS = 10000  # the API never returns more than 10,000 objects per query
DEFAULT_PAGE_SIZE = 200
MAX_RETRIES = 5

CSV_FIELDS = [
    "name", "id", "secret", "authScopes", "roles", "disabled", "expiry",
    "latestRotation", "created", "creator", "lastUpdated", "lastUpdatedBy",
    "description", "exceedingLimits",
]


def log(msg):
    print(msg, file=sys.stderr)


def api_get(url, token, timeout):
    """GET a URL with retry/backoff on 429 and 5xx responses."""
    req = urllib.request.Request(
        url, headers={"X-SF-TOKEN": token, "Accept": "application/json"}
    )
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise SystemExit(
                    "HTTP %d: token rejected. Use a user session API token for an "
                    "admin or power user, and check the realm." % e.code
                )
            if (e.code == 429 or e.code >= 500) and attempt < MAX_RETRIES:
                wait = int(e.headers.get("Retry-After") or 2 ** attempt)
                log("HTTP %d, retrying in %ds (attempt %d/%d)" % (e.code, wait, attempt, MAX_RETRIES))
                time.sleep(wait)
                continue
            body = e.read().decode("utf-8", "replace")[:500]
            raise SystemExit("HTTP %d from %s: %s" % (e.code, url.split("?")[0], body))
        except urllib.error.URLError as e:
            if attempt < MAX_RETRIES:
                log("Connection error (%s), retrying in %ds" % (e.reason, 2 ** attempt))
                time.sleep(2 ** attempt)
                continue
            raise SystemExit("Cannot reach %s: %s" % (url.split("?")[0], e.reason))


def fetch_all_tokens(base_url, token, page_size, name_filter=None, timeout=30):
    """Page through GET /v2/token until every matching token has been read."""
    tokens, offset, total = [], 0, None
    while True:
        params = {"limit": page_size, "offset": offset}
        if name_filter:
            params["name"] = name_filter
        url = "%s/v2/token?%s" % (base_url, urllib.parse.urlencode(params))
        data = api_get(url, token, timeout)

        page = data.get("results") or []
        if total is None:
            total = data.get("count", 0)
            log("API reports %d token(s)" % total)
            if total > API_MAX_RESULTS:
                log("WARNING: more than %d tokens; the API caps results at %d. "
                    "Run again with --name <prefix> to export the rest in slices."
                    % (API_MAX_RESULTS, API_MAX_RESULTS))
        tokens.extend(page)
        offset += len(page)
        log("  fetched %d/%d" % (len(tokens), min(total, API_MAX_RESULTS)))

        if not page or offset >= min(total, API_MAX_RESULTS):
            break
    return tokens


def ms_to_iso(ms):
    if not ms:
        return ""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def to_row(t):
    return {
        "name": t.get("name", ""),
        "id": t.get("id", ""),
        "secret": t.get("secret", ""),
        "authScopes": ";".join(t.get("authScopes") or []),
        "roles": ";".join(r.get("title", "") for r in (t.get("roles") or [])),
        "disabled": t.get("disabled", ""),
        "expiry": ms_to_iso(t.get("expiry")),
        "latestRotation": ms_to_iso(t.get("latestRotation")),
        "created": ms_to_iso(t.get("created")),
        "creator": t.get("creator", ""),
        "lastUpdated": ms_to_iso(t.get("lastUpdated")),
        "lastUpdatedBy": t.get("lastUpdatedBy", ""),
        "description": t.get("description", ""),
        "exceedingLimits": t.get("exceedingLimits", ""),
    }


def render(tokens, fmt):
    if fmt == "json":
        return json.dumps(tokens, indent=2) + "\n"
    if fmt == "jsonl":
        return "".join(json.dumps(t, separators=(",", ":")) + "\n" for t in tokens)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=CSV_FIELDS)
    w.writeheader()
    for t in tokens:
        w.writerow(to_row(t))
    return buf.getvalue()


def write_private(path, content):
    """Write the file readable only by the current user (it contains secrets)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", newline="") as f:
        f.write(content)
    os.chmod(path, 0o600)  # tighten if the file already existed


def main():
    p = argparse.ArgumentParser(description="Export all Splunk Observability Cloud org access tokens and secrets.")
    p.add_argument("--realm", required=True, help="Your realm, e.g. us0, us1, eu0, jp0")
    p.add_argument("--format", choices=["json", "csv", "jsonl"], default="json")
    p.add_argument("-o", "--output", help="Output file (default o11y_tokens_<realm>.<ext>; '-' for stdout)")
    p.add_argument("--name", help="Only tokens whose name contains this string")
    p.add_argument("--active-only", action="store_true", help="Skip disabled tokens")
    p.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE)
    p.add_argument("--legacy-domain", action="store_true",
                   help="Use api.<realm>.signalfx.com instead of api.<realm>.observability.splunkcloud.com")
    p.add_argument("--api-url", help="Override the full API base URL (e.g. for testing)")
    args = p.parse_args()

    token = os.environ.get("SFX_TOKEN") or getpass.getpass("Splunk O11y user API token: ")
    if not token:
        raise SystemExit("No API token provided (set SFX_TOKEN).")

    domain = "signalfx.com" if args.legacy_domain else "observability.splunkcloud.com"
    base_url = (args.api_url or "https://api.%s.%s" % (args.realm, domain)).rstrip("/")

    tokens = fetch_all_tokens(base_url, token, args.page_size, args.name)
    if args.active_only:
        tokens = [t for t in tokens if not t.get("disabled")]

    missing = sum(1 for t in tokens if not t.get("secret"))
    if missing:
        log("WARNING: %d token(s) came back without a secret (insufficient permission?)" % missing)

    content = render(tokens, args.format)
    out = args.output or "o11y_tokens_%s.%s" % (args.realm, args.format)
    if out == "-":
        sys.stdout.write(content)
    else:
        write_private(out, content)
        log("Wrote %d token(s) to %s (mode 600). This file contains live secrets." % (len(tokens), out))


if __name__ == "__main__":
    main()

