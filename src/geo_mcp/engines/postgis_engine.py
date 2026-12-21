"""Production PostGIS 3.6 read-only adapter (PgBouncer-safe SET LOCAL + RLS + GEOGRAPHY)."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import asyncpg

from geo_mcp.engines.spatial_math import (
    SpatialValidationError,
    geodesic_area_km2,
    validate_and_repair_geojson,
)
from geo_mcp.middleware.payload_guard import estimate_tokens
from geo_mcp.security.ssrf import SecurityViolationError


class PostGISEngine:
    """Async read-only PostGIS 3.6 adapter with PgBouncer transaction-pooling safety."""

    def __init__(self, dsn: str, pool: Optional[Any] = None) -> None:
        self.dsn = dsn
        self._pool = pool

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
    ) -> Dict[str, Any]:
        if not tenant_id:
            raise SecurityViolationError("Missing tenant_id: PostGIS queries fail closed without an explicit tenant context")
        if layer != "infrastructure_assets":
            raise SpatialValidationError(f"PostGIS operational layer '{layer}' not allowlisted")

        geom_col = "ST_AsGeoJSON(geom, 5)::jsonb AS geojson" if include_geometry else "NULL::jsonb AS geojson"
        sql = f"""
            SELECT
                asset_id,
                name,
                asset_type,
                risk_level,
                ROUND(ST_Distance(geog, ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography)::numeric, 2) AS distance_m,
                latest_velocity_mm_yr,
                elevation_m,
                vertical_datum,
                ROUND(ST_X(geom)::numeric, 5) AS lon,
                ROUND(ST_Y(geom)::numeric, 5) AS lat,
                {geom_col}
            FROM api_ro.v_infrastructure_assets
            WHERE ST_DWithin(geog, ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography, $3)
            ORDER BY geog <-> ST_SetSRID(ST_MakePoint($1, $2), 4326)::geography
            LIMIT $4;
        """

        pool = await self.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction(readonly=True):
                await conn.execute("SET LOCAL statement_timeout = '5s';")
                await conn.execute("SELECT set_config('app.current_tenant', $1, true);", tenant_id)
                rows = await conn.fetch(sql, lon, lat, radius_m, limit)

        features = []
        for r in rows:
            item: Dict[str, Any] = {
                "id": r["asset_id"],
                "name": r["name"],
                "asset_type": r["asset_type"],
                "risk_level": r["risk_level"],
                "distance_m": float(r["distance_m"]),
                "velocity_mm_yr": float(r["latest_velocity_mm_yr"]),
                "elevation_m": float(r["elevation_m"]),
                "vertical_datum": r["vertical_datum"],
                "lon": float(r["lon"]),
                "lat": float(r["lat"]),
            }
            if include_geometry and r["geojson"] is not None:
                gj = r["geojson"]
                item["geometry"] = json.loads(gj) if isinstance(gj, str) else gj
            features.append(item)

        res = {
            "layer": layer,
            "engine": "postgis_3_6",
            "crs": "EPSG:4326",
            "crs_epoch": "CGCS2000 (ITRF97@2000.0)",
            "vertical_datum": "1985 National Height Datum (Qingdao)",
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
    ) -> Dict[str, Any]:
        if not tenant_id:
            raise SecurityViolationError("Missing tenant_id: PostGIS queries fail closed without an explicit tenant context")
        if layer not in {"infrastructure_assets", "monitoring_zones"}:
            raise SpatialValidationError(f"PostGIS layer '{layer}' not allowlisted")

        geom, warnings = validate_and_repair_geojson(aoi_geojson)
        aoi_wkt = geom.wkt
        aoi_area_km2 = round(geodesic_area_km2(geom), 4)
        minx, miny, maxx, maxy = [round(v, 5) for v in geom.bounds]

        if layer == "monitoring_zones":
            # Uses ST_Subdivide(256) child table + DISTINCT zone_id deduplication per Doc 2.1
            sql = """
                SELECT district, COUNT(DISTINCT zone_id) AS cnt
                FROM api_ro.v_monitoring_zones_subdivided
                WHERE ST_Intersects(geom, ST_GeomFromText($1, 4326))
                GROUP BY district
                ORDER BY cnt DESC;
            """
        else:
            grp_col = "asset_type" if group_by_fields and "asset_type" in group_by_fields else "risk_level"
            sql = f"""
                SELECT
                    {grp_col} AS grp,
                    COUNT(*) AS cnt,
                    ROUND(AVG(latest_velocity_mm_yr)::numeric, 2) AS mean_vel,
                    ROUND(MIN(latest_velocity_mm_yr)::numeric, 2) AS min_vel
                FROM api_ro.v_infrastructure_assets
                WHERE ST_Intersects(geom, ST_GeomFromText($1, 4326))
                GROUP BY 1
                ORDER BY cnt DESC;
            """

        pool = await self.get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction(readonly=True):
                await conn.execute("SET LOCAL statement_timeout = '5s';")
                await conn.execute("SELECT set_config('app.current_tenant', $1, true);", tenant_id)
                rows = await conn.fetch(sql, aoi_wkt)

        groups = [dict(r) for r in rows]
        res = {
            "layer": layer,
            "engine": "postgis_3_6",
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
