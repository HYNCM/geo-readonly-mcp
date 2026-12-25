"""Config-driven PostGIS 3.7+ read-only adapter (PgBouncer-safe SET LOCAL + RLS + GEOGRAPHY)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import asyncpg

from geo_mcp.catalog import LayerConfig, LayersCatalog, _validate_view, load_layers_catalog, validate_layer_filters
from geo_mcp.engines.spatial_math import (
    SpatialValidationError,
    geodesic_area_km2,
    validate_and_repair_geojson,
)
from geo_mcp.middleware.payload_guard import estimate_tokens
from geo_mcp.security.ssrf import SecurityViolationError


class PostGISEngine:
    """Async read-only PostGIS adapter with PgBouncer transaction-pooling safety."""

    def __init__(
        self,
        dsn: str,
        pool: Optional[Any] = None,
        catalog: Optional[LayersCatalog] = None,
    ) -> None:
        self.dsn = dsn
        self._pool = pool
        self.catalog = catalog or load_layers_catalog(None, Path("."))

    def _resolve_layer(self, layer: str, layer_cfg: Optional[LayerConfig]) -> LayerConfig:
        return layer_cfg if layer_cfg is not None else self.catalog.get_layer(layer)

    @staticmethod
    def _resolve_view(lcfg: LayerConfig, prefer_subdivided: bool = False) -> str:
        fallback_view = lcfg.uri_or_table if lcfg.backend == "postgis_view" else None
        candidates = (
            [lcfg.postgis_subdivided_view, lcfg.postgis_view, fallback_view]
            if prefer_subdivided
            else [lcfg.postgis_view, fallback_view]
        )
        view = next((c for c in candidates if c), None)
        if not view:
            raise SpatialValidationError(f"Layer '{lcfg.layer_id}' has no PostGIS view configured")
        validated = _validate_view(view, "postgis_view")
        assert validated is not None
        return validated

    @staticmethod
    def _pg_filter_sql(
        lcfg: LayerConfig,
        filters: Optional[Dict[str, Any]],
        start_idx: int,
    ) -> Tuple[str, List[Any]]:
        """Build parameterized PostgreSQL AND predicates ($N placeholders) from validated filters."""
        validated = validate_layer_filters(lcfg, filters)
        if not validated:
            return "", []
        clauses: List[str] = []
        params: List[Any] = []
        idx = start_idx
        for col, vals in validated:
            if len(vals) == 1:
                clauses.append(f" AND {col} = ${idx}")
                params.append(vals[0])
                idx += 1
            else:
                placeholders = ", ".join(f"${idx + i}" for i in range(len(vals)))
                clauses.append(f" AND {col} IN ({placeholders})")
                params.extend(vals)
                idx += len(vals)
        return "".join(clauses), params

    async def get_pool(self) -> Any:
        if self._pool is None:
            # statement_cache_size=0 avoids prepared statement collisions under PgBouncer <1.24
            self._pool = await asyncpg.create_pool(
                dsn=self.dsn,
                min_size=1,
                max_size=10,
                statement_cache_size=0,
            )
        return self._pool

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def query_nearby(
        self,
        layer: str,
        lon: float,
        lat: float,
        radius_m: float,
        limit: int = 20,
        include_geometry: bool = False,
        tenant_id: Optional[str] = None,
        layer_cfg: Optional[LayerConfig] = None,
        filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if not tenant_id:
            raise SecurityViolationError("Missing tenant_id: PostGIS queries fail closed without an explicit tenant context")

        lcfg = self._resolve_layer(layer, layer_cfg)
        if not lcfg.geom_column:
            raise SpatialValidationError(f"Layer '{layer}' requires geom_column for PostGIS queries.")
        if lcfg.geometry_type != "point":
            raise SpatialValidationError(
                f"Layer '{layer}' has geometry_type='{lcfg.geometry_type}' and does not support point-radius nearby query."
            )
        view_name = self._resolve_view(lcfg, prefer_subdivided=False)
        filter_clause, filter_params = self._pg_filter_sql(lcfg, filters, start_idx=5)

        geog_expr = lcfg.geog_column if lcfg.geog_column else f"({lcfg.geom_column}::geography)"
        name_sel = lcfg.name_column if lcfg.name_column else "NULL::text AS name"
        type_sel = lcfg.type_column if lcfg.type_column else "NULL::text AS feat_type"
        risk_sel = lcfg.risk_column if lcfg.risk_column else "'normal'::text AS feat_risk"
        val_sel = lcfg.value_column if lcfg.value_column else "NULL::double precision AS feat_val"
        elev_sel = lcfg.elevation_column if lcfg.elevation_column else "NULL::double precision AS feat_elev"
        vdatum_sel = lcfg.vertical_datum_column if lcfg.vertical_datum_column else "NULL::text AS feat_vdatum"
        geom_col = (
            f"ST_AsGeoJSON({lcfg.geom_column}, 5)::jsonb AS geojson"
            if include_geometry
            else "NULL::jsonb AS geojson"
        )
        sql = f"""
            SELECT
                {lcfg.id_column},
                {name_sel},
                {type_sel},
                {risk_sel},
                ROUND(ST_Distance({geog_expr}, ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography)::numeric, 2) AS distance_m,
                {val_sel},
                {elev_sel},
                {vdatum_sel},
                ROUND(ST_X({lcfg.geom_column})::numeric, 5) AS lon,
                ROUND(ST_Y({lcfg.geom_column})::numeric, 5) AS lat,
                {geom_col}
            FROM {view_name}
            WHERE ST_DWithin({geog_expr}, ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography, $3){filter_clause}
            ORDER BY {geog_expr} <-> ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography
            LIMIT $4;
        """

        pool = await self.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction(readonly=True):
                await conn.execute("SET LOCAL statement_timeout = '5s';")
                await conn.execute("SELECT set_config('app.current_tenant', $1, true);", tenant_id)
                rows = await conn.fetch(sql, lon, lat, radius_m, limit, *filter_params)

        features = []
        for r in rows:
            d = dict(r)
            vel_raw = d.get(lcfg.value_column) if lcfg.value_column else d.get("feat_val")
            elev_raw = d.get(lcfg.elevation_column) if lcfg.elevation_column else d.get("feat_elev")
            vdatum_raw = d.get(lcfg.vertical_datum_column) if lcfg.vertical_datum_column else d.get("feat_vdatum")
            item: Dict[str, Any] = {
                "id": d.get(lcfg.id_column),
                "name": d.get(lcfg.name_column) if lcfg.name_column else d.get("name"),
                "asset_type": d.get(lcfg.type_column) if lcfg.type_column else (d.get("feat_type") or lcfg.layer_id),
                "risk_level": d.get(lcfg.risk_column) if lcfg.risk_column else (d.get("feat_risk") or "normal"),
                "distance_m": float(d["distance_m"]),
                "velocity_mm_yr": float(vel_raw) if vel_raw is not None else None,
                "elevation_m": float(elev_raw) if elev_raw is not None else None,
                "vertical_datum": vdatum_raw if vdatum_raw is not None else (lcfg.vertical_datum or "UNSPECIFIED"),
                "lon": float(d["lon"]),
                "lat": float(d["lat"]),
            }
            if include_geometry and d.get("geojson") is not None:
                gj = d["geojson"]
                item["geometry"] = json.loads(gj) if isinstance(gj, str) else gj
            features.append(item)

        res = {
            "layer": layer,
            "engine": "postgis_3_7",
            "crs": lcfg.crs,
            "crs_epoch": lcfg.crs_epoch,
            "vertical_datum": lcfg.vertical_datum or "UNSPECIFIED",
            "query_center": {"lon": round(lon, 5), "lat": round(lat, 5)},
            "radius_m": radius_m,
            "count": len(features),
            "payload_tier": "Tier-2 (5-dec Geometry)" if include_geometry else "Tier-1 (Attribute+Distance)",
            "features": features,
        }
        res["token_estimate"] = estimate_tokens(res)
        return res

    async def spatial_summary(
        self,
        layer: str,
        aoi_geojson: Dict[str, Any],
        group_by_fields: Optional[List[str]] = None,
        tenant_id: Optional[str] = None,
        layer_cfg: Optional[LayerConfig] = None,
        filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if not tenant_id:
            raise SecurityViolationError("Missing tenant_id: PostGIS queries fail closed without an explicit tenant context")

        lcfg = self._resolve_layer(layer, layer_cfg)
        if not lcfg.geom_column:
            raise SpatialValidationError(f"Layer '{layer}' requires geom_column for PostGIS queries.")
        view_name = self._resolve_view(lcfg, prefer_subdivided=(lcfg.geometry_type == "polygon"))
        filter_clause, filter_params = self._pg_filter_sql(lcfg, filters, start_idx=2)

        geom, warnings = validate_and_repair_geojson(aoi_geojson)
        aoi_wkt = geom.wkt
        aoi_area_km2 = round(geodesic_area_km2(geom), 4)
        minx, miny, maxx, maxy = [round(v, 5) for v in geom.bounds]

        grp_col: Optional[str] = None
        if group_by_fields:
            for g in group_by_fields:
                if g in lcfg.group_columns:
                    grp_col = g
                    break
        if not grp_col:
            if lcfg.group_columns:
                grp_col = lcfg.group_columns[0]
            elif lcfg.type_column:
                grp_col = lcfg.type_column
            else:
                grp_col = "'all'"

        if lcfg.geometry_type == "polygon":
            sql = f"""
                SELECT {grp_col} AS grp, COUNT(DISTINCT {lcfg.id_column}) AS cnt
                FROM {view_name}
                WHERE ST_Intersects({lcfg.geom_column}, ST_GeomFromText($1, 4326)){filter_clause}
                GROUP BY 1
                ORDER BY cnt DESC;
            """
        else:
            if lcfg.value_column:
                val_agg = (
                    f"ROUND(AVG({lcfg.value_column})::numeric, 2) AS mean_vel, "
                    f"ROUND(MIN({lcfg.value_column})::numeric, 2) AS min_vel"
                )
            else:
                val_agg = "NULL::numeric AS mean_vel, NULL::numeric AS min_vel"
            sql = f"""
                SELECT
                    {grp_col} AS grp,
                    COUNT(*) AS cnt,
                    {val_agg}
                FROM {view_name}
                WHERE ST_Intersects({lcfg.geom_column}, ST_GeomFromText($1, 4326)){filter_clause}
                GROUP BY 1
                ORDER BY cnt DESC;
            """

        pool = await self.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction(readonly=True):
                await conn.execute("SET LOCAL statement_timeout = '5s';")
                await conn.execute("SELECT set_config('app.current_tenant', $1, true);", tenant_id)
                rows = await conn.fetch(sql, aoi_wkt, *filter_params)

        groups = [dict(r) for r in rows]
        res = {
            "layer": layer,
            "engine": "postgis_3_7",
            "aoi_area_km2": aoi_area_km2,
            "aoi_bbox": [minx, miny, maxx, maxy],
            "total_matched": sum(int(g.get("cnt", 0)) for g in groups),
            "groups": groups,
            "result_handle": None,
            "payload_tier": "Tier-4 (PostGIS Aggregated Summary)",
            "warnings": warnings,
        }
        res["token_estimate"] = estimate_tokens(res)
        return res
