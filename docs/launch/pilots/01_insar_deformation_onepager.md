# 行业试点方案（一页纸）：InSAR 城市基础设施形变监测与风险排查

- **目标客户**：商业 InSAR 服务商、轨道交通集团监测中心、大型水利/桥梁管养单位
- **配套配置模板**：[config/templates/insar_layers.yaml](../../../config/templates/insar_layers.yaml)

## 1. 业务痛点
1. **数据量大、问答门槛高**：动辄百万级 PS/DS 沉降点与多期形变栅格分散在 PostGIS 与 GeoTIFF 中，业务人员每次想查“某条地铁沿线最近沉降异常点”都要找 GIS 工程师写 SQL 或在 QGIS 手工套叠。
2. **重型 3D 大屏维护贵、不回答复杂问题**：大屏只能看预设图层，无法即时回答“通州北沉降漏斗内有多少设计限值 -25mm/yr 的地铁站点”。
3. **数据安全顾虑**：生产监测库包含敏感点位坐标与设施台账，不敢直接开放自由 SQL 给大模型。

## 2. `geo-readonly-mcp` 轻量接入方案
- **只读零入侵**：连接 PostGIS 只读副本 `api_ro` 视图 + Hilbert 排序 GeoParquet + 局部 COG 切片，**不修改原库表结构、不搬运全量影像**。
- **自然语言闭环**：“免费/常态 10m 普查 → `h3_aggregate_region` 锁定沉降热点 → `vector_query_nearby` 关联高风险设施 → `raster_zonal_stats_h3` 核查局部 ≤25 km² 像元”。
- **合规与安全**：强制标注 `CGCS2000 (ITRF97@2000.0)` 与 `LOS_RELATIVE` / `1985 国家高程基准`，实施租户级 `FORCE ROW LEVEL SECURITY` 与空间 k-匿名。

## 3. 7 天试点验证指标
1. 1 天内通过 `layers.yaml` 完成 1 个典型城市走廊（≥10,000 点 + 1 期形变 COG）只读接入；
2. Claude / Cursor / 内部 Agent 完成 10 个高频排查问答（响应 <3s，单次上下文 <3,000 Token）；
3. 现场通过只读逃逸测试（`pg_read_file` / `lock_configuration` / 跨租户句柄隔离）。
