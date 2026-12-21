"""Idempotent PostGIS 3.6 seeder for infrastructure_assets and subdivided monitoring_zones."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import asyncpg
import duckdb

from generate_sample_data import generate_all


async def seed_postgis(data_dir: Path, dsn: str) -> None:
    assets_pq = data_dir / "infrastructure_assets.parquet"
    zones_pq = data_dir / "monitoring_zones.parquet"
    if not assets_pq.exists() or not zones_pq.exists():
        generate_all(data_dir)

    con = duckdb.connect()
    try:
        con.execute("LOAD spatial;")
    except duckdb.Error:
        con.execute("INSTALL spatial; LOAD spatial;")

    asset_rows = con.execute(
        f"""
        SELECT asset_id, name, asset_type, tenant_id, risk_level,
               design_limit_mm_yr, latest_velocity_mm_yr, elevation_m, vertical_datum,
               ST_AsText(geom) AS wkt
        FROM read_parquet('{assets_pq}')
        """
    ).fetchall()

    zone_rows = con.execute(
        f"""
        SELECT zone_id, zone_name, district, tenant_id, ST_AsText(geom) AS wkt
        FROM read_parquet('{zones_pq}')
        """
    ).fetchall()
    con.close()

    conn = await asyncpg.connect(dsn)
    try:
        await conn.executemany(
            """
            INSERT INTO core_geo.infrastructure_assets (
                asset_id, name, asset_type, tenant_id, risk_level,
                design_limit_mm_yr, latest_velocity_mm_yr, elevation_m, vertical_datum, geom
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, ST_GeomFromText($10, 4326))
            ON CONFLICT (asset_id) DO NOTHING
            """,
            asset_rows,
        )

        await conn.executemany(
            """
            INSERT INTO core_geo.monitoring_zones (zone_id, zone_name, district, tenant_id, geom)
            VALUES ($1, $2, $3, $4, ST_Multi(ST_GeomFromText($5, 4326)))
            ON CONFLICT (zone_id) DO NOTHING
            """,
            zone_rows,
        )

        existing_sub = await conn.fetchval("SELECT COUNT(*) FROM core_geo.monitoring_zones_subdivided")
        if existing_sub == 0:
            await conn.execute(
                """
                INSERT INTO core_geo.monitoring_zones_subdivided (zone_id, zone_name, district, tenant_id, geom)
                SELECT zone_id, zone_name, district, tenant_id, ST_Subdivide(geom, 256)
                FROM core_geo.monitoring_zones
                """
            )
        print(f"Seeded {len(asset_rows)} assets and {len(zone_rows)} monitoring zones into PostGIS.")
    finally:
        await conn.close()


if __name__ == "__main__":
    data_dir = Path(os.environ.get("GEO_MCP_READONLY_DATA_DIR", "/app/data/readonly"))
    dsn = os.environ.get("POSTGIS_ADMIN_DSN", "postgresql://postgres:change_me_in_production@postgis:5432/geodb")
    asyncio.run(seed_postgis(data_dir, dsn))
