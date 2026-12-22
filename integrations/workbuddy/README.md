# Tencent WorkBuddy 连接器包 (`geo-readonly-mcp`)

本目录包含面向 **腾讯 WorkBuddy**（自定义连接器 / 开放平台）的标准连接器清单与技能定义。

## 目录结构

```text
integrations/workbuddy/
├── connector-meta.json              # 市场元数据（中英文名称、版本、minWorkbuddyVersion、示例）
├── mcp.json                         # stdio 传输声明（uvx geo-readonly-mcp + 环境变量模板）
├── mcp.streamable-http.json         # 远程 Streamable HTTP 传输参考模板
├── token-schema.json                # WorkBuddy UI 连接配置表单 Schema
├── icon.svg                         # 128x128 矢量图标
├── skills/
│   └── geo-readonly-spatial/
│       └── SKILL.md                 # Agent 空间分析技能指引
└── README.md                        # 本说明文档（不打入开放平台扁平 zip）
```

## 方式一：本地导入（WorkBuddy 自定义连接器）

1. 在仓库根目录使用 CLI 一键生成配置片段（不修改本机配置可加 `--dry-run`）：
   ```bash
   geo-readonly-mcp init --data-dir /path/to/spatial_data --client workbuddy --dry-run
   ```
   或直接写入 `~/.workbuddy/mcp.json`：
   ```bash
   geo-readonly-mcp init --data-dir /path/to/spatial_data --client workbuddy
   ```
2. 也可打开 WorkBuddy 桌面端 -> **连接器（Connectors）** -> **自定义连接器**，参考 [config/workbuddy_mcp_config.json](../../config/workbuddy_mcp_config.json) 填入 `uvx geo-readonly-mcp` 命令与环境变量。

## 方式二：打包上架 WorkBuddy 开放平台

WorkBuddy 开放平台要求上传扁平结构的 `.zip` 压缩包（`connector-meta.json` 必须直接位于压缩包根目录）。使用仓库自带打包脚本生成：

```bash
python scripts/build_platform_packages.py --output-dir dist
```

生成的 `dist/geo-readonly-mcp-workbuddy-connector.zip` 仅包含连接器运行与展示所需的扁平文件，可直接用于开放平台上传与版本发布。

## 方式三：远程 Streamable HTTP 企业部署

若团队将 `geo-readonly-mcp` 部署在内网或云端容器（参考 `Dockerfile` / `docker-compose.yml`）：

1. 服务端开启远程访问时，需在环境变量中放行客户端 `Host` 与 `Origin` 并启用 OAuth 2.1：
   - `GEO_MCP_OAUTH_REQUIRED=true`
   - `GEO_MCP_ALLOWED_HOSTS='["your-domain.example.com"]'`
   - `GEO_MCP_ALLOWED_ORIGINS='["https://workbuddy.ai","https://your-domain.example.com"]'`
2. WorkBuddy 侧参考 [mcp.streamable-http.json](mcp.streamable-http.json) 或执行：
   ```bash
   geo-readonly-mcp init --client workbuddy --transport streamable-http --url https://your-domain.example.com/mcp --dry-run
   ```
