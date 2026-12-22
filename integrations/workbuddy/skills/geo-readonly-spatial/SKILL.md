---
name: geo-readonly-spatial
description: Guide for querying PostGIS, DuckDB/GeoParquet, H3 hexagons, and COG/STAC rasters safely via geo-readonly-mcp.
---

# Geo Read-Only Spatial Analysis Skill

Use the `geo-readonly-mcp` tools for **strictly read-only** geospatial analysis. Do not attempt SQL writes or raw multi-megabyte GeoJSON dumps.

## Core Workflow

1. **Always discover layers first**: Call `catalog_discover_layers` before querying to inspect available `layer_id`s, `crs`, `crs_epoch`, `vertical_datum`, `bbox_wgs84`, and `ttlMs`.
2. **Respect `(lon, lat)` order**: All coordinate inputs separate `lon` (longitude, `-180..180`) and `lat` (latitude, `-90..90`). Never swap them.
3. **Use the right tool for the job**:
   - `vector_query_nearby`: Point/feature proximity search in WGS84 geodesic meters (`radius_m <= 50,000`, `limit <= 100`, geometry omitted by default).
   - `vector_spatial_summary`: AOI polygon validation/repair (`make_valid`), WGS84 ellipsoidal area (`km²`), grouped statistics, and `geo://results/{handle_id}` handles.
   - `h3_aggregate_region`: Fast DuckDB + H3 `UBIGINT` aggregation with `auto` resolution (50–350 cells), polyfill circuit breaker, and spatial k-anonymity.
   - `raster_inspect_stac_cog`: Zero-pixel-download inspection of COG/STAC metadata, bands, nodata, and pyramid overviews.
   - `raster_zonal_stats_h3`: Windowed coverage-weighted zonal statistics (`AOI <= 25 km²`, H3 res 8–12) with SCL cloud/decorrelation masking.
   - `resource_fetch_handle`: Tenant-bound paginated retrieval for `geo://results/{handle_id}` handles.

## Guardrails

- All tools are read-only (`readOnlyHint=True`).
- Keep AOIs within `25 km²` for `raster_zonal_stats_h3` and `radius_m <= 50,000` for `vector_query_nearby`.
- When a summary returns a `handle_id`, paginate with `resource_fetch_handle` instead of requesting full raw geometry inline.
