<!--
Name: dsh-mcp-geo-readonly
Version: 0.4.2
Tags: gis, geospatial, postgis, duckdb, h3, cog, stac, readonly, mcp
Icon: https://raw.githubusercontent.com/HYNCM/geo-readonly-mcp/main/integrations/workbuddy/icon.svg
Compatible Harness: DeepSeek Harness (dsh) >= 0.1.0
Repository: https://github.com/HYNCM/geo-readonly-mcp
-->

# `dsh-mcp-geo-readonly` — DeepSeek Harness (DSH) Bundle

将轻量级、内核级只读空间分析 MCP 服务 [`geo-readonly-mcp`](https://github.com/HYNCM/geo-readonly-mcp) 挂载到 **DeepSeek Harness (DSH)**。

接入后，DSH Agent 将以 `mcp__geo_readonly__*` 命名空间获得 7 个原子只读空间分析工具（`catalog_discover_layers`、`vector_query_nearby`、`vector_spatial_summary`、`h3_aggregate_region`、`raster_inspect_stac_cog`、`raster_zonal_stats_h3`、`resource_fetch_handle`）。

## 安装方式

### 1. 通过 `dsh plugin` CLI 安装 Bundle

```bash
# 本地开发链接（指向本目录）
dsh plugin --profile web add link:/path/to/geo-readonly-mcp/integrations/dsh

# 或从 npm 安装（发布后）
dsh plugin --profile web add dsh-mcp-geo-readonly

# 或直接从 GitHub 安装
dsh plugin --profile web add "github:HYNCM/geo-readonly-mcp#main"
```

### 2. 通过 `geo-readonly-mcp init` 合并到 `cordis.patch.yml`

```bash
# 仅预览合并结果（不修改本机 ~/.dsh）
geo-readonly-mcp init --data-dir /path/to/spatial_data --client dsh --dry-run

# 写入 $DSH_HOME/profiles/web/cordis.patch.yml（自动创建 .bak 备份）
geo-readonly-mcp init --data-dir /path/to/spatial_data --client dsh
```

### 3. 远程 Streamable HTTP 模式

参考 [cordis.patch.http.yml](cordis.patch.http.yml)，或执行：

```bash
geo-readonly-mcp init --client dsh --transport streamable-http --url https://your-domain.example.com/mcp --dry-run
```

## 环境变量

| 变量名 | 说明 | 默认值 |
|---|---|---|
| `GEO_MCP_DATA_DIR` | 本地空间数据目录（自动发现 GeoParquet / COG / STAC） | 空（使用内置样本） |
| `GEO_MCP_LAYERS_CONFIG` | 自定义 `layers.yaml` 路径（优先级高于 `GEO_MCP_DATA_DIR`） | 空 |
| `GEO_MCP_DEFAULT_STDIO_TENANT` | `stdio` 模式下的显式租户 ID | `tenant_bj_metro` |
| `GEO_MCP_POSTGIS_DSN` | 可选的 PostGIS 只读副本 DSN | 空 |
| `GEO_MCP_URL` | 远程 `streamable-http` 模式服务端点 URL | `http://127.0.0.1:8080/mcp` |
| `GEO_MCP_TOKEN` | 远程 `streamable-http` 模式 OAuth 2.1 Bearer Token | 空 |
