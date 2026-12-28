"""Items 5 & 7: DuckDB irreversible sandbox red-team attacks & R-tree / SPATIAL_JOIN plan checks."""

from __future__ import annotations

import shutil
from pathlib import Path

import duckdb
import pytest

from geo_mcp.config import GeoMCPSettings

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


def test_duckdb_memory_fallback_without_operational_db_preserves_sandbox(settings, tmp_path):
    ext_dir = tmp_path / "external_geo"
    ext_dir.mkdir()
    src_pq = settings.readonly_data_dir / "insar_ps_points.parquet"
    dst_pq = ext_dir / "insar_ps_points.parquet"
    shutil.copy2(src_pq, dst_pq)

    custom_yaml = tmp_path / "ext_layers.yaml"
    custom_yaml.write_text(
        f"""
layers:
  - layer_id: ext_ps_points
    title: External InSAR PS Points
    source_type: lakehouse
    backend: geoparquet
    uri_or_table: "{dst_pq}"
    crs: EPSG:4326
    bbox_wgs84: [116.35, 39.80, 116.75, 40.05]
    geometry_type: point
    id_column: point_id
    value_column: velocity_mm_yr
    elevation_column: elevation_m
    vertical_datum_column: vertical_datum
    lon_column: lon
    lat_column: lat
    geom_column: geom
    tenant_column: tenant_id
    group_columns: [observed_month]
    h3_columns:
      9: h3_r9
      11: h3_r11
""",
        encoding="utf-8",
    )

    mem_settings = GeoMCPSettings(
        readonly_data_dir=tmp_path / "empty_readonly",
        duckdb_path=tmp_path / "nonexistent.duckdb",
        duckdb_extension_dir=settings.duckdb_extension_dir,
        layers_config=custom_yaml,
        spill_dir=tmp_path / "spill",
        handle_store_dir=tmp_path / "handles",
    )
    engine = DuckDBEngine(mem_settings, HandleStore(mem_settings.handle_store_dir))
    try:
        cat = engine.discover_layers()
        assert cat["total_matched"] == 1
        assert cat["layers"][0]["row_count"] > 0

        nearby = engine.query_nearby(
            layer="ext_ps_points",
            lon=116.65,
            lat=39.92,
            radius_m=5000.0,
            tenant_id="tenant_bj_metro",
        )
        assert nearby["count"] >= 1

        aoi = {
            "type": "Polygon",
            "coordinates": [[[116.645, 39.915], [116.655, 39.915], [116.655, 39.925], [116.645, 39.925], [116.645, 39.915]]],
        }
        agg = engine.h3_aggregate_region(
            dataset="ext_ps_points",
            aoi_geojson=aoi,
            h3_res=9,
            min_k=1,
            tenant_id="tenant_bj_metro",
        )
        assert agg["returned_cells"] >= 1

        con = engine.get_connection()
        with pytest.raises(duckdb.Error):
            con.execute("SET enable_external_access = true;")
        with pytest.raises(duckdb.Error):
            con.execute("SELECT * FROM read_csv('/etc/passwd');")
        with pytest.raises(duckdb.Error):
            con.execute("INSTALL httpfs;")
        with pytest.raises(duckdb.Error):
            con.execute("SELECT * FROM ST_Read('/etc/hosts');")
    finally:
        engine.close()


def test_default_duckdb_extension_dir_and_missing_spatial_hint(tmp_path, monkeypatch):
    from pathlib import Path
    from geo_mcp.config import _default_duckdb_extension_dir
    from geo_mcp.security.duckdb_sandbox import DuckDBSandbox

    # Source checkout (has pyproject.toml) uses repo-local .duckdb_extensions
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / "pyproject.toml").write_text("[project]\nname='geo-readonly-mcp'\n", encoding="utf-8")
    assert _default_duckdb_extension_dir(repo_root) == repo_root / ".duckdb_extensions"

    # Installed wheel / uvx (no pyproject.toml) uses persistent user cache
    site_root = tmp_path / "site-packages"
    site_root.mkdir()
    custom_cache = tmp_path / "xdg_cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(custom_cache))
    assert _default_duckdb_extension_dir(site_root) == custom_cache / "geo-readonly-mcp" / "duckdb_extensions"

    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    assert _default_duckdb_extension_dir(site_root) == Path.home() / ".cache" / "geo-readonly-mcp" / "duckdb_extensions"

    # Missing spatial extension error guides user to doctor --fix
    class _FakeCon:
        def execute(self, sql: str):
            if sql.strip().upper().startswith("SELECT NAME FROM DUCKDB_SETTINGS"):
                class _Res:
                    @staticmethod
                    def fetchall():
                        return []
                return _Res()
            if "LOAD spatial" in sql:
                raise duckdb.IOException("Extension 'spatial' not found")
            return None

    monkeypatch.setattr("geo_mcp.security.duckdb_sandbox.duckdb.connect", lambda *a, **kw: _FakeCon())
    sandbox = DuckDBSandbox(db_path=None, allowed_dirs=[tmp_path], spill_dir=tmp_path / "spill")
    with pytest.raises(RuntimeError, match="doctor --fix"):
        sandbox.connect_locked()
