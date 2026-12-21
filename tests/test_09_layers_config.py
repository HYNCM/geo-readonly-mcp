"""Config-driven layers.yaml catalog loading, SQL identifier injection guard, and custom layer queries."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from geo_mcp.catalog import load_layers_catalog
from geo_mcp.cli import run_doctor, run_init
from geo_mcp.config import GeoMCPSettings
from geo_mcp.server import create_server

PROJECT_ROOT = Path(__file__).resolve().parents[1]


async def test_custom_layers_yaml_works_end_to_end(settings, tmp_path):
    custom_yaml = tmp_path / "custom_layers.yaml"
    custom_yaml.write_text(
        """
layers:
  - layer_id: custom_metro_assets
    title: Custom Metro Assets
    source_type: vector
    backend: geoparquet
    uri_or_table: "${DATA_DIR}/infrastructure_assets.parquet"
    crs: EPSG:4326
    bbox_wgs84: [116.35, 39.80, 116.75, 40.05]
    geometry_type: point
    id_column: asset_id
    name_column: name
    type_column: asset_type
    risk_column: risk_level
    value_column: latest_velocity_mm_yr
    elevation_column: elevation_m
    vertical_datum_column: vertical_datum
    lon_column: lon
    lat_column: lat
    geom_column: geom
    tenant_column: tenant_id
    group_columns: [asset_type, risk_level]
    fields: [asset_id, name, asset_type]
""",
        encoding="utf-8",
    )
    settings.layers_config = custom_yaml
    mcp, ctx = create_server(settings)
    try:
        async with Client(mcp) as client:
            cat = (await client.call_tool("catalog_discover_layers", {})).data
            assert cat["total_matched"] == 1
            assert cat["layers"][0]["layer_id"] == "custom_metro_assets"

            nearby = (
                await client.call_tool(
                    "vector_query_nearby",
                    {"layer": "custom_metro_assets", "lon": 116.65, "lat": 39.92, "radius_m": 5000},
                )
            ).data
            assert nearby["layer"] == "custom_metro_assets"
            assert nearby["count"] >= 1

            with pytest.raises(ToolError, match="custom_metro_assets"):
                await client.call_tool(
                    "vector_query_nearby",
                    {"layer": "nonexistent_layer", "lon": 116.65, "lat": 39.92, "radius_m": 1000},
                )
    finally:
        ctx.duckdb.close()


def test_layers_yaml_rejects_sql_injection_identifiers(settings, tmp_path):
    evil_yaml = tmp_path / "evil_layers.yaml"
    evil_yaml.write_text(
        """
layers:
  - layer_id: evil_layer
    title: Evil
    source_type: vector
    backend: duckdb_table
    uri_or_table: "infrastructure_assets; DROP TABLE x"
    bbox_wgs84: [116.35, 39.80, 116.75, 40.05]
    id_column: "asset_id FROM pg_read_file('/etc/passwd')"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Unsafe SQL"):
        load_layers_catalog(evil_yaml, settings.readonly_data_dir)

    evil_pg = tmp_path / "evil_pg.yaml"
    evil_pg.write_text(
        """
layers:
  - layer_id: evil_pg
    title: Evil PG
    source_type: vector
    backend: postgis_view
    uri_or_table: "api_ro.v_ok; DROP TABLE users"
    bbox_wgs84: [116.35, 39.80, 116.75, 40.05]
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Unsafe SQL"):
        load_layers_catalog(evil_pg, settings.readonly_data_dir)

    evil_geog = tmp_path / "evil_geog.yaml"
    evil_geog.write_text(
        """
layers:
  - layer_id: evil_geog
    title: Evil Geog
    source_type: vector
    backend: postgis_view
    uri_or_table: "api_ro.v_ok"
    geog_column: "geog; SELECT 1"
    bbox_wgs84: [116.35, 39.80, 116.75, 40.05]
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Unsafe SQL"):
        load_layers_catalog(evil_geog, settings.readonly_data_dir)


async def test_custom_external_cog_allowed_while_outside_blocked(settings, tmp_path):
    ext_raster_dir = tmp_path / "ext_raster"
    forbidden_dir = tmp_path / "forbidden"
    ext_raster_dir.mkdir()
    forbidden_dir.mkdir()

    src_cog = settings.readonly_data_dir / "insar_velocity_cog.tif"
    allowed_cog = ext_raster_dir / "custom_vel.tif"
    blocked_cog = forbidden_dir / "outside.tif"
    shutil.copy2(src_cog, allowed_cog)
    shutil.copy2(src_cog, blocked_cog)

    custom_yaml = tmp_path / "raster_layers.yaml"
    custom_yaml.write_text(
        f"""
layers:
  - layer_id: ext_cog
    title: External COG
    source_type: raster
    backend: cog
    uri_or_table: "{allowed_cog}"
    crs: EPSG:4326
    bbox_wgs84: [116.35, 39.80, 116.75, 40.05]
    geometry_type: raster
""",
        encoding="utf-8",
    )
    ext_settings = GeoMCPSettings(
        readonly_data_dir=tmp_path / "empty_readonly",
        duckdb_path=tmp_path / "nonexistent.duckdb",
        duckdb_extension_dir=settings.duckdb_extension_dir,
        layers_config=custom_yaml,
        spill_dir=tmp_path / "spill",
        handle_store_dir=tmp_path / "handles",
    )
    mcp, ctx = create_server(ext_settings)
    try:
        async with Client(mcp) as client:
            insp = await client.call_tool("raster_inspect_stac_cog", {"asset_uri": str(allowed_cog)})
            assert insp.data["pixels_downloaded"] == 0
            assert insp.data["band_count"] == 2

            with pytest.raises(ToolError, match="outside allowed"):
                await client.call_tool("raster_inspect_stac_cog", {"asset_uri": str(blocked_cog)})
    finally:
        ctx.duckdb.close()


def test_cli_init_and_doctor_end_to_end(settings, tmp_path, capsys):
    user_data = tmp_path / "user_data"
    user_data.mkdir()
    shutil.copy2(settings.readonly_data_dir / "insar_ps_points.parquet", user_data / "insar_ps_points.parquet")
    shutil.copy2(settings.readonly_data_dir / "insar_velocity_cog.tif", user_data / "insar_velocity_cog.tif")
    shutil.copy2(settings.readonly_data_dir / "stac_catalog.json", user_data / "stac_catalog.json")

    gen_yaml = tmp_path / "generated.yaml"
    rc_init = run_init(["--data-dir", str(user_data), "--output", str(gen_yaml)])
    assert rc_init == 0
    assert gen_yaml.exists()

    cat = load_layers_catalog(gen_yaml, user_data)
    assert len(cat.list_layers()) == 3

    capsys.readouterr()
    rc_doc = run_doctor(["--config", str(gen_yaml), "--json"])
    assert rc_doc == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert all(c["status"] in {"PASS", "WARN"} for c in report["checks"])


def test_server_json_matches_registry_and_readme():
    server_json = json.loads((PROJECT_ROOT / "server.json").read_text(encoding="utf-8"))
    assert server_json["name"] == "io.github.hyncm/geo-readonly-mcp"
    assert server_json["packages"][0]["registryType"] == "pypi"
    assert server_json["packages"][0]["identifier"] == "geo-readonly-mcp"

    readme_text = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "<!-- mcp-name: io.github.hyncm/geo-readonly-mcp -->" in readme_text
