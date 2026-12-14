# Repository Map (Active Files Only)

Read this first instead of running exploratory directory scans or repo-wide greps.

## Frontend (`web/`)
| Area | Active Files | Role |
| :--- | :--- | :--- |
| **Main Dashboard** | `web/index.html`, `web/dashboard.js`, `web/editorial.css` | 4-Act Overview, Reservoir Storage/Heatmaps, Law of the River, Provenance modal |
| **3D Basin Map** | `web/map.html`, `web/map_embed.html`, `web/app.js`, `web/style.css` | MapLibre 3D terrain + hydrology entrypoint (`web/app.js` loads `web/js/*`) |
| **Map Modules** | `web/js/{state,apiSpecs,portalLinks,usgsClient,liveTelemetry,mapLayers,metricsAndPopups,sidebarTray,controls}.js` | Modularized map state, API snippets, portal links, shared USGS client, live telemetry, MapLibre layers, popups, drawer, controls |
| **Map Add-ons** | `web/flowReplay.js`, `web/cameraFlight.js` | 7D/30D replay engine + keyboard/3D camera flight |
| **Standalone Views** | `web/sankey.html`, `web/pipeline.html`, `web/telemetry.html` + `web/js/telemetry.js`, `web/ml_analysis.html`, `web/law.html`, `web/data_sources.html`, `web/methodology.html` | Water Budget Sankey, Transit Schematic, Gages Table, RBI Flashiness ML, Law, Data Sources, Methodology |

## Data Ingestion & Network (`src/`)
| File | Role |
| :--- | :--- |
| `src/fetch_water_data.py` + `src/water_data/{stations_config,usgs_client,providers,validation,sqlite_sync}.py` | Live USGS/CDWR/USBR ingestion (`--quiet` for compact output), validation, SQLite sync & JSON export |
| `src/fetch_historical_portal_data.py` | Historical reservoir storage/elevation matrices + Lees Ferry daily |
| `src/fetch_replay_7d.py`, `src/fetch_replay_30d.py` | 7-day and 30-day hydrograph replay matrices |
| `src/fetch_historical_normals.py` | Rebuilds `web/data/historical_normals.json` from SQLite |
| `src/rebuild_river_network.py` | Declarative HCU generator for `web/data/river_network.geojson` (119 reaches, 36 spines) |
| `src/audit_river_network.py` | 5-check HCU topology/bijection/mass-balance auditor → `qa_reach_audit.csv` |
| `src/compute_rbi_and_sentinels.py` | Richards-Baker Flashiness Index (WY 2016–2025) |

## Database, Build & QA (`scripts/`, `data/`, `.github/`)
| File | Role |
| :--- | :--- |
| `scripts/build_database.py` | Builds `data/colorado_river_basin.db` from `data/raw/` |
| `scripts/export_sqlite_to_json.py` | Exports 10 static JSON feeds into `web/data/` |
| `scripts/data_smoke_test.py` | SHA-256 manifest, SQLite/JSON parity, reach-gage bijection, claims register check |
| `scripts/audit_links.py` | External URL policy (`--offline`) & live HTTP 200 auditor |
| `scripts/check_link_lock.py` | Verifies `web/js/portalLinks.js` against `data/verified_links.csv` |
| `scripts/smoke_test.js` | Headless Chrome CDP layout/runtime check (`9 pages × 2 viewports`) |
| `scripts/release_check.sh` | Full release gate: recompiles AI transcript, runs `npm test`, checks `CHANGELOG.md` & `AI_LOG.md` |
| `scripts/sync_to_portfolio.sh` | Syncs `web/` + SQLite to `~/Documents/Antigravity/Website` (`schochdo.github.io`) |
| `.github/workflows/{ci.yml,update_data.yml}` | Push/PR test suite + weekly link audit; 6-hour automated telemetry refresh |

## Standard Commands
- **Full test suite:** `npm test`
- **JS syntax check:** `for f in web/*.js web/js/*.js; do node --check "$f"; done`
- **River network audit:** `.venv/bin/python3 src/audit_river_network.py`
- **Release check (incl. AI archive recompile):** `./scripts/release_check.sh`

## Do Not Read / Grep Whole Files
- `web/ai_complete_prompt_archive.html` (`8.6 MB`), `archive/`, `data/raw/`, `web/data/*.geojson`, `web/vendor/`
- Read only the top `~30–60` lines of `CHANGELOG.md` and `AI_LOG.md` when appending entries.
