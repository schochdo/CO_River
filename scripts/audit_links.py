#!/usr/bin/env python3
"""
Automated External Link & Usability Auditor for the Colorado River Basin Platform.

Scans all user-facing HTML, JS, and JSON-driven links across web/ and verifies:
  1. Every clickable external URL returns HTTP 200 with browser Accept headers.
  2. Zero clickable links point to rate-limited Colorado DWR raw REST API endpoints
     (dwr.state.co.us/Rest/GET/api/...), which return HTTP 403 XML once the 600k
     rows/day per-IP unauthenticated quota is hit.
  3. Zero clickable primary links return raw application/json dumps or XML error
     payloads ("Exceeded Daily Data Limit").
  4. Zero primary portalUrl entries in water_budget.json point to raw USBR CSVs
     (truncated at 10,000 rows by iPadOS QuickLook) instead of dashboard.html.

Usage:
  python3 scripts/audit_links.py
  python3 scripts/audit_links.py --offline   # Static policy checks only (no network)
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB_DIR = os.path.join(ROOT_DIR, "web")

IGNORE_SUBSTRINGS = (
    "${",
    "cdn.tailwindcss.com",
    "cdn.jsdelivr.net",
    "unpkg.com",
    "fonts.googleapis.com",
    "fonts.gstatic.com",
    "basemaps.cartocdn.com",
    "tiles.openfreemap.org",
    "server.arcgisonline.com",
    "s3.amazonaws.com/elevation-tiles",
    "tile.openstreetmap.org",
    "w3.org/2000/svg",
    "github.com/schochdo",
    "schochdo.github.io",
    "keepachangelog.com",
)


def collect_links() -> tuple[dict[str, set[str]], list[str]]:
    urls: dict[str, set[str]] = {}
    policy_errors: list[str] = []

    def add(u: str, src: str) -> None:
        u = u.replace("&amp;", "&").strip().rstrip(".,;)")
        if not u.startswith(("http://", "https://")):
            return
        if any(skip in u for skip in IGNORE_SUBSTRINGS):
            return
        urls.setdefault(u, set()).add(src)
        if re.match(r"^https?://dwr\.state\.co\.us/Rest/GET/api/", u, re.I):
            policy_errors.append(f"[RATE-LIMITED CDWR API LINK] {u} (from {src})")

    # 1. Static HTML hrefs and JS portal URL literals
    for path in sorted(glob.glob(os.path.join(WEB_DIR, "*.html")) + glob.glob(os.path.join(WEB_DIR, "*.js")) + glob.glob(os.path.join(WEB_DIR, "js", "*.js"))):
        base = os.path.basename(path)
        if base == "ai_complete_prompt_archive.html":
            continue
        txt = open(path, encoding="utf-8", errors="ignore").read()
        for m in re.finditer(r'href="(https?://[^"]+)"', txt):
            add(m.group(1), base)
        for m in re.finditer(r"url:\s*'([^']+)'", txt):
            add(m.group(1), base)
        for m in re.finditer(r'portalUrl:\s*"([^"]+)"', txt):
            add(m.group(1), base)

    # 2. Rendered links from provenance_registry.json (mirrors data_sources.html & index.html)
    prov_path = os.path.join(WEB_DIR, "data", "provenance_registry.json")
    if os.path.exists(prov_path):
        prov = json.load(open(prov_path, encoding="utf-8"))
        for s in prov.get("sources", []):
            sid = s.get("source_id", "unknown")
            ou = s.get("official_url") or ""
            du = s.get("doc_url") or ""
            m_usbr = re.match(r"^(https://www\.usbr\.gov/uc/water/hydrodata/reservoir_data/(\d+))/csv/\d+\.csv$", ou)
            m_cdwr = re.match(r"^https://dwr\.state\.co\.us/Rest/GET/api/v2/telemetrystations/[^?]+\?.*abbrev=([A-Z0-9]+)", ou, re.I)
            m_usgs = re.match(r"^https://waterservices\.usgs\.gov/nwis/(dv|iv)/\?.*format=json.*sites=(\d{8})", ou, re.I)
            if m_usbr:
                add(f"{m_usbr.group(1)}/dashboard.html#storage/", f"prov:{sid}:primary")
                add(ou, f"prov:{sid}:download")
            elif m_cdwr:
                ab = m_cdwr.group(1).upper()
                portal = (
                    f"https://dwr.state.co.us/Tools/Stations/{ab}?params=DISCHRG"
                    if ab.endswith("TUNCO")
                    else f"https://dwr.state.co.us/Tools/Stations/{ab}"
                )
                add(portal, f"prov:{sid}:primary")
                add("https://dwr.state.co.us/Rest/GET/Help", f"prov:{sid}:docs")
            elif m_usgs:
                add(f"https://waterdata.usgs.gov/monitoring-location/USGS-{m_usgs.group(2)}/#parameterCode=00060", f"prov:{sid}:primary")
                docs = (
                    "https://waterservices.usgs.gov/docs/instantaneous-values/instantaneous-values-details/"
                    if m_usgs.group(1).lower() == "iv"
                    else "https://waterservices.usgs.gov/docs/dv-service/daily-values-service-details/"
                )
                add(docs, f"prov:{sid}:docs")
            else:
                add(ou, f"prov:{sid}:primary")
                if du and du != ou:
                    add(du, f"prov:{sid}:docs")

    # 3. Dynamic JSON portal links (water_budget.json, tributary_hydrology.json)
    wb_path = os.path.join(WEB_DIR, "data", "water_budget.json")
    if os.path.exists(wb_path):
        wb = json.load(open(wb_path, encoding="utf-8"))
        for node in wb.get("nodes", []):
            pu = node.get("portalUrl") or ""
            if pu:
                add(pu, f"water_budget.json:{node.get('id', '?')}")
                if re.search(r"usbr\.gov/uc/water/hydrodata/reservoir_data/\d+/csv/", pu):
                    policy_errors.append(
                        f"[RAW USBR CSV IN WATER BUDGET] {pu} (node {node.get('id')}) — use dashboard.html instead"
                    )

    trib_path = os.path.join(WEB_DIR, "data", "tributary_hydrology.json")
    if os.path.exists(trib_path):
        trib = json.load(open(trib_path, encoding="utf-8"))
        for t in trib.get("tributaries", []):
            if t.get("usgs_url"):
                add(t["usgs_url"], f"tributary_hydrology.json:{t.get('id', '?')}")

    return urls, policy_errors


TRANSIENT_HTTP_CODES = {429, 502, 503, 504}


def check_url(u: str, retries: int = 3) -> tuple[str, int, str, str, str]:
    ctx = ssl.create_default_context()
    req = urllib.request.Request(
        u,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/130.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    last_result: tuple[str, int, str, str, str] = (u, 0, "", "", "unknown error")
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
                ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                sample = r.read(2048).decode("utf-8", errors="ignore")
                return (u, r.status, ctype, sample, "")
        except urllib.error.HTTPError as e:
            ctype = (e.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            last_result = (u, e.code, ctype, "", str(e.reason))
            if e.code not in TRANSIENT_HTTP_CODES or attempt == retries - 1:
                return last_result
        except Exception as e:
            last_result = (u, 0, "", "", str(e))
            if attempt == retries - 1:
                return last_result
        time.sleep(2 ** (attempt + 1))
    return last_result


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit all user-facing external links in web/.")
    parser.add_argument("--offline", action="store_true", help="Run static link policy checks only (skip HTTP requests).")
    args = parser.parse_args()

    urls, policy_errors = collect_links()
    print(f"[LINK AUDIT] Discovered {len(urls)} unique user-facing external URLs.")

    failures = list(policy_errors)

    if not args.offline:
        with ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(check_url, sorted(urls)))

        for u, status, ctype, sample, err in results:
            srcs = sorted(urls[u])
            if status != 200:
                failures.append(f"[HTTP {status}] {u} ({err}) | from: {', '.join(srcs[:3])}")
            elif "Exceeded Daily Data Limit" in sample:
                failures.append(f"[RATE-LIMIT PAYLOAD] {u} | from: {', '.join(srcs[:3])}")
            elif ctype == "application/json":
                failures.append(f"[RAW JSON LINK] {u} (returns raw JSON to browser) | from: {', '.join(srcs[:3])}")
            elif ctype in ("application/xml", "text/xml"):
                failures.append(f"[RAW XML LINK] {u} (returns raw XML to browser) | from: {', '.join(srcs[:3])}")

    if failures:
        print(f"\n[LINK AUDIT FAILED] {len(failures)} issue(s) found:")
        for f in failures:
            print(f"  - {f}")
        return 1

    mode = "offline static policy" if args.offline else "live HTTP 200 + content-type"
    print(f"[LINK AUDIT PASSED] All {len(urls)} user-facing URLs passed ({mode}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
