# 行业案例：农业指数保险与旱情遥感核查（河南周口）

本案例演示如何通过声明式 `layers.yaml` 零代码接入一套**农业指数保险与旱情遥感核查**空间数据集，在不修改 `geo-readonly-mcp` 核心源码的前提下，跑通全部 7 个只读空间工具、投影坐标系 COG 透明重投影、SCL 云掩膜剔除、共享公共图层与多租户隔离。

## 业务场景与数据目录

区域覆盖河南周口（商水、川汇、项城，`[114.60, 33.40, 115.00, 33.65]`），包含商水西部重度旱情中心与项城东部中度旱情中心。

| 图层 ID | 类型 / 后端 | 坐标系 & 高程基准 | 租户隔离 | 业务说明 |
|---|---|---|---|---|
| `agromet_stations` | GeoParquet (Point) | `EPSG:4326` / 1985 国家高程 | **共享 (`tenant_column: null`)** | 180 个公共农气站、机井与土壤墒情监测点 |
| `insured_farmland_parcels` | GeoParquet (Polygon) | `EPSG:4326` / 1985 国家高程 | **隔离 (`insurer_tenant_id`)** | 120 块承保农田边界（分属 `insurer_picc` 与 `insurer_cpic`） |
| `crop_ndvi_samples` | GeoParquet (Lakehouse) | `EPSG:4326` / 1985 国家高程 | **隔离 (`insurer_tenant_id`)** | 15,000 个 Hilbert 排序作物 NDVI 采样点（含 H3 7/9/11/12 级列） |
| `sentinel2_ndvi_cog` | COG (2 Bands) | **`EPSG:32650` (UTM 50N)** | 共享只读目录 | Sentinel-2 L2A 10m NDVI + SCL 云掩膜（演示透明重投影） |
| `soil_moisture_cog` | COG (1 Band) | `EPSG:4326` | 共享只读目录 | 区域表层土壤含水量（%） |
| `stac_catalog` | STAC 1.1 JSON | `EPSG:4326` | 共享只读目录 | 上述两幅栅格的 STAC 编目 |

> **字段映射说明**：当前版本的 `geo-readonly-mcp` 在通用聚合输出中使用 `velocity_mm_yr` / `mean_velocity_mm_yr` 键名承载各图层在 `layers.yaml` 中配置的 `value_column`（本案例中分别为 `ndvi` 与 `soil_moisture_pct`）。

---

## 快速运行

在 `geo-readonly-mcp` 仓库根目录下执行：

```bash
# 1. 生成模拟数据（生成到 examples/agriculture_drought_insurance/data/）
.venv/bin/python examples/agriculture_drought_insurance/generate_data.py

# 2. 运行端到端 8 步核查演示（含 SCL 去云对比、护栏拦截、多租户隔离）
.venv/bin/python examples/agriculture_drought_insurance/run_demo.py

# 3. 使用内置 CLI 体检工具校验配置与安全沙箱
GEO_MCP_READONLY_DATA_DIR="$PWD/examples/agriculture_drought_insurance/data" \
  .venv/bin/geo-readonly-mcp doctor --config examples/agriculture_drought_insurance/layers.yaml
```

## 接入 Cursor / Claude Desktop（stdio 模式）

```bash
GEO_MCP_READONLY_DATA_DIR="$PWD/examples/agriculture_drought_insurance/data" \
GEO_MCP_DEFAULT_STDIO_TENANT=insurer_picc \
  .venv/bin/python -m geo_mcp.server --transport stdio --config examples/agriculture_drought_insurance/layers.yaml
```
