"""End-to-end runnable walkthrough for Agriculture Index Insurance & Drought Loss Assessment."""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

from fastmcp import Client
from fastmcp.exceptions import ToolError

from generate_data import generate_all
from geo_mcp.config import GeoMCPSettings
from geo_mcp.server import create_server

EXAMPLE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = EXAMPLE_DIR.parents[1]
DATA_DIR = EXAMPLE_DIR / "data"

EXPECTED_FILES = [
    "agromet_stations.parquet",
    "insured_farmland_parcels.parquet",
    "crop_ndvi_samples.parquet",
    "sentinel2_ndvi_cog.tif",
    "soil_moisture_cog.tif",
    "stac_catalog.json",
]

SHANGSHUI_AOI = {
    "type": "Polygon",
    "coordinates": [[[114.66, 33.49], [114.79, 33.49], [114.79, 33.59], [114.66, 33.59], [114.66, 33.49]]],
}

CORE_DROUGHT_AOI = {
    "type": "Polygon",
    "coordinates": [[[114.705, 33.528], [114.735, 33.528], [114.735, 33.552], [114.705, 33.552], [114.705, 33.528]]],
}


def ensure_data() -> None:
    if not all((DATA_DIR / name).exists() for name in EXPECTED_FILES):
        generate_all(DATA_DIR)


async def run_walkthrough() -> None:
    ensure_data()
    with tempfile.TemporaryDirectory(prefix="geo_mcp_agri_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        handle_dir = tmp_path / "handles"
        spill_dir = tmp_path / "spill"
        await _run_walkthrough_with_dirs(handle_dir, spill_dir)


async def _run_walkthrough_with_dirs(handle_dir: Path, spill_dir: Path) -> None:

    picc_settings = GeoMCPSettings(
        readonly_data_dir=DATA_DIR,
        duckdb_path=DATA_DIR / "nonexistent.duckdb",
        duckdb_extension_dir=PROJECT_ROOT / ".duckdb_extensions",
        layers_config=EXAMPLE_DIR / "layers.yaml",
        default_stdio_tenant="insurer_picc",
        handle_store_dir=handle_dir,
        spill_dir=spill_dir,
    )

    ndvi_cog = str((DATA_DIR / "sentinel2_ndvi_cog.tif").resolve())
    mcp, ctx = create_server(picc_settings)
    picc_handle_id = ""
    picc_parcels_count = 0

    try:
        async with Client(mcp) as client:
            # 1. 图层发现与共享图层提示
            r1 = (await client.call_tool("catalog_discover_layers", {})).data
            assert r1["total_matched"] == 7, f"Expected 7 layers, got {r1['total_matched']}"
            print("=== [1/8] catalog_discover_layers ===")
            print(f"发现图层数: {r1['total_matched']} | 图层: {[l['layer_id'] for l in r1['layers']]}")
            print(f"基准与共享提示: {r1['notes']}")

            # 2. H3 区域旱情聚合 (k-匿名保护)
            r2 = (
                await client.call_tool(
                    "h3_aggregate_region",
                    {
                        "dataset": "crop_ndvi_samples",
                        "aoi_geojson": SHANGSHUI_AOI,
                        "h3_res": "auto",
                        "min_k": 5,
                    },
                )
            ).data
            assert r2["returned_cells"] >= 1
            assert all(c["count"] >= 5 for c in r2["cells"])
            print("\n=== [2/8] h3_aggregate_region (crop_ndvi_samples) ===")
            print(
                f"自动分辨率: res={r2['h3_res']} | 返回格数: {r2['returned_cells']} | "
                f"k-匿名抑制格数: {r2['suppressed_cells']} | Token估算: {r2['token_estimate']}"
            )
            for cell in r2["cells"][:3]:
                print(
                    f"  - H3={cell['h3']} | 样本数={cell['count']} | "
                    f"平均NDVI={cell['mean_velocity_mm_yr']} | 最低NDVI={cell['min_velocity_mm_yr']}"
                )

            # 3. 承保地块空间汇总 (insurer_picc 租户隔离)
            r3 = (
                await client.call_tool(
                    "vector_spatial_summary",
                    {
                        "layer": "insured_farmland_parcels",
                        "aoi_geojson": SHANGSHUI_AOI,
                        "group_by_fields": ["crop_type"],
                    },
                )
            ).data
            assert r3["tenant_scoped"] is True
            assert r3["total_matched"] >= 1
            picc_handle_id = r3["result_handle"]
            picc_parcels_count = r3["total_matched"]
            print("\n=== [3/8] vector_spatial_summary (insured_farmland_parcels) ===")
            print(
                f"AOI椭球面积: {r3['aoi_area_km2']} km² | 命中PICC保单地块: {picc_parcels_count} | "
                f"作物分组: {r3['groups']} | 句柄: {picc_handle_id}"
            )

            # 4. 句柄分页拉取简化多边形 GeoJSON
            r4 = (
                await client.call_tool(
                    "resource_fetch_handle",
                    {
                        "handle_id": picc_handle_id,
                        "format": "geojson_simplified",
                        "offset": 0,
                        "limit": 3,
                    },
                )
            ).data
            assert r4["returned_records"] <= 3
            print("\n=== [4/8] resource_fetch_handle (geojson_simplified) ===")
            for feat in r4["data"]["features"]:
                props = feat["properties"]
                print(f"  - {props['parcel_id']} ({props['group']}) | 面积: {props['area_km2']} km²")

            # 5. 共享公共图层农气站/机井邻近查询
            r5 = (
                await client.call_tool(
                    "vector_query_nearby",
                    {
                        "layer": "agromet_stations",
                        "lon": 114.72,
                        "lat": 33.54,
                        "radius_m": 4000,
                        "limit": 5,
                        "include_geometry": False,
                    },
                )
            ).data
            assert r5["tenant_scoped"] is False
            assert r5["count"] >= 1
            print("\n=== [5/8] vector_query_nearby (共享图层 agromet_stations) ===")
            print(f"tenant_scoped={r5['tenant_scoped']} | 命中站点: {r5['count']}")
            for st in r5["features"]:
                print(
                    f"  - {st['id']} ({st['asset_type']}, {st['risk_level']}) | "
                    f"距离: {st['distance_m']} m | 土壤墒情: {st['velocity_mm_yr']}%"
                )

            # 6. 零像元下载检视投影坐标系 COG (EPSG:32650)
            r6 = (await client.call_tool("raster_inspect_stac_cog", {"asset_uri": ndvi_cog})).data
            assert r6["pixels_downloaded"] == 0
            assert r6["crs"] == "EPSG:32650"
            assert r6["crs_is_geographic"] is False
            print("\n=== [6/8] raster_inspect_stac_cog (EPSG:32650 投影栅格) ===")
            print(
                f"CRS={r6['crs']} | crs_is_geographic={r6['crs_is_geographic']} | "
                f"pixels_downloaded={r6['pixels_downloaded']} | 云量={r6['tags'].get('CLOUD_COVER_PCT')}%"
            )
            print(f"  Native UTM Bounds: {r6['bounds_native']}")
            print(f"  WGS84 Bounds:      {r6['bounds_wgs84']}")

            # 7. 核心旱情子区 SCL 云掩膜对比 (apply_quality_mask=False vs True)
            r7_unmasked = (
                await client.call_tool(
                    "raster_zonal_stats_h3",
                    {
                        "asset_uri": ndvi_cog,
                        "aoi_geojson": CORE_DROUGHT_AOI,
                        "h3_res": 10,
                        "apply_quality_mask": False,
                    },
                )
            ).data
            r7_masked = (
                await client.call_tool(
                    "raster_zonal_stats_h3",
                    {
                        "asset_uri": ndvi_cog,
                        "aoi_geojson": CORE_DROUGHT_AOI,
                        "h3_res": 10,
                        "apply_quality_mask": True,
                    },
                )
            ).data
            assert r7_unmasked["raster_crs"] == "EPSG:32650"
            assert r7_unmasked["scl_mask_applied"] is False
            assert r7_masked["scl_mask_applied"] is True
            mean_unmasked = sum(c["mean"] for c in r7_unmasked["cells"]) / len(r7_unmasked["cells"])
            mean_masked = sum(c["mean"] for c in r7_masked["cells"]) / len(r7_masked["cells"])
            assert abs(mean_masked - mean_unmasked) > 0.005, "Expected SCL mask to remove cloud-contaminated NDVI bias"
            print("\n=== [7/8] raster_zonal_stats_h3 (EPSG:32650 自动重投影 + SCL 掩膜对比) ===")
            print(
                f"子区面积: {r7_masked['aoi_area_km2']} km² | H3 10级格数: {len(r7_masked['cells'])}\n"
                f"  未去云 (apply_quality_mask=False) 平均NDVI: {mean_unmasked:.4f}\n"
                f"  去云后 (apply_quality_mask=True)  平均NDVI: {mean_masked:.4f} (剔除云/云影低值像元干扰)"
            )

            # 8a. 护栏校验: 超过 25 km² 的大区域栅格请求必须拦截
            try:
                await client.call_tool(
                    "raster_zonal_stats_h3",
                    {"asset_uri": ndvi_cog, "aoi_geojson": SHANGSHUI_AOI, "h3_res": 10},
                )
                raise AssertionError("Expected ToolError for AOI > 25 km^2")
            except ToolError as exc:
                print(f"\n=== [8/8] 护栏与多租户隔离校验 ===")
                print(f"  [护栏拦截] 超大AOI栅格统计被拒绝: {exc}")
    finally:
        ctx.duckdb.close()

    # 8b. 另一租户 insurer_cpic 隔离与跨租户句柄阻断校验
    cpic_settings = GeoMCPSettings(
        readonly_data_dir=DATA_DIR,
        duckdb_path=DATA_DIR / "nonexistent.duckdb",
        duckdb_extension_dir=PROJECT_ROOT / ".duckdb_extensions",
        layers_config=EXAMPLE_DIR / "layers.yaml",
        default_stdio_tenant="insurer_cpic",
        handle_store_dir=handle_dir,
        spill_dir=spill_dir,
    )
    mcp_cpic, ctx_cpic = create_server(cpic_settings)
    try:
        async with Client(mcp_cpic) as client_cpic:
            r_cpic = (
                await client_cpic.call_tool(
                    "vector_spatial_summary",
                    {"layer": "insured_farmland_parcels", "aoi_geojson": SHANGSHUI_AOI},
                )
            ).data
            assert r_cpic["total_matched"] >= 1
            print(
                f"  [多租户隔离] insurer_picc 命中 {picc_parcels_count} 块地 vs "
                f"insurer_cpic 命中 {r_cpic['total_matched']} 块地"
            )
            try:
                await client_cpic.call_tool(
                    "resource_fetch_handle",
                    {"handle_id": picc_handle_id, "format": "json_records", "limit": 1},
                )
                raise AssertionError("Expected ToolError when insurer_cpic accesses insurer_picc handle")
            except ToolError as exc:
                print(f"  [跨租户句柄拦截] insurer_cpic 读取 PICC 句柄被拒绝: {exc}")
    finally:
        ctx_cpic.duckdb.close()


if __name__ == "__main__":
    asyncio.run(run_walkthrough())
