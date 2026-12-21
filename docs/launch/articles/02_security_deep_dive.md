# 为什么 SQL 正则校验拦不住 Prompt 注入？空间 MCP 四层内核级只读隔离实战

> 在开发 **[geo-readonly-mcp](https://github.com/HYNCM/geo-readonly-mcp)** 时，我们把“任何应用层字符串校验都不可信”作为第一条安全假设，并针对 PostGIS、DuckDB、GDAL 与 HTTP 传输层落地了四层默认拒绝（Fail-Closed）的纵深防线。

---

## 一、应用层“假只读”的常见失效路径

1. **事务包装绕过**：只用 `BEGIN READ ONLY` 拼接 SQL，一旦存在多语句注入 `COMMIT; CREATE TABLE ...`，只读事务即被跳出。
2. **AST 漏检系统函数**：只检查 `UPDATE/DELETE` 关键字或表达式上下文，容易漏掉 `FROM pg_read_file(...)`、`COPY ... TO PROGRAM` 等服务端文件与命令执行函数。
3. **未加锁的 DuckDB 沙箱**：仅设置 `SET enable_external_access = false` 但未执行 `SET lock_configuration = true`，注入一条 `SET enable_external_access = true;` 即可重新打开本地文件读取；或通过 DuckDB `spatial` 扩展内置的 `ST_Read()` 绕过 DuckDB 文件白名单去触发 GDAL 驱动。
4. **GDAL 打开期嗅探攻击**：把恶意 `<VRTDataset>` XML 伪装成 `.tif` 后缀，或传入 `MEM:::DATAPOINTER=0`、`http://169.254.169.254/`，在 `open()` 返回之前就会触发文件读取或 SSRF。

---

## 二、我们在 `geo-readonly-mcp` 中的四层内核级防线

### 1. PostGIS 3.6：最小权限角色 + Fail-Closed RLS（`sql/postgis_init_ro.sql`）

- 绝不授予 `pg_read_all_data`，而是创建无继承、无建库权限的 `geo_mcp_ro` 角色；
- 显式 `REVOKE EXECUTE ON FUNCTION pg_read_file(...), pg_read_binary_file(...), pg_ls_dir(...) FROM PUBLIC, geo_mcp_ro`；
- 在角色级锁定 `default_transaction_read_only = on` 与 `statement_timeout = '5s'`；
- 在多租户 `FORCE ROW LEVEL SECURITY` 策略中采用严格 Fail-Closed：

```sql
USING (
    NULLIF(current_setting('app.current_tenant', true), '') IS NOT NULL
    AND tenant_id = current_setting('app.current_tenant', true)
)
```

配合 PgBouncer 事务级连接池使用时，每次查询在 `BEGIN READ ONLY` 事务块内通过 `set_config('app.current_tenant', $1, true)`（`SET LOCAL` 等价）绑定租户，事务结束自动清零，防止串租。

### 2. DuckDB 2.0：四阶段不可逆配置锁（`src/geo_mcp/security/duckdb_sandbox.py`）

初始化严格按顺序执行：
1. `duckdb.connect(db_path, read_only=True)` 只读打开；
2. 仅加载容器构建期预装的 `spatial` / `h3` 扩展；
3. 关闭扩展自动安装/仓库与未脱敏密钥（`autoload_known_extensions=false`、`allow_community_extensions=false`、`allow_extension_repositories='forbidden'`），锁定 `geometry_always_xy=true` 与 `allowed_directories`；
4. 最后一步执行不可逆锁定：`SET enable_external_access = false; SET lock_configuration = true;`。

同时在 SQL 模板层拦截 `ST_Read`、`ST_Read_Meta`、`COPY`、`ATTACH`、`INSTALL`、`SET`，封堵跨组件 GDAL 绕过路径。

### 3. GDAL / Rasterio：导入前固化 `GDAL_SKIP` + 驱动显式指定 + SSRF 重定向校验

- **必须在首次 `import rasterio` 之前**在 `src/geo_mcp/__init__.py` 设置 `GDAL_SKIP=VRT,GTI,MEM,PDF,WMS,WFS,WCS,OAPIF,OGCAPI,KMLSuperOverlay,HDF4` 与 `PROJ_NETWORK=OFF`（因为 GDAL 仅在初始化注册驱动时读取一次环境变量）；
- 打开前检查本地文件头字节，拒绝伪装成 `.tif` 的 `<VRTDataset>` / `<GDALTileIndex>` XML；
- 打开时显式传入 `rasterio.open(safe_uri, "r", driver="GTiff")`（或 `"Zarr"`），避免任意格式嗅探；
- 远程 `https://` URI 强校验域名白名单、DNS 解析后拦截私网/回环/`169.254.0.0/16` 元数据 IP，并默认禁止 HTTP 重定向（开启时逐跳复检）。

### 4. 协议与认证层（`src/geo_mcp/security/auth.py`）

- 远程 Streamable HTTP 模式充当 OAuth 2.1 Resource Server：发布 RFC 9728 `/.well-known/oauth-protected-resource`，校验 JWT `aud`/`iss`/`exp` 与 `tenant_id`，并彻底剥离入站 `Authorization` 头（严禁令牌透传）；
- 校验 `Host`（421）与 `Origin`（403），并校验 MCP `2026-07-28` 的 `MCP-Protocol-Version` 与 `_meta.protocolVersion` 一致性（`-32020`）。

以上所有防线均已在仓库 `tests/test_02_*` 至 `tests/test_05_*` 中编写为可复现的自动化红队测试用例。
