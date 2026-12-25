"""Items 3 & 4: PostGIS 3.7 kernel-level read-only SQL & PgBouncer SET LOCAL RLS adapter."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from geo_mcp.catalog import load_layers_catalog
from geo_mcp.engines.postgis_engine import PostGISEngine
from geo_mcp.engines.spatial_math import SpatialValidationError
from geo_mcp.security.ssrf import SecurityViolationError

SQL_FILE = Path(__file__).resolve().parents[1] / "sql" / "postgis_init_ro.sql"


def test_postgis_hardening_sql_contains_mandatory_controls():
    sql = SQL_FILE.read_text(encoding="utf-8")
    assert "CREATE ROLE geo_mcp_ro" in sql
    assert "REVOKE EXECUTE ON FUNCTION" in sql
    assert "pg_read_file" in sql
    assert "pg_read_binary_file" in sql
    assert "pg_ls_dir" in sql
    assert "default_transaction_read_only = on" in sql
    assert "statement_timeout = '5s'" in sql
    assert "USING GIST (tenant_id, geom)" in sql
    assert "ST_Subdivide" in sql
    assert "ENABLE ROW LEVEL SECURITY" in sql
    assert "FORCE ROW LEVEL SECURITY" in sql
    assert "current_setting('app.current_tenant', true) IS NULL" not in sql
    assert "NULLIF(current_setting('app.current_tenant', true), '') IS NOT NULL" in sql


async def test_postgis_engine_uses_readonly_transaction_and_set_local():
    executed_stmts = []

    class FakeTx:
        def __init__(self, readonly=False):
            self.readonly = readonly

        async def __aenter__(self):
            assert self.readonly is True

        async def __aexit__(self, *args):
            pass

    class FakeConn:
        def transaction(self, readonly=False):
            return FakeTx(readonly=readonly)

        async def execute(self, sql, *args):
            executed_stmts.append((sql, args))

        async def fetch(self, sql, *args):
            executed_stmts.append((sql, args))
            return [
                {
                    "asset_id": "ASSET_0001",
                    "name": "Subway Station #001",
                    "asset_type": "subway_station",
                    "risk_level": "critical",
                    "distance_m": 120.5,
                    "latest_velocity_mm_yr": -42.1,
                    "elevation_m": 24.3,
                    "vertical_datum": "1985 National Height Datum (Qingdao)",
                    "lon": 116.65,
                    "lat": 39.92,
                    "geojson": None,
                }
            ]

    class FakeAcquire:
        async def __aenter__(self):
            return FakeConn()

        async def __aexit__(self, *args):
            pass

    fake_pool = MagicMock()
    fake_pool.acquire.return_value = FakeAcquire()

    engine = PostGISEngine("postgresql://geo_mcp_ro:x@localhost:6432/geodb", pool=fake_pool)
    res = await engine.query_nearby(
        layer="infrastructure_assets",
        lon=116.65,
        lat=39.92,
        radius_m=1500.0,
        tenant_id="tenant_bj_metro",
    )
    assert res["engine"] == "postgis_3_7"
    assert res["count"] == 1
    assert any("SET LOCAL statement_timeout" in s[0] for s in executed_stmts)
    assert any("app.current_tenant" in s[0] and s[1] == ("tenant_bj_metro",) for s in executed_stmts)

    with pytest.raises(SecurityViolationError, match="tenant_id"):
        await engine.query_nearby(
            layer="infrastructure_assets",
            lon=116.65,
            lat=39.92,
            radius_m=1500.0,
            tenant_id=None,
        )


async def test_postgis_engine_supports_custom_layers_yaml_views(tmp_path):
    custom_yaml = tmp_path / "pg_layers.yaml"
    custom_yaml.write_text(
        """
layers:
  - layer_id: water_pipes
    title: Municipal Water Pipes
    source_type: vector
    backend: postgis_view
    uri_or_table: custom_schema.v_water_pipes
    crs: EPSG:4326
    vertical_datum: EGM2008
    bbox_wgs84: [116.35, 39.80, 116.75, 40.05]
    geometry_type: point
    id_column: pipe_id
    name_column: pipe_name
    type_column: material
    value_column: pressure_bar
    geom_column: geom
    tenant_column: tenant_id
    group_columns: [material]
  - layer_id: flood_zones
    title: Flood Zones
    source_type: vector
    backend: postgis_view
    uri_or_table: custom_schema.v_flood_zones
    crs: EPSG:4326
    bbox_wgs84: [116.35, 39.80, 116.75, 40.05]
    geometry_type: polygon
    id_column: zone_code
    type_column: hazard_level
    geom_column: geom
    tenant_column: tenant_id
    group_columns: [hazard_level]
""",
        encoding="utf-8",
    )
    catalog = load_layers_catalog(custom_yaml, tmp_path)
    executed_stmts = []

    class FakeTx:
        def __init__(self, readonly=False):
            self.readonly = readonly

        async def __aenter__(self):
            assert self.readonly is True

        async def __aexit__(self, *args):
            pass

    class FakeConn:
        def transaction(self, readonly=False):
            return FakeTx(readonly=readonly)

        async def execute(self, sql, *args):
            executed_stmts.append((sql, args))

        async def fetch(self, sql, *args):
            executed_stmts.append((sql, args))
            if "custom_schema.v_water_pipes" in sql:
                return [
                    {
                        "pipe_id": "PIPE_1",
                        "pipe_name": "Main Line A",
                        "material": "ductile_iron",
                        "feat_risk": "normal",
                        "distance_m": 42.5,
                        "pressure_bar": 4.2,
                        "feat_elev": None,
                        "feat_vdatum": None,
                        "lon": 116.65,
                        "lat": 39.92,
                        "geojson": None,
                    }
                ]
            return [{"grp": "high", "cnt": 3}]

    class FakeAcquire:
        async def __aenter__(self):
            return FakeConn()

        async def __aexit__(self, *args):
            pass

    fake_pool = MagicMock()
    fake_pool.acquire.return_value = FakeAcquire()

    engine = PostGISEngine("postgresql://geo_mcp_ro:x@localhost:6432/geodb", pool=fake_pool, catalog=catalog)
    nearby = await engine.query_nearby(
        layer="water_pipes",
        lon=116.65,
        lat=39.92,
        radius_m=1000.0,
        tenant_id="tenant_water",
    )
    assert nearby["count"] == 1
    assert nearby["features"][0]["id"] == "PIPE_1"
    assert nearby["features"][0]["vertical_datum"] == "EGM2008"
    assert any("custom_schema.v_water_pipes" in s[0] and "geom::geography" in s[0] for s in executed_stmts)
    assert any("app.current_tenant" in s[0] and s[1] == ("tenant_water",) for s in executed_stmts)

    aoi = {
        "type": "Polygon",
        "coordinates": [[[116.64, 39.91], [116.66, 39.91], [116.66, 39.93], [116.64, 39.93], [116.64, 39.91]]],
    }
    summary = await engine.spatial_summary(
        layer="flood_zones",
        aoi_geojson=aoi,
        tenant_id="tenant_water",
    )
    assert summary["total_matched"] == 3
    assert any("custom_schema.v_flood_zones" in s[0] and "COUNT(DISTINCT zone_code)" in s[0] for s in executed_stmts)


async def test_postgis_engine_parameterized_filters(tmp_path):
    custom_yaml = tmp_path / "pg_filter_layers.yaml"
    custom_yaml.write_text(
        """
layers:
  - layer_id: water_pipes
    title: Municipal Water Pipes
    source_type: vector
    backend: postgis_view
    uri_or_table: custom_schema.v_water_pipes
    crs: EPSG:4326
    bbox_wgs84: [116.35, 39.80, 116.75, 40.05]
    geometry_type: point
    id_column: pipe_id
    type_column: material
    risk_column: risk_level
    geom_column: geom
    tenant_column: tenant_id
    group_columns: [material, risk_level]
    fields: [pipe_id, material, risk_level]
""",
        encoding="utf-8",
    )
    catalog = load_layers_catalog(custom_yaml, tmp_path)
    executed_stmts = []

    class FakeTx:
        def __init__(self, readonly=False):
            self.readonly = readonly

        async def __aenter__(self):
            assert self.readonly is True

        async def __aexit__(self, *args):
            pass

    class FakeConn:
        def transaction(self, readonly=False):
            return FakeTx(readonly=readonly)

        async def execute(self, sql, *args):
            executed_stmts.append((sql, args))

        async def fetch(self, sql, *args):
            executed_stmts.append((sql, args))
            return []

    class FakeAcquire:
        async def __aenter__(self):
            return FakeConn()

        async def __aexit__(self, *args):
            pass

    fake_pool = MagicMock()
    fake_pool.acquire.return_value = FakeAcquire()

    engine = PostGISEngine("postgresql://geo_mcp_ro:x@localhost:6432/geodb", pool=fake_pool, catalog=catalog)
    await engine.query_nearby(
        layer="water_pipes",
        lon=116.65,
        lat=39.92,
        radius_m=1000.0,
        tenant_id="tenant_water",
        filters={"material": "steel", "risk_level": ["high", "critical"]},
    )
    nearby_fetch = [s for s in executed_stmts if "ST_DWithin" in s[0]][-1]
    assert "AND material = $5 AND risk_level IN ($6, $7)" in nearby_fetch[0]
    assert nearby_fetch[1] == (116.65, 39.92, 1000.0, 20, "steel", "high", "critical")

    aoi = {
        "type": "Polygon",
        "coordinates": [[[116.64, 39.91], [116.66, 39.91], [116.66, 39.93], [116.64, 39.93], [116.64, 39.91]]],
    }
    await engine.spatial_summary(
        layer="water_pipes",
        aoi_geojson=aoi,
        tenant_id="tenant_water",
        filters={"material": "steel"},
    )
    summary_fetch = [s for s in executed_stmts if "ST_Intersects" in s[0]][-1]
    assert "AND material = $2" in summary_fetch[0]
    assert summary_fetch[1][1:] == ("steel",)

    for bad_filter in (
        {"unknown_col": "x"},
        {"tenant_id": "other_tenant"},
        {"material; DROP TABLE x": "y"},
    ):
        with pytest.raises(SpatialValidationError):
            await engine.query_nearby(
                layer="water_pipes",
                lon=116.65,
                lat=39.92,
                radius_m=1000.0,
                tenant_id="tenant_water",
                filters=bad_filter,
            )
