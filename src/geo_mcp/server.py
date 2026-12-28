"""Lightweight Read-Only Spatial MCP Server (FastMCP 4.x + MCP 2026-07-28)."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from contextvars import ContextVar
from typing import Any, Dict, List, Literal, Optional

import uvicorn
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware.response_limiting import ResponseLimitingMiddleware
from mcp.types import ToolAnnotations
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from geo_mcp.config import GeoMCPSettings
from geo_mcp.engines.duckdb_engine import DuckDBEngine
from geo_mcp.engines.handle_store import HandleNotFoundError, HandleStore
from geo_mcp.engines.postgis_engine import PostGISEngine
from geo_mcp.engines.raster_engine import RasterEngine
from geo_mcp.engines.spatial_math import SpatialValidationError
from geo_mcp.middleware.payload_guard import PayloadBudgetExceededError, enforce_response_budget, estimate_tokens
from geo_mcp.middleware.telemetry import trace_mcp_tool
from geo_mcp.models import BBoxWGS84
from geo_mcp.security.auth import (
    AuthError,
    HeaderMismatchError,
    HostOriginError,
    OAuth2ResourceServer,
    check_mcp_protocol_headers,
    validate_host_origin,
)
from geo_mcp.security.ssrf import SecurityViolationError

# CRITICAL: stdio transport requires stdout to carry ONLY valid JSON-RPC frames.
logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("geo_mcp.server")

_CURRENT_TENANT: ContextVar[Optional[str]] = ContextVar("current_tenant", default=None)

READONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


class ServerContext:
    """Holds initialized engines and security components."""

    def __init__(self, settings: GeoMCPSettings) -> None:
        self.settings = settings
        self.handle_store = HandleStore(settings.handle_store_dir, ttl_seconds=settings.handle_ttl_seconds)
        self.duckdb = DuckDBEngine(settings, self.handle_store)
        self.postgis = (
            PostGISEngine(settings.postgis_dsn, catalog=self.duckdb.catalog)
            if settings.postgis_dsn
            else None
        )
        self.raster = RasterEngine(
            settings,
            extra_allowed_dirs=self.duckdb.catalog.local_data_dirs({"cog", "stac_catalog"}),
            catalog=self.duckdb.catalog,
        )
        self.oauth = OAuth2ResourceServer(
            issuer=settings.oauth_issuer,
            audience=settings.oauth_audience,
            jwks_secret=settings.oauth_jwks_secret,
            max_ttl_seconds=settings.oauth_max_ttl_seconds,
        )


def _resolve_tenant(cfg: GeoMCPSettings, http_mode: bool) -> str:
    """Resolve explicit tenant_id from verified JWT context or configured stdio default (fail-closed)."""
    tenant_id = _CURRENT_TENANT.get()
    if tenant_id:
        return tenant_id
    if http_mode and cfg.oauth_required:
        raise ToolError("Authentication required: missing verified tenant context from OAuth 2.1 token")
    if cfg.default_stdio_tenant:
        return cfg.default_stdio_tenant
    raise ToolError("Missing tenant context; configure GEO_MCP_DEFAULT_STDIO_TENANT or OAuth 2.1 JWT")


def create_server(settings: Optional[GeoMCPSettings] = None, http_mode: bool = False) -> tuple[FastMCP, ServerContext]:
    cfg = settings or GeoMCPSettings()
    ctx = ServerContext(cfg)

    mcp = FastMCP(
        name="geo-readonly-mcp",
        instructions=(
            "Read-only geospatial MCP server for PostGIS, DuckDB, GeoParquet, H3, Cloud Optimized GeoTIFF (COG), "
            "and STAC datasets configured via layers.yaml. All coordinates use EPSG:4326 (lon, lat) with explicit "
            "vertical_datum metadata and WGS84 ellipsoidal math. Always start with catalog_discover_layers and "
            "prefer H3 summaries or geo:// handles over raw geometry dumps."
        ),
    )
    mcp.add_middleware(ResponseLimitingMiddleware(max_size=cfg.max_response_bytes))

    @mcp.tool(annotations=READONLY_ANNOTATIONS)
    def catalog_discover_layers(
        keyword: Optional[str] = None,
        bbox_wgs84: Optional[BBoxWGS84] = None,
        source_type: Optional[Literal["vector", "lakehouse", "raster", "stac"]] = None,
    ) -> Dict[str, Any]:
        """Discover available read-only vector, GeoParquet, COG raster, and STAC layers with CRS/datum/field metadata."""
        tenant_id = _CURRENT_TENANT.get() or (
            None if (http_mode and cfg.oauth_required) else cfg.default_stdio_tenant
        )
        with trace_mcp_tool("catalog_discover_layers", engine="catalog", protocol_version=cfg.protocol_version) as span:
            try:
                res = ctx.duckdb.discover_layers(
                    keyword=keyword,
                    bbox=bbox_wgs84,
                    source_type=source_type,
                    tenant_id=tenant_id,
                )
                size_b = enforce_response_budget(res, cfg.max_response_bytes)
                span.set_attribute("geo.payload_bytes", size_b)
                span.set_attribute("geo.rows_returned", res["total_matched"])
                return res
            except (SpatialValidationError, SecurityViolationError, PayloadBudgetExceededError) as exc:
                raise ToolError(str(exc)) from exc
            except Exception as exc:
                raise ToolError(f"Tool execution failed ({type(exc).__name__}): {exc}") from exc

    @mcp.tool(annotations=READONLY_ANNOTATIONS)
    async def vector_query_nearby(
        layer: str,
        lon: float,
        lat: float,
        radius_m: float = 1500.0,
        limit: int = 20,
        include_geometry: bool = False,
        filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Query nearby vector features in EPSG:4326 (lon, lat) using exact spheroidal distance (meters) and optional attribute filters."""
        if not (-180.0 <= lon <= 180.0) or not (-90.0 <= lat <= 90.0):
            raise ToolError(f"Coordinates out of range: lon={lon} (-180..180), lat={lat} (-90..90).")
        if radius_m <= 0 or radius_m > 50_000:
            raise ToolError("radius_m must be > 0 and <= 50,000 meters. Use h3_aggregate_region for regional queries.")
        if limit < 1 or limit > 100:
            raise ToolError("limit must be between 1 and 100.")

        tenant_id = _resolve_tenant(cfg, http_mode)
        try:
            lcfg = ctx.duckdb.catalog.get_layer(layer)
        except SpatialValidationError as exc:
            raise ToolError(str(exc)) from exc
        is_pg_only = lcfg.backend == "postgis_view"
        if is_pg_only and ctx.postgis is None:
            raise ToolError(f"Layer '{layer}' uses backend 'postgis_view' but GEO_MCP_POSTGIS_DSN is not configured.")
        use_pg = ctx.postgis is not None and (lcfg.postgis_view is not None or is_pg_only)
        engine_name = "postgis_3_7" if use_pg else "duckdb_locked"

        with trace_mcp_tool("vector_query_nearby", engine=engine_name, protocol_version=cfg.protocol_version) as span:
            try:
                if use_pg and ctx.postgis is not None:
                    res = await ctx.postgis.query_nearby(
                        layer=layer,
                        lon=lon,
                        lat=lat,
                        radius_m=radius_m,
                        limit=limit,
                        include_geometry=include_geometry,
                        tenant_id=tenant_id,
                        layer_cfg=lcfg,
                        filters=filters,
                    )
                else:
                    res = ctx.duckdb.query_nearby(
                        layer=layer,
                        lon=lon,
                        lat=lat,
                        radius_m=radius_m,
                        limit=limit,
                        include_geometry=include_geometry,
                        tenant_id=tenant_id,
                        filters=filters,
                    )
                size_b = enforce_response_budget(res, cfg.max_response_bytes)
                span.set_attribute("geo.payload_bytes", size_b)
                span.set_attribute("geo.rows_returned", res["count"])
                return res
            except (SpatialValidationError, SecurityViolationError, PayloadBudgetExceededError) as exc:
                raise ToolError(str(exc)) from exc
            except Exception as exc:
                raise ToolError(f"Tool execution failed ({type(exc).__name__}): {exc}") from exc

    @mcp.tool(annotations=READONLY_ANNOTATIONS)
    async def vector_spatial_summary(
        layer: str,
        aoi_geojson: Dict[str, Any],
        group_by_fields: Optional[List[str]] = None,
        filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Compute grouped spatial statistics inside an EPSG:4326 GeoJSON Polygon/MultiPolygon with optional attribute filters and return a geo:// handle."""
        tenant_id = _resolve_tenant(cfg, http_mode)
        try:
            lcfg = ctx.duckdb.catalog.get_layer(layer)
        except SpatialValidationError as exc:
            raise ToolError(str(exc)) from exc
        is_pg_only = lcfg.backend == "postgis_view"
        if is_pg_only and ctx.postgis is None:
            raise ToolError(f"Layer '{layer}' uses backend 'postgis_view' but GEO_MCP_POSTGIS_DSN is not configured.")
        use_pg = ctx.postgis is not None and (lcfg.postgis_view is not None or is_pg_only)
        engine_name = "postgis_3_7" if use_pg else "duckdb_geoparquet_hilbert"

        with trace_mcp_tool("vector_spatial_summary", engine=engine_name, protocol_version=cfg.protocol_version) as span:
            try:
                if use_pg and ctx.postgis is not None:
                    res = await ctx.postgis.spatial_summary(
                        layer=layer,
                        aoi_geojson=aoi_geojson,
                        group_by_fields=group_by_fields,
                        tenant_id=tenant_id,
                        layer_cfg=lcfg,
                        filters=filters,
                    )
                else:
                    res = ctx.duckdb.spatial_summary(
                        layer=layer,
                        aoi_geojson=aoi_geojson,
                        group_by_fields=group_by_fields,
                        tenant_id=tenant_id,
                        filters=filters,
                    )
                size_b = enforce_response_budget(res, cfg.max_response_bytes)
                span.set_attribute("geo.payload_bytes", size_b)
                span.set_attribute("geo.rows_returned", res["total_matched"])
                return res
            except (SpatialValidationError, SecurityViolationError, PayloadBudgetExceededError) as exc:
                raise ToolError(str(exc)) from exc
            except Exception as exc:
                raise ToolError(f"Tool execution failed ({type(exc).__name__}): {exc}") from exc

    @mcp.tool(annotations=READONLY_ANNOTATIONS)
    def h3_aggregate_region(
        dataset: str = "insar_ps_points",
        bbox_wgs84: Optional[BBoxWGS84] = None,
        aoi_geojson: Optional[Dict[str, Any]] = None,
        h3_res: Any = "auto",
        min_k: Optional[int] = None,
        filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Aggregate point dataset into H3 hexagons with auto-resolution (50-350 cells), polyfill circuit breaker, k-anonymity, and optional attribute filters."""
        tenant_id = _resolve_tenant(cfg, http_mode)
        with trace_mcp_tool("h3_aggregate_region", engine="duckdb_h3_ubigint", protocol_version=cfg.protocol_version) as span:
            try:
                res = ctx.duckdb.h3_aggregate_region(
                    dataset=dataset,
                    bbox=bbox_wgs84,
                    aoi_geojson=aoi_geojson,
                    h3_res=h3_res,
                    min_k=min_k,
                    tenant_id=tenant_id,
                    filters=filters,
                )
                size_b = enforce_response_budget(res, cfg.max_response_bytes)
                span.set_attribute("geo.h3_res", res["h3_res"])
                span.set_attribute("geo.payload_bytes", size_b)
                span.set_attribute("geo.rows_returned", res["returned_cells"])
                return res
            except (SpatialValidationError, SecurityViolationError, PayloadBudgetExceededError) as exc:
                raise ToolError(str(exc)) from exc
            except Exception as exc:
                raise ToolError(f"Tool execution failed ({type(exc).__name__}): {exc}") from exc

    @mcp.tool(annotations=READONLY_ANNOTATIONS)
    def raster_inspect_stac_cog(
        asset_uri: str,
        bands: Optional[List[int]] = None,
        asset_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Inspect Cloud Optimized GeoTIFF / STAC asset metadata (accepts layer_id, stac:<item_id>, STAC .json, COG path, or allowlisted HTTPS URL) with zero pixel downloads."""
        with trace_mcp_tool("raster_inspect_stac_cog", engine="gdal_rasterio", protocol_version=cfg.protocol_version) as span:
            try:
                res = ctx.raster.inspect_stac_cog(asset_uri=asset_uri, bands=bands, asset_key=asset_key)
                size_b = enforce_response_budget(res, cfg.max_response_bytes)
                span.set_attribute("geo.payload_bytes", size_b)
                return res
            except (SecurityViolationError, SpatialValidationError, PayloadBudgetExceededError) as exc:
                raise ToolError(str(exc)) from exc
            except Exception as exc:
                raise ToolError(f"Tool execution failed ({type(exc).__name__}): {exc}") from exc

    @mcp.tool(annotations=READONLY_ANNOTATIONS)
    def raster_zonal_stats_h3(
        asset_uri: str,
        aoi_geojson: Dict[str, Any],
        band: int = 1,
        h3_res: int = 10,
        stats: Optional[List[Literal["mean", "min", "max", "p50", "p90"]]] = None,
        apply_quality_mask: bool = True,
        asset_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Compute windowed Raster-to-H3 zonal statistics (accepts layer_id, stac:<item_id>, COG path, or allowlisted HTTPS URL; AOI <= 25 km^2, H3 res 8-12) with SCL masking."""
        with trace_mcp_tool("raster_zonal_stats_h3", engine="gdal_rasterio_exactextract", protocol_version=cfg.protocol_version) as span:
            try:
                res = ctx.raster.zonal_stats_h3(
                    asset_uri=asset_uri,
                    aoi_geojson=aoi_geojson,
                    band=band,
                    h3_res=h3_res,
                    stats=list(stats) if stats else None,
                    apply_quality_mask=apply_quality_mask,
                    asset_key=asset_key,
                )
                size_b = enforce_response_budget(res, cfg.max_response_bytes)
                span.set_attribute("geo.h3_res", res["h3_res"])
                span.set_attribute("geo.payload_bytes", size_b)
                span.set_attribute("geo.rows_returned", len(res["cells"]))
                return res
            except (SecurityViolationError, SpatialValidationError, PayloadBudgetExceededError) as exc:
                raise ToolError(str(exc)) from exc
            except Exception as exc:
                raise ToolError(f"Tool execution failed ({type(exc).__name__}): {exc}") from exc

    @mcp.tool(annotations=READONLY_ANNOTATIONS)
    def resource_fetch_handle(
        handle_id: str,
        format: Literal["geojson_simplified", "json_records"] = "geojson_simplified",
        offset: int = 0,
        limit: int = 50,
    ) -> Dict[str, Any]:
        """Paginate results stored behind a geo://results/{handle_id} handle without flooding the LLM context."""
        if limit < 1 or limit > 200:
            raise ToolError("limit must be between 1 and 200.")
        if offset < 0:
            raise ToolError("offset must be >= 0.")

        clean_id = handle_id.replace("geo://results/", "")
        tenant_id = _resolve_tenant(cfg, http_mode)
        with trace_mcp_tool("resource_fetch_handle", engine="handle_store", protocol_version=cfg.protocol_version) as span:
            try:
                res = ctx.handle_store.fetch(
                    handle_id=clean_id,
                    fmt=format,
                    offset=offset,
                    limit=limit,
                    caller_tenant=tenant_id,
                )
                res["token_estimate"] = estimate_tokens(res)
                size_b = enforce_response_budget(res, cfg.max_response_bytes)
                span.set_attribute("geo.payload_bytes", size_b)
                span.set_attribute("geo.rows_returned", res["returned_records"])
                return res
            except (HandleNotFoundError, PayloadBudgetExceededError) as exc:
                raise ToolError(str(exc)) from exc
            except Exception as exc:
                raise ToolError(f"Tool execution failed ({type(exc).__name__}): {exc}") from exc

    @mcp.resource("geo://results/{handle_id}")
    def read_geo_handle_resource(handle_id: str) -> str:
        """Read simplified GeoJSON FeatureCollection for a geo://results/{handle_id} handle."""
        tenant_id = _resolve_tenant(cfg, http_mode)
        data = ctx.handle_store.fetch(handle_id=handle_id, fmt="geojson_simplified", offset=0, limit=200, caller_tenant=tenant_id)
        return json.dumps(data, ensure_ascii=False)

    return mcp, ctx


def create_http_app(settings: Optional[GeoMCPSettings] = None):
    """Build hardened Starlette ASGI app with Host/Origin, OAuth 2.1, and MCP 2026-07-28 header checks."""
    cfg = settings or GeoMCPSettings()
    mcp, ctx = create_server(cfg, http_mode=True)
    app = mcp.http_app(path="/mcp", transport="streamable-http", stateless_http=True)

    async def well_known_oauth(request: Request) -> JSONResponse:
        return JSONResponse(ctx.oauth.protected_resource_metadata())

    app.routes.insert(0, Route("/.well-known/oauth-protected-resource", well_known_oauth, methods=["GET"]))

    class ZeroTrustMCPMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            # 1. Host & Origin validation (421 / 403)
            try:
                validate_host_origin(
                    host=request.headers.get("host"),
                    origin=request.headers.get("origin"),
                    allowed_hosts=cfg.allowed_hosts,
                    allowed_origins=cfg.allowed_origins,
                )
            except HostOriginError as exc:
                return JSONResponse({"error": str(exc)}, status_code=exc.status_code)

            if request.url.path == "/.well-known/oauth-protected-resource":
                return await call_next(request)

            # 2. OAuth 2.1 Resource Server Bearer validation
            token_ctx = None
            if cfg.oauth_required:
                try:
                    principal = ctx.oauth.verify_bearer_token(request.headers.get("authorization"))
                    token_ctx = _CURRENT_TENANT.set(principal.tenant_id)
                except AuthError as exc:
                    return JSONResponse({"error": str(exc)}, status_code=exc.status_code)

            # 3. MCP 2026-07-28 header vs _meta.protocolVersion consistency (-32020)
            if request.method == "POST" and request.url.path == "/mcp":
                body = await request.body()
                if body:
                    try:
                        rpc = json.loads(body)
                        meta_ver = None
                        if isinstance(rpc, dict):
                            meta_ver = (rpc.get("params") or {}).get("_meta", {}).get("protocolVersion")
                        check_mcp_protocol_headers(request.headers, meta_ver, expected_version=cfg.protocol_version)
                    except HeaderMismatchError as exc:
                        return JSONResponse(
                            {
                                "jsonrpc": "2.0",
                                "id": rpc.get("id") if isinstance(rpc, dict) else None,
                                "error": {"code": HeaderMismatchError.code, "message": str(exc)},
                            },
                            status_code=400,
                        )
                    except json.JSONDecodeError:
                        pass

                    async def receive():
                        return {"type": "http.request", "body": body, "more_body": False}

                    request = Request(request.scope, receive)

            try:
                return await call_next(request)
            finally:
                if token_ctx is not None:
                    _CURRENT_TENANT.reset(token_ctx)

    app.add_middleware(ZeroTrustMCPMiddleware)
    return app


def main(argv: Optional[List[str]] = None) -> None:
    raw_args = sys.argv[1:] if argv is None else list(argv)
    if raw_args and raw_args[0] == "init":
        from geo_mcp.cli import run_init

        sys.exit(run_init(raw_args[1:]))
    if raw_args and raw_args[0] == "doctor":
        from geo_mcp.cli import run_doctor

        sys.exit(run_doctor(raw_args[1:]))

    parser = argparse.ArgumentParser(description="Lightweight Read-Only Spatial MCP Server")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--config", default=None, help="Path to custom layers.yaml configuration file")
    parser.add_argument("--data-dir", default=None, help="Auto-discover spatial files in directory without layers.yaml")
    args = parser.parse_args(raw_args)

    from pathlib import Path

    cfg = GeoMCPSettings()
    cli_config = args.config.strip() if isinstance(args.config, str) and args.config.strip() else None
    cli_data_dir = args.data_dir.strip() if isinstance(args.data_dir, str) and args.data_dir.strip() else None

    if cli_config:
        cfg.layers_config = Path(cli_config)
    elif cfg.layers_config is None:
        effective_data_dir = Path(cli_data_dir) if cli_data_dir else cfg.data_dir
        if effective_data_dir is not None:
            import tempfile

            import yaml

            from geo_mcp.catalog import load_layers_catalog
            from geo_mcp.cli import build_layers_from_dir

            data_dir = effective_data_dir.expanduser().resolve()
            if not data_dir.is_dir():
                print(f"Error: --data-dir is not a directory: {data_dir}", file=sys.stderr)
                sys.exit(2)
            existing_yaml = data_dir / "layers.yaml"
            if existing_yaml.is_file():
                load_layers_catalog(existing_yaml, data_dir)
                cfg.layers_config = existing_yaml
                logger.info("Loaded existing catalog from %s", existing_yaml)
            else:
                layers = build_layers_from_dir(data_dir, ext_dir=cfg.duckdb_extension_dir)
                if not layers:
                    print(f"Error: No supported .parquet, .tif/.tiff, or STAC .json files found in {data_dir}", file=sys.stderr)
                    sys.exit(2)
                auto_dir = Path(tempfile.mkdtemp(prefix="geo_mcp_auto_"))
                auto_yaml = auto_dir / "layers.yaml"
                auto_yaml.write_text(yaml.safe_dump({"layers": layers}, sort_keys=False, allow_unicode=True), encoding="utf-8")
                load_layers_catalog(auto_yaml, data_dir)
                cfg.layers_config = auto_yaml
                logger.info("Auto-discovered %d layer(s) from %s", len(layers), data_dir)
    if args.transport == "stdio":
        mcp, _ = create_server(cfg)
        mcp.run(transport="stdio", show_banner=False)
    else:
        app = create_http_app(cfg)
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
