"""Items 5 & 7: DuckDB irreversible sandbox red-team attacks & R-tree / SPATIAL_JOIN plan checks."""

from __future__ import annotations

import duckdb
import pytest

from geo_mcp.engines.duckdb_engine import DuckDBEngine
from geo_mcp.engines.handle_store import HandleNotFoundError, HandleStore
from geo_mcp.security.duckdb_sandbox import assert_safe_sql_template
from geo_mcp.security.ssrf import SecurityViolationError


def test_duckdb_sandbox_blocks_escape_attempts(settings, tmp_path):
    engine = DuckDBEngine(settings, HandleStore(tmp_path / "handles"))
    con = engine.get_connection()
    try:
        with pytest.raises(duckdb.Error):
            con.execute("SET enable_external_access = true;")

        with pytest.raises(duckdb.Error):
            con.execute("SELECT * FROM read_csv('/etc/passwd');")

        with pytest.raises(duckdb.Error):
            con.execute("INSTALL httpfs;")

        with pytest.raises(duckdb.Error):
            con.execute("SELECT * FROM ST_Read('/etc/hosts');")

        with pytest.raises(SecurityViolationError):
            assert_safe_sql_template("SELECT * FROM ST_Read('/etc/hosts')")
    finally:
        engine.close()


def test_duckdb_query_plans_use_rtree_and_spatial_join(settings, tmp_path):
    engine = DuckDBEngine(settings, HandleStore(tmp_path / "handles"))
    try:
        # 1-to-N constant geometry filter -> Rtree Index Scan
        plan_1n = engine.explain_plan(
            "SELECT point_id FROM insar_ps_points "
            "WHERE ST_Intersects(geom, ST_MakeEnvelope(116.64, 39.91, 116.66, 39.93))"
        )
        assert "Rtree Index Scan" in plan_1n or "RTREE_INDEX_SCAN" in plan_1n

        # N-to-M table join -> Spatial Join
        plan_nm = engine.explain_plan(
            "SELECT a.asset_id, z.zone_id FROM infrastructure_assets a "
            "JOIN monitoring_zones z ON ST_Intersects(a.geom, z.geom)"
        )
        assert "Spatial Join" in plan_nm or "SPATIAL_JOIN" in plan_nm
    finally:
        engine.close()


def test_duckdb_and_handle_fail_closed_tenant_isolation_and_h3_res12(settings, tmp_path):
    store = HandleStore(tmp_path / "handles")
    engine = DuckDBEngine(settings, store)
    aoi = {
        "type": "Polygon",
        "coordinates": [[[116.645, 39.915], [116.655, 39.915], [116.655, 39.925], [116.645, 39.925], [116.645, 39.915]]],
    }
    try:
        # Missing tenant_id must fail closed
        with pytest.raises(SecurityViolationError, match="tenant_id"):
            engine.h3_aggregate_region(aoi_geojson=aoi, h3_res=9, tenant_id=None)

        # Tenant isolation on H3 & handles
        r_metro = engine.h3_aggregate_region(aoi_geojson=aoi, h3_res=9, min_k=1, tenant_id="tenant_bj_metro")
        r_water = engine.h3_aggregate_region(aoi_geojson=aoi, h3_res=9, min_k=1, tenant_id="tenant_bj_water")
        assert r_metro["returned_cells"] > 0 and r_water["returned_cells"] > 0
        assert sum(c["count"] for c in r_metro["cells"]) != sum(c["count"] for c in r_water["cells"])

        hid = store.create_handle([{"id": "1"}], owner_tenant="tenant_bj_metro")
        with pytest.raises(HandleNotFoundError):
            store.fetch(hid, caller_tenant=None)
        with pytest.raises(HandleNotFoundError):
            store.fetch(hid, caller_tenant="tenant_bj_water")

        # h3_res=12 must work without H3ResMismatchError
        r12 = engine.h3_aggregate_region(aoi_geojson=aoi, h3_res=12, min_k=1, tenant_id="tenant_bj_metro")
        assert r12["h3_res"] == 12
        assert r12["returned_cells"] >= 1
    finally:
        engine.close()
