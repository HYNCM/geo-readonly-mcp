# 行业试点邀约话术与 7 天 PoC 交付清单

---

## 一、微信 / 飞书短消息邀约（适合熟人转发或技术群私聊）

> 你好，我们近期开源了一个面向 GIS / 遥感业务的轻量只读 MCP 服务 **`geo-readonly-mcp`**（Apache-2.0，支持 PostGIS 3.6 + DuckDB 2.0 + H3 + GDAL/exactextract）。
>
> 它主要解决大模型接空间数据时最头疼的三个问题：**① 自由 SQL 容易越权和注入**（我们在数据库和引擎内核层做了只读锁和租户 RLS）；**② 原始 GeoJSON 极易烧穿 Token**（内置 H3 格网压缩和 `geo://` 结果句柄）；**③ 零代码接入**（写一份 `layers.yaml` 就能接你们现有的 PostGIS 视图、GeoParquet 或 COG 影像）。
>
> 目前我们在找 1–2 家 **InSAR 监测 / 水务管网 / 农业定损 / 应急防灾** 团队做 **7 天免费轻量只读试点**（不改你们原库、只连只读副本，也可内网 Docker 部署）。如果有兴趣，我发你一页纸方案和 3 分钟试跑指引看看？

---

## 二、正式合作邮件模板（适合发给方案总监 / 技术负责人）

**主题**：开源轻量只读空间 MCP（PostGIS/DuckDB + H3 + GDAL）7 天免费试点合作邀约

您好，[姓名/老师]：

关注到贵司在 **[InSAR 形变监测 / 城市生命线水务管网 / 农业指数保险 / 应急防灾]** 领域有深厚的空间数据沉淀。我们近期开源了 **`geo-readonly-mcp`**（GitHub: `https://github.com/HYNCM/geo-readonly-mcp`，PyPI: `geo-readonly-mcp`），专门用于将企业现有的 PostGIS、GeoParquet 与 COG 遥感影像**安全、低成本地接入 Claude / Cursor 或企业自研 AI Agent**。

针对企业落地最关心的安全与实用性，本项目提供三项开箱即用的保障：
1. **内核级只读与多租户隔离**：不依赖脆弱的应用层 SQL 正则拦截，采用 PostGIS 最小权限只读角色 + `FORCE ROW LEVEL SECURITY`、DuckDB 不可逆配置锁（`lock_configuration=true`）以及 GDAL 驱动白名单与防 SSRF 校验。
2. **零代码配置化接入**：仅需编写一份声明式 `layers.yaml`（仓库已内置贵行业模板），即可连接只读副本或对象存储，无需改动现有生产数据库。
3. **可控的 Token 与运维成本**：通过 H3 离散格网聚合与 `exactextract` 按需窗口读取，避免全量影像下载与 GeoJSON 上下文爆炸。

我们诚邀贵司参与 **7 天只读试点（不修改原库、支持纯本地/内网 Docker 部署）**：
- **Day 1–2**：梳理 1 个典型业务切片 + 编写 `layers.yaml` 完成只读对接；
- **Day 3–5**：围绕 5–10 个真实业务问题联调验证精度、响应速度与多租户隔离；
- **Day 6–7**：输出试点验收报告与生产部署建议。

随信附上行业一页纸方案（见 `docs/launch/pilots/`），如方便可约 15 分钟线上演示。

祝好！  
[你的名字 / 联系方式]

---

## 三、LinkedIn / 海外社区英文短邀约（DM）

> Hi [Name], saw your work on [InSAR / GeoParquet / PostGIS / EO]. We just open-sourced **geo-readonly-mcp** (Apache-2.0) — a lightweight, config-driven (`layers.yaml`) read-only MCP server bridging **PostGIS 3.6**, **DuckDB 2.0**, **H3**, and **GDAL/exactextract**.
>
> Unlike regex-based SQL wrappers, it enforces kernel-level read-only isolation (`lock_configuration=true`, fail-closed RLS, pre-import `GDAL_SKIP`), compresses payloads with H3 & `geo://` handles, and runs out of the box via `uvx geo-readonly-mcp` or Docker.
>
> Repo: https://github.com/HYNCM/geo-readonly-mcp — would love your feedback or to help set up a quick read-only pilot on one of your datasets!

---

## 四、企业客户常见安全/合规问答（FAQ）

1. **Q：AI 会不会通过提示注入篡改或删除我们的空间库？**  
   A：不会。服务只应连接数据库的 `geo_mcp_ro` 只读角色（`default_transaction_read_only = on`），并吊销 `pg_read_file` 等服务端函数；DuckDB 引擎在启动末尾执行不可逆的 `SET lock_configuration = true`。
2. **Q：你们需要把我们的数据上传到外网吗？**  
   A：不需要。镜像内置 `PROJ_NETWORK=OFF`、非 root 运行（UID 10001）与只读根文件系统支持，可完全离线部署在客户内网或专网环境。
3. **Q：国内坐标系（CGCS2000 / 1985 高程基准 / GCJ-02）会不会算混？**  
   A：所有工具元数据显式标注 `crs_epoch` 与 `vertical_datum`，面积与距离强制使用 WGS84 椭球面计算（禁用 EPSG:3857），内部计算不混入 GCJ-02/BD-09 偏移坐标。
