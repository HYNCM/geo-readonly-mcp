# 别再用 GeoJSON 烧穿 LLM 上下文：H3 格网、五级载荷压缩与 exactextract 窗口统计实践

> 在空间 AI 应用中，决定体验上限的往往不是模型参数量，而是**空间载荷怎么压缩、经纬度与投影怎么不算错、以及栅格统计怎么不 OOM**。本文结合 **[geo-readonly-mcp](https://github.com/HYNCM/geo-readonly-mcp)** 的真实实现分享工程落地细节。

---

## 一、五级空间载荷压缩：把几何流从 LLM 上下文中剥离

在 `geo-readonly-mcp` 中，我们把空间返回载荷分为 5 个层级，并由中间件强制守住 `max_response_bytes` 预算（超限直接返回可自修复的 `ToolError`，绝不截断破坏 JSON）：

1. **Tier 1（默认属性 + 精确距离）**：`vector_query_nearby` 默认 `include_geometry=false`，仅返回 ID、关键指标、垂直基准与精确 WGS84 椭球距离（米）。
2. **Tier 2（拓扑保持抽稀 + 5 位小数截断）**：仅当调用方显式要求渲染轮廓时，执行 `preserve_topology=True` 抽稀并将经纬度截断至 5 位小数（赤道约 1.11 m 精度）。
3. **Tier 3（H3 六边形摘要）**：将数万个离散点位压缩为 50–350 个 H3 六边形统计单元，在引擎内使用 64 位无符号整型 `UBIGINT` 聚合，仅在 JSON 序列化边界转为 15 位十六进制字符串（避免 JavaScript / IEEE-754 对超过 $2^{53}-1$ 整数的静默精度截断）。
4. **Tier 4（分组统计 + `geo://` 结果句柄）**：`vector_spatial_summary` 仅向对话返回分组聚合表与 `geo://results/{handle_id}` 句柄，前端地图组件或模型需要明细时再通过 `resource_fetch_handle` 分页拉取。

---

## 二、H3 与测地线量算的四个经典防呆设计

1. **严禁使用 `EPSG:3857` 算面积**：在 `tests/test_06_h3_and_geodesy.py` 中，我们对北纬 30°、40°、45° 的 0.1°×0.1° 测试块做了对比，`EPSG:3857` 面积相对 `pyproj.Geod(ellps="WGS84")` 理论椭球面积分别虚增超过 30% 至约 100%。服务端所有面积与距离一律走 WGS84 椭球面计算。
2. **封装 `lat/lon` 参数顺序**：H3 的 `latlng_to_cell(lat, lon, res)` 与 GIS 常见的 `(lon, lat)` 顺序相反且传反不报错。我们在工具契约中强制命名分离 `lon`（-180..180）与 `lat`（-90..90），并在底层封装层统一转换。
3. **Polyfill 熔断器 + 动态 BBox-to-Res**：在执行区域填充前先用 `h3.average_hexagon_area(res)` 估算单元数，超过 `50,000` 格直接熔断并提示降级分辨率；`h3_res="auto"` 时根据 AOI 面积自动锚定到 50–350 格。
4. **面积归一化密度与空间 k-匿名**：H3 六边形并非全球严格等面积，因此聚合结果同时返回 `area_km2` 与 `density_per_km2`；同时默认开启 `min_k=5` 空间 k-匿名抑制稀疏单元，避免泄露敏感点位。

---

## 三、按需窗口读取 COG + `exactextract` 覆盖率加权统计

面对遥感栅格（如 Sentinel-1 InSAR 形变速率或 Sentinel-2 NDVI），全量读图是性能杀手。`raster_zonal_stats_h3` 采用两级控制：

- **只读最小窗口**：强制 AOI ≤ 25 km²，先用 `rasterio.windows.from_bounds` 仅读取 AOI 覆盖的像素窗口；
- **质量掩膜 + 覆盖率加权**：若存在第 2 波段 SCL 质量层，自动剔除云影/云/卷云类别 `[3, 8, 9, 10]`；随后通过 `exactextract`（`NumPyRasterSource` + `JSONFeatureSource`）按像元与 H3 六边形的实际几何覆盖比例计算 `mean`、`min`、`max`、`p50`、`p90` 与有效覆盖率 `valid_frac`。

这套管线在本地笔记本与无状态容器中均可在百毫秒至秒级完成区域核查。
