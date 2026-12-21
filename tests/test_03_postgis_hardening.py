"""Items 3 & 4: PostGIS 3.6 kernel-level read-only SQL & PgBouncer SET LOCAL RLS adapter."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from geo_mcp.engines.postgis_engine import PostGISEngine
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
    assert res["engine"] == "postgis_3_6"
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
