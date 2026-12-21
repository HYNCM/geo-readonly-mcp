# 给大模型装一个不会越权的 GIS 数据库：PostGIS / DuckDB + H3 + GDAL 轻量只读 MCP 实战

> 本文面向正在把大模型（Claude / Cursor / 自研 Agent）接入空间数据库或遥感影像的工程团队。所有架构、代码与测试均已在开源项目 **[HYNCM/geo-readonly-mcp](https://github.com/HYNCM/geo-readonly-mcp)** 中实现并通过自动化验证。

---

## 一、为什么“给 LLM 一个自由 SQL 工具”在 GIS 场景几乎必踩坑？

很多团队做空间 AI 助手的第一步，是把 `postgres-mcp` 或通用 SQL 工具直接连上 PostGIS。上线一周后往往会遇到三个现实问题：

1. **安全边界形同虚设**：在提示词或应用层加 `readOnlyHint: true`、正则拦截 `DROP/UPDATE` 并不能真正防住间接提示注入（Indirect Prompt Injection）。一旦查询逃逸到 `pg_read_file`、`COPY ... TO PROGRAM` 或 DuckDB 的 `SET enable_external_access = true`，宿主机文件与内网元数据就暴露在风险之中。
2. **GeoJSON 瞬间烧穿上下文**：让模型查一次“通州区监测片区与周边设施”，如果直接把 15 位浮点小数的原始多边形 GeoJSON 塞回对话，单次调用就能消耗数万 Token，既贵又容易让模型推理失焦。
3. **静默空间失真**：在 `EPSG:4326` 里把 `(lon, lat)` 与 H3 的 `(lat, lon)` 传反、在 `EPSG:3857`（Web Mercator）下直接量算面积导致中纬度面积虚增、或者混淆大地高与 `1985 国家高程基准`，模型会一本正经地输出看似合理却完全错误的数字。

---

## 二、核心设计：五条工程原则 + 7 个原子工具

`geo-readonly-mcp` 选择一条克制、可验证的路径——**用 7 个窄领域只读工具替代自由 SQL**，底层由 **PostGIS 3.6**（高并发运营矢量）、**DuckDB 2.0**（GeoParquet 湖仓分析与 H3 聚合）、**GDAL/Rasterio + exactextract**（云原生 COG 窗口读取）分工协作：

| 工具名称 | 执行引擎 | 核心作用与硬性护栏 |
|---|---|---|
| `catalog_discover_layers` | `LayersCatalog` | 返回配置化图层清单、CRS、历元、`vertical_datum` 与 `ttlMs` 缓存提示 |
| `vector_query_nearby` | PostGIS 3.6 / DuckDB | 强制 WGS84 椭球面米制距离（`radius_m <= 50,000`），默认 `include_geometry=false` |
| `vector_spatial_summary` | PostGIS 3.6 / DuckDB | 自动校验修复 AOI（`make_valid`）、输出椭球面积与 `geo://results/{handle_id}` 句柄 |
| `h3_aggregate_region` | DuckDB 2.0 + H3 | `UBIGINT` 聚合、`auto` 分辨率（50–350 格）、Polyfill 50,000 格熔断、空间 k-匿名 |
| `raster_inspect_stac_cog` | GDAL / Rasterio | 零像元下载读取 COG/STAC 元数据、波段与金字塔概览 |
| `raster_zonal_stats_h3` | GDAL + `exactextract` | 窗口化覆盖率加权分区统计（AOI ≤ 25 km²），自动剔除 SCL 云/失相干像元 |
| `resource_fetch_handle` | `HandleStore` | 租户绑定的 `geo://results/{id}` 分页拉取，把几何流与 LLM 对话解耦 |

---

## 三、3 分钟本地跑通（支持 `uvx` 一键启动）

项目已发布至 PyPI 与 GHCR，你可以直接用 `uvx` 或 `pip` 零配置体验，也可以通过 `layers.yaml` 接入自己的 PostGIS 视图、GeoParquet 与 COG：

```bash
# 1. 一键安装或直接运行（自带内存沙箱回退与示例模式）
pip install geo-readonly-mcp
uvx geo-readonly-mcp --transport stdio

# 2. 接入你自己的数据（仅需一份声明式 layers.yaml）
uvx geo-readonly-mcp --config /path/to/layers.yaml --transport stdio
```

如果你希望跑通内置的**北京朝阳—通州 InSAR 城市基础设施沉降监测**完整样本（20,000 个 Hilbert 排序 PS 点 + 300 个地铁/桥梁/管网设施 + 两景带金字塔与质量掩膜的 COG 影像）：

```bash
git clone https://github.com/HYNCM/geo-readonly-mcp.git
cd geo-readonly-mcp
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev,raster]"
.venv/bin/python scripts/generate_sample_data.py
.venv/bin/pytest -v
```

---

## 四、用 `layers.yaml` 接入你自己的业务数据

仓库在 `config/templates/` 中内置了 4 套行业模板（InSAR 形变、水务管网、农业 NDVI 定损、城市防汛应急），核心只需声明数据源与字段映射，启动期会自动校验所有 SQL 标识符防注入：

```yaml
layers:
  - layer_id: municipal_pipelines
    title: 城市供水管网监测点
    source_type: vector
    backend: geoparquet # 支持 duckdb_table / geoparquet / postgis_view / cog / stac_catalog
    uri_or_table: "${DATA_DIR}/pipelines.parquet"
    crs: EPSG:4326
    vertical_datum: "1985 National Height Datum (Qingdao)"
    bbox_wgs84: [116.35, 39.80, 116.75, 40.05]
    geometry_type: point
    id_column: asset_id
    lon_column: lon
    lat_column: lat
    tenant_column: tenant_id
```

欢迎到 GitHub 提 Issue 或试用：https://github.com/HYNCM/geo-readonly-mcp
