# Global Community Launch Posts (Hacker News / Reddit / Cloud-Native Geo)

---

## 1. Hacker News — Show HN

**Title:**
`Show HN: Geo-readonly-mcp – Kernel-locked PostGIS/DuckDB + H3 + GDAL MCP server`

**Body:**
Hi HN,

I built **geo-readonly-mcp**, an open-source (Apache-2.0) read-only Model Context Protocol (MCP) server for connecting AI agents (Claude Desktop, Cursor, or stateless Streamable HTTP clients) to **PostGIS 3.6**, **DuckDB 2.0**, **H3**, and **Cloud Optimized GeoTIFFs (COG)** without exposing raw SQL or blowing up the LLM context window.

Repo: https://github.com/HYNCM/geo-readonly-mcp  
PyPI: `uvx geo-readonly-mcp --transport stdio`

**Why I built it:**
1. **App-level SQL checks fail under indirect prompt injection.** Regex/AST "read-only" wrappers get bypassed via `pg_read_file`, `COPY TO PROGRAM`, or `SET enable_external_access = true`. Here, PostGIS uses a dedicated `geo_mcp_ro` role + fail-closed `FORCE ROW LEVEL SECURITY`, DuckDB executes `SET lock_configuration = true` after loading signed extensions, and GDAL sets `GDAL_SKIP` before `rasterio` is imported plus explicit `driver="GTiff"` at `open()` and SSRF/redirect checks.
2. **Raw GeoJSON destroys token budgets.** Instead of returning 15-decimal polygons, the 7 atomic tools default to attribute-only or 5-decimal simplified results, aggregate into 50–350 H3 hexagons (`UBIGINT` internally, 15-char hex at JSON boundary), and offload large geometries to tenant-bound `geo://results/{handle_id}` handles.
3. **Geodesy guardrails.** Explicit `(lon, lat)` fields, WGS84 ellipsoidal math (`pyproj.Geod`) instead of `EPSG:3857` area distortion, polyfill circuit breakers, and windowed `exactextract` zonal stats with SCL quality masking.
4. **Bring your own data via `layers.yaml`.** Includes starter templates for InSAR subsidence monitoring, water utilities, agricultural NDVI, and urban flood screening.

Feedback and security reviews are very welcome!

---

## 2. Reddit (`r/gis` & `r/mcp` & `r/LocalLLaMA`)

**Title (`r/gis`):**
`Built an open-source read-only Spatial MCP server (PostGIS + DuckDB 2.0 + H3 + GDAL/exactextract) with kernel-level isolation and layers.yaml config`

**Title (`r/mcp`):**
`geo-readonly-mcp: A defense-in-depth read-only geospatial MCP server (uvx / Docker / OAuth 2.1 / H3)`

**Post Body:**
If you've tried hooking Claude or Cursor up to PostGIS or GeoParquet, you've probably hit two walls:
- Sending raw GeoJSON polygons eats tens of thousands of tokens immediately.
- "Read-only" SQL regex filters are brittle, and `lat/lon` vs `lon/lat` or `EPSG:3857` area calculations silently produce wrong numbers.

I put together **[geo-readonly-mcp](https://github.com/HYNCM/geo-readonly-mcp)** (`pip install geo-readonly-mcp` / `uvx geo-readonly-mcp`) to solve this cleanly:
- **7 narrow-domain read-only tools** (`catalog_discover_layers`, `vector_query_nearby`, `vector_spatial_summary`, `h3_aggregate_region`, `raster_inspect_stac_cog`, `raster_zonal_stats_h3`, `resource_fetch_handle`).
- **Config-driven `layers.yaml`**: plug in your own PostGIS views, Hilbert-sorted GeoParquet, COGs, or STAC catalogs with SQL identifier validation.
- **24 automated red-team & geodesy tests** covering DuckDB `lock_configuration=true`, disguised `<VRTDataset>` `.tif` rejection, SSRF redirect blocking, fail-closed tenant RLS, and H3 res 3–12 aggregation.

Demo GIF & quickstart are in the README: https://github.com/HYNCM/geo-readonly-mcp

---

## 3. DuckDB / Cloud-Native Geo Community Post

**Title:**
`Using DuckDB 2.0 (lock_configuration=true + spatial + h3) as a sandboxed lakehouse engine for Spatial MCP`

**Key talking points:**
- How we use a 4-stage irreversible DuckDB 2.0 initialization sequence (`read_only=True` -> load pre-installed extensions -> disable `autoload`/`community_extensions` -> `SET enable_external_access = false; SET lock_configuration = true;`) plus SQL template blocking `ST_Read`/`COPY`.
- Verifying `Rtree Index Scan` (1-to-N) and `Spatial Join` (N-to-M) plans in pytest, plus Hilbert-sorted GeoParquet bounding-box pruning.
- Bridging GeoParquet point clouds with windowed COG rasters via H3 + `exactextract`.
