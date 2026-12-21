"""Items 5 & 7: DuckDB irreversible sandbox red-team attacks & R-tree / SPATIAL_JOIN plan checks."""

from __future__ import annotations

import duckdb
import pytest

from geo_mcp.engines.duckdb_engine import DuckDBEngine
from geo_mcp.engines.handle_store import HandleStore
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
