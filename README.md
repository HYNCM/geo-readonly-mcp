<!-- mcp-name: io.github.HYNCM/geo-readonly-mcp -->

# geo-readonly-mcp

English | [简体中文](README.zh-CN.md)

[![CI](https://github.com/HYNCM/geo-readonly-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/HYNCM/geo-readonly-mcp/actions/workflows/ci.yml)
[![Release](https://github.com/HYNCM/geo-readonly-mcp/actions/workflows/release.yml/badge.svg)](https://github.com/HYNCM/geo-readonly-mcp/actions/workflows/release.yml)
[![PyPI](https://img.shields.io/pypi/v/geo-readonly-mcp.svg)](https://pypi.org/project/geo-readonly-mcp/)
[![GHCR](https://img.shields.io/badge/ghcr.io-hyncm%2Fgeo--readonly--mcp-blue)](https://github.com/HYNCM/geo-readonly-mcp/pkgs/container/geo-readonly-mcp)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](pyproject.toml)

**A production-grade, config-driven, lightweight read-only Spatial MCP Server** built on **PostGIS 3.7 / DuckDB 2.0 + H3 + GDAL/Rasterio + exactextract** (targeting **MCP `2026-07-28`** & **FastMCP 4.x**).

Instead of dumping raw SQL or megabyte GeoJSON polygons into an LLM's context window, `geo-readonly-mcp` exposes **7 narrow-domain atomic read-only tools**, enforces **kernel-level read-only isolation**, bridges vector & raster data via **64-bit H3 hexagons**, and lets you plug in your own spatial data via **`layers.yaml`** with zero code changes.

![geo-readonly-mcp Demo](assets/demo.gif)

---

## Why `geo-readonly-mcp`?

| Capability | Typical Text-to-SQL / GIS MCP | `geo-readonly-mcp` |
|---|---|---|
| **Read-Only Security Boundary** | Regex / SQL AST checks or `readOnlyHint` (bypassable via `pg_read_file`, `COPY TO PROGRAM`, or `SET enable_external_access=true`) | **Kernel-level fail-closed**: PostGIS `geo_mcp_ro` + `FORCE ROW LEVEL SECURITY`, DuckDB `SET lock_configuration = true`, `GDAL_SKIP` set pre-import + explicit `driver="GTiff"` |
| **Token & Payload Budget** | Raw 15-decimal GeoJSON polygons explode LLM context | **5-tier compression**: attribute-only default, 5-decimal truncation, topology-preserving simplify, H3 summaries (~50–350 cells), and `geo://results/{handle_id}` handles |
| **Geodesy & H3 Guardrails** | Silent `(lat, lon)` swaps, `EPSG:3857` area distortion, OOM on high-res polyfill | Strict `lon`/`lat` fields, WGS84 ellipsoidal math (`pyproj.Geod`), polyfill circuit breaker (50,000 cells), spatial k-anonymity |
| **Bring Your Own Data** | Hardcoded tables/paths in Python | **Declarative `layers.yaml`** supporting PostGIS views, Hilbert-sorted GeoParquet, COGs, and STAC 1.1 catalogs |

### Best For / When NOT to Use

- **Best for**: Production **read-only** GIS/geospatial AI assistants querying **PostGIS**, **DuckDB / GeoParquet**, **H3 hexagons**, and **Cloud Optimized GeoTIFFs (COG) / STAC** — especially when you need strict multi-tenant RLS, SSRF/prompt-injection defense, WGS84 geodesic accuracy, and bounded LLM token budgets.
- **When NOT to use**: If you need **read-write** geometry editing (`INSERT`/`UPDATE`/`DELETE`), arbitrary ad-hoc SQL execution, or interactive desktop **QGIS GUI** automation.

---

## Architecture

```mermaid
flowchart LR
    Host["AI Host (Claude / Cursor / WorkBuddy / DSH / HTTP)"] -->|stdio or Streamable HTTP| Auth["Zero-Trust Layer (Host/Origin 421/403 + OAuth 2.1 + MCP Header -32020)"]
    Auth --> Server["FastMCP 4.x Server (7 Atomic Read-Only Tools + OTel + Payload Guard)"]
    Catalog["layers.yaml Catalog"] --> Server
    Server -->|Operational Vectors| PG["PostGIS 3.7 Adapter (PgBouncer SET LOCAL + Fail-Closed RLS)"]
    Server -->|Lakehouse / Local Fallback| Duck["Locked DuckDB 2.0 Sandbox (Hilbert GeoParquet + H3 UBIGINT + lock_configuration)"]
    Server -->|Windowed COG / STAC| Raster["Hardened GDAL/Rasterio + exactextract (SSRF Check + Driver Allowlist + SCL Mask)"]
    Server -->|Out-of-Band Results| Handles["geo://results/{handle_id} Store (Tenant-Bound + TTL)"]
```

---

## Quickstart

### Option 1: Run via `uvx` / `pip` / `.mcpb` (Zero-Config or Bring Your Own `layers.yaml`)

```bash
# Zero-config: point directly at your GeoParquet / COG / STAC folder via uvx
uvx geo-readonly-mcp --data-dir /path/to/spatial_data --transport stdio

# Or install and generate layers.yaml + auto-merge into Cursor / Claude Desktop / WorkBuddy / DSH:
pip install geo-readonly-mcp
geo-readonly-mcp init --data-dir /path/to/spatial_data --client cursor --dry-run
geo-readonly-mcp init --data-dir /path/to/spatial_data --client claude-desktop
geo-readonly-mcp init --data-dir /path/to/spatial_data --client workbuddy --dry-run
geo-readonly-mcp init --data-dir /path/to/spatial_data --client dsh --dry-run
# Verify environment, extensions, and GDAL hardening (add --fix on first uvx run to pre-install DuckDB spatial):
geo-readonly-mcp doctor --fix --config /path/to/spatial_data/layers.yaml
geo-readonly-mcp doctor --config /path/to/spatial_data/layers.yaml
```

> **Desktop & Agent Bundles (`.mcpb` / WorkBuddy / DSH)**:
> - **Claude Desktop**: Download `geo-readonly-mcp.mcpb` from GitHub Releases for one-click `.mcpb` v0.4 `uv` installation;
> - **Tencent WorkBuddy**: Use `geo-readonly-mcp-workbuddy-connector.zip` from Releases (source in [integrations/workbuddy/](integrations/workbuddy/README.md)) or `config/workbuddy_mcp_config.json`;
> - **DeepSeek Harness (DSH)**: Install the Cordis bundle in [integrations/dsh/](integrations/dsh/README.md) via `dsh plugin --profile web add` (`mcp__geo_readonly__*`).

### Option 2: Run Locally with Sample InSAR Data

```bash
git clone https://github.com/HYNCM/geo-readonly-mcp.git
cd geo-readonly-mcp
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev,raster]"
.venv/bin/python scripts/generate_sample_data.py
.venv/bin/pytest -v
```

Start the server:
```bash
# Local stdio (Claude Desktop / Cursor)
.venv/bin/python -m geo_mcp.server --transport stdio --config config/layers.yaml

# Remote Stateless Streamable HTTP (OAuth 2.1 + Host/Origin protection)
GEO_MCP_OAUTH_REQUIRED=true .venv/bin/python -m geo_mcp.server --transport streamable-http --host 127.0.0.1 --port 8080
```

### Option 3: Docker & GHCR (`PostGIS 3.7 + PgBouncer + MCP`)

```bash
docker pull ghcr.io/hyncm/geo-readonly-mcp:latest
# Or spin up the full stack (PostGIS 3.7 + PgBouncer + auto-seeded InSAR data):
docker compose up --build
# Upgrading an existing PostGIS 3.7.0 container to 3.7.1:
# docker compose pull postgis && docker compose up -d postgis
# (If you have geography GiST/SP-GiST/BRIN indexes near poles/±180°, run REINDEX per PostGIS 3.7.1 notes.)
```

---

## Bring Your Own Data with `layers.yaml`

Configure any PostGIS view, GeoParquet file, projected or WGS84 COG raster (e.g., UTM `EPSG:326xx` is reprojected transparently), or STAC catalog in `layers.yaml` (SQL identifiers are strictly validated at startup; set `tenant_column: null` for shared single-tenant/public datasets):

```yaml
layers:
  - layer_id: my_assets
    title: Municipal Water Pipelines
    source_type: vector
    backend: geoparquet # or duckdb_table / postgis_view / cog / stac_catalog
    uri_or_table: "${DATA_DIR}/pipelines.parquet"
    crs: EPSG:4326
    crs_epoch: "CGCS2000 (ITRF97@2000.0)"
    vertical_datum: "1985 National Height Datum (Qingdao)"
    bbox_wgs84: [116.35, 39.80, 116.75, 40.05]
    geometry_type: point
    id_column: asset_id
    lon_column: lon
    lat_column: lat
    tenant_column: tenant_id
```

Starter templates are included in `config/templates/`:
- [insar_layers.yaml](config/templates/insar_layers.yaml) — Urban InSAR infrastructure deformation monitoring
- [agriculture_ndvi_layers.yaml](config/templates/agriculture_ndvi_layers.yaml) — Agricultural index insurance & Sentinel-2 NDVI/SCL
- [urban_emergency_layers.yaml](config/templates/urban_emergency_layers.yaml) — Urban flood depth & emergency shelter screening

---

## 7 Atomic Read-Only Tools

| Tool | Engine | Purpose & Guardrails |
|---|---|---|
| `catalog_discover_layers` | `LayersCatalog` | List configured vector/lakehouse/raster/STAC layers with CRS, epoch, vertical datum, and `ttlMs`. |
| `vector_query_nearby` | PostGIS 3.7 / DuckDB | Exact WGS84 spheroidal distance search (`radius_m <= 50,000`, `limit <= 100`, geometry off by default). |
| `vector_spatial_summary` | PostGIS 3.7 / DuckDB | AOI validation/repair (`make_valid`), geodesic area (`km²`), grouped stats + `geo://results/{id}` handle. |
| `h3_aggregate_region` | DuckDB 2.0 + H3 | `UBIGINT` aggregation, `auto` resolution (50–350 cells), polyfill circuit breaker, k-anonymity, `filters`, 15-hex output. |
| `raster_inspect_stac_cog` | GDAL / Rasterio | Zero-pixel-download header, CRS, band, nodata, and overview inspection (`layer_id`, `stac:<id>`, STAC `.json`, COG URI). |
| `raster_zonal_stats_h3` | GDAL + `exactextract` | Windowed coverage-weighted zonal stats (`AOI <= 25 km²`, H3 res 8–12, `layer_id`/`stac:<id>`/`asset_key`) with SCL masking. |
| `resource_fetch_handle` | `HandleStore` | Tenant-bound paginated retrieval for `geo://results/{handle_id}` handles. |

---

## 12-Item Red-Line Verification Matrix

| # | Red-Line Control | Verification Test |
|---|---|---|
| 1 | MCP `2026-07-28` header check (`-32020`), clean `stdio` JSON-RPC stdout, schema annotations | [test_01_protocol_and_schemas.py](tests/test_01_protocol_and_schemas.py) |
| 2 | OAuth 2.1 `aud`/`iss`/`exp` & tenant claim enforcement, No Token Passthrough, Host/Origin `421`/`403` | [test_02_auth_and_origin.py](tests/test_02_auth_and_origin.py) |
| 3 | PostGIS `geo_mcp_ro` least-privilege SQL, `REVOKE EXECUTE` on `pg_read_file`/`pg_ls_dir` | [test_03_postgis_hardening.py](tests/test_03_postgis_hardening.py) |
| 4 | PgBouncer `BEGIN READ ONLY` + `SET LOCAL app.current_tenant` + fail-closed `FORCE ROW LEVEL SECURITY` | [test_03_postgis_hardening.py](tests/test_03_postgis_hardening.py) |
| 5 | DuckDB `lock_configuration=true` blocking `SET enable_external_access=true`, `read_csv`, `INSTALL`, `ST_Read` | [test_04_duckdb_sandbox.py](tests/test_04_duckdb_sandbox.py) |
| 6 | GDAL pre-import `GDAL_SKIP`, `driver="GTiff"`, disguised `<VRTDataset>` rejection, SSRF & redirect blocks | [test_05_gdal_ssrf_and_raster.py](tests/test_05_gdal_ssrf_and_raster.py) |
| 7 | DuckDB `Rtree Index Scan` (1-to-N) & `Spatial Join` (N-to-M) plan verification | [test_04_duckdb_sandbox.py](tests/test_04_duckdb_sandbox.py) |
| 8 | H3 polyfill circuit breaker, `(lat, lon)` order, dynamic BBox-to-Res, spatial k-anonymity, `res=12` | [test_06_h3_and_geodesy.py](tests/test_06_h3_and_geodesy.py) |
| 9 | WGS84 ellipsoidal area accuracy vs `EPSG:3857` distortion + explicit `vertical_datum` | [test_06_h3_and_geodesy.py](tests/test_06_h3_and_geodesy.py) |
| 10 | 5-tier payload compression & `max_response_bytes` budget guard | [test_07_payload_and_telemetry.py](tests/test_07_payload_and_telemetry.py) |
| 11 | OpenTelemetry low-cardinality spans, `isError` -> `StatusCode.ERROR`, coordinate redaction | [test_07_payload_and_telemetry.py](tests/test_07_payload_and_telemetry.py) |
| 12 | 30-case Golden InSAR QA evaluation + `layers.yaml` SQL injection & custom catalog tests | [test_08_golden_qa_eval.py](tests/test_08_golden_qa_eval.py), [test_09_layers_config.py](tests/test_09_layers_config.py) |

---

## Publishing to PyPI & GHCR

Tagging `v*` (e.g. `git tag v0.1.0 && git push origin v0.1.0`) triggers [.github/workflows/release.yml](.github/workflows/release.yml) to:
1. Run the full `pytest` suite.
2. Build and push `ghcr.io/hyncm/geo-readonly-mcp` using `GITHUB_TOKEN`.
3. Build `sdist`/`wheel` and publish to PyPI via **OIDC Trusted Publishing** (configure `HYNCM/geo-readonly-mcp` -> `.github/workflows/release.yml` -> environment `pypi` on `pypi.org`, or set `PYPI_API_TOKEN` in repository secrets).

## License

Apache License 2.0 — see [LICENSE](LICENSE).
