"""Item 12: 30-case Golden InSAR Business QA Evaluation Suite through FastMCP Client."""

from __future__ import annotations

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from geo_mcp.server import create_server

TONGCHOU_AOI = {
    "type": "Polygon",
    "coordinates": [[[116.60, 39.88], [116.70, 39.88], [116.70, 39.96], [116.60, 39.96], [116.60, 39.88]]],
}

SMALL_RASTER_AOI = {
    "type": "Polygon",
    "coordinates": [[[116.635, 39.91], [116.66, 39.91], [116.66, 39.93], [116.635, 39.93], [116.635, 39.91]]],
}

CHAOYANG_AOI = {
    "type": "Polygon",
    "coordinates": [[[116.48, 39.86], [116.56, 39.86], [116.56, 39.92], [116.48, 39.92], [116.48, 39.86]]],
}


async def test_30_golden_insar_qa_scenarios(settings):
    mcp, ctx = create_server(settings)
    vel_cog = str(settings.readonly_data_dir / "insar_velocity_cog.tif")
    dem_cog = str(settings.readonly_data_dir / "dem_egm2008_cog.tif")
    try:
        async with Client(mcp) as client:
            # 1-4: Catalog discovery
            r1 = (await client.call_tool("catalog_discover_layers", {})).data
            assert r1["total_matched"] >= 5
            r2 = (await client.call_tool("catalog_discover_layers", {"source_type": "raster"})).data
            assert r2["total_matched"] == 2
            r3 = (await client.call_tool("catalog_discover_layers", {"keyword": "insar"})).data
            assert r3["total_matched"] >= 2
            r4 = (await client.call_tool("catalog_discover_layers", {"source_type": "stac"})).data
            assert r4["total_matched"] == 2

            # 5-10: Nearby vector queries
            r5 = (await client.call_tool("vector_query_nearby", {"layer": "infrastructure_assets", "lon": 116.65, "lat": 39.92, "radius_m": 5000})).data
            assert r5["count"] >= 1
            r6 = (await client.call_tool("vector_query_nearby", {"layer": "infrastructure_assets", "lon": 116.65, "lat": 39.92, "radius_m": 5000, "include_geometry": True})).data
            assert "geometry" in r6["features"][0]
            r7 = (await client.call_tool("vector_query_nearby", {"layer": "insar_ps_points", "lon": 116.65, "lat": 39.92, "radius_m": 1500, "limit": 10})).data
            assert r7["count"] <= 10
            r8 = (await client.call_tool("vector_query_nearby", {"layer": "insar_ps_points", "lon": 116.52, "lat": 39.89, "radius_m": 2000})).data
            assert r8["count"] >= 1
            r9 = (await client.call_tool("vector_query_nearby", {"layer": "infrastructure_assets", "lon": 116.52, "lat": 39.89, "radius_m": 3000, "limit": 5})).data
            assert r9["count"] <= 5
            r10 = (await client.call_tool("vector_query_nearby", {"layer": "infrastructure_assets", "lon": 116.65, "lat": 39.92, "radius_m": 100})).data
            assert r10["vertical_datum"] == "1985 National Height Datum (Qingdao)"

            # 11-16: Spatial summaries + handle pagination
            r11 = (await client.call_tool("vector_spatial_summary", {"layer": "infrastructure_assets", "aoi_geojson": TONGCHOU_AOI, "group_by_fields": ["risk_level"]})).data
            assert r11["total_matched"] >= 1
            assert r11["result_handle"].startswith("geo://results/q_")
            r12 = (await client.call_tool("vector_spatial_summary", {"layer": "insar_ps_points", "aoi_geojson": TONGCHOU_AOI})).data
            assert r12["total_matched"] >= 100
            r13 = (await client.call_tool("vector_spatial_summary", {"layer": "monitoring_zones", "aoi_geojson": TONGCHOU_AOI})).data
            assert r13["total_matched"] >= 1
            r14 = (await client.call_tool("vector_spatial_summary", {"layer": "infrastructure_assets", "aoi_geojson": CHAOYANG_AOI, "group_by_fields": ["asset_type"]})).data
            assert r14["aoi_area_km2"] > 0
            r15 = (await client.call_tool("resource_fetch_handle", {"handle_id": r11["result_handle"], "format": "geojson_simplified", "offset": 0, "limit": 5})).data
            assert r15["returned_records"] <= 5
            r16 = (await client.call_tool("resource_fetch_handle", {"handle_id": r12["result_handle"], "format": "json_records", "offset": 0, "limit": 10})).data
            assert r16["returned_records"] <= 10

            # 17-21: H3 aggregation
            r17 = (await client.call_tool("h3_aggregate_region", {"aoi_geojson": TONGCHOU_AOI, "h3_res": "auto"})).data
            assert r17["returned_cells"] >= 1
            assert len(r17["cells"][0]["h3"]) == 15
            r18 = (await client.call_tool("h3_aggregate_region", {"aoi_geojson": TONGCHOU_AOI, "h3_res": 8, "min_k": 5})).data
            assert all(c["count"] >= 5 for c in r18["cells"])
            r19 = (await client.call_tool("h3_aggregate_region", {"bbox_wgs84": {"min_lon": 116.45, "min_lat": 39.85, "max_lon": 116.70, "max_lat": 39.98}, "h3_res": 7})).data
            assert r19["h3_res"] == 7
            r20 = (await client.call_tool("h3_aggregate_region", {"aoi_geojson": CHAOYANG_AOI, "h3_res": 9, "min_k": 10})).data
            assert all(c["count"] >= 10 for c in r20["cells"])
            r21 = (await client.call_tool("h3_aggregate_region", {"aoi_geojson": TONGCHOU_AOI, "h3_res": 9})).data
            assert r21["cells"][0]["mean_velocity_mm_yr"] < -15.0
            assert "p10_velocity_mm_yr" in r21["cells"][0]

            # Verify res 8, 10, and 12 also work cleanly without error
            r21_8 = (await client.call_tool("h3_aggregate_region", {"aoi_geojson": TONGCHOU_AOI, "h3_res": 8})).data
            assert r21_8["h3_res"] == 8 and r21_8["returned_cells"] >= 1
            r21_12 = (await client.call_tool("h3_aggregate_region", {"aoi_geojson": SMALL_RASTER_AOI, "h3_res": 12, "min_k": 1})).data
            assert r21_12["h3_res"] == 12 and r21_12["returned_cells"] >= 1

            # 22-25: Raster inspect & zonal stats
            r22 = (await client.call_tool("raster_inspect_stac_cog", {"asset_uri": vel_cog})).data
            assert r22["pixels_downloaded"] == 0
            r23 = (await client.call_tool("raster_inspect_stac_cog", {"asset_uri": dem_cog})).data
            assert r23["vertical_datum"] == "1985 National Height Datum (Qingdao)"
            r24 = (await client.call_tool("raster_zonal_stats_h3", {"asset_uri": vel_cog, "aoi_geojson": SMALL_RASTER_AOI, "h3_res": 10})).data
            assert len(r24["cells"]) >= 1
            r25 = (await client.call_tool("raster_zonal_stats_h3", {"asset_uri": dem_cog, "aoi_geojson": SMALL_RASTER_AOI, "h3_res": 10, "apply_quality_mask": False})).data
            assert r25["scl_mask_applied"] is False

            # 26-30: Guardrail refusals (infeasible / out-of-bounds queries must return ToolError)
            for tool_name, args in [
                ("vector_query_nearby", {"layer": "infrastructure_assets", "lon": 116.65, "lat": 39.92, "radius_m": 80_000}),
                ("vector_query_nearby", {"layer": "infrastructure_assets", "lon": 200.0, "lat": 39.92, "radius_m": 1000}),
                ("h3_aggregate_region", {"bbox_wgs84": {"min_lon": 115.0, "min_lat": 39.0, "max_lon": 118.0, "max_lat": 41.5}, "h3_res": 12}),
                ("raster_zonal_stats_h3", {"asset_uri": vel_cog, "aoi_geojson": TONGCHOU_AOI, "h3_res": 10}),
                ("resource_fetch_handle", {"handle_id": "geo://results/q_nonexistent"}),
            ]:
                with pytest.raises(ToolError):
                    await client.call_tool(tool_name, args)
    finally:
        ctx.duckdb.close()
