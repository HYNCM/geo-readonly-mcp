# 2026 GIS / 空间数据 MCP 怎么选？PostGIS、DuckDB、GDAL 与只读安全架构横向对比

> 当你准备给 Claude、Cursor 或企业内部 Agent 接入 GIS 数据库与遥感影像时，市面上主要有四类 MCP 方案：**通用 SQL MCP**、**通用 GIS 工具箱 MCP（如 `gis-mcp` / `gdal-mcp`）**、**桌面 GIS 桥接（如 QGIS MCP）**，以及**面向生产只读分析的窄领域 MCP（如 `geo-readonly-mcp`）**。本文从真实工程维度做一次客观横向对比，帮你快速选型。

---

## 一、四类空间 MCP 方案核心对比矩阵

| 评估维度 | 通用 SQL MCP（Postgres / DuckDB SQL） | 通用 GIS / GDAL MCP（`gis-mcp` / `gdal-mcp`） | 桌面 GIS 桥接（QGIS MCP） | **`geo-readonly-mcp`** |
|---|---|---|---|---|
| **核心定位** | 自由 Text-to-SQL 执行器 | 通用空间几何/栅格算法工具箱 | 操控本地桌面 QGIS 工程与图层 | **生产级只读空间数据查询与聚合底座** |
| **只读安全边界** | 常依赖正则/AST 拦截或事务包装，面对间接提示注入易失效 | 偏重本地处理工具，通常无多租户数据库 RLS 隔离 | 依赖桌面进程权限，适合个人本地交互 | **内核级 Fail-Closed**：PostGIS `geo_mcp_ro` + `FORCE ROW LEVEL SECURITY`、DuckDB `lock_configuration=true`、导入前 `GDAL_SKIP` + SSRF 拦截 |
| **Token 消耗控制** | 容易直接 `SELECT ST_AsGeoJSON(geom)` 把大几何体打进上下文 | 需人工注意关闭几何输出或控制返回体积 | 偏工程制图与状态操作 | **五级载荷压缩**：默认不返几何、5 位小数截断、H3 格网摘要（50–350 格）、`geo://results/{handle_id}` 分页句柄 |
| **多引擎与云原生** | 单一数据库引擎 | 偏重本地 Shapely/GDAL 文件处理 | 依赖桌面环境 | **双引擎 + 栅格**：PostGIS 3.6 + DuckDB 2.0（Hilbert GeoParquet + H3）+ GDAL/Rasterio + `exactextract` COG 窗口统计 |
| **接入自有数据** | 需暴露表结构给 LLM 猜 SQL | 手工传本地文件路径 | 在 QGIS 桌面端预先打开工程 | **声明式 `layers.yaml`** + `geo-readonly-mcp init/doctor` 一键生成与体检 |
| **安装方式** | `npx` / `uvx` | `pip` / `uvx` | QGIS 插件 + 本地脚本 | **`uvx geo-readonly-mcp` / PyPI / GHCR Docker** |

---

## 二、什么场景选哪个？（决策树）

1. **如果你要在桌面端做交互式制图、调图层样式、跑本地 QGIS 处理流程**
   → 选 **QGIS MCP** 类桌面桥接。
2. **如果你需要让 Agent 写临时脚本做任意几何变换、格式转换、本地文件批处理**
   → 选 **`gis-mcp` / `gdal-mcp`** 等通用工具箱。
3. **如果你要做内部研发探索、允许 DBA/专家对非敏感测试库执行任意探索性 SQL**
   → 选 **通用 Postgres/DuckDB SQL MCP**（务必配只读库）。
4. **如果你要把企业生产 PostGIS、对象存储 GeoParquet、H3 网格和 COG 遥感影像安全地接给业务 Agent（或对外提供多租户问答）**
   → 选 **`geo-readonly-mcp`**（[GitHub](https://github.com/HYNCM/geo-readonly-mcp) · [PyPI](https://pypi.org/project/geo-readonly-mcp/)）：
   - 不暴露自由 SQL，用 7 个窄领域只读工具杜绝越权与幻觉；
   - 强制 WGS84 椭球面量算（规避 `EPSG:3857` 面积失真）与显式 `vertical_datum` 标签；
   - 3 分钟通过 `uvx geo-readonly-mcp` + `layers.yaml` 零代码接入。

---

## 三、快速验证 `geo-readonly-mcp`

```bash
pip install geo-readonly-mcp
# 根据本地 GeoParquet / COG / STAC 目录自动生成 layers.yaml
geo-readonly-mcp init --data-dir /path/to/your_spatial_data
# 运行环境与安全配置体检
geo-readonly-mcp doctor --config /path/to/your_spatial_data/layers.yaml
# 启动 MCP 服务（stdio）
uvx geo-readonly-mcp --config /path/to/your_spatial_data/layers.yaml --transport stdio
```
