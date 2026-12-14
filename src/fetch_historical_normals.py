#!/usr/bin/env python3
"""
Fetches USGS historical daily-mean streamflow normals for all dashboard gauge sites.
Writes web/data/historical_normals.json:
  { "09380000": { "09-29": 8400, "09-30": 8350, ... }, ... }
  (keys are MM-DD, values are long-term daily mean in cfs)
"""
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from src.water_data.stations_config import USGS_STREAMFLOW_SITES

GAUGE_SITES = list(USGS_STREAMFLOW_SITES.keys()) + [
    "09307000",  # Green River near Ouray, UT (historical POR)
    "09400000",  # Little Colorado near Winslow, AZ (historical POR)
]

def main():
    """Rebuild normals tables from archived RDB into SQLite and export historical_normals.json."""
    from scripts.build_database import main as rebuild_database
    from scripts.export_sqlite_to_json import DB_PATH, export_historical_normals, get_conn

    if not os.path.exists(DB_PATH):
        rebuild_database()
    conn = get_conn(DB_PATH)
    try:
        export_historical_normals(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
