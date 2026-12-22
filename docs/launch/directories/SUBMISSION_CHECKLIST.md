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
