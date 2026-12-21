# 行业试点方案（一页纸）：农业指数保险定损与 Sentinel-2 物候监测

- **目标客户**：农业保险公司农险科技团队、数字农业平台、县域涉农气象服务商
- **配套配置模板**：[config/templates/agriculture_ndvi_layers.yaml](../../../config/templates/agriculture_ndvi_layers.yaml)

## 1. 业务痛点
1. **云影污染导致定损失真**：直接对 Sentinel-2 NDVI 求均值而不剔除云/云影，会把云遮挡误判为作物长势骤降。
2. **全量影像下载成本高**：核赔员往往只需核查某个受灾乡镇（≤25 km²）的地块指数，却要下载整景上 GB 的影像。
3. **承保地块多边形顶点多**：直接把上千个农田地块多边形塞进大模型上下文，Token 成本高且易超时。

## 2. `geo-readonly-mcp` 轻量接入方案
- **按需窗口 + SCL 云掩膜**：`raster_zonal_stats_h3` 仅按 AOI 边界读取 COG 窗口，自动读取第 2 波段 SCL 场景分类层并剔除 `[3, 8, 9, 10]` 云及云影，通过 `exactextract` 计算覆盖率加权 NDVI 与有效像元比例 `valid_frac`。
- **H3 Res-11（~2,150 m²）精细对齐**：与 Sentinel-2 10m / HLS 30m 影像天然适配，将核损统计压缩为紧凑六边形指标。
- **保险公司租户隔离**：承保地块通过 `insurer_tenant_id` 强制隔离。

## 3. 7 天试点验证指标
1. 接入 1 个试点县域 GeoParquet 地块 + 1 期 Sentinel-2 NDVI/SCL COG；
2. 对比 `apply_quality_mask=true/false` 验证云掩膜剔除效果与 `valid_frac` 指标；
3. 验证单次受灾区域核查端到端耗时与 Token 消耗。
