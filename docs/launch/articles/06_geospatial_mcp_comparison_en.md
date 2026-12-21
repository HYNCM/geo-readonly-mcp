# Choosing a Geospatial MCP Server in 2026: Read-Only Security, Token Budgets, and PostGIS/DuckDB/GDAL Trade-offs

> When connecting Claude, Cursor, or production AI agents to geospatial databases and Earth Observation (EO) rasters, teams usually choose between four categories of Model Context Protocol (MCP) servers: **general SQL MCPs**, **general GIS/GDAL toolkits (`gis-mcp`, `gdal-mcp`)**, **desktop GIS bridges (QGIS MCP)**, and **narrow-domain production read-only servers (`geo-readonly-mcp`)**. Here is an engineering comparison to help you pick the right fit.

---

## 1. Side-by-Side Comparison

| Dimension | General SQL MCP (Postgres / DuckDB) | General GIS / GDAL MCP (`gis-mcp` / `gdal-mcp`) | Desktop GIS Bridge (QGIS MCP) | **`geo-readonly-mcp`** |
|---|---|---|---|---|
| **Primary Role** | Ad-hoc Text-to-SQL execution | Broad geometry/raster manipulation toolkit | Controlling a local QGIS Desktop session | **Production read-only spatial query & aggregation layer** |
| **Read-Only Security** | Often relies on regex/AST parsing or `BEGIN READ ONLY` (vulnerable to indirect prompt injection) | Local file/processing focus; typically no multi-tenant DB RLS | Tied to local desktop user permissions | **Kernel-level fail-closed**: PostGIS `geo_mcp_ro` + `FORCE ROW LEVEL SECURITY`, DuckDB `lock_configuration=true`, pre-import `GDAL_SKIP` + SSRF checks |
| **LLM Token Control** | `ST_AsGeoJSON(geom)` easily blows up context windows | Caller must manage geometry verbosity | Desktop project state focus | **5-tier payload compression**: attribute-only default, 5-decimal truncation, H3 hex summaries (50–350 cells), `geo://results/{handle_id}` |
| **Engines & Formats** | Single database engine | Local Shapely / GDAL workflows | QGIS project layers | **PostGIS 3.6 + DuckDB 2.0 (Hilbert GeoParquet + H3) + GDAL/Rasterio + `exactextract` COG** |
| **Connecting Your Data** | Schema exposure for LLM SQL generation | Passing local file paths per call | Opening layers in QGIS GUI | **Declarative `layers.yaml`** + `geo-readonly-mcp init` / `doctor` CLI |
| **Distribution** | `npx` / `uvx` | `pip` / `uvx` | QGIS plugin + bridge | **PyPI (`uvx geo-readonly-mcp`) + GHCR Docker + Official MCP Registry** |

---

## 2. Which One Should You Pick?

- **Pick a QGIS Desktop bridge** if you want an AI assistant to style layers, build print layouts, or drive interactive QGIS Desktop workflows.
- **Pick `gis-mcp` or `gdal-mcp`** if you want a general-purpose local GIS Swiss-army knife for format conversions and ad-hoc geometry/raster operations.
- **Pick a general SQL MCP** if an internal engineer is exploring a non-sensitive test database and explicitly needs arbitrary SQL.
- **Pick [`geo-readonly-mcp`](https://github.com/HYNCM/geo-readonly-mcp)** if you are exposing **production PostGIS, GeoParquet, H3 grids, or Cloud Optimized GeoTIFFs (COG)** to AI agents and care about:
  1. **Zero-trust read-only isolation** (no free SQL, fail-closed tenant isolation, SSRF & disguised-VRT blocking);
  2. **Bounded token budgets** (H3 aggregation & out-of-band `geo://` handles instead of raw polygons);
  3. **Geodesy correctness** (explicit `lon`/`lat`, WGS84 ellipsoidal math instead of `EPSG:3857` area distortion, explicit `vertical_datum`);
  4. **Zero-code onboarding** via `layers.yaml` and `uvx geo-readonly-mcp`.

---

## 3. Try It in 60 Seconds

```bash
pip install geo-readonly-mcp
geo-readonly-mcp init --data-dir /path/to/spatial_data
geo-readonly-mcp doctor --config /path/to/spatial_data/layers.yaml
uvx geo-readonly-mcp --config /path/to/spatial_data/layers.yaml --transport stdio
```

- GitHub: https://github.com/HYNCM/geo-readonly-mcp
- PyPI: https://pypi.org/project/geo-readonly-mcp/
- Official MCP Registry: `io.github.HYNCM/geo-readonly-mcp`
