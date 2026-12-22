#!/usr/bin/env python3
"""
Link lock for hardcoded dam / reservoir / station links in web/app.js
(function getPortalInfo: tables exactResUrls, resUrls, damUrls, plus fixed inline links).

Registry: data/verified_links.csv  (one row per link)
  url, status, confirmed_by, confirmed_on, page_title_seen, title_seen_on, used_by, notes
One row per UNIQUE URL. 'used_by' lists every place in app.js that uses it, so a page shared by
several dams/reservoirs is confirmed once, for exactly those uses.

status = unconfirmed | confirmed
  - Only a human confirms, via:  --confirm KEY --by NAME
  - 'page_title_seen' is machine evidence (what the page said when fetched), NOT a confirmation.

Commit-blocking checks (offline, default):
  1. Every link in app.js has a registry row.
  2. A confirmed URL's 'used_by' must equal what app.js uses today (repointing a dam at some other
     already-confirmed page fails until that row is re-confirmed).
  3. 'confirmed' rows must have confirmed_by and confirmed_on.
  4. Registry rows with no matching link in app.js are reported (stale).
Unconfirmed links are listed as a count; they do not block.

Other modes:
  --live                 fetch every URL; fail if HTTP error or page title differs from page_title_seen
  --snapshot             (with --live) record page_title_seen for rows where it is blank
  --init                 add rows for new URLs (unconfirmed) and refresh used_by; confirmed rows whose
                         used_by changed are reset to unconfirmed
  --confirm URL --by N   mark confirmed (URL may be a unique substring, e.g. 'id=153')
  --prune                delete registry rows no longer used in app.js
  --list                 print registry status
"""
from __future__ import annotations

import argparse
import csv
import datetime
import os
import re
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_JS = os.path.join(ROOT, "web", "js", "portalLinks.js")
REGISTRY = os.path.join(ROOT, "data", "verified_links.csv")
FIELDS = ["url", "status", "confirmed_by", "confirmed_on", "page_title_seen", "title_seen_on", "used_by", "notes"]
TABLES = ("exactResUrls", "damUrls")


def extract_uses() -> dict[str, str]:
    src = open(APP_JS, encoding="utf-8").read()
    start = src.index("function getPortalInfo(")
    end = src.index("function formatPortalHtml(")
    body = src[start:end]
    links: dict[str, str] = {}
    spans: list[tuple[int, int]] = []

    for table in TABLES:
        m = re.search(r"const %s = \{" % table, body)
        if not m:
            sys.exit(f"ERROR: table {table} not found in getPortalInfo (parser needs updating)")
        i, depth = m.end(), 1
        while depth:
            c = body[i]
            depth += (c == "{") - (c == "}")
            i += 1
        spans.append((m.start(), i))
        for e in re.finditer(r"(\w+):\s*\{[^{}]*?url:\s*'([^']+)'", body[m.end():i]):
            links[f"{table}.{e.group(1)}"] = e.group(2)

    for e in re.finditer(r"url:\s*'([^']+)',\s*label:\s*'([^']+)'", body):
        if any(a <= e.start() < b for a, b in spans):
            continue
        links[f"fixed:{e.group(2)}"] = e.group(1)
    return links


def extract_links() -> dict[str, str]:
    """url -> '; '-joined list of code locations using it (one registry row per unique URL)."""
    out: dict[str, list[str]] = {}
    for k, u in extract_uses().items():
        out.setdefault(u, []).append(k)
    return {u: "; ".join(sorted(ks)) for u, ks in out.items()}


def read_registry() -> dict[str, dict]:
    if not os.path.exists(REGISTRY):
        return {}
    with open(REGISTRY, newline="", encoding="utf-8") as f:
        return {r["url"]: r for r in csv.DictReader(f)}


def write_registry(rows: dict[str, dict]) -> None:
    with open(REGISTRY, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, lineterminator="\n")
        w.writeheader()
        for k in sorted(rows):
            w.writerow({fld: rows[k].get(fld, "") for fld in FIELDS})


TRANSIENT_HTTP_CODES = {429, 502, 503, 504}


def fetch_title(url: str, retries: int = 3) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Macintosh) AppleWebKit/537.36 Chrome/124 Safari/537.36",
        "Accept": "text/html,*/*"})
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                html = r.read(400000).decode("utf-8", "ignore")
                status = r.status
            m = re.search(r'<h1 class="text-center">\s*(.*?)\s*</h1>', html, re.S) or \
                re.search(r"<title[^>]*>\s*(.*?)\s*</title>", html, re.S | re.I)
            return status, re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
        except urllib.error.HTTPError as e:
            if e.code not in TRANSIENT_HTTP_CODES or attempt == retries - 1:
                raise
        except Exception:
            if attempt == retries - 1:
                raise
        time.sleep(2 ** (attempt + 1))
    raise RuntimeError(f"exhausted retries for {url}")


def check_offline(links, reg) -> int:
    errors = []
    for u, uses in sorted(links.items()):
        r = reg.get(u)
        if not r:
            errors.append(f"NOT REGISTERED: {u}\n    used by: {uses}\n    -> run scripts/check_link_lock.py --init, then confirm it")
        elif r["status"] == "confirmed" and r["used_by"] != uses:
            errors.append(f"USE CHANGED FOR CONFIRMED URL: {u}\n    app.js:   {uses}\n    registry: {r['used_by']}\n"
                          "    -> --init resets it to unconfirmed; re-confirm after checking")
    for u, r in sorted(reg.items()):
        if u not in links:
            errors.append(f"STALE ROW (URL no longer in app.js): {u}  (--prune removes)")
        if r["status"] == "confirmed" and not (r["confirmed_by"] and r["confirmed_on"]):
            errors.append(f"CONFIRMED WITHOUT WHO/WHEN: {u}")
        if r["status"] not in ("confirmed", "unconfirmed"):
            errors.append(f"BAD STATUS '{r['status']}': {u}")
    for e in errors:
        print("[link-lock]", e)
    conf = sum(1 for u in links if reg.get(u, {}).get("status") == "confirmed")
    print(f"[link-lock] {len(links)} unique URLs in app.js; {conf} confirmed, {len(links) - conf} unconfirmed (unconfirmed do not block).")
    return 1 if errors else 0


def check_live(links, reg, snapshot) -> int:
    bad, today = 0, datetime.date.today().isoformat()
    for u in sorted(links):
        try:
            code, title = fetch_title(u)
        except Exception as ex:  # noqa: BLE001
            print(f"[live] FAIL  {u}: {ex}")
            bad += 1
            continue
        r = reg.get(u)
        seen = r["page_title_seen"] if r else ""
        if r and not seen and snapshot:
            r["page_title_seen"], r["title_seen_on"] = title, today
            print(f"[live] SNAP  {u}: {title!r}")
        elif r and seen and seen != title:
            print(f"[live] TITLE CHANGED {u}: was {seen!r}, now {title!r}")
            bad += 1
        else:
            print(f"[live] ok    {u}: {title!r}")
    if snapshot:
        write_registry(reg)
    return 1 if bad else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--snapshot", action="store_true")
    ap.add_argument("--init", action="store_true")
    ap.add_argument("--prune", action="store_true")
    ap.add_argument("--confirm")
    ap.add_argument("--by")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()

    links, reg = extract_links(), read_registry()

    if a.init:
        for u, uses in links.items():
            r = reg.setdefault(u, {"url": u, "status": "unconfirmed"})
            if r.get("status") == "confirmed" and r.get("used_by") != uses:
                r.update(status="unconfirmed", confirmed_by="", confirmed_on="",
                         notes="uses changed; re-confirm (was: %s)" % r.get("used_by"))
            r["used_by"] = uses
        write_registry(reg)
        print(f"[link-lock] registry has {len(reg)} rows")
        return 0
    if a.prune:
        for u in [u for u in reg if u not in links]:
            del reg[u]
        write_registry(reg)
        return 0
    if a.confirm:
        hits = [u for u in reg if a.confirm in u]
        if len(hits) != 1 or not a.by:
            sys.exit(f"need --by NAME and a pattern matching exactly one URL (matched {len(hits)})")
        r = reg[hits[0]]
        if links.get(hits[0]) != r["used_by"]:
            sys.exit("registry used_by is out of date; run --init first")
        r.update(status="confirmed", confirmed_by=a.by, confirmed_on=datetime.date.today().isoformat())
        write_registry(reg)
        return 0
    if a.list:
        for u, r in sorted(reg.items()):
            print(f"{r['status']:12} {r['confirmed_by']:5} {r['confirmed_on']:11} {u}\n{'':31}used by: {r['used_by']}")
        return 0
    if a.live:
        return check_live(links, reg, a.snapshot)
    return check_offline(links, reg)


if __name__ == "__main__":
    sys.exit(main())
