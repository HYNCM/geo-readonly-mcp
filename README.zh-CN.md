# geo-readonly-mcp

[English](README.md) | 简体中文

[![CI](https://github.com/HYNCM/geo-readonly-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/HYNCM/geo-readonly-mcp/actions/workflows/ci.yml)
[![Release](https://github.com/HYNCM/geo-readonly-mcp/actions/workflows/release.yml/badge.svg)](https://github.com/HYNCM/geo-readonly-mcp/actions/workflows/release.yml)
[![PyPI](https://img.shields.io/pypi/v/geo-readonly-mcp.svg)](https://pypi.org/project/geo-readonly-mcp/)
[![GHCR](https://img.shields.io/badge/ghcr.io-hyncm%2Fgeo--readonly--mcp-blue)](https://github.com/HYNCM/geo-readonly-mcp/pkgs/container/geo-readonly-mcp)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](pyproject.toml)

**生产级、配置驱动的轻量只读空间 MCP（Model Context Protocol）服务端**，基于 **PostGIS 3.7 / DuckDB 2.0 + H3 + GDAL/Rasterio + exactextract** 构建（遵循 **MCP `2026-07-28`** 无状态规范与 **FastMCP 4.x**）。

它不把自由 SQL 或动辄数十万 Token 的原始 GeoJSON 塞进大模型上下文，而是收敛为 **7 个窄领域原子只读工具**，在**数据库与引擎内核层强制实施只读与多租户隔离**，通过 **64 位 H3 网格**打通矢量与栅格，并支持通过 **`layers.yaml`** 零代码接入你自己的空间数据。

![geo-readonly-mcp 演示](assets/demo.gif)

---

## 为什么选择 `geo-readonly-mcp`？

| 能力维度 | 常见 Text-to-SQL / GIS MCP | `geo-readonly-mcp` |
|---|---|---|
| **只读安全边界** | 依赖正则/AST 校验或 `readOnlyHint`（易被 `pg_read_file`、`COPY TO PROGRAM`、`SET enable_external_access=true` 绕过） | **内核级默认拒绝（Fail-Closed）**：PostGIS 最小权限 `geo_mcp_ro` + `FORCE ROW LEVEL SECURITY`、DuckDB `SET lock_configuration = true`、导入前固化 `GDAL_SKIP` 与显式 `driver="GTiff"` |
| **Token 与载荷预算** | 返回 15 位小数原始坐标瞬间烧穿上下文 | **五级载荷压缩**：默认不返几何、5 位小数截断、拓扑保持抽稀、H3 摘要（50–350 格）与 `geo://results/{handle_id}` 句柄 |
| **空间精度与防呆** | 经纬度顺序反转、`EPSG:3857` 面积虚增、高分辨率 Polyfill OOM | 严格分离 `lon`/`lat` 字段、WGS84 椭球面量算（`pyproj.Geod`）、Polyfill 50,000 格熔断、空间 k-匿名 |
| **接入自有数据** | 表名与路径硬编码在 Python 中 | **声明式 `layers.yaml`**，零代码接入 PostGIS 视图、Hilbert 排序 GeoParquet、COG 与 STAC 1.1 |

### 适用场景与边界（Best For / When NOT to Use）

- **最适合**：需要把 **PostGIS、DuckDB / GeoParquet、H3 六边形网格、COG 遥感栅格 / STAC** 安全接入 AI 助手的生产级**只读**空间分析场景——尤其适合对**防越权注入、多租户 RLS 隔离、测地线精度、防 GeoJSON Token 爆炸**有明确要求的团队。
- **不适合**：需要对空间库执行**增删改写（`INSERT`/`UPDATE`/`DELETE`）**、开放任意自由 SQL、或操作桌面端 **QGIS GUI** 的场景。

---

## 架构概览

```mermaid
flowchart LR
    Host["AI 宿主 (Claude / Cursor / WorkBuddy / DSH / HTTP)"] -->|stdio 或 Streamable HTTP| Auth["零信任网关 (Host/Origin 421/403 + OAuth 2.1 + MCP Header -32020)"]
    Auth --> Server["FastMCP 4.x 服务端 (7 个原子只读工具 + OTel + 载荷守卫)"]
    Catalog["layers.yaml 图层目录"] --> Server
    Server -->|高并发运营矢量| PG["PostGIS 3.7 适配层 (PgBouncer SET LOCAL + Fail-Closed RLS)"]
    Server -->|湖仓 / 本地回退| Duck["锁定 DuckDB 2.0 沙箱 (Hilbert GeoParquet + H3 UBIGINT + lock_configuration)"]
    Server -->|窗口化 COG / STAC| Raster["加固 GDAL/Rasterio + exactextract (SSRF 校验 + 驱动白名单 + SCL 掩膜)"]
    Server -->|大结果集句柄| Handles["geo://results/{handle_id} 存储 (租户绑定 + TTL)"]
```

---

## 快速开始

### 方式一：通过 `uvx` / `pip` / `.mcpb` 运行（零配置直连或接入自有 `layers.yaml`）

```bash
# 零配置直连：直接指向你的 GeoParquet / COG / STAC 目录
uvx geo-readonly-mcp --data-dir /path/to/spatial_data --transport stdio

# 或安装后一键生成 layers.yaml 并自动写入 Cursor / Claude Desktop / WorkBuddy / DSH 配置：
pip install geo-readonly-mcp
geo-readonly-mcp init --data-dir /path/to/spatial_data --client cursor --dry-run
geo-readonly-mcp init --data-dir /path/to/spatial_data --client claude-desktop
geo-readonly-mcp init --data-dir /path/to/spatial_data --client workbuddy --dry-run
geo-readonly-mcp init --data-dir /path/to/spatial_data --client dsh --dry-run
# 一键体检（校验环境、DuckDB 扩展与 GDAL 安全加固；首次 uvx 可加 --fix 预装 DuckDB spatial 扩展）：
geo-readonly-mcp doctor --fix --config /path/to/spatial_data/layers.yaml
geo-readonly-mcp doctor --config /path/to/spatial_data/layers.yaml
```

> **Claude Desktop `.mcpb` / 腾讯 WorkBuddy / DeepSeek Harness (DSH) 一键包**：
> - Claude Desktop：在 GitHub Releases 下载 `geo-readonly-mcp.mcpb` 双击安装；
> - 腾讯 WorkBuddy：下载 Release 中的 `geo-readonly-mcp-workbuddy-connector.zip`（源码位于 [integrations/workbuddy/](integrations/workbuddy/README.md)）或使用 `config/workbuddy_mcp_config.json`；
> - DeepSeek Harness (DSH)：通过 `dsh plugin --profile web add` 安装 [integrations/dsh/](integrations/dsh/README.md) Cordis Bundle（工具命名空间 `mcp__geo_readonly__*`）。

### 方式二：本地运行 InSAR 完整实践案例

```bash
git clone https://github.com/HYNCM/geo-readonly-mcp.git
cd geo-readonly-mcp
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev,raster]"
.venv/bin/python scripts/generate_sample_data.py
.venv/bin/pytest -v
```

启动服务：
```bash
# 本地 stdio 模式（Claude Desktop / Cursor）
.venv/bin/python -m geo_mcp.server --transport stdio --config config/layers.yaml

# 远程无状态 Streamable HTTP 模式（启用 OAuth 2.1 与 Host/Origin 防护）
GEO_MCP_OAUTH_REQUIRED=true .venv/bin/python -m geo_mcp.server --transport streamable-http --host 127.0.0.1 --port 8080
```

### 方式三：Docker 与 GHCR（`PostGIS 3.7 + PgBouncer + MCP`）

```bash
docker pull ghcr.io/hyncm/geo-readonly-mcp:latest
# 或一键拉起完整栈（PostGIS 3.7 + PgBouncer + 自动导入样本数据）：
docker compose up --build
# 已有 PostGIS 3.7.0 容器升级至 3.7.1：
# docker compose pull postgis && docker compose up -d postgis
# （若存在跨极地/±180° 经线的 geography 索引，按 3.7.1 说明执行 REINDEX。）
```

---

## 通过 `layers.yaml` 接入自有数据

在 `layers.yaml` 中声明任意 PostGIS 视图、GeoParquet、投影或经纬度坐标系 COG 栅格（如 UTM `EPSG:326xx` 会自动透明重投影）或 STAC 目录（启动期对所有表名与列名执行严格 SQL 标识符白名单校验；单租户/公开数据集可设 `tenant_column: null` 表示共享图层）：

```yaml
layers:
  - layer_id: my_assets
    title: 城市供水管网监测点
    source_type: vector
    backend: geoparquet # 支持 duckdb_table / geoparquet / postgis_view / cog / stac_catalog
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

`config/templates/` 目录内置 3 套行业配置模板：
- [insar_layers.yaml](config/templates/insar_layers.yaml) — 城市 InSAR 基础设施形变监测
- [agriculture_ndvi_layers.yaml](config/templates/agriculture_ndvi_layers.yaml) — 农业指数保险与 Sentinel-2 NDVI/SCL 物候监测
- [urban_emergency_layers.yaml](config/templates/urban_emergency_layers.yaml) — 城市防汛淹没推演与应急避难场所排查

---

## 7 个原子化只读工具

| 工具名称 | 执行引擎 | 核心能力与硬性护栏 |
|---|---|---|
| `catalog_discover_layers` | `LayersCatalog` | 列出配置的矢量、湖仓、栅格与 STAC 图层（含 CRS、历元、垂直基准与 `ttlMs`）。 |
| `vector_query_nearby` | PostGIS 3.7 / DuckDB | 基于 WGS84 椭球面精确距离（米）检索周边要素（`radius_m <= 50,000`、`limit <= 100`，默认不返几何）。 |
| `vector_spatial_summary` | PostGIS 3.7 / DuckDB | AOI 合法性修复（`make_valid`）、椭球面积量算、分组统计与 `geo://results/{id}` 句柄。 |
| `h3_aggregate_region` | DuckDB 2.0 + H3 | `UBIGINT` 高速聚合、`auto` 动态分辨率（50–350 格）、Polyfill 熔断、空间 k-匿名、`filters` 属性过滤、15 位 hex 输出。 |
| `raster_inspect_stac_cog` | GDAL / Rasterio | 零像元下载检视 COG/STAC 元数据、波段、NoData 与概览（支持 `layer_id`、`stac:<id>`、STAC `.json` 与 COG URI）。 |
| `raster_zonal_stats_h3` | GDAL + `exactextract` | 窗口化覆盖率加权分区统计（`AOI <= 25 km²`、H3 8–12 级，支持 `layer_id`/`stac:<id>`/`asset_key`）与 SCL 掩膜剔除。 |
| `resource_fetch_handle` | `HandleStore` | 租户绑定的 `geo://results/{handle_id}` 分页拉取。 |

---

## 12 项工程上线红线与测试对照

| # | 红线验收项 | 对应自动化测试 |
|---|---|---|
| 1 | MCP `2026-07-28` 请求头校验（`-32020`）、`stdio` 纯净 JSON-RPC 输出、只读注解 | [test_01_protocol_and_schemas.py](tests/test_01_protocol_and_schemas.py) |
| 2 | OAuth 2.1 `aud`/`iss`/`exp` 与租户校验、禁止令牌透传、Host/Origin `421`/`403` | [test_02_auth_and_origin.py](tests/test_02_auth_and_origin.py) |
| 3 | PostGIS `geo_mcp_ro` 最小权限、吊销 `pg_read_file`/`pg_ls_dir` 执行权 | [test_03_postgis_hardening.py](tests/test_03_postgis_hardening.py) |
| 4 | PgBouncer `BEGIN READ ONLY` + `SET LOCAL app.current_tenant` + 默认拒绝 `FORCE ROW LEVEL SECURITY` | [test_03_postgis_hardening.py](tests/test_03_postgis_hardening.py) |
| 5 | DuckDB `lock_configuration=true` 阻断 `SET enable_external_access=true`、`read_csv`、`INSTALL`、`ST_Read` | [test_04_duckdb_sandbox.py](tests/test_04_duckdb_sandbox.py) |
| 6 | GDAL 导入前固化 `GDAL_SKIP`、强制 `driver="GTiff"`、拦截伪装 `<VRTDataset>` 与 SSRF 重定向 | [test_05_gdal_ssrf_and_raster.py](tests/test_05_gdal_ssrf_and_raster.py) |
| 7 | DuckDB `Rtree Index Scan`（1-to-N）与 `Spatial Join`（N-to-M）查询计划验证 | [test_04_duckdb_sandbox.py](tests/test_04_duckdb_sandbox.py) |
| 8 | H3 Polyfill 熔断、`(lat, lon)` 防反转、动态 BBox-to-Res、空间 k-匿名、`res=12` | [test_06_h3_and_geodesy.py](tests/test_06_h3_and_geodesy.py) |
| 9 | WGS84 椭球面积精度校验（对比 `EPSG:3857` 畸变）与 `vertical_datum` 元数据 | [test_06_h3_and_geodesy.py](tests/test_06_h3_and_geodesy.py) |
| 10 | 五级载荷压缩与 `max_response_bytes` 预算保护 | [test_07_payload_and_telemetry.py](tests/test_07_payload_and_telemetry.py) |
| 11 | OpenTelemetry 低基数 Span、`isError` 标记 `StatusCode.ERROR` 与坐标脱敏 | [test_07_payload_and_telemetry.py](tests/test_07_payload_and_telemetry.py) |
| 12 | 30 个端到端 InSAR 黄金问答用例 + `layers.yaml` SQL 注入拦截与自定义图层测试 | [test_08_golden_qa_eval.py](tests/test_08_golden_qa_eval.py)、[test_09_layers_config.py](tests/test_09_layers_config.py) |

---

## 发布到 PyPI 与 GHCR

推送 `v*` 标签（例如 `git tag v0.1.0 && git push origin v0.1.0`）会自动触发 [.github/workflows/release.yml](.github/workflows/release.yml)：
1. 运行完整 `pytest` 测试套件；
2. 使用 `GITHUB_TOKEN` 自动构建并推送 `ghcr.io/hyncm/geo-readonly-mcp`；
3. 构建 `sdist`/`wheel` 并通过 **PyPI OIDC Trusted Publishing** 发布（在 `pypi.org` 绑定 `HYNCM/geo-readonly-mcp` 的 `.github/workflows/release.yml` 与 `pypi` 环境，或在仓库 Secrets 中配置 `PYPI_API_TOKEN`）。

## 开源协议

Apache License 2.0 — 详见 [LICENSE](LICENSE)。
