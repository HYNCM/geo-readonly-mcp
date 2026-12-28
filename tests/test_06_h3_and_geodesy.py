"""Items 8 & 9: H3 circuit breaker, lat/lon order, dynamic BBox-to-Res, k-anonymity, and WGS84 geodesy."""

from __future__ import annotations

import h3
import pytest
from pyproj import Transformer
import shapely
from shapely.geometry import box

from geo_mcp.engines.spatial_math import (
    SpatialValidationError,
    apply_spatial_k_anonymity,
    check_polyfill_circuit_breaker,
    geodesic_area_km2,
    h3_uint64_to_hex,
    latlon_to_h3_uint64,
    select_h3_resolution,
)


def test_h3_latlon_order_matches_standard_cities():
    # Beijing (lat=39.9042, lon=116.4074)
    bj_uint = latlon_to_h3_uint64(lat=39.9042, lon=116.4074, res=9)
    assert h3_uint64_to_hex(bj_uint) == h3.latlng_to_cell(39.9042, 116.4074, 9)

    # London (lat=51.5074, lon=-0.1278)
    ldn_uint = latlon_to_h3_uint64(lat=51.5074, lon=-0.1278, res=9)
    assert h3_uint64_to_hex(ldn_uint) == h3.latlng_to_cell(51.5074, -0.1278, 9)


def test_polyfill_circuit_breaker_and_dynamic_res():
    # Province-scale area (~16,400 km^2) at res 12 -> must trigger circuit breaker
    with pytest.raises(SpatialValidationError, match="h3_res="):
        check_polyfill_circuit_breaker(area_km2=16_400.0, res=12, max_cells=50_000)

    # Dynamic BBox-to-Res targets 50-350 cells
    res_auto = select_h3_resolution(18.0)
    assert res_auto == 9


def test_spatial_k_anonymity_suppresses_sparse_cells():
    rows = [
        {"h3": "89283082a33ffff", "count": 2},
        {"h3": "89283082a37ffff", "count": 5},
        {"h3": "89283082a3bffff", "count": 12},
    ]
    kept, suppressed = apply_spatial_k_anonymity(rows, min_k=5)
    assert suppressed == 1
    assert len(kept) == 2


def test_geodesic_area_accuracy_vs_epsg3857_distortion():
    # Test at 30N, 40N, 45N: 0.1 deg x 0.1 deg square
    to_3857 = Transformer.from_crs("EPSG:4326", "EPSG:3857", always_xy=True)
    for lat in (30.0, 40.0, 45.0):
        poly = box(116.0, lat, 116.1, lat + 0.1)
        area_geod = geodesic_area_km2(poly)
        poly_3857 = shapely.transform(poly, lambda coords: list(zip(*to_3857.transform(coords[:, 0], coords[:, 1]))))
        area_3857 = poly_3857.area / 1_000_000.0
        # EPSG:3857 inflates area by >30% at 30N and ~100% at 45N
        assert area_3857 > area_geod * 1.30
        # Geodesic area at 40N for 0.1x0.1 deg is ~94.9 km^2
        assert area_geod > 70.0 and area_geod < 120.0


async def test_h3_aggregate_region_filters(settings):
    from fastmcp import Client
    from fastmcp.exceptions import ToolError
    from geo_mcp.server import create_server

    mcp, ctx = create_server(settings)
    aoi = {
        "type": "Polygon",
        "coordinates": [[[116.60, 39.88], [116.70, 39.88], [116.70, 39.96], [116.60, 39.96], [116.60, 39.88]]],
    }
    try:
        async with Client(mcp) as client:
            matched = (
                await client.call_tool(
                    "h3_aggregate_region",
                    {
                        "dataset": "insar_ps_points",
                        "aoi_geojson": aoi,
                        "h3_res": 8,
                        "min_k": 1,
                        "filters": {"observed_month": "2026-10"},
                    },
                )
            ).data
            assert matched["returned_cells"] >= 1

            empty = (
                await client.call_tool(
                    "h3_aggregate_region",
                    {
                        "dataset": "insar_ps_points",
                        "aoi_geojson": aoi,
                        "h3_res": 9,
                        "min_k": 1,
                        "filters": {"observed_month": "1999-01"},
                    },
                )
            ).data
            assert empty["returned_cells"] == 0

            assets_filtered = (
                await client.call_tool(
                    "h3_aggregate_region",
                    {
                        "dataset": "infrastructure_assets",
                        "aoi_geojson": aoi,
                        "h3_res": 8,
                        "min_k": 1,
                        "filters": {"risk_level": ["critical", "high"]},
                    },
                )
            ).data
            assert assets_filtered["returned_cells"] >= 1

            with pytest.raises(ToolError, match="Filter column"):
                await client.call_tool(
                    "h3_aggregate_region",
                    {
                        "dataset": "insar_ps_points",
                        "aoi_geojson": aoi,
                        "h3_res": 9,
                        "filters": {"tenant_id": "tenant_bj_water"},
                    },
                )
    finally:
        ctx.duckdb.close()
