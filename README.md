# geo-readonly-mcp: PostGIS / DuckDB + H3 + GDAL 轻量只读空间 MCP 实践案例

本项目是 **PostGIS 3.6 / DuckDB 2.0 + H3 + GDAL/Rasterio 轻量只读空间 MCP（Model Context Protocol）** 的生产级参考实现，以**北京朝阳—通州 InSAR 城市基础设施形变监测与风险排查**为业务场景，完整落地“窄领域契约、双引擎分工、H3 跨模态桥接、云原生按需读取、内核级只读隔离”五大工程原则。

## 架构概览

```mermaid
flowchart LR
    Client["AI Host (Claude / Cursor / HTTP Client)"] -->|stdio or Streamable HTTP| Guard["Zero-Trust Gateway (Host/Origin 421/403 + OAuth 2.1 + MCP Header -32020)"]
    Guard --> Server["FastMCP 4.x Server (7 Atomic Read-Only Tools + OTel + Payload Guard)"]
    Server -->|Operational Vectors| PG["PostGIS 3.6 Adapter (PgBouncer SET LOCAL + RLS + GEOGRAPHY)"]
    Server -->|Lakehouse / Local Fallback| Duck["Locked DuckDB 2.0 Sandbox (Hilbert GeoParquet + H3 UBIGINT + lock_configuration)"]
    Server -->|Windowed COG / STAC| Raster["Hardened GDAL/Rasterio Engine (SSRF Check + Driver Allowlist + SCL Mask)"]
    Server -->|Large Results| Handles["geo://results/{handle_id} Store"]
```

## 快速开始

```bash
git clone https://github.com/HYNCM/geo-readonly-mcp.git
cd geo-readonly-mcp
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python scripts/generate_sample_data.py
.venv/bin/pytest -v
```

### 启动 MCP 服务

- **本地 stdio（Claude Desktop / Cursor）**：
  ```bash
  .venv/bin/python -m geo_mcp.server --transport stdio
  ```
- **远程 Streamable HTTP（含 OAuth 2.1 / Host-Origin 校验）**：
  ```bash
  GEO_MCP_OAUTH_REQUIRED=true .venv/bin/python -m geo_mcp.server --transport streamable-http --host 127.0.0.1 --port 8080
  ```

## 7 个原子化只读工具

1. `catalog_discover_layers` — 发现矢量、GeoParquet、COG 栅格与 STAC 图层（含 `crs_epoch`、`vertical_datum`、`ttlMs`）。
2. `vector_query_nearby` — 基于 WGS84 椭球面精确距离（米）检索周边设施或 PS 点，默认不回传几何。
3. `vector_spatial_summary` — AOI 空间分组汇总（`make_valid` 修复、椭球面积、`geo://` 结果句柄）。
4. `h3_aggregate_region` — DuckDB `UBIGINT` H3 聚合（`auto` 瞄准 50–350 格、Polyfill 熔断、空间 k-匿名、15 位 hex 序列化）。
5. `raster_inspect_stac_cog` — 零像元下载检视 COG/STAC 元数据与金字塔概览。
6. `raster_zonal_stats_h3` — 窗口化 Raster-to-H3 分区统计（≤25 km² 熔断、SCL 云/失相干掩膜剔除）。
7. `resource_fetch_handle` — 分页拉取 `geo://results/{handle_id}` 句柄结果。
