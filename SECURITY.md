# Security Policy

## Defense-in-Depth Read-Only Architecture

`geo-readonly-mcp` enforces **kernel-level read-only isolation** rather than relying solely on LLM tool annotations or SQL regex checks:

1. **Protocol & Auth**: OAuth 2.1 Resource Server (`aud`/`iss`/`exp` verification, no token passthrough), Host/Origin checks (`421`/`403`), and MCP `2026-07-28` header consistency (`-32020`).
2. **PostGIS 3.6**: Least-privilege `geo_mcp_ro` role, explicit `REVOKE EXECUTE` on `pg_read_file`/`pg_ls_dir`, `default_transaction_read_only = on`, `SET LOCAL app.current_tenant` with fail-closed `FORCE ROW LEVEL SECURITY`.
3. **DuckDB 2.0**: Read-only open, preloaded signed extensions only, `SET enable_external_access = false`, `SET lock_configuration = true`, and SQL template allowlisting blocking `ST_Read`/`COPY`.
4. **GDAL / Rasterio**: `GDAL_SKIP` set before `import rasterio`, explicit `driver="GTiff"`/`"Zarr"` at `open()`, disguised VRT/XML header rejection, and SSRF IP/domain/redirect validation.

## Reporting a Vulnerability

Please report suspected security issues via GitHub Security Advisories (`https://github.com/HYNCM/geo-readonly-mcp/security/advisories/new`) rather than opening a public issue.
