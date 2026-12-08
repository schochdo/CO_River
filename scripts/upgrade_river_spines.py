#!/usr/bin/env python3
"""
Upgrade data/river_spines.geojson to high-resolution NHD geometry (~8-15m tolerance)
and append missing orphan-reservoir tributaries (Strawberry River, Homestake Creek).

Preserves exact welded confluence endpoints from the existing spines.
"""

import heapq
import json
import math
import os
from shapely.geometry import LineString

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPINES_PATH = os.path.join(REPO_ROOT, "data", "river_spines.geojson")

RAW_MAP = {
    "colorado_mainstem": "web/data/co_river_raw.geojson",
    "green_river": "web/data/green_river_raw.geojson",
    "gunnison_river": "web/data/gunnison_river_raw.geojson",
    "sanjuan_river": "web/data/sanjuan_river_raw.geojson",
    "yampa_river": "web/data/yampa_river_raw.geojson",
    "dolores_river": "web/data/tributaries/dolores_river_raw.geojson",
    "blue_river": "web/data/tributaries/blue_river_raw.geojson",
    "fryingpan_river": "web/data/tributaries/fryingpan_river_raw.geojson",
    "salt_river": "web/data/tributaries/salt_river_raw.geojson",
    "verde_river": "web/data/tributaries/verde_river_raw.geojson",
    "gila_river": "web/data/tributaries/gila_river_raw.geojson",
    "williams_fork": "web/data/tributaries/williams_fork_raw.geojson",
    "muddy_creek_co": "web/data/tributaries/muddy_creek_co_raw.geojson",
    "little_colorado_river": "web/data/tributaries/little_colorado_river_raw.geojson",
    "virgin_river": "web/data/tributaries/virgin_river_raw.geojson",
    "white_river": "web/data/tributaries/white_river_raw.geojson",
    "roaring_fork_river": "web/data/tributaries/roaring_fork_river_raw.geojson",
    "duchesne_river": "web/data/tributaries/duchesne_river_raw.geojson",
    "price_river": "web/data/tributaries/price_river_raw.geojson",
    "little_snake_river": "web/data/tributaries/little_snake_river_raw.geojson",
    "uncompahgre_river": "web/data/tributaries/uncompahgre_river_raw.geojson",
    "san_rafael_river": "web/data/tributaries/san_rafael_river_raw.geojson",
    "dirty_devil_river": "web/data/tributaries/dirty_devil_river_raw.geojson",
    "escalante_river": "web/data/tributaries/escalante_river_raw.geojson",
    "animas_river": "web/data/tributaries/animas_river_raw.geojson",
    "paria_river": "web/data/tributaries/paria_river_raw.geojson",
    "muddy_river": "web/data/tributaries/muddy_river_raw.geojson",
    "kanab_creek": "web/data/tributaries/kanab_creek_raw.geojson",
    "havasu_creek": "web/data/tributaries/havasu_creek_raw.geojson",
    "bill_williams_river": "web/data/tributaries/bill_williams_river_raw.geojson",
    "san_pedro_river": "web/data/tributaries/san_pedro_river_raw.geojson",
    "eagle_river": "web/data/tributaries/eagle_river_raw.geojson",
    "fraser_river": "web/data/tributaries/fraser_river_raw.geojson",
}


def dkm(a, b):
    lat = 0.5 * (a[1] + b[1])
    return math.hypot((b[0] - a[0]) * math.cos(math.radians(lat)), b[1] - a[1]) * 111.32


def line_len(coords):
    return sum(dkm(coords[i], coords[i + 1]) for i in range(len(coords) - 1))


def nearest_point_on_line(coords, pt):
    best_d = 1e9
    best_p = coords[0]
    for c in coords:
        d = dkm(c, pt)
        if d < best_d:
            best_d = d
            best_p = c
    return best_p, best_d


def stitch_raw(raw_rel_path, start_pt, end_pt, tol=0.00008):
    with open(os.path.join(REPO_ROOT, raw_rel_path)) as f:
        fc = json.load(f)
    segs = []
    for feat in fc["features"]:
        g = feat["geometry"]
        if g["type"] == "LineString":
            segs.append(g["coordinates"])
        elif g["type"] == "MultiLineString":
            segs.extend(g["coordinates"])

    grid = {}
    nodes = []

    def get_node(pt):
        gx, gy = int(pt[0] / 0.0005), int(pt[1] / 0.0005)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for idx in grid.get((gx + dx, gy + dy), ()):
                    if abs(nodes[idx][0] - pt[0]) < 0.0006 and abs(nodes[idx][1] - pt[1]) < 0.0006:
                        return idx
        idx = len(nodes)
        nodes.append((pt[0], pt[1]))
        grid.setdefault((gx, gy), []).append(idx)
        return idx

    adj = {}
    for c in segs:
        if len(c) < 2:
            continue
        u = get_node(c[0])
        v = get_node(c[-1])
        if u == v:
            continue
        L = line_len(c)
        adj.setdefault(u, []).append((v, L, c))
        adj.setdefault(v, []).append((u, L, list(reversed(c))))

    # Bridge tiny NHD gaps (< 2.5 km) with penalty so real flowlines are strongly preferred
    cgrid = {}
    for i, n in enumerate(nodes):
        cgrid.setdefault((int(n[0] / 0.03), int(n[1] / 0.03)), []).append(i)
    for i, n in enumerate(nodes):
        cx, cy = int(n[0] / 0.03), int(n[1] / 0.03)
        existing = {v for v, _, _ in adj.get(i, ())}
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in cgrid.get((cx + dx, cy + dy), ()):
                    if j <= i or j in existing:
                        continue
                    d = dkm(n, nodes[j])
                    if d < 2.5:
                        adj.setdefault(i, []).append((j, d * 6.0, [list(n), list(nodes[j])]))
                        adj.setdefault(j, []).append((i, d * 6.0, [list(nodes[j]), list(n)]))

    s_idx = min(range(len(nodes)), key=lambda i: dkm(nodes[i], start_pt))
    e_idx = min(range(len(nodes)), key=lambda i: dkm(nodes[i], end_pt))

    dist = {s_idx: 0.0}
    prev = {}
    pq = [(0.0, s_idx)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist.get(u, 1e18):
            continue
        if u == e_idx:
            break
        for v, w, c in adj.get(u, ()):
            nd = d + w
            if nd < dist.get(v, 1e18):
                dist[v] = nd
                prev[v] = (u, c)
                heapq.heappush(pq, (nd, v))

    if e_idx not in prev:
        return None
    path_segs = []
    cur = e_idx
    while cur != s_idx:
        u, c = prev[cur]
        path_segs.append(c)
        cur = u
    path_segs.reverse()

    coords = []
    for c in path_segs:
        if coords and coords[-1] == c[0]:
            coords.extend(c[1:])
        else:
            coords.extend(c)
    ls = LineString(coords).simplify(tol, preserve_topology=True)
    return [[round(x, 5), round(y, 5)] for x, y in ls.coords]


def main():
    with open(SPINES_PATH) as f:
        sp = json.load(f)

    by_id = {}
    total_pts_before = 0
    total_pts_after = 0

    for feat in sp["features"]:
        sid = feat["properties"]["spine_id"]
        old_c = feat["geometry"]["coordinates"]
        total_pts_before += len(old_c)
        if sid in RAW_MAP:
            old_L = line_len(old_c)
            new_c = stitch_raw(RAW_MAP[sid], old_c[0], old_c[-1], tol=0.00008)
            if new_c:
                # Preserve exact welded confluence mouth if original was snapped
                if dkm(new_c[-1], old_c[-1]) > 0.05:
                    new_c.append([round(old_c[-1][0], 5), round(old_c[-1][1], 5)])
                new_L = line_len(new_c)
                if 0.85 <= (new_L / old_L) <= 1.25:
                    feat["geometry"]["coordinates"] = new_c
                    feat["properties"]["length_km"] = round(new_L, 2)
                    feat["properties"]["vertex_count"] = len(new_c)
        total_pts_after += len(feat["geometry"]["coordinates"])
        by_id[sid] = feat

    # Add Strawberry River (UT) connecting Strawberry Reservoir & Starvation Reservoir to Duchesne River
    straw_c = stitch_raw(
        "web/data/tributaries/strawberry_river_raw.geojson",
        (-111.20, 40.25),
        (-110.39, 40.165),
        tol=0.00008,
    )
    assert straw_c, "Failed to stitch Strawberry River"
    duch_c = by_id["duchesne_river"]["geometry"]["coordinates"]
    weld_pt, weld_d = nearest_point_on_line(duch_c, straw_c[-1])
    if weld_d > 0.02:
        straw_c.append([round(weld_pt[0], 5), round(weld_pt[1], 5)])
    straw_feat = {
        "type": "Feature",
        "properties": {
            "spine_id": "strawberry_river",
            "category": "minor_tributary",
            "length_km": round(line_len(straw_c), 2),
            "vertex_count": len(straw_c),
        },
        "geometry": {"type": "LineString", "coordinates": straw_c},
    }

    # Add Homestake Creek (CO) connecting Homestake Reservoir & Homestake Dam to Eagle River
    home_c = stitch_raw(
        "web/data/tributaries/homestake_creek_raw.geojson",
        (-106.470, 39.355),
        (-106.380, 39.500),
        tol=0.00008,
    )
    assert home_c, "Failed to stitch Homestake Creek"
    # Prepend Homestake Reservoir basin centerline -> Homestake Dam so the spine enters the reservoir
    if dkm(home_c[0], (-106.470, 39.355)) > 0.5:
        home_c = [[-106.475, 39.345], [-106.470, 39.355], [-106.462, 39.368]] + home_c
    eagle_c = by_id["eagle_river"]["geometry"]["coordinates"]
    e_weld, e_d = nearest_point_on_line(eagle_c, home_c[-1])
    if e_d > 0.02:
        home_c.append([round(e_weld[0], 5), round(e_weld[1], 5)])
    home_feat = {
        "type": "Feature",
        "properties": {
            "spine_id": "homestake_creek",
            "category": "minor_tributary",
            "length_km": round(line_len(home_c), 2),
            "vertex_count": len(home_c),
        },
        "geometry": {"type": "LineString", "coordinates": home_c},
    }

    # Replace or append the 2 new spines cleanly (idempotent)
    sp["features"] = [
        f for f in sp["features"]
        if f["properties"]["spine_id"] not in ("strawberry_river", "homestake_creek")
    ] + [straw_feat, home_feat]

    with open(SPINES_PATH, "w") as f:
        json.dump(sp, f)

    print(f"Upgraded {len(sp['features'])} spines: {total_pts_before} -> {total_pts_after + len(straw_c) + len(home_c)} total vertices")
    print(f"  strawberry_river: {len(straw_c)} pts, {straw_feat['properties']['length_km']} km (welded to Duchesne, d={weld_d:.2f} km)")
    print(f"  homestake_creek : {len(home_c)} pts, {home_feat['properties']['length_km']} km (welded to Eagle, d={e_d:.2f} km)")


if __name__ == "__main__":
    main()
