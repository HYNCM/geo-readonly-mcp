"""Config-driven layers.yaml catalog loading, SQL identifier injection guard, and custom layer queries."""

from __future__ import annotations

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from geo_mcp.catalog import load_layers_catalog
from geo_mcp.server import create_server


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
