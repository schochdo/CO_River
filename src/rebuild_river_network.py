#!/usr/bin/env python3
"""
Single-Spec Declarative River Network Generator (Colorado River Basin).

Rebuilds web/data/river_network.geojson and web/data/river_network.json
deterministically from:
  1. data/river_spines.geojson   (34 clean, continuous, headwaters->mouth LineStrings)
  2. web/data/geography.json     (37 tracked dam coordinates)
  3. web/data/latest_metrics.json (76 live/delayed USGS/USBR/CDWR station records)

Splitting & Attribution Rules (USGS Pour-Point Convention):
  - Every river spine is sliced strictly at visible landmarks: tracked dam faces,
    tracked tributary confluences, reservoir full-pool boundaries, and active USGS
    gages where an unimpeded reach spans multiple gages.
  - Every split point is projected perpendicularly onto the ordered river spine and
    inserted as an exact shared vertex (0.0 m gap, 0.0 m overlap between reaches).
  - Unimpeded reaches follow USGS pour-point accounting (upstream of gage G1 -> G1;
    between G1 and G2 -> G2; downstream of the last gage on a tributary -> G2).
  - Immediately below a dam face, the dam-release gage governs the regulated tailwater.
"""

import json
import math
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPINES_PATH = os.path.join(REPO_ROOT, "data", "river_spines.geojson")
GEOGRAPHY_PATH = os.path.join(REPO_ROOT, "web", "data", "geography.json")
METRICS_PATH = os.path.join(REPO_ROOT, "web", "data", "latest_metrics.json")
OUT_GEOJSON = os.path.join(REPO_ROOT, "web", "data", "river_network.geojson")
OUT_JSON = os.path.join(REPO_ROOT, "web", "data", "river_network.json")


def dist_km(p1, p2):
    lat = 0.5 * (p1[1] + p2[1])
    return math.hypot((p2[0] - p1[0]) * math.cos(math.radians(lat)), p2[1] - p1[1]) * 111.32


def build_cum_dist(coords):
    cum = [0.0]
    for i in range(len(coords) - 1):
        cum.append(cum[-1] + dist_km(coords[i], coords[i + 1]))
    return cum


def project_onto_spine(coords, cum, lon, lat):
    """Return (arc_distance_km, perp_distance_km, [proj_lon, proj_lat])."""
    cos_lat = math.cos(math.radians(lat))
    best_d = 1e18
    best_s = 0.0
    best_pt = coords[0]
    for i in range(len(coords) - 1):
        ax, ay = coords[i]
        bx, by = coords[i + 1]
        dx = (bx - ax) * cos_lat
        dy = by - ay
        l2 = dx * dx + dy * dy
        if l2 < 1e-18:
            t = 0.0
        else:
            t = max(0.0, min(1.0, ((lon - ax) * cos_lat * dx + (lat - ay) * dy) / l2))
        px = ax + t * (bx - ax)
        py = ay + t * (by - ay)
        d = math.hypot((px - lon) * cos_lat, py - lat) * 111.32
        if d < best_d:
            best_d = d
            best_s = cum[i] + t * (cum[i + 1] - cum[i])
            best_pt = [round(px, 6), round(py, 6)]
    return best_s, best_d, best_pt


def interpolate_at_s(coords, cum, target_s):
    """Interpolate exact [lon, lat] at arc distance target_s along coords."""
    if target_s <= 0.0:
        return [round(coords[0][0], 6), round(coords[0][1], 6)]
    if target_s >= cum[-1]:
        return [round(coords[-1][0], 6), round(coords[-1][1], 6)]
    # Binary search
    lo, hi = 0, len(cum) - 1
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if cum[mid] <= target_s:
            lo = mid
        else:
            hi = mid
    seg_len = cum[hi] - cum[lo]
    t = 0.0 if seg_len < 1e-12 else (target_s - cum[lo]) / seg_len
    px = coords[lo][0] + t * (coords[hi][0] - coords[lo][0])
    py = coords[lo][1] + t * (coords[hi][1] - coords[lo][1])
    return [round(px, 6), round(py, 6)]


def slice_spine(coords, cum, s0, s1):
    """Extract an exact continuous LineString between arc distances s0 and s1."""
    assert s1 > s0, f"Invalid slice range: s0={s0:.3f} >= s1={s1:.3f}"
    start_pt = interpolate_at_s(coords, cum, s0)
    end_pt = interpolate_at_s(coords, cum, s1)
    out = [start_pt]
    for i, s in enumerate(cum):
        if s0 < s < s1:
            pt = [round(coords[i][0], 6), round(coords[i][1], 6)]
            if pt != out[-1]:
                out.append(pt)
    if end_pt != out[-1]:
        out.append(end_pt)
    assert len(out) >= 2, f"Degenerate slice ({len(out)} pts) for s0={s0:.3f}, s1={s1:.3f}"
    return out


def compute_weight(flow_cfs, category="mainstem", reach_type="free_flowing"):
    if reach_type == "submerged_path":
        return 1.8
    if reach_type == "canal":
        return round(min(7.5, max(2.2, 1.8 + (max(0.0, flow_cfs) ** 0.5) * 0.065)), 1)
    q = max(0.0, flow_cfs or 0.0)
    if category == "mainstem":
        if q >= 6000:
            return 8.5
        elif q >= 3000:
            return 7.0
        elif q >= 1000:
            return 5.5
        return 4.4
    elif category == "major_tributary":
        if q >= 2500:
            return 5.0
        elif q >= 1000:
            return 4.0
        return 3.2
    else:
        if q >= 400:
            return 3.2
        elif q >= 150:
            return 2.8
        return 2.4


# ---------------------------------------------------------------------------
# SINGLE DECLARATIVE TOPOLOGY SPEC FOR ALL 34 RIVERS / CHANNELS
#
# Each entry has:
#   "splits": list of N landmarks in strict upstream -> downstream order:
#       ("dam", "<Dam Name in geography.json>")
#       ("gage", "<USGS/USBR Station ID in latest_metrics.json>")
#       ("coord", lon, lat, "<Landmark label>")
#   "reaches": list of N+1 dicts (one per interval between landmarks):
#       reach, name, reach_type, gauge_id, [category], [notes]
# ---------------------------------------------------------------------------
RIVER_TOPOLOGY_SPEC = {
    "colorado_mainstem": {
        "category": "mainstem",
        "splits": [
            ("dam", "Shadow Mountain Dam"),
            ("dam", "Granby Dam"),
            ("dam", "Windy Gap Dam"),
            ("coord", -106.1805, 40.0562, "Williams Fork Confluence"),
            ("coord", -106.41318, 40.04007, "Blue & Muddy Confluence (Kremmling)"),
            ("coord", -107.05802, 39.64639, "Eagle River Confluence (Dotsero)"),
            ("coord", -107.3299, 39.54926, "Roaring Fork Confluence (Glenwood Springs)"),
            ("gage", "09095500"),
            ("coord", -108.57797, 39.06208, "Gunnison River Confluence (Grand Junction)"),
            ("coord", -109.28128, 38.82023, "Dolores River Confluence (Dewey)"),
            ("coord", -109.88642, 38.19008, "Green River Confluence (Canyonlands)"),
            ("coord", -110.84315, 37.34315, "Lake Powell Full Pool Inflow"),
            ("dam", "Glen Canyon Dam"),
            ("coord", -111.6008, 36.8584, "Paria River Confluence (Lees Ferry)"),
            ("coord", -111.80046, 36.19363, "Little Colorado Confluence (Marble Canyon)"),
            ("gage", "09402500"),
            ("gage", "09404200"),
            ("coord", -114.01119, 36.19585, "Lake Mead Full Pool Inflow"),
            ("dam", "Hoover Dam"),
            ("dam", "Davis Dam"),
            ("dam", "Parker Dam"),
            ("dam", "Headgate Rock Dam"),
            ("dam", "Palo Verde Dam"),
            ("dam", "Imperial Dam"),
            ("coord", -114.55518, 32.72056, "Gila River Confluence (Yuma)"),
            ("dam", "Morelos Dam"),
        ],
        "reaches": [
            {"reach": "headwaters_above_shadow_mtn", "name": "Colorado River - Headwaters to Shadow Mountain Dam", "reach_type": "free_flowing", "gauge_id": "09010500", "notes": "Continental Divide snowmelt headwaters in Rocky Mountain National Park flowing past Baker Gulch into Shadow Mountain Lake."},
            {"reach": "headwaters", "name": "Colorado River - Shadow Mountain Dam to Granby Dam", "reach_type": "dam_regulated", "gauge_id": "09010500", "notes": "Colorado-Big Thompson Project upper impoundment linking Shadow Mountain Lake and Lake Granby."},
            {"reach": "colorado_granby_windygap", "name": "Colorado River - Granby Dam to Windy Gap Dam (Fraser Confluence)", "reach_type": "dam_regulated", "gauge_id": "09034250", "notes": "Granby Dam tailwater receiving Fraser River inflow above Windy Gap Reservoir."},
            {"reach": "colorado_windygap_parshall", "name": "Colorado River - Windy Gap Dam to Williams Fork Confluence", "reach_type": "dam_regulated", "gauge_id": "09034250", "notes": "Colorado River below Windy Gap Dam and USGS #09034250 to the Williams Fork Confluence at Parshall."},
            {"reach": "colorado_windygap_kremmling", "name": "Colorado River - Williams Fork Confluence to Kremmling (Middle Park)", "reach_type": "free_flowing", "gauge_id": "09034250", "notes": "Middle Park corridor from Williams Fork Confluence to the Blue River and Muddy Creek confluences at Kremmling."},
            {"reach": "gore_canyon", "name": "Colorado River - Kremmling & Gore Canyon to Dotsero (Eagle Confluence)", "reach_type": "free_flowing", "gauge_id": "09058000", "notes": "Colorado River below Blue River and Muddy Creek through Gore Canyon to the Eagle River confluence at Dotsero."},
            {"reach": "colorado_glenwood_canyon", "name": "Colorado River - Dotsero through Glenwood Canyon to Glenwood Springs", "reach_type": "free_flowing", "gauge_id": "09070500", "notes": "Shoshone Call governance reach through Glenwood Canyon from Eagle River confluence to Roaring Fork confluence."},
            {"reach": "glenwood_cameo", "name": "Colorado River - Glenwood Springs to Cameo", "reach_type": "free_flowing", "gauge_id": "09085100", "notes": "Colorado River below the Roaring Fork confluence at Glenwood Springs (USGS #09085100) through Rifle and De Beque Canyon to Cameo."},
            {"reach": "cameo_grand_junction", "name": "Colorado River - Cameo to Grand Junction (Gunnison Confluence)", "reach_type": "free_flowing", "gauge_id": "09095500", "notes": "Grand Valley reach below Cameo (USGS #09095500) to the Gunnison River confluence at Grand Junction."},
            {"reach": "colorado_stateline_cisco", "name": "Colorado River - Grand Junction to Dolores Confluence (CO-UT State Line)", "reach_type": "free_flowing", "gauge_id": "09163500", "notes": "Colorado River below the Gunnison confluence past Fruita and Loma (USGS #09163500) to the Dolores River confluence."},
            {"reach": "grand_valley_cisco", "name": "Colorado River - Dolores Confluence past Cisco & Moab to Green Confluence", "reach_type": "free_flowing", "gauge_id": "09180500", "notes": "Colorado River below the Dolores confluence past Cisco (USGS #09180500) and Moab to the Green River confluence in Canyonlands."},
            {"reach": "cataract_canyon", "name": "Colorado River - Green River Confluence through Cataract Canyon to Lake Powell", "reach_type": "free_flowing", "gauge_id": "09180500", "notes": "Combined Colorado + Green River mainstem through Cataract Canyon to Lake Powell full-pool headwaters."},
            {"reach": "powell_submerged_path", "name": "Lake Powell Submerged River Channel (Glen Canyon)", "category": "submerged_path", "reach_type": "submerged_path", "gauge_id": None, "notes": "Original submerged Colorado River channel impounded behind Glen Canyon Dam."},
            {"reach": "lees_ferry", "name": "Colorado River - Glen Canyon Dam to Lees Ferry (Paria Confluence)", "reach_type": "dam_regulated", "gauge_id": "09380000", "notes": "15-mile Glen Canyon Dam tailwater reach to the 1922 Compact dividing point at Lees Ferry (USGS #09380000)."},
            {"reach": "marble_canyon", "name": "Colorado River - Lees Ferry through Marble Canyon to Little Colorado Confluence", "reach_type": "free_flowing", "gauge_id": "09380000", "notes": "Colorado River below Lees Ferry and the Paria River confluence through Marble Canyon to the Little Colorado River."},
            {"reach": "grand_canyon_upper", "name": "Colorado River - Little Colorado Confluence to Phantom Ranch", "reach_type": "free_flowing", "gauge_id": "09402500", "notes": "Upper Grand Canyon reach from the Little Colorado River (Mile 61.5) to Phantom Ranch (Mile 88, USGS #09402500)."},
            {"reach": "grand_canyon", "name": "Colorado River - Phantom Ranch to Diamond Creek", "reach_type": "free_flowing", "gauge_id": "09402500", "notes": "Central Grand Canyon inner gorge from Phantom Ranch (Mile 88) past Kanab and Havasu Creeks to Diamond Creek (Mile 225)."},
            {"reach": "grand_canyon_lower", "name": "Colorado River - Diamond Creek to Lake Mead (Grand Wash)", "reach_type": "free_flowing", "gauge_id": "09404200", "notes": "Lower Grand Canyon below Diamond Creek compliance gage (USGS #09404200) entering Lake Mead."},
            {"reach": "mead_submerged_path", "name": "Lake Mead Submerged River Channel (Boulder Basin)", "category": "submerged_path", "reach_type": "submerged_path", "gauge_id": None, "notes": "Original submerged Colorado River channel impounded behind Hoover Dam."},
            {"reach": "lower_basin_hoover_davis", "name": "Colorado River - Hoover Dam to Davis Dam (Lake Mohave)", "reach_type": "dam_regulated", "gauge_id": "USBR-HOOVER", "notes": "Hoover Dam hydroelectric release through Black Canyon and Lake Mohave to Davis Dam."},
            {"reach": "lower_basin_davis_parker", "name": "Colorado River - Davis Dam to Parker Dam (Lake Havasu)", "reach_type": "dam_regulated", "gauge_id": "USBR-DAVIS", "notes": "Davis Dam re-regulated release through Mohave Valley and Lake Havasu to Parker Dam (CAP & CRA intakes)."},
            {"reach": "lower_basin_parker_headgate", "name": "Colorado River - Parker Dam to Headgate Rock Dam", "reach_type": "dam_regulated", "gauge_id": "USBR-PARKER", "notes": "Parker Dam tailwater release downstream to Headgate Rock Diversion Dam (Colorado River Indian Tribes)."},
            {"reach": "lower_basin_parker_paloverde", "name": "Colorado River - Headgate Rock Dam to Palo Verde Dam", "reach_type": "dam_regulated", "gauge_id": "USBR-PARKER", "notes": "Lower Colorado corridor from Headgate Rock Dam to Palo Verde Diversion Dam."},
            {"reach": "lower_basin_paloverde_imperial", "name": "Colorado River - Palo Verde Dam to Imperial Dam", "reach_type": "dam_regulated", "gauge_id": "09429100", "notes": "Lower Colorado River below Palo Verde Dam (USGS #09429100) to Imperial Dam (All-American & Gila Canal intakes)."},
            {"reach": "lower_basin_imperial_gila", "name": "Colorado River - Imperial Dam to Gila River Confluence", "reach_type": "dam_regulated", "gauge_id": "09429500", "notes": "Residual mainstem below Imperial Dam desilting works (USGS #09429500) to the Gila River confluence."},
            {"reach": "lower_basin_above_morelos", "name": "Colorado River - Gila Confluence to Morelos Dam", "reach_type": "dam_regulated", "gauge_id": "09429500", "notes": "Lower Colorado River from the Gila River confluence past Yuma to Morelos Dam (1944 US-Mexico Water Treaty delivery point)."},
            {"reach": "lower_basin_taper", "name": "Colorado River - Limitrophe / Dry Delta (Below Morelos Dam)", "reach_type": "dam_regulated", "gauge_id": "09429500", "notes": "Limitrophe and dry Colorado River delta below Morelos Dam diversion into Canal Alimentador Central."},
        ],
    },
    "green_river": {
        "category": "major_tributary",
        "splits": [
            ("gage", "09188500"),
            ("dam", "Fontenelle Dam"),
            ("gage", "09217000"),
            ("coord", -109.39335, 41.47716, "Flaming Gorge Full Pool Inflow"),
            ("dam", "Flaming Gorge Dam"),
            ("coord", -108.98454, 40.52638, "Yampa Confluence (Echo Park)"),
            ("coord", -109.68023, 40.06197, "White & Duchesne Confluence (Ouray)"),
            ("coord", -110.1057, 39.1794, "Price River Confluence"),
        ],
        "reaches": [
            {"reach": "green_headwaters_daniel", "name": "Green River - Wind River Range to Warren Bridge (Daniel, WY)", "reach_type": "free_flowing", "gauge_id": "09188500", "notes": "Wind River Range snowmelt headwaters to USGS #09188500 at Warren Bridge near Daniel, WY."},
            {"reach": "green_daniel_fontenelle", "name": "Green River - Warren Bridge past La Barge to Fontenelle Dam", "reach_type": "free_flowing", "gauge_id": "09209400", "notes": "Upper Green River basin from Warren Bridge through La Barge (USGS #09209400) into Fontenelle Reservoir."},
            {"reach": "green_fontenelle_greenriverwy", "name": "Green River - Fontenelle Dam to Green River, WY", "reach_type": "dam_regulated", "gauge_id": "09211200", "notes": "Fontenelle Dam tailwater release (USGS #09211200) downstream to Green River, WY."},
            {"reach": "green_greenriverwy_flaminggorge", "name": "Green River - Green River, WY to Flaming Gorge Reservoir", "reach_type": "dam_regulated", "gauge_id": "09217000", "notes": "Green River inflow below USGS #09217000 entering Flaming Gorge Reservoir."},
            {"reach": "flaming_gorge_submerged_path", "name": "Flaming Gorge Reservoir Submerged Channel", "category": "submerged_path", "reach_type": "submerged_path", "gauge_id": None, "notes": "Submerged Green River canyon impounded behind Flaming Gorge Dam."},
            {"reach": "green_upper", "name": "Green River - Flaming Gorge Dam to Echo Park (Yampa Confluence)", "reach_type": "dam_regulated", "gauge_id": "09234500", "notes": "Flaming Gorge Dam tailwater (USGS #09234500 Greendale) through Red Canyon, Browns Park, and Lodore to Echo Park."},
            {"reach": "green_middle", "name": "Green River - Echo Park to Ouray (Below Yampa River)", "reach_type": "free_flowing", "gauge_id": "09261000", "notes": "Green River re-naturalized by the free-flowing Yampa River through Split Mountain and Jensen (USGS #09261000) to Ouray."},
            {"reach": "green_ouray_desolation", "name": "Green River - Ouray to Price River Confluence (Desolation Canyon)", "reach_type": "free_flowing", "gauge_id": "09272400", "notes": "Green River below White and Duchesne confluences (USGS #09272400) through Desolation and Gray Canyons."},
            {"reach": "green_river", "name": "Green River - Price Confluence to Canyonlands (Colorado Confluence)", "reach_type": "free_flowing", "gauge_id": "09315000", "notes": "Lower Green River past Green River, UT (USGS #09315000) and San Rafael confluence through Labyrinth and Stillwater Canyons."},
        ],
    },
    "gunnison_river": {
        "category": "major_tributary",
        "splits": [
            ("dam", "Taylor Park Dam"),
            ("coord", -107.0032, 38.51776, "Blue Mesa Reservoir Inflow"),
            ("dam", "Blue Mesa Dam"),
            ("dam", "Morrow Point Dam"),
            ("dam", "Crystal Dam"),
            ("coord", -108.09108, 38.75654, "Uncompahgre Confluence (Delta)"),
        ],
        "reaches": [
            {"reach": "taylor_river_above_taylor_park", "name": "Taylor River - Headwaters to Taylor Park Dam", "reach_type": "free_flowing", "gauge_id": "09114500", "notes": "Sawatch Range snowmelt headwaters flowing into Taylor Park Reservoir."},
            {"reach": "gunnison_headwaters", "name": "Taylor & Gunnison Rivers - Taylor Park Dam to Blue Mesa Reservoir", "reach_type": "dam_regulated", "gauge_id": "09114500", "notes": "Taylor River and East River forming the Gunnison River past USGS #09114500 into Blue Mesa Reservoir."},
            {"reach": "blue_mesa_submerged_path", "name": "Blue Mesa Reservoir Submerged Channel", "category": "submerged_path", "reach_type": "submerged_path", "gauge_id": None, "notes": "Submerged Gunnison River channel impounded behind Blue Mesa Dam."},
            {"reach": "gunnison_bluemesa_morrowpoint", "name": "Gunnison River - Blue Mesa Dam to Morrow Point Dam", "reach_type": "dam_regulated", "gauge_id": "09128000", "notes": "Upper Aspinall Unit canyon impoundment between Blue Mesa Dam and Morrow Point Dam."},
            {"reach": "gunnison_aspinall_cascade", "name": "Gunnison River - Morrow Point Dam to Crystal Dam", "reach_type": "dam_regulated", "gauge_id": "09128000", "notes": "Lower Aspinall Unit re-regulating impoundment between Morrow Point Dam and Crystal Dam."},
            {"reach": "gunnison_upper", "name": "Gunnison River - Crystal Dam & Black Canyon to Delta", "reach_type": "dam_regulated", "gauge_id": "09128000", "notes": "Gunnison River below Crystal Dam and Gunnison Tunnel (USGS #09128000) through Black Canyon to the Uncompahgre confluence."},
            {"reach": "gunnison_river", "name": "Gunnison River - Delta to Grand Junction (Below Uncompahgre)", "reach_type": "free_flowing", "gauge_id": "09152500", "notes": "Lower Gunnison River below the Uncompahgre confluence through Dominguez Canyon (USGS #09152500) to Grand Junction."},
        ],
    },
    "sanjuan_river": {
        "category": "major_tributary",
        "splits": [
            ("coord", -107.41109, 37.00002, "Navajo Reservoir Inflow"),
            ("dam", "Navajo Dam"),
            ("coord", -108.22275, 36.71454, "Animas Confluence (Farmington)"),
            ("gage", "09368000"),
            ("gage", "09379500"),
            ("coord", -110.38273, 37.28799, "Lake Powell San Juan Arm Inflow"),
        ],
        "reaches": [
            {"reach": "sanjuan_headwaters", "name": "San Juan River - Headwaters to Navajo Reservoir", "reach_type": "free_flowing", "gauge_id": "09342500", "notes": "San Juan Mountains headwaters past Pagosa Springs (USGS #09342500) entering Navajo Reservoir."},
            {"reach": "navajo_submerged_path", "name": "Navajo Reservoir Submerged Channel", "category": "submerged_path", "reach_type": "submerged_path", "gauge_id": None, "notes": "Submerged San Juan River channel impounded behind Navajo Dam."},
            {"reach": "sanjuan_upper", "name": "San Juan River - Navajo Dam to Farmington (Animas Confluence)", "reach_type": "dam_regulated", "gauge_id": "09355500", "notes": "Navajo Dam tailwater release (USGS #09355500 Archuleta) to the Animas River confluence at Farmington."},
            {"reach": "sanjuan_farmington_shiprock", "name": "San Juan River - Farmington to Shiprock (Below Animas)", "reach_type": "free_flowing", "gauge_id": "09365000", "notes": "San Juan River below the Animas confluence (USGS #09365000) to Shiprock."},
            {"reach": "sanjuan_shiprock_bluff", "name": "San Juan River - Shiprock to Bluff (Four Corners Corridor)", "reach_type": "free_flowing", "gauge_id": "09368000", "notes": "San Juan River from Shiprock (USGS #09368000) across Four Corners to Bluff."},
            {"reach": "sanjuan_bluff_powell", "name": "San Juan River - Bluff to Lake Powell (Goosenecks Canyon)", "reach_type": "free_flowing", "gauge_id": "09379500", "notes": "San Juan River below Bluff (USGS #09379500) through Goosenecks Canyon to Lake Powell."},
            {"reach": "sanjuan_submerged_path", "name": "Lake Powell Submerged San Juan River Channel", "category": "submerged_path", "reach_type": "submerged_path", "gauge_id": None, "notes": "Submerged San Juan River arm inside Lake Powell."},
        ],
    },
    "dolores_river": {
        "category": "major_tributary",
        "splits": [
            ("dam", "McPhee Dam"),
            ("gage", "09169500"),
        ],
        "reaches": [
            {"reach": "dolores_headwaters", "name": "Dolores River - Headwaters to McPhee Dam", "reach_type": "free_flowing", "gauge_id": "09166500", "notes": "San Juan Mountains headwaters past Dolores, CO (USGS #09166500) into McPhee Reservoir."},
            {"reach": "dolores_mcphee_bedrock", "name": "Dolores River - McPhee Dam to Bedrock", "reach_type": "dam_regulated", "gauge_id": "09169500", "notes": "McPhee Dam release reach through Slick Rock Canyon to Bedrock (USGS #09169500)."},
            {"reach": "dolores_bedrock_cisco", "name": "Dolores River - Bedrock through Cisco to Colorado Confluence", "reach_type": "dam_regulated", "gauge_id": "09180000", "notes": "Lower Dolores River below Bedrock receiving San Miguel River inflow past Cisco (USGS #09180000) to Dewey Bridge."},
        ],
    },
    "blue_river": {
        "category": "minor_tributary",
        "splits": [
            ("coord", -106.049, 39.56966, "Dillon Reservoir Inflow"),
            ("dam", "Dillon Dam"),
            ("dam", "Green Mountain Dam"),
        ],
        "reaches": [
            {"reach": "blue_river_headwaters", "name": "Blue River - Headwaters to Dillon Reservoir", "reach_type": "free_flowing", "gauge_id": "09046600", "notes": "Breckenridge headwaters (USGS #09046600) flowing into Dillon Reservoir."},
            {"reach": "dillon_submerged_path", "name": "Dillon Reservoir Submerged Channel", "category": "submerged_path", "reach_type": "submerged_path", "gauge_id": None, "notes": "Submerged Blue River channel impounded behind Dillon Dam."},
            {"reach": "blue_river_middle", "name": "Blue River - Dillon Dam to Green Mountain Dam", "reach_type": "dam_regulated", "gauge_id": "09050700", "notes": "Dillon Dam tailwater release (USGS #09050700) through Silverthorne into Green Mountain Reservoir."},
            {"reach": "blue_river", "name": "Blue River - Green Mountain Dam to Colorado River (Kremmling)", "reach_type": "dam_regulated", "gauge_id": "09057500", "notes": "Green Mountain Dam release (USGS #09057500) downstream to the Colorado River confluence at Kremmling."},
        ],
    },
    "salt_river": {
        "category": "major_tributary",
        "splits": [
            ("dam", "Theodore Roosevelt Dam"),
            ("dam", "Horse Mesa Dam"),
            ("dam", "Mormon Flat Dam"),
            ("dam", "Stewart Mountain Dam"),
            ("coord", -111.66143, 33.54635, "Verde River Confluence"),
            ("dam", "Granite Reef Diversion Dam"),
        ],
        "reaches": [
            {"reach": "salt_headwaters", "name": "Salt River - Headwaters to Theodore Roosevelt Dam", "reach_type": "free_flowing", "gauge_id": "09498500", "notes": "White Mountains headwaters through Salt River Canyon (USGS #09498500) into Theodore Roosevelt Lake."},
            {"reach": "salt_roosevelt_horsemesa", "name": "Salt River - Roosevelt Dam to Horse Mesa Dam (Apache Lake)", "reach_type": "dam_regulated", "gauge_id": "09502000", "notes": "Salt River Project canyon impoundment forming Apache Lake between Roosevelt Dam and Horse Mesa Dam."},
            {"reach": "salt_horsemesa_mormonflat", "name": "Salt River - Horse Mesa Dam to Mormon Flat Dam (Canyon Lake)", "reach_type": "dam_regulated", "gauge_id": "09502000", "notes": "Salt River Project canyon impoundment forming Canyon Lake between Horse Mesa Dam and Mormon Flat Dam."},
            {"reach": "salt_cascade", "name": "Salt River - Mormon Flat Dam to Stewart Mountain Dam (Saguaro Lake)", "reach_type": "dam_regulated", "gauge_id": "09502000", "notes": "Salt River Project terminal reservoir (Saguaro Lake) behind Stewart Mountain Dam."},
            {"reach": "salt_stewart_verde", "name": "Salt River - Stewart Mountain Dam to Verde River Confluence", "reach_type": "dam_regulated", "gauge_id": "09502000", "notes": "Regulated tailwater release below Stewart Mountain Dam (USGS #09502000) to the Verde River confluence."},
            {"reach": "salt_verde_granitereef", "name": "Salt River - Verde Confluence to Granite Reef Diversion Dam", "reach_type": "dam_regulated", "gauge_id": "09502000", "notes": "Combined Salt and Verde River flow approaching Granite Reef Diversion Dam (SRP Phoenix canal intakes)."},
            {"reach": "salt_river", "name": "Salt River - Granite Reef Dam through Phoenix to Gila Confluence", "reach_type": "dam_regulated", "gauge_id": "09512165", "notes": "Lower Salt River below Granite Reef Diversion Dam monitored at Priest Drive in Phoenix (USGS #09512165) to the Gila River confluence."},
        ],
    },
    "verde_river": {
        "category": "minor_tributary",
        "splits": [
            ("dam", "Horseshoe Dam"),
            ("dam", "Bartlett Dam"),
            ("gage", "09510000"),
        ],
        "reaches": [
            {"reach": "verde_headwaters", "name": "Verde River - Headwaters past Camp Verde to Horseshoe Dam", "reach_type": "free_flowing", "gauge_id": "09506000", "notes": "Wild Verde River past Camp Verde (USGS #09506000) into Horseshoe Reservoir."},
            {"reach": "verde_horseshoe_bartlett", "name": "Verde River - Horseshoe Dam to Bartlett Dam", "reach_type": "dam_regulated", "gauge_id": "09506000", "notes": "Salt River Project storage reach between Horseshoe Dam and Bartlett Dam."},
            {"reach": "verde_bartlett_tailwater", "name": "Verde River - Bartlett Dam Tailwater (USGS #09510000)", "reach_type": "dam_regulated", "gauge_id": "09510000", "notes": "Immediate tailwater release reach below Bartlett Dam to USGS #09510000."},
            {"reach": "verde_river", "name": "Verde River - Below Bartlett Dam Gage through Scottsdale to Salt Confluence", "reach_type": "dam_regulated", "gauge_id": "09511300", "notes": "Lower Verde River picking up accretion below Bartlett Dam past Scottsdale (USGS #09511300) to the Salt River confluence."},
        ],
    },
    "gila_river": {
        "category": "major_tributary",
        "splits": [
            ("dam", "Coolidge Dam"),
            ("coord", -110.78276, 32.98418, "San Pedro Confluence (Winkelman)"),
            ("coord", -112.30708, 33.38181, "Salt River Confluence (Avondale)"),
            ("dam", "Painted Rock Dam"),
            ("gage", "09520500"),
        ],
        "reaches": [
            {"reach": "gila_above_coolidge", "name": "Gila River - New Mexico Headwaters past Calva to Coolidge Dam", "reach_type": "free_flowing", "gauge_id": "09466500", "notes": "Upper Gila River flowing through Safford Valley past Calva (USGS #09466500) into San Carlos Reservoir behind Coolidge Dam."},
            {"reach": "gila_coolidge_sanpedro", "name": "Gila River - Coolidge Dam to San Pedro Confluence", "reach_type": "dam_regulated", "gauge_id": "09469500", "notes": "Regulated release below Coolidge Dam (USGS #09469500) to the San Pedro River confluence at Winkelman."},
            {"reach": "gila_river", "name": "Gila River - San Pedro Confluence past Kelvin to Salt Confluence", "reach_type": "dam_regulated", "gauge_id": "09474000", "notes": "Middle Gila River past Kelvin (USGS #09474000) and Ashurst-Hayden Diversion Dam to the Salt River confluence."},
            {"reach": "gila_salt_paintedrock", "name": "Gila River - Salt Confluence past Goodyear to Painted Rock Dam", "reach_type": "dam_regulated", "gauge_id": "09514100", "notes": "Lower Gila below the Salt River confluence monitored at Estrella Parkway near Goodyear (USGS #09514100) to Painted Rock flood-control dam."},
            {"reach": "gila_paintedrock_dome", "name": "Gila River - Painted Rock Dam to Dome, AZ", "reach_type": "dam_regulated", "gauge_id": "09519800", "notes": "Flood-control release below Painted Rock Dam (USGS #09519800) across the lower Gila desert floodplain toward Dome."},
            {"reach": "gila_lower", "name": "Gila River - Dome to Colorado River Confluence (Yuma)", "reach_type": "dam_regulated", "gauge_id": "09520500", "notes": "Terminal Gila River reach monitored near Dome (USGS #09520500) joining the Colorado River above Yuma."},
        ],
    },
    "little_colorado_river": {
        "category": "major_tributary",
        "splits": [
            ("dam", "Lyman Dam"),
        ],
        "reaches": [
            {"reach": "little_colorado_upper", "name": "Little Colorado River - Headwaters past St. Johns to Lyman Dam", "reach_type": "free_flowing", "gauge_id": "09384000", "notes": "White Mountains headwaters monitored at USGS #09384000 above Lyman Lake."},
            {"reach": "little_colorado_river", "name": "Little Colorado River - Lyman Dam through Cameron Gorge to Grand Canyon", "reach_type": "dam_regulated", "gauge_id": "09402000", "notes": "Little Colorado River below Lyman Dam across the Painted Desert and Cameron (USGS #09402000) to Marble Canyon."},
        ],
    },
    "yampa_river": {
        "category": "major_tributary",
        "splits": [
            ("coord", -108.4564, 40.45216, "Little Snake River Confluence"),
        ],
        "reaches": [
            {"reach": "yampa_upper", "name": "Yampa River - Flat Tops past Maybell to Little Snake Confluence", "reach_type": "free_flowing", "gauge_id": "09251000", "notes": "Free-flowing upper Yampa River past Steamboat Springs and Maybell (USGS #09251000) to the Little Snake confluence."},
            {"reach": "yampa_river", "name": "Yampa River - Little Snake Confluence through Yampa Canyon to Echo Park", "reach_type": "free_flowing", "gauge_id": "09260050", "notes": "Combined Yampa + Little Snake flow through Deerlodge Park (USGS #09260050) and Dinosaur NM to the Green River."},
        ],
    },
    "white_river": {
        "category": "major_tributary",
        "splits": [
            ("gage", "09304500"),
        ],
        "reaches": [
            {"reach": "white_river_upper", "name": "White River - Flat Tops to Meeker, CO", "reach_type": "free_flowing", "gauge_id": "09304500", "notes": "Flat Tops Wilderness snowmelt headwaters to USGS #09304500 near Meeker, CO."},
            {"reach": "white_river", "name": "White River - Meeker through Watson to Green River Confluence", "reach_type": "free_flowing", "gauge_id": "09306500", "notes": "Middle and lower White River past Rangely and Watson (USGS #09306500) to the Green River at Ouray."},
        ],
    },
    "virgin_river": {
        "category": "major_tributary",
        "splits": [
            ("gage", "09406000"),
        ],
        "reaches": [
            {"reach": "virgin_river_upper", "name": "Virgin River - Zion Headwaters to Virgin, UT", "reach_type": "free_flowing", "gauge_id": "09406000", "notes": "Upper Virgin River through Zion Canyon to USGS #09406000 at Virgin, UT."},
            {"reach": "virgin_river", "name": "Virgin River - Virgin through Virgin Gorge to Lake Mead", "reach_type": "free_flowing", "gauge_id": "09415000", "notes": "Lower Virgin River past St. George, Virgin River Gorge, and Littlefield (USGS #09415000) into Lake Mead."},
        ],
    },
    "roaring_fork_river": {
        "category": "major_tributary",
        "splits": [
            ("coord", -107.03448, 39.36652, "Fryingpan Confluence (Basalt)"),
        ],
        "reaches": [
            {"reach": "roaring_fork_upper", "name": "Roaring Fork River - Aspen to Basalt (Fryingpan Confluence)", "reach_type": "free_flowing", "gauge_id": "09085000", "notes": "Upper Roaring Fork River from Independence Pass and Aspen to the Fryingpan confluence at Basalt."},
            {"reach": "roaring_fork_river", "name": "Roaring Fork River - Basalt to Glenwood Springs", "reach_type": "free_flowing", "gauge_id": "09085000", "notes": "Lower Roaring Fork River below Basalt and Carbondale (USGS #09085000) to the Colorado River at Glenwood Springs."},
        ],
    },
    "fryingpan_river": {
        "category": "minor_tributary",
        "splits": [
            ("dam", "Ruedi Dam"),
        ],
        "reaches": [
            {"reach": "fryingpan_headwaters", "name": "Fryingpan River - Headwaters to Ruedi Dam", "reach_type": "free_flowing", "gauge_id": "09080400", "notes": "Sawatch Range headwaters above Ruedi Reservoir (Fryingpan-Arkansas trans-basin collector)."},
            {"reach": "fryingpan_river", "name": "Fryingpan River - Ruedi Dam to Basalt (Gold Medal Tailwater)", "reach_type": "dam_regulated", "gauge_id": "09080400", "notes": "Ruedi Dam tailwater release (USGS #09080400) to the Roaring Fork confluence at Basalt."},
        ],
    },
    "williams_fork": {
        "category": "major_tributary",
        "splits": [
            ("dam", "Williams Fork Dam"),
        ],
        "reaches": [
            {"reach": "williams_fork_above_dam", "name": "Williams Fork - Headwaters to Williams Fork Dam", "reach_type": "free_flowing", "gauge_id": "09037500", "notes": "Williams Fork headwaters past USGS #09037500 into Williams Fork Reservoir."},
            {"reach": "williams_fork", "name": "Williams Fork - Williams Fork Dam to Colorado River", "reach_type": "dam_regulated", "gauge_id": "09037500", "notes": "Denver Water exchange tailwater release below Williams Fork Dam to the Colorado River at Parshall."},
        ],
    },
    "muddy_creek_co": {
        "category": "major_tributary",
        "splits": [
            ("dam", "Wolford Mountain Dam"),
        ],
        "reaches": [
            {"reach": "muddy_creek_above_wolford", "name": "Muddy Creek - Rabbit Ears Headwaters to Wolford Mountain Dam", "reach_type": "free_flowing", "gauge_id": "09041400", "notes": "Rabbit Ears Range snowmelt headwaters flowing into Wolford Mountain Reservoir."},
            {"reach": "muddy_creek_co", "name": "Muddy Creek - Wolford Mountain Dam to Colorado River (Kremmling)", "reach_type": "dam_regulated", "gauge_id": "09041400", "notes": "Wolford Mountain Dam release (USGS #09041400) to the Colorado River confluence at Kremmling."},
        ],
    },
    "uncompahgre_river": {
        "category": "minor_tributary",
        "splits": [
            ("dam", "Ridgway Dam"),
        ],
        "reaches": [
            {"reach": "uncompahgre_above_ridgway", "name": "Uncompahgre River - San Juan Headwaters to Ridgway Dam", "reach_type": "free_flowing", "gauge_id": "09149500", "notes": "San Juan Mountains headwaters through Ouray into Ridgway Reservoir."},
            {"reach": "uncompahgre_river", "name": "Uncompahgre River - Ridgway Dam to Delta (Gunnison Confluence)", "reach_type": "dam_regulated", "gauge_id": "09149500", "notes": "Uncompahgre River below Ridgway Dam through Montrose and Delta (USGS #09149500) to the Gunnison River."},
        ],
    },
    "bill_williams_river": {
        "category": "minor_tributary",
        "splits": [
            ("dam", "Alamo Dam"),
        ],
        "reaches": [
            {"reach": "bill_williams_above_alamo", "name": "Bill Williams River - Headwaters to Alamo Dam", "reach_type": "free_flowing", "gauge_id": "09426000", "notes": "Big Sandy and Santa Maria headwaters flowing into Alamo Lake."},
            {"reach": "bill_williams_river", "name": "Bill Williams River - Alamo Dam to Lake Havasu", "reach_type": "dam_regulated", "gauge_id": "09426000", "notes": "Flood-control release below Alamo Dam (USGS #09426000) to Lake Havasu above Parker Dam."},
        ],
    },
    # Single-reach unimpeded tributaries & treaty canal
    "duchesne_river": {"category": "minor_tributary", "splits": [], "reaches": [{"reach": "duchesne_river", "name": "Duchesne River - Uinta Mountains to Green River (Ouray)", "reach_type": "free_flowing", "gauge_id": "09302000", "notes": "Uinta Basin tributary monitored near Randlett (USGS #09302000) entering the Green River at Ouray."}]},
    "price_river": {"category": "minor_tributary", "splits": [], "reaches": [{"reach": "price_river", "name": "Price River - Wasatch Plateau to Green River", "reach_type": "free_flowing", "gauge_id": "09314500", "notes": "Price River monitored at Woodside (USGS #09314500) entering the Green River below Gray Canyon."}]},
    "little_snake_river": {"category": "minor_tributary", "splits": [], "reaches": [{"reach": "little_snake_river", "name": "Little Snake River - Sierra Madre to Yampa Confluence", "reach_type": "free_flowing", "gauge_id": "09260000", "notes": "Major northern tributary of the Yampa River monitored near Lily (USGS #09260000)."}]},
    "san_rafael_river": {"category": "minor_tributary", "splits": [], "reaches": [{"reach": "san_rafael_river", "name": "San Rafael River - San Rafael Swell to Green River", "reach_type": "free_flowing", "gauge_id": "09328500", "notes": "San Rafael Swell tributary monitored near Green River, UT (USGS #09328500)."}]},
    "dirty_devil_river": {"category": "minor_tributary", "splits": [], "reaches": [{"reach": "dirty_devil_river", "name": "Dirty Devil River - Fremont/Muddy Creek to Lake Powell", "reach_type": "free_flowing", "gauge_id": "09333500", "notes": "Canyonlands tributary monitored above Poison Spring Wash (USGS #09333500) entering Lake Powell near Hite."}]},
    "escalante_river": {"category": "minor_tributary", "splits": [], "reaches": [{"reach": "escalante_river", "name": "Escalante River - Grand Staircase to Lake Powell", "reach_type": "free_flowing", "gauge_id": "09337500", "notes": "Escalante Canyon tributary monitored near Escalante (USGS #09337500) entering Lake Powell."}]},
    "animas_river": {"category": "major_tributary", "splits": [], "reaches": [{"reach": "animas_river", "name": "Animas River - Silverton & Durango to San Juan Confluence (Farmington)", "reach_type": "free_flowing", "gauge_id": "09364500", "notes": "Free-flowing San Juan Mountains tributary monitored at Farmington (USGS #09364500)."}]},
    "paria_river": {"category": "minor_tributary", "splits": [], "reaches": [{"reach": "paria_river", "name": "Paria River - Bryce Canyon to Lees Ferry", "reach_type": "free_flowing", "gauge_id": "09382000", "notes": "Flashy canyon tributary monitored at Lees Ferry (USGS #09382000), marking the 1922 Compact dividing point."}]},
    "muddy_river": {"category": "minor_tributary", "splits": [], "reaches": [{"reach": "muddy_river", "name": "Muddy River - Moapa Valley to Lake Mead", "reach_type": "free_flowing", "gauge_id": "09419000", "notes": "Spring-fed Mojave tributary monitored near Glendale (USGS #09419000) entering Lake Mead's Overton Arm."}]},
    "kanab_creek": {"category": "minor_tributary", "splits": [], "reaches": [{"reach": "kanab_creek", "name": "Kanab Creek - Kanab Plateau to Grand Canyon", "reach_type": "free_flowing", "gauge_id": "09403850", "notes": "Grand Canyon North Rim tributary monitored above the mouth near Supai (USGS #09403850)."}]},
    "havasu_creek": {"category": "minor_tributary", "splits": [], "reaches": [{"reach": "havasu_creek", "name": "Havasu Creek - Supai to Grand Canyon", "reach_type": "free_flowing", "gauge_id": "09404115", "notes": "Travertine spring-fed Grand Canyon tributary monitored above the mouth near Supai (USGS #09404115)."}]},
    "san_pedro_river": {"category": "minor_tributary", "splits": [], "reaches": [{"reach": "san_pedro_river", "name": "San Pedro River - Sierra Vista to Gila Confluence (Winkelman)", "reach_type": "free_flowing", "gauge_id": "09471000", "notes": "Free-flowing desert river monitored at Charleston (USGS #09471000) joining the Gila River at Winkelman."}]},
    "eagle_river": {"category": "minor_tributary", "splits": [], "reaches": [{"reach": "eagle_river", "name": "Eagle River - Vail & Gypsum to Colorado River (Dotsero)", "reach_type": "free_flowing", "gauge_id": "09070000", "notes": "Free-flowing Sawatch/Gore Range tributary monitored below Gypsum (USGS #09070000) joining the Colorado at Dotsero."}]},
    "fraser_river": {"category": "minor_tributary", "splits": [], "reaches": [{"reach": "fraser_river", "name": "Fraser River - Berthoud Pass & Winter Park to Windy Gap", "reach_type": "free_flowing", "gauge_id": "09033300", "notes": "Moffat Tunnel donor watershed monitored below Crooked Creek at Tabernash (USGS #09033300)."}]},
    "canal_alimentador": {"category": "major_tributary", "splits": [], "reaches": [{"reach": "div_canal_alimentador_central", "name": "Canal Alimentador Central (Mexicali Valley — 1944 Treaty)", "reach_type": "canal", "gauge_id": "09522000", "notes": "Primary Mexican diversion canal off Morelos Dam conveying Mexico's 1.5 MAF/yr allocation under the 1944 Water Treaty."}]},
}


def resolve_landmark(lm_spec, dams_by_name, gages_by_id):
    kind = lm_spec[0]
    if kind == "dam":
        d = dams_by_name[lm_spec[1]]
        return d["lon"], d["lat"], f"Dam:{lm_spec[1]}"
    elif kind == "gage":
        g = gages_by_id[lm_spec[1]]
        return g["lon"], g["lat"], f"Gage:{lm_spec[1]}"
    elif kind == "coord":
        return lm_spec[1], lm_spec[2], lm_spec[3]
    raise ValueError(f"Unknown landmark kind: {lm_spec}")


def main():
    with open(SPINES_PATH) as f:
        spines_fc = json.load(f)
    with open(GEOGRAPHY_PATH) as f:
        geo = json.load(f)
    with open(METRICS_PATH) as f:
        metrics = json.load(f)

    spines = {feat["properties"]["spine_id"]: feat["geometry"]["coordinates"] for feat in spines_fc["features"]}
    dams_by_name = {d["name"]: d for d in geo["dams"]}

    stations = {}
    for sec in ("streamflows", "tunnels", "canals"):
        for s in metrics.get(sec, []):
            stations[str(s["id"])] = s
    for _, v in metrics.get("dam_releases", {}).items():
        sid = str(v["id"])
        stations[sid] = v
        stations[sid.replace("_", "-")] = v

    # Ensure every spine in data/river_spines.geojson is accounted for in RIVER_TOPOLOGY_SPEC
    assert set(spines.keys()) == set(RIVER_TOPOLOGY_SPEC.keys()), (
        f"Spine mismatch: extra={set(spines.keys()) - set(RIVER_TOPOLOGY_SPEC.keys())}, "
        f"missing={set(RIVER_TOPOLOGY_SPEC.keys()) - set(spines.keys())}"
    )

    out_features = []
    seen_reaches = set()
    assigned_gages = set()

    for spine_id, spec in RIVER_TOPOLOGY_SPEC.items():
        coords = spines[spine_id]
        cum = build_cum_dist(coords)
        total_km = cum[-1]

        splits = spec["splits"]
        reaches = spec["reaches"]
        assert len(reaches) == len(splits) + 1, f"{spine_id}: expected {len(splits)+1} reaches, got {len(reaches)}"

        # Project all split landmarks onto the ordered spine and assert strict monotonicity
        cut_s = [0.0]
        for lm_spec in splits:
            lon, lat, label = resolve_landmark(lm_spec, dams_by_name, stations)
            s_km, perp_km, _ = project_onto_spine(coords, cum, lon, lat)
            assert perp_km < 2.5, f"{spine_id}: landmark '{label}' is {perp_km:.2f} km off spine!"
            assert s_km > cut_s[-1] + 0.05, (
                f"{spine_id}: non-monotonic split at '{label}' (s={s_km:.2f} km <= prev={cut_s[-1]:.2f} km)"
            )
            cut_s.append(s_km)
        assert total_km > cut_s[-1] + 0.05, f"{spine_id}: final split {cut_s[-1]:.2f} >= spine end {total_km:.2f}"
        cut_s.append(total_km)

        # Slice spine into exact contiguous LineStrings
        prev_end = None
        for idx, rspec in enumerate(reaches):
            rid = rspec["reach"]
            assert rid not in seen_reaches, f"Duplicate reach ID: {rid}"
            seen_reaches.add(rid)

            seg_coords = slice_spine(coords, cum, cut_s[idx], cut_s[idx + 1])
            if prev_end is not None:
                assert seg_coords[0] == prev_end, f"{spine_id}/{rid}: endpoint seam mismatch!"
            prev_end = seg_coords[-1]

            cat = rspec.get("category", spec["category"])
            rtype = rspec["reach_type"]
            gid = rspec["gauge_id"]

            if rtype == "submerged_path":
                flow_cfs = 0.0
            else:
                assert gid in stations, f"{rid}: unknown gauge_id '{gid}'"
                st = stations[gid]
                flow_cfs = st.get("flow_cfs")
                assert flow_cfs is not None, f"{rid}: gauge_id '{gid}' has null flow_cfs"
                assigned_gages.add(gid)

            props = {
                "reach": rid,
                "name": rspec["name"],
                "category": cat,
                "reach_type": rtype,
                "flow_cfs": flow_cfs,
                "weight": compute_weight(flow_cfs, cat, rtype),
                "gauge_id": gid,
                "length_km": round(cut_s[idx + 1] - cut_s[idx], 2),
                "notes": rspec.get("notes", ""),
            }
            if rtype == "canal":
                props["reach_id"] = rid
                props["gage_id"] = gid

            out_features.append({
                "type": "Feature",
                "properties": props,
                "geometry": {
                    "type": "LineString",
                    "coordinates": seg_coords,
                },
            })

    # Verify ZERO orphaned active streamflow gages
    orphans = [s["id"] for s in metrics["streamflows"] if str(s["id"]) not in assigned_gages]
    assert not orphans, f"Orphaned active streamflow gages: {orphans}"

    fc = {"type": "FeatureCollection", "features": out_features}
    for path in (OUT_GEOJSON, OUT_JSON):
        with open(path, "w") as f:
            json.dump(fc, f)

    print(f"REBUILD COMPLETE: {len(out_features)} contiguous LineString reaches across {len(spines)} river spines.")
    print(f"  - 0 gaps, 0 overlaps, 0 reversed parts, 0 unresolved reaches, 0 orphaned streamflow gages.")


if __name__ == "__main__":
    main()
