"""Config-driven layers.yaml catalog loading, SQL identifier injection guard, and custom layer queries."""

from __future__ import annotations

import json
import shutil
import tomllib
from pathlib import Path
from unittest.mock import MagicMock, patch

import duckdb
import pytest
import yaml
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
    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    proj_ver = pyproject["project"]["version"]

    server_json = json.loads((PROJECT_ROOT / "server.json").read_text(encoding="utf-8"))
    assert server_json["name"] == "io.github.HYNCM/geo-readonly-mcp"
    assert len(server_json["description"]) <= 100
    assert server_json["version"] == proj_ver
    assert server_json["packages"][0]["registryType"] == "pypi"
    assert server_json["packages"][0]["identifier"] == "geo-readonly-mcp"
    assert server_json["packages"][0]["version"] == proj_ver

    readme_text = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "<!-- mcp-name: io.github.HYNCM/geo-readonly-mcp -->" in readme_text


async def test_third_party_geoparquet_byod(settings, tmp_path):
    user_dir = tmp_path / "user"
    user_dir.mkdir()
    plain_pq = user_dir / "plain.parquet"
    src_pq = settings.readonly_data_dir / "insar_ps_points.parquet"

    con = duckdb.connect(config={"extension_directory": str(settings.duckdb_extension_dir)})
    try:
        con.execute("LOAD spatial;")
        con.execute(
            f"COPY (SELECT point_id AS id, velocity_mm_yr AS value, geom AS geometry "
            f"FROM read_parquet('{src_pq}') LIMIT 2000) TO '{plain_pq}' (FORMAT parquet)"
        )
    finally:
        con.close()

    gen_yaml = tmp_path / "plain_layers.yaml"
    rc = run_init(["--data-dir", str(user_dir), "--output", str(gen_yaml)])
    assert rc == 0

    parsed = yaml.safe_load(gen_yaml.read_text(encoding="utf-8"))
    layer_entry = parsed["layers"][0]
    assert layer_entry["tenant_column"] is None
    assert layer_entry["geometry_type"] == "point"
    layer_id = layer_entry["layer_id"]
    bx0, by0, bx1, by1 = layer_entry["bbox_wgs84"]
    cx, cy = round((bx0 + bx1) / 2.0, 5), round((by0 + by1) / 2.0, 5)

    byod_settings = GeoMCPSettings(
        readonly_data_dir=tmp_path / "empty",
        duckdb_path=tmp_path / "none.duckdb",
        duckdb_extension_dir=settings.duckdb_extension_dir,
        layers_config=gen_yaml,
        spill_dir=tmp_path / "spill",
        handle_store_dir=tmp_path / "handles",
    )
    mcp, ctx = create_server(byod_settings)
    try:
        async with Client(mcp) as client:
            cat = (await client.call_tool("catalog_discover_layers", {})).data
            assert cat["total_matched"] == 1
            assert any("Shared (non-tenant-scoped) layers" in n for n in cat["notes"])

            nearby = (
                await client.call_tool(
                    "vector_query_nearby",
                    {"layer": layer_id, "lon": cx, "lat": cy, "radius_m": 25000},
                )
            ).data
            assert nearby["count"] >= 1
            assert nearby["tenant_scoped"] is False

            aoi = {
                "type": "Polygon",
                "coordinates": [[[bx0, by0], [bx1, by0], [bx1, by1], [bx0, by1], [bx0, by0]]],
            }
            summary = (
                await client.call_tool(
                    "vector_spatial_summary",
                    {"layer": layer_id, "aoi_geojson": aoi},
                )
            ).data
            assert summary["total_matched"] >= 1
            assert summary["tenant_scoped"] is False

            h3_agg = (
                await client.call_tool(
                    "h3_aggregate_region",
                    {
                        "dataset": layer_id,
                        "bbox_wgs84": {"min_lon": bx0, "min_lat": by0, "max_lon": bx1, "max_lat": by1},
                        "min_k": 1,
                    },
                )
            ).data
            assert h3_agg["returned_cells"] >= 1
            assert h3_agg["tenant_scoped"] is False
    finally:
        ctx.duckdb.close()

    # Verify default configured layer remains tenant-scoped
    default_mcp, default_ctx = create_server(settings)
    try:
        async with Client(default_mcp) as client:
            h3_def = (
                await client.call_tool(
                    "h3_aggregate_region",
                    {
                        "dataset": "insar_ps_points",
                        "bbox_wgs84": {"min_lon": 116.6, "min_lat": 39.88, "max_lon": 116.7, "max_lat": 39.96},
                        "min_k": 1,
                    },
                )
            ).data
            assert h3_def["tenant_scoped"] is True
    finally:
        default_ctx.duckdb.close()


def test_mcpb_manifest_consistent():
    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    proj_ver = pyproject["project"]["version"]

    manifest = json.loads((PROJECT_ROOT / "mcpb" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == "0.4"
    assert manifest["version"] == proj_ver
    assert manifest["server"]["type"] == "uv"
    assert manifest["user_config"]["data_dir"]["type"] == "directory"

    mcpb_py = tomllib.loads((PROJECT_ROOT / "mcpb" / "pyproject.toml").read_text(encoding="utf-8"))
    assert any(f"=={proj_ver}" in dep for dep in mcpb_py["project"]["dependencies"])
    assert not (PROJECT_ROOT / "mcpb" / "venv").exists()
    assert not (PROJECT_ROOT / "mcpb" / ".venv").exists()


def test_cli_init_client_merge(settings, tmp_path, capsys):
    user_data = tmp_path / "user_data"
    user_data.mkdir()
    shutil.copy2(settings.readonly_data_dir / "insar_ps_points.parquet", user_data / "insar_ps_points.parquet")

    client_cfg = tmp_path / "mcp.json"
    original_payload = {"mcpServers": {"other": {"command": "x"}}}
    client_cfg.write_text(json.dumps(original_payload), encoding="utf-8")

    # --dry-run must not mutate existing config
    rc_dry = run_init(
        [
            "--data-dir",
            str(user_data),
            "--client",
            "cursor",
            "--client-config",
            str(client_cfg),
            "--dry-run",
        ]
    )
    assert rc_dry == 0
    assert json.loads(client_cfg.read_text(encoding="utf-8")) == original_payload

    # Actual merge preserves 'other', adds 'geo-readonly-mcp', and writes .bak
    rc_merge = run_init(
        [
            "--data-dir",
            str(user_data),
            "--client",
            "cursor",
            "--client-config",
            str(client_cfg),
        ]
    )
    assert rc_merge == 0
    merged = json.loads(client_cfg.read_text(encoding="utf-8"))
    assert merged["mcpServers"]["other"] == {"command": "x"}
    assert "geo-readonly-mcp" in merged["mcpServers"]
    bak_path = client_cfg.with_name("mcp.json.bak")
    assert bak_path.exists()
    assert json.loads(bak_path.read_text(encoding="utf-8")) == original_payload

    # Corrupted JSON must fail without overwriting
    bad_cfg = tmp_path / "bad.json"
    bad_raw = "{not valid json"
    bad_cfg.write_text(bad_raw, encoding="utf-8")
    rc_bad = run_init(
        [
            "--data-dir",
            str(user_data),
            "--client",
            "claude-desktop",
            "--client-config",
            str(bad_cfg),
        ]
    )
    assert rc_bad == 1
    assert bad_cfg.read_text(encoding="utf-8") == bad_raw


def test_server_main_data_dir_no_stdout(settings, tmp_path, capsys):
    from geo_mcp.server import main as server_main

    user_data = tmp_path / "user_data"
    user_data.mkdir()
    shutil.copy2(settings.readonly_data_dir / "insar_ps_points.parquet", user_data / "insar_ps_points.parquet")

    mock_mcp = MagicMock()
    captured_cfg = {}

    def fake_create_server(cfg, http_mode=False):
        captured_cfg["cfg"] = cfg
        return mock_mcp, MagicMock()

    capsys.readouterr()
    with patch("geo_mcp.server.create_server", side_effect=fake_create_server):
        server_main(["--transport", "stdio", "--data-dir", str(user_data)])

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured_cfg["cfg"].layers_config is not None
    assert captured_cfg["cfg"].layers_config.exists()
    mock_mcp.run.assert_called_once_with(transport="stdio", show_banner=False)


async def test_plain_lon_lat_and_wkb_blob_parquet_byod(settings, tmp_path):
    user_dir = tmp_path / "mixed_pq"
    user_dir.mkdir()
    lonlat_pq = user_dir / "lonlat_only.parquet"
    blob_pq = user_dir / "wkb_blob.parquet"
    src_pq = settings.readonly_data_dir / "insar_ps_points.parquet"

    con = duckdb.connect(config={"extension_directory": str(settings.duckdb_extension_dir)})
    try:
        con.execute("LOAD spatial;")
        con.execute(
            f"COPY (SELECT point_id AS id, lon, lat, velocity_mm_yr AS value "
            f"FROM read_parquet('{src_pq}') LIMIT 1000) TO '{lonlat_pq}' (FORMAT parquet)"
        )
        con.execute(
            f"COPY (SELECT point_id AS id, velocity_mm_yr AS value, ST_AsWKB(geom)::BLOB AS geometry "
            f"FROM read_parquet('{src_pq}') LIMIT 1000) TO '{blob_pq}' (FORMAT parquet)"
        )
    finally:
        con.close()

    gen_yaml = tmp_path / "mixed_layers.yaml"
    rc = run_init(["--data-dir", str(user_dir), "--output", str(gen_yaml)])
    assert rc == 0

    parsed = yaml.safe_load(gen_yaml.read_text(encoding="utf-8"))
    by_id = {layer["layer_id"]: layer for layer in parsed["layers"]}
    assert by_id["lonlat_only"]["geom_column"] is None
    assert by_id["wkb_blob"]["geom_column"] == "geometry"

    byod_settings = GeoMCPSettings(
        readonly_data_dir=tmp_path / "empty",
        duckdb_path=tmp_path / "none.duckdb",
        duckdb_extension_dir=settings.duckdb_extension_dir,
        layers_config=gen_yaml,
        spill_dir=tmp_path / "spill",
        handle_store_dir=tmp_path / "handles",
    )
    mcp, ctx = create_server(byod_settings)
    try:
        async with Client(mcp) as client:
            cat = (await client.call_tool("catalog_discover_layers", {})).data
            assert cat["total_matched"] == 2

            for lid in ("lonlat_only", "wkb_blob"):
                bx0, by0, bx1, by1 = by_id[lid]["bbox_wgs84"]
                cx, cy = round((bx0 + bx1) / 2.0, 5), round((by0 + by1) / 2.0, 5)

                nearby = (
                    await client.call_tool(
                        "vector_query_nearby",
                        {"layer": lid, "lon": cx, "lat": cy, "radius_m": 25000},
                    )
                ).data
                assert nearby["count"] >= 1

                aoi = {
                    "type": "Polygon",
                    "coordinates": [[[bx0, by0], [bx1, by0], [bx1, by1], [bx0, by1], [bx0, by0]]],
                }
                summary = (
                    await client.call_tool(
                        "vector_spatial_summary",
                        {"layer": lid, "aoi_geojson": aoi},
                    )
                ).data
                assert summary["total_matched"] >= 1

                h3_agg = (
                    await client.call_tool(
                        "h3_aggregate_region",
                        {
                            "dataset": lid,
                            "bbox_wgs84": {"min_lon": bx0, "min_lat": by0, "max_lon": bx1, "max_lat": by1},
                            "min_k": 1,
                        },
                    )
                ).data
                assert h3_agg["returned_cells"] >= 1
    finally:
        ctx.duckdb.close()


def test_cli_init_resolves_uvx_and_data_dir_prefers_existing_layers_yaml(settings, tmp_path, capsys):
    from geo_mcp.server import main as server_main

    user_data = tmp_path / "desktop_data"
    user_data.mkdir()
    shutil.copy2(settings.readonly_data_dir / "insar_ps_points.parquet", user_data / "insar_ps_points.parquet")

    claude_cfg = tmp_path / "claude_desktop_config.json"
    with patch("geo_mcp.cli.shutil.which", return_value="/opt/homebrew/bin/uvx"):
        rc_resolved = run_init(
            [
                "--data-dir",
                str(user_data),
                "--client",
                "claude-desktop",
                "--client-config",
                str(claude_cfg),
            ]
        )
    assert rc_resolved == 0
    resolved_entry = json.loads(claude_cfg.read_text(encoding="utf-8"))["mcpServers"]["geo-readonly-mcp"]
    assert resolved_entry["command"] == "/opt/homebrew/bin/uvx"
    assert resolved_entry["env"]["PROJ_NETWORK"] == "OFF"
    assert "HDF4" in resolved_entry["env"]["GDAL_SKIP"]

    with patch("geo_mcp.cli.shutil.which", return_value="/opt/homebrew/bin/uvx"):
        rc_bare = run_init(
            [
                "--data-dir",
                str(user_data),
                "--client",
                "claude-desktop",
                "--client-config",
                str(claude_cfg),
                "--no-resolve-command",
            ]
        )
    assert rc_bare == 0
    bare_entry = json.loads(claude_cfg.read_text(encoding="utf-8"))["mcpServers"]["geo-readonly-mcp"]
    assert bare_entry["command"] == "uvx"

    existing_yaml = user_data / "layers.yaml"
    assert existing_yaml.exists()

    mock_mcp = MagicMock()
    captured_cfg = {}

    def fake_create_server(cfg, http_mode=False):
        captured_cfg["cfg"] = cfg
        return mock_mcp, MagicMock()

    capsys.readouterr()
    with patch("geo_mcp.server.create_server", side_effect=fake_create_server):
        server_main(["--transport", "stdio", "--data-dir", str(user_data)])

    assert capsys.readouterr().out == ""
    assert captured_cfg["cfg"].layers_config == existing_yaml
    mock_mcp.run.assert_called_once_with(transport="stdio", show_banner=False)


def test_layers_yaml_rejects_malformed_or_unsafe_crs(settings, tmp_path):
    for bad_crs in ("EPSG:4326'; DROP TABLE x--", "INVALID:999999", ""):
        bad_yaml = tmp_path / "bad_crs.yaml"
        bad_yaml.write_text(
            f"""
layers:
  - layer_id: bad_crs_layer
    title: Bad CRS
    source_type: vector
    backend: geoparquet
    uri_or_table: "${{DATA_DIR}}/insar_ps_points.parquet"
    crs: "{bad_crs}"
    bbox_wgs84: [116.35, 39.80, 116.75, 40.05]
""",
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="CRS"):
            load_layers_catalog(bad_yaml, settings.readonly_data_dir)


async def test_projected_epsg32650_geoparquet_and_xy_parquet_byod(settings, tmp_path, monkeypatch):
    monkeypatch.setenv("PROJ_NETWORK", "OFF")
    user_dir = tmp_path / "utm_pq"
    user_dir.mkdir()
    utm_geom_pq = user_dir / "utm_geom.parquet"
    utm_xy_pq = user_dir / "utm_xy.parquet"
    src_pq = settings.readonly_data_dir / "insar_ps_points.parquet"

    con = duckdb.connect(config={"extension_directory": str(settings.duckdb_extension_dir)})
    try:
        con.execute("LOAD spatial;")
        con.execute(
            f"COPY ("
            f"  SELECT point_id AS id, velocity_mm_yr AS value, "
            f"         ST_Transform(geom, 'EPSG:4326', 'EPSG:32650', always_xy := true) AS geom "
            f"  FROM read_parquet('{src_pq}') LIMIT 500"
            f") TO '{utm_geom_pq}' (FORMAT parquet)"
        )
        con.execute(
            f"COPY ("
            f"  SELECT point_id AS id, velocity_mm_yr AS value, "
            f"         ST_X(ST_Transform(geom, 'EPSG:4326', 'EPSG:32650', always_xy := true)) AS x, "
            f"         ST_Y(ST_Transform(geom, 'EPSG:4326', 'EPSG:32650', always_xy := true)) AS y "
            f"  FROM read_parquet('{src_pq}') LIMIT 500"
            f") TO '{utm_xy_pq}' (FORMAT parquet)"
        )
    finally:
        con.close()

    utm_yaml = tmp_path / "utm_layers.yaml"
    utm_yaml.write_text(
        f"""
layers:
  - layer_id: utm_geom
    title: UTM 50N GeoParquet
    source_type: vector
    backend: geoparquet
    uri_or_table: "{utm_geom_pq}"
    crs: EPSG:32650
    bbox_wgs84: [116.35, 39.80, 116.75, 40.05]
    geometry_type: point
    id_column: id
    value_column: value
    geom_column: geom
    lon_column: null
    lat_column: null
    tenant_column: null
    fields: [id, value]
  - layer_id: utm_xy
    title: UTM 50N Scalar XY Parquet
    source_type: vector
    backend: geoparquet
    uri_or_table: "{utm_xy_pq}"
    crs: EPSG:32650
    bbox_wgs84: [116.35, 39.80, 116.75, 40.05]
    geometry_type: point
    id_column: id
    value_column: value
    geom_column: null
    lon_column: x
    lat_column: y
    tenant_column: null
    fields: [id, value]
""",
        encoding="utf-8",
    )

    utm_settings = GeoMCPSettings(
        readonly_data_dir=tmp_path / "empty",
        duckdb_path=tmp_path / "none.duckdb",
        duckdb_extension_dir=settings.duckdb_extension_dir,
        layers_config=utm_yaml,
        spill_dir=tmp_path / "spill",
        handle_store_dir=tmp_path / "handles",
    )
    mcp, ctx = create_server(utm_settings)
    try:
        async with Client(mcp) as client:
            aoi = {
                "type": "Polygon",
                "coordinates": [[[116.35, 39.80], [116.75, 39.80], [116.75, 40.05], [116.35, 40.05], [116.35, 39.80]]],
            }
            for lid in ("utm_geom", "utm_xy"):
                summary = (
                    await client.call_tool(
                        "vector_spatial_summary",
                        {"layer": lid, "aoi_geojson": aoi},
                    )
                ).data
                assert summary["total_matched"] >= 1
                fetched = (
                    await client.call_tool(
                        "resource_fetch_handle",
                        {"handle_id": summary["result_handle"], "format": "json_records", "offset": 0, "limit": 5},
                    )
                ).data
                sample_pt = fetched["data"][0]
                assert 116.3 <= sample_pt["lon"] <= 116.8
                assert 39.7 <= sample_pt["lat"] <= 40.1

                nearby = (
                    await client.call_tool(
                        "vector_query_nearby",
                        {
                            "layer": lid,
                            "lon": sample_pt["lon"],
                            "lat": sample_pt["lat"],
                            "radius_m": 5000,
                        },
                    )
                ).data
                assert nearby["count"] >= 1
                assert 116.3 <= nearby["features"][0]["lon"] <= 116.8
                assert 39.7 <= nearby["features"][0]["lat"] <= 40.1

                h3_agg = (
                    await client.call_tool(
                        "h3_aggregate_region",
                        {
                            "dataset": lid,
                            "aoi_geojson": aoi,
                            "h3_res": 8,
                            "min_k": 1,
                        },
                    )
                ).data
                assert h3_agg["returned_cells"] >= 1
    finally:
        ctx.duckdb.close()


async def test_catalog_metadata_and_duckdb_filters(settings):
    from geo_mcp.engines.duckdb_engine import DuckDBEngine
    from geo_mcp.engines.handle_store import HandleStore

    engine = DuckDBEngine(settings, HandleStore(settings.handle_store_dir))
    try:
        cat_no_tenant = engine.discover_layers(source_type="vector", tenant_id=None)
        infra_no_t = next(l for l in cat_no_tenant["layers"] if l["layer_id"] == "infrastructure_assets")
        assert infra_no_t["sample_groups"] == {}
        assert cat_no_tenant["cacheScope"] == "public"

        cat_with_tenant = engine.discover_layers(source_type="vector", tenant_id="tenant_bj_metro")
        infra = next(l for l in cat_with_tenant["layers"] if l["layer_id"] == "infrastructure_assets")
        assert "asset_id" in infra["field_types"]
        assert "risk_level" in infra["sample_groups"]
        assert cat_with_tenant["cacheScope"] == "tenant"
    finally:
        engine.close()

    mcp, ctx = create_server(settings)
    try:
        async with Client(mcp) as client:
            filtered_nearby = (
                await client.call_tool(
                    "vector_query_nearby",
                    {
                        "layer": "infrastructure_assets",
                        "lon": 116.65,
                        "lat": 39.92,
                        "radius_m": 25000,
                        "filters": {"risk_level": "critical"},
                    },
                )
            ).data
            assert filtered_nearby["count"] >= 1
            assert all(f["risk_level"] == "critical" for f in filtered_nearby["features"])

            aoi = {
                "type": "Polygon",
                "coordinates": [[[116.60, 39.88], [116.70, 39.88], [116.70, 39.96], [116.60, 39.96], [116.60, 39.88]]],
            }
            filtered_summary = (
                await client.call_tool(
                    "vector_spatial_summary",
                    {
                        "layer": "infrastructure_assets",
                        "aoi_geojson": aoi,
                        "group_by_fields": ["risk_level"],
                        "filters": {"risk_level": ["high", "critical"]},
                    },
                )
            ).data
            assert filtered_summary["total_matched"] >= 1
            assert all(g["group"] in {"high", "critical"} for g in filtered_summary["groups"])

            for bad in ({"nonexistent_col": "x"}, {"tenant_id": "tenant_bj_water"}):
                with pytest.raises(ToolError):
                    await client.call_tool(
                        "vector_query_nearby",
                        {
                            "layer": "infrastructure_assets",
                            "lon": 116.65,
                            "lat": 39.92,
                            "radius_m": 1500,
                            "filters": bad,
                        },
                    )
    finally:
        ctx.duckdb.close()


def test_doctor_fix_and_install_extensions_offline_safe(settings, tmp_path, capsys):
    from geo_mcp.cli import install_duckdb_extensions

    # (a) Existing populated extension_dir reports already_installed and rc == 0
    capsys.readouterr()
    rc_ok = run_doctor(["--fix", "--json"])
    assert rc_ok == 0
    report_ok = json.loads(capsys.readouterr().out)
    assert report_ok["ok"] is True
    fix_chk = next(c for c in report_ok["checks"] if c["name"] == "duckdb_extension_fix")
    assert fix_chk["status"] == "PASS"
    assert "spatial=already_installed" in fix_chk["detail"]

    # (b) Mocked connection simulates missing extension -> INSTALL -> LOAD
    executed_sql = []
    load_attempts = {"spatial": 0, "h3": 0}

    class FakeCon:
        def execute(self, sql):
            executed_sql.append(sql)
            if sql == "LOAD spatial;":
                load_attempts["spatial"] += 1
                if load_attempts["spatial"] == 1:
                    raise duckdb.Error("missing spatial")
            if sql == "LOAD h3;":
                load_attempts["h3"] += 1
                if load_attempts["h3"] == 1:
                    raise duckdb.Error("missing h3")

        def close(self):
            pass

    with patch("geo_mcp.cli.duckdb.connect", return_value=FakeCon()):
        res = install_duckdb_extensions(tmp_path / "ext", include_h3=True)
    assert res["spatial"] == "installed"
    assert res["h3"] == "installed"
    assert "INSTALL spatial;" in executed_sql
    assert "INSTALL h3 FROM community;" in executed_sql

    # (c) Offline install failure in doctor --fix returns rc == 1 with FAIL check
    with patch("geo_mcp.cli.install_duckdb_extensions", side_effect=RuntimeError("offline")):
        capsys.readouterr()
        rc_fail = run_doctor(["--fix", "--json"])
    assert rc_fail == 1
    report_fail = json.loads(capsys.readouterr().out)
    assert report_fail["ok"] is False
    assert any(c["name"] == "duckdb_extension_fix" and c["status"] == "FAIL" for c in report_fail["checks"])
