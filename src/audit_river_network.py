#!/usr/bin/env python3
"""
Deterministic Hydrologic Control Unit (HCU) River Network Audit Engine.
Validates all reaches in web/data/river_network.geojson and web/data/river_network.json
against web/data/latest_metrics.json and web/data/historical_normals.json,
exports qa_reach_audit.csv, and exits non-zero on hard integrity failures.
"""
from __future__ import annotations

import csv
import json
import os
import sys
from datetime import datetime

try:
    from pyproj import Geod
    from shapely.geometry import shape

    _GEOD = Geod(ellps="WGS84")
except ImportError:
    shape = None
    _GEOD = None


HARD_FAIL_FLAGS = (
    "PARITY_MISMATCH",
    "DUPLICATE_GAGE",
    "UNRESOLVED_GAGE",
    "INVALID_SUBMERGED_OR_UNGAGED",
    "FORMULA_MISMATCH",
    "UNIT_HYGIENE_VIOLATION",
)


def _resolve_date_key(latest_metrics: dict) -> str:
    """Derive MM-DD normal lookup key from latest_metrics timestamp or current date."""
    raw_ts = (
        latest_metrics.get("updated_utc")
        or latest_metrics.get("generated_at")
        or latest_metrics.get("fetched_at")
    )
    if raw_ts:
        try:
            dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
            return dt.strftime("%m-%d")
        except ValueError:
            pass
    return datetime.now().strftime("%m-%d")


def _compute_length_miles(feat: dict) -> float:
    """Compute geodesic WGS84 length in miles, falling back to stored length_km."""
    if shape is not None and _GEOD is not None and feat.get("geometry"):
        geom = shape(feat["geometry"])
        return round(_GEOD.geometry_length(geom) / 1609.344, 2)
    length_km = feat.get("properties", {}).get("length_km") or 0.0
    return round(float(length_km) / 1.609344, 2)


def _build_metrics_index(latest_metrics: dict) -> dict[str, dict]:
    """Index streamflows, canals, tunnels, and dam_releases by station ID."""
    by_id: dict[str, dict] = {}
    for sec in ("streamflows", "canals", "tunnels"):
        for item in latest_metrics.get(sec, []):
            by_id[str(item["id"])] = item
    for item in latest_metrics.get("dam_releases", {}).values():
        sid = str(item["id"])
        by_id[sid] = item
        by_id[sid.replace("_", "-")] = item
        by_id[sid.replace("-", "_")] = item
    return by_id


def _format_formula(flow_formula: list) -> str:
    """Format a flow_formula array into a readable algebraic expression."""
    parts = []
    for idx, (sign, sid) in enumerate(flow_formula):
        op = "+" if float(sign) >= 0 else "-"
        if idx == 0 and op == "+":
            parts.append(str(sid))
        else:
            parts.append(f"{op} {sid}")
    return " ".join(parts)


def run_audit() -> int:
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    geojson_path = os.path.join(repo_root, "web", "data", "river_network.geojson")
    json_path = os.path.join(repo_root, "web", "data", "river_network.json")
    metrics_path = os.path.join(repo_root, "web", "data", "latest_metrics.json")
    normals_path = os.path.join(repo_root, "web", "data", "historical_normals.json")
    output_csv_path = os.path.join(repo_root, "qa_reach_audit.csv")

    with open(geojson_path, "r", encoding="utf-8") as f:
        rn_geo = json.load(f)
    with open(json_path, "r", encoding="utf-8") as f:
        rn_json = json.load(f)
    with open(metrics_path, "r", encoding="utf-8") as f:
        lm = json.load(f)
    with open(normals_path, "r", encoding="utf-8") as f:
        hn = json.load(f)

    date_key = _resolve_date_key(lm)
    normals_sites = hn.get("sites", hn)
    metrics_by_id = _build_metrics_index(lm)
    geo_by_gage_id = {
        str(f["properties"]["gauge_id"]): f["properties"].get("flow_cfs")
        for f in rn_geo.get("features", [])
        if f.get("properties", {}).get("gauge_id")
    }

    json_by_reach = {
        f["properties"]["reach"]: f["properties"]
        for f in rn_json.get("features", [])
        if f.get("properties", {}).get("reach")
    }
    geo_reaches = {
        f["properties"]["reach"]
        for f in rn_geo.get("features", [])
        if f.get("properties", {}).get("reach")
    }

    missing_in_json = sorted(geo_reaches - set(json_by_reach.keys()))
    extra_in_json = sorted(set(json_by_reach.keys()) - geo_reaches)

    seen_direct_gages: dict[str, str] = {}
    mode_counts: dict[str, int] = {}
    hard_failures: list[str] = []
    warnings: list[str] = []
    rows: list[dict] = []

    if missing_in_json:
        hard_failures.append(f"Reaches missing in river_network.json: {missing_in_json}")
    if extra_in_json:
        hard_failures.append(f"Extra reaches in river_network.json: {extra_in_json}")

    for order_idx, feat in enumerate(rn_geo.get("features", []), start=1):
        props = feat.get("properties", {})
        rid = props.get("reach", "")
        rname = props.get("name", "")
        category = props.get("category", "")
        rtype = props.get("reach_type", "free_flowing")
        mode = props.get("attribution_mode", "")
        gid = props.get("gauge_id")
        formula = props.get("flow_formula")
        geo_cfs = props.get("flow_cfs")
        live_cfs = geo_cfs
        length_mi = _compute_length_miles(feat)

        mode_counts[mode] = mode_counts.get(mode, 0) + 1
        flags: list[str] = []

        # 1. GeoJSON <-> JSON parity
        jp = json_by_reach.get(rid)
        if jp is None:
            flags.append("PARITY_MISMATCH")
        else:
            for key in ("reach_type", "attribution_mode", "gauge_id", "flow_formula"):
                if jp.get(key) != props.get(key):
                    flags.append("PARITY_MISMATCH")
                    break

        # 2. HCU 1-to-1 gage bijection & resolution
        if rtype in ("submerged_path", "ungaged"):
            if gid is not None or formula:
                flags.append("INVALID_SUBMERGED_OR_UNGAGED")
        elif formula:
            if gid is not None:
                flags.append("DUPLICATE_GAGE")
            calc_sum = 0.0
            calc_norm = 0.0
            all_terms_valid = True
            all_norms_valid = True
            for sign, sid in formula:
                st = metrics_by_id.get(str(sid))
                if not st or st.get("flow_cfs") is None:
                    all_terms_valid = False
                    flags.append("UNRESOLVED_GAGE")
                    break
                calc_sum += float(sign) * float(st["flow_cfs"])
                n_val = normals_sites.get(str(sid), {}).get(date_key)
                if n_val is not None and float(n_val) > 0:
                    calc_norm += float(sign) * float(n_val)
                else:
                    all_norms_valid = False

            # 4. Mass-balance formula consistency (compare snapshot against snapshot, export live_cfs from latest_metrics)
            if all_terms_valid:
                live_cfs = max(0.0, round(calc_sum, 1))
                if all(str(sid) in geo_by_gage_id and geo_by_gage_id[str(sid)] is not None for _, sid in formula):
                    expected_geo = max(0.0, round(sum(float(sign) * float(geo_by_gage_id[str(sid)]) for sign, sid in formula), 1))
                    if geo_cfs is None or abs(float(geo_cfs) - expected_geo) > 0.2:
                        flags.append("FORMULA_MISMATCH")
            normal_cfs = round(calc_norm, 1) if all_terms_valid and all_norms_valid and calc_norm > 0 else None
        else:
            if not gid:
                flags.append("UNRESOLVED_GAGE")
            else:
                gid_str = str(gid)
                if gid_str in seen_direct_gages:
                    flags.append("DUPLICATE_GAGE")
                else:
                    seen_direct_gages[gid_str] = rid
                st = metrics_by_id.get(gid_str)
                if not st or st.get("flow_cfs") is None:
                    flags.append("UNRESOLVED_GAGE")
                else:
                    live_cfs = st["flow_cfs"]

        # 3. Long non-submerged mainstem warning (informational)
        if category == "mainstem" and rtype != "submerged_path" and length_mi > 120.0:
            flags.append("LONG_REACH")
            warnings.append(f"LONG_REACH: {rid} ({length_mi:.2f} mi)")

        # 5. Unit hygiene
        if isinstance(live_cfs, str):
            upper = live_cfs.upper()
            if "AF" in upper or "MAF" in upper:
                flags.append("UNIT_HYGIENE_VIOLATION")
        elif isinstance(live_cfs, (int, float)) and live_cfs < 0:
            flags.append("UNIT_HYGIENE_VIOLATION")

        # Resolve normal_cfs for direct_gage reaches
        if not formula:
            normal_cfs = (
                normals_sites.get(str(gid), {}).get(date_key)
                if gid and str(gid) in normals_sites
                else None
            )

        pct_of_normal = None
        if isinstance(live_cfs, (int, float)) and normal_cfs is not None and float(normal_cfs) > 0:
            pct_of_normal = round((float(live_cfs) / float(normal_cfs)) * 100.0, 1)

        if rtype == "submerged_path":
            source_display = "submerged (flow=0)"
        elif rtype == "ungaged":
            source_display = "ungaged (flow=null)"
        elif formula:
            source_display = _format_formula(formula)
        else:
            source_display = str(gid or "")

        dedup_flags = list(dict.fromkeys(flags))
        for fl in dedup_flags:
            if fl in HARD_FAIL_FLAGS:
                hard_failures.append(f"{fl}: {rid} (source={source_display})")

        rows.append(
            {
                "reach_order": order_idx,
                "reach_id": rid,
                "reach_name": rname,
                "category": category,
                "reach_type": rtype,
                "attribution_mode": mode,
                "length_miles": length_mi,
                "source_id_or_formula": source_display,
                "live_cfs": live_cfs if live_cfs is not None else "",
                "normal_cfs": normal_cfs if normal_cfs is not None else "",
                "pct_of_normal": pct_of_normal if pct_of_normal is not None else "",
                "qa_flags": "; ".join(dedup_flags),
            }
        )

    # Orphaned active streamflows check
    orphaned_gages = [
        f"{s['id']} ({s.get('name', '')})"
        for s in lm.get("streamflows", [])
        if str(s["id"]) not in seen_direct_gages
    ]
    for og in orphaned_gages:
        hard_failures.append(f"ORPHANED_STREAMFLOW_GAGE: {og}")

    fieldnames = [
        "reach_order",
        "reach_id",
        "reach_name",
        "category",
        "reach_type",
        "attribution_mode",
        "length_miles",
        "source_id_or_formula",
        "live_cfs",
        "normal_cfs",
        "pct_of_normal",
        "qa_flags",
    ]
    with open(output_csv_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    print(f"[audit] Exported {len(rows)} reaches to {output_csv_path} (date_key={date_key})")
    print(f"[audit] Attribution modes: {mode_counts}")
    print(f"[audit] Direct gages assigned: {len(seen_direct_gages)} | Orphaned streamflows: {len(orphaned_gages)}")
    if warnings:
        print(f"[audit] Informational warnings ({len(warnings)}): {', '.join(warnings)}")
    if hard_failures:
        print(f"[audit] HARD FAILURES ({len(hard_failures)}):", file=sys.stderr)
        for msg in hard_failures:
            print(f"  [FAIL] {msg}", file=sys.stderr)
        return 1

    print("[audit] PASSED: 0 hard integrity failures.")
    return 0


if __name__ == "__main__":
    sys.exit(run_audit())
