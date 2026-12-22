# MCP 目录上架执行清单（Submission Checklist）

仓库已备齐 `server.json`、`smithery.yaml`、`glama.json`、`Dockerfile` 以及 `README.md` 中的 PyPI 归属校验标记 `<!-- mcp-name: io.github.HYNCM/geo-readonly-mcp -->`。

---

## 1. 官方 MCP Registry（`registry.modelcontextprotocol.io`）

> **自动发布（已集成）**：`.github/workflows/release.yml` 已集成 `publish-mcp-registry` Job，每次推送 `v*` 标签或手动触发 `workflow_dispatch` 时，会先发布 PyPI，再通过 `github-oidc` 免密自动发布至官方 MCP Registry。

如需在本机手动执行（推荐使用 Go 原生版，不依赖 Node）：

```bash
brew install mcp-publisher
cd /path/to/geo-readonly-mcp
mcp-publisher validate server.json
mcp-publisher login github
mcp-publisher publish
```

---

## 2. Smithery（`smithery.ai`）

> **架构变更说明**：Smithery 已于 **2026-10-31** 正式下线托管代理（`run.tools` / `server.smithery.ai`）与旧版 CLI，转型为直连厂商原生端点的目录索引。

1. 访问 https://smithery.ai/ 并使用 GitHub（`HYNCM`）登录。
2. 点击 **Add Server**，填入仓库：`https://github.com/HYNCM/geo-readonly-mcp`，安装方式指向 PyPI / `uvx geo-readonly-mcp`。
3. 根目录 `smithery.yaml` 仅作历史兼容保留，不再作为托管代理运行依赖。

---

## 2.5 Claude Desktop `.mcpb` 一键包

- 仓库 `mcpb/` 目录提供符合 `.mcpb` `v0.4`（`server.type: "uv"`）的桌面端扩展清单，无需预打包跨平台 `venv/`。
- 推送 `v*` 标签后，`.github/workflows/release.yml` 中的 `publish-mcpb` Job 会自动校验、打包并上传 `geo-readonly-mcp.mcpb` 至 GitHub Release 资产，供桌面端直接导入。

---

## 3. Glama（`glama.ai/mcp`）

1. 访问 https://glama.ai/mcp/servers 并使用 GitHub 登录。
2. 点击 **Add MCP Server**，绑定 `HYNCM/geo-readonly-mcp`（仓库已含 `glama.json` 维护者声明与 `Dockerfile`）。
3. 分类建议勾选：`Geospatial / GIS`、`Databases`、`Analytics`。

---

## 4. `mcp.so` 与 `PulseMCP`

- **mcp.so**：提交 `https://github.com/HYNCM/geo-readonly-mcp`，标签填写 `GIS`、`PostGIS`、`DuckDB`、`H3`、`GDAL`、`Read-Only`。
- **PulseMCP**：在官网 Submit Server 页面提交 GitHub 仓库与 PyPI 包名 `geo-readonly-mcp`。

---

## 5. `awesome-mcp-servers` PR 模板

适用仓库：`punkpeye/awesome-mcp-servers`（分类：`Spatial & GIS` 或 `Databases`）或 `modelcontextprotocol/servers`（Community Servers）：

```markdown
- [geo-readonly-mcp](https://github.com/HYNCM/geo-readonly-mcp) - Lightweight read-only spatial MCP server (PostGIS 3.6 / DuckDB 2.0 + H3 + GDAL/exactextract) with kernel-level isolation, fail-closed multi-tenant RLS, 5-tier payload compression, and declarative `layers.yaml` configuration.
```

---

## 6. 腾讯 WorkBuddy 开放平台 & 自定义连接器

仓库 `integrations/workbuddy/` 已备齐扁平打包所需的 `connector-meta.json`、`mcp.json`、`token-schema.json`、`icon.svg` 与 `skills/geo-readonly-spatial/SKILL.md`：

1. **生成扁平 `.zip` 连接器包**（`connector-meta.json` 必须直接位于压缩包根目录）：
   ```bash
   python scripts/build_platform_packages.py --output-dir dist
   # 产物：dist/geo-readonly-mcp-workbuddy-connector.zip
   ```
   > 推送 `v*` 标签时，`.github/workflows/release.yml` 中的 `publish-platform-packages` Job 会自动构建并上传至 GitHub Release 资产。
2. **本地快速校验（冒烟测试）**：
   ```bash
   geo-readonly-mcp init --data-dir /path/to/spatial_data --client workbuddy --dry-run
   geo-readonly-mcp doctor --config /path/to/spatial_data/layers.yaml
   ```
3. **开放平台提交上架**：
   - 登录 WorkBuddy 开放平台 -> **连接器（Connector）** 发布入口。
   - 上传 `geo-readonly-mcp-workbuddy-connector.zip`，核对 `connector-meta.json` 中的中英文名称、版本号与 `minWorkbuddyVersion`（`4.24.0`），提交审核并发布（后续迭代请使用“更新版本”以保留历史关联数据）。
4. **远程 Streamable HTTP 企业部署注意事项**：
   - 服务端需开启 `GEO_MCP_OAUTH_REQUIRED=true`，并在 `GEO_MCP_ALLOWED_HOSTS` / `GEO_MCP_ALLOWED_ORIGINS` 中放行服务端域名与 WorkBuddy 来源（如 `https://workbuddy.ai`）；客户端模板见 `integrations/workbuddy/mcp.streamable-http.json` 与 `config/workbuddy_mcp_http_config.json`。

---

## 7. DeepSeek Harness (DSH) 插件 Bundle & 社区市场

仓库 `integrations/dsh/` 已提供标准 Cordis Bundle（`package.json` 声明 `dsh.bundle.patch: "cordis.patch.yml"`，挂载 `@deepseek-ai/dsh-mcp-client`，工具命名空间为 `mcp__geo_readonly__*`）：

1. **打包或发布到 npm**：
   ```bash
   python scripts/build_platform_packages.py --output-dir dist
   # 产物：dist/geo-readonly-mcp-dsh-bundle.tar.gz
   # 如需发布至 npm：
   cd integrations/dsh && npm publish
   ```
2. **用户侧安装与配置**：
   - 通过 `dsh plugin` CLI 安装：
     ```bash
     dsh plugin --profile web add dsh-mcp-geo-readonly
     # 或直接从 GitHub 安装：
     dsh plugin --profile web add "github:HYNCM/geo-readonly-mcp#main"
     ```
   - 或通过 `geo-readonly-mcp init` 自动合并至 `$DSH_HOME/profiles/web/cordis.patch.yml`（保留已有 `!!js` 表达式并创建 `.bak` 备份）：
     ```bash
     geo-readonly-mcp init --data-dir /path/to/spatial_data --client dsh --dry-run
     ```
   - 远程 Streamable HTTP 模板见 `integrations/dsh/cordis.patch.http.yml` 与 `config/dsh_cordis_patch_http.yml`。
3. **提交至 DSH 社区目录（`awesome-dsh-plugin` / `DSH Marketplace`）PR 模板**：
   - `integrations/dsh/README.md` 顶部已包含标准元数据注释块（Name / Version / Tags / Compatible Harness / Repository）。
   ```markdown
   - [dsh-mcp-geo-readonly](https://github.com/HYNCM/geo-readonly-mcp/tree/main/integrations/dsh) - Read-only geospatial MCP bundle (PostGIS 3.6 / DuckDB 2.0 + H3 + GDAL/COG/STAC) via `@deepseek-ai/dsh-mcp-client` (`mcp__geo_readonly__*`).
   ```
