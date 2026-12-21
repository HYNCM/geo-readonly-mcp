# 行业试点方案（一页纸）：城市水务与地下管网生命线巡检

- **目标客户**：城市水务集团、排水防涝管理部门、地下管网运维平台厂商
- **配套配置模板**：[config/templates/water_utility_layers.yaml](../../../config/templates/water_utility_layers.yaml)

## 1. 业务痛点
1. **多部门多租户权限复杂**：供水、排水、再生水与不同区县分公司共用空间库，通用 AI SQL 工具极易因连接池或过滤遗漏发生跨区串租。
2. **高程基准混用风险**：管底标高采用 `1985 国家高程基准`，而无人机/GNSS 外业点位常为椭球高，混用会导致内涝与水力坡度判断偏差。
3. **巡检报表耗时**：一线调度员需要快速统计“某 DMA 分区内压力异常或高漏损风险管点分布”。

## 2. `geo-readonly-mcp` 轻量接入方案
- **PgBouncer + `SET LOCAL` 租户隔离**：配合 `geo_mcp_ro` 最小权限角色，每个请求自动绑定 `utility_tenant_id`，事务结束清零。
- **高程与坐标防呆**：在 `catalog_discover_layers` 与返回结果中强制携带 `vertical_datum` 标签，所有距离与面积严格走 WGS84 椭球面计算。
- **DMA 分区快速汇总**：通过 `vector_spatial_summary` 与 `geo://results/{handle_id}` 将大批量管网点位交由前端地图流式拉取，避免大模型卡死。

## 3. 7 天试点验证指标
1. 仅用 `water_utility_layers.yaml` 对接只读视图（零代码改动）；
2. 验证两个区县租户（如 `tenant_a` / `tenant_b`）并发交替查询零串租；
3. 输出面向调度员的 5 个高频巡检问答模板。
