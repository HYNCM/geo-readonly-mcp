"""Item 6: GDAL/Rasterio malicious sample & SSRF red-team defense + COG/SCL zonal stats."""

from __future__ import annotations

import math
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import numpy as np
import pytest
import rasterio
from fastmcp import Client
from fastmcp.exceptions import ToolError
from pyproj import Transformer
from rasterio.transform import from_origin

from geo_mcp.config import GeoMCPSettings
from geo_mcp.engines.raster_engine import RasterEngine, build_gdal_env_options
from geo_mcp.security.ssrf import SecurityViolationError, validate_dns_and_ip, validate_remote_redirects
from geo_mcp.server import create_server

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_gdal_ssrf_and_disguised_vrt_blocked(settings, tmp_path):
    # Create a disguised .tif containing <VRTDataset> inside readonly dir temporarily
    malicious_tif = settings.readonly_data_dir / "_test_malicious_vrt.tif"
    malicious_tif.write_text(
        '<VRTDataset rasterXSize="10" rasterYSize="10"><VRTRasterBand dataType="Byte" band="1">'
        '<SimpleSource><SourceFilename relativeToVRT="0">/etc/passwd</SourceFilename></SimpleSource>'
        "</VRTRasterBand></VRTDataset>",
        encoding="utf-8",
    )
    try:
        engine = RasterEngine(settings)
        with pytest.raises(SecurityViolationError, match="VRT"):
            engine.inspect_stac_cog(str(malicious_tif))

        with pytest.raises(SecurityViolationError):
            engine.inspect_stac_cog("MEM:::DATAPOINTER=0,PIXELS=10,LINES=10")

        with pytest.raises(SecurityViolationError):
            engine.inspect_stac_cog(str(settings.readonly_data_dir / "../../etc/passwd"))

        with pytest.raises(SecurityViolationError):
            engine.inspect_stac_cog("http://169.254.169.254/latest/meta-data/")

        with pytest.raises(SecurityViolationError):
            engine.inspect_stac_cog("https://127.0.0.1/secret.tif")

        with pytest.raises(SecurityViolationError):
            engine.inspect_stac_cog("https://10.0.0.5/internal.tif")
    finally:
        malicious_tif.unlink(missing_ok=True)


async def test_raster_inspect_and_zonal_stats_h3_with_guardrail(settings):
    mcp, ctx = create_server(settings)
    vel_cog = str(settings.readonly_data_dir / "insar_velocity_cog.tif")
    try:
        async with Client(mcp) as client:
            insp = await client.call_tool("raster_inspect_stac_cog", {"asset_uri": vel_cog})
            data = insp.data
            assert data["pixels_downloaded"] == 0
            assert data["band_count"] == 2
            assert data["vertical_datum"] == "LOS_RELATIVE"

            # Small AOI around Tongzhou North subsidence funnel (~4 km^2)
            small_aoi = {
                "type": "Polygon",
                "coordinates": [[[116.635, 39.91], [116.66, 39.91], [116.66, 39.93], [116.635, 39.93], [116.635, 39.91]]],
            }
            zonal = await client.call_tool(
                "raster_zonal_stats_h3",
                {"asset_uri": vel_cog, "aoi_geojson": small_aoi, "band": 1, "h3_res": 10},
            )
            zdata = zonal.data
            assert zdata["engine"] == "gdal_rasterio_exactextract"
            assert zdata["scl_mask_applied"] is True
            assert len(zdata["cells"]) >= 1
            assert any(c["mean"] < -20.0 for c in zdata["cells"])

            # Oversized AOI (> 25 km^2) must fail with actionable ToolError
            big_aoi = {
                "type": "Polygon",
                "coordinates": [[[116.40, 39.85], [116.70, 39.85], [116.70, 40.00], [116.40, 40.00], [116.40, 39.85]]],
            }
            with pytest.raises(ToolError, match="25"):
                await client.call_tool(
                    "raster_zonal_stats_h3",
                    {"asset_uri": vel_cog, "aoi_geojson": big_aoi, "band": 1, "h3_res": 10},
                )
    finally:
        ctx.duckdb.close()


def test_gdal_skip_effective_before_rasterio_import():
    code = (
        "import geo_mcp, rasterio\n"
        "with rasterio.Env() as env:\n"
        "    drivers = env.drivers()\n"
        "    assert 'GTiff' in drivers\n"
        "    assert not any(d in drivers for d in ['VRT', 'MEM', 'PDF', 'HDF4']), drivers\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_ssrf_redirect_and_egress_proxy_guard(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport, follow_redirects=False) as client:
        with pytest.raises(SecurityViolationError, match="redirect"):
            validate_remote_redirects(
                "https://data.example.org/cog.tif",
                allowed_domains=["data.example.org"],
                allow_redirects=False,
                http_client=client,
            )
        with pytest.raises(SecurityViolationError, match="SSRF"):
            validate_remote_redirects(
                "https://data.example.org/cog.tif",
                allowed_domains=["data.example.org"],
                allow_redirects=True,
                http_client=client,
            )

    settings.raster_egress_proxy = "http://egress-proxy.internal:3128"
    opts = build_gdal_env_options(settings)
    assert opts["GDAL_HTTP_PROXY"] == "http://egress-proxy.internal:3128"


async def test_projected_utm_cog_zonal_stats(settings, tmp_path):
    utm_dir = tmp_path / "utm"
    utm_dir.mkdir()
    utm_tif = utm_dir / "utm_vel.tif"

    tr = Transformer.from_crs("EPSG:4326", "EPSG:32650", always_xy=True)
    xmin, ymin, xmax, ymax = tr.transform_bounds(116.62, 39.90, 116.68, 39.94)
    res_m = 10.0
    width = int(math.ceil((xmax - xmin) / res_m))
    height = int(math.ceil((ymax - ymin) / res_m))
    transform = from_origin(xmin, ymax, res_m, res_m)

    band1 = np.full((height, width), -30.0, dtype=np.float32)
    band2 = np.zeros((height, width), dtype=np.float32)
    with rasterio.open(
        utm_tif,
        "w",
        driver="GTiff",
        height=height,
        width=width,
        count=2,
        dtype="float32",
        crs="EPSG:32650",
        transform=transform,
        nodata=-9999.0,
        tiled=True,
        blockxsize=256,
        blockysize=256,
    ) as dst:
        dst.write(band1, 1)
        dst.write(band2, 2)

    layers_yaml = tmp_path / "utm_layers.yaml"
    layers_yaml.write_text(
        f"""
layers:
  - layer_id: utm_cog
    title: UTM Projected COG
    source_type: raster
    backend: cog
    uri_or_table: "{utm_tif}"
    crs: EPSG:32650
    bbox_wgs84: [116.62, 39.90, 116.68, 39.94]
    geometry_type: raster
""",
        encoding="utf-8",
    )
    utm_settings = GeoMCPSettings(
        readonly_data_dir=tmp_path / "empty_readonly",
        duckdb_path=tmp_path / "none.duckdb",
        duckdb_extension_dir=settings.duckdb_extension_dir,
        layers_config=layers_yaml,
        spill_dir=tmp_path / "spill",
        handle_store_dir=tmp_path / "handles",
    )

    mcp, ctx = create_server(utm_settings)
    try:
        async with Client(mcp) as client:
            insp = (await client.call_tool("raster_inspect_stac_cog", {"asset_uri": str(utm_tif)})).data
            expected = (116.62, 39.90, 116.68, 39.94)
            for got, exp in zip(insp["bounds_wgs84"], expected):
                assert abs(got - exp) < 0.01
            assert insp["crs_is_geographic"] is False

            small_aoi = {
                "type": "Polygon",
                "coordinates": [[[116.635, 39.91], [116.66, 39.91], [116.66, 39.93], [116.635, 39.93], [116.635, 39.91]]],
            }
            zonal = (
                await client.call_tool(
                    "raster_zonal_stats_h3",
                    {"asset_uri": str(utm_tif), "aoi_geojson": small_aoi, "band": 1, "h3_res": 10},
                )
            ).data
            assert zonal["raster_crs"] == "EPSG:32650"
            assert len(zonal["cells"]) >= 1
            for cell in zonal["cells"]:
                assert abs(cell["mean"] - (-30.0)) <= 0.3
    finally:
        ctx.duckdb.close()


def test_ssrf_blocks_ipv6_transition_addresses():
    blocked_targets = [
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
        "64:ff9b::169.254.169.254",
        "64:ff9b:1::10.0.0.1",
        "2002:7f00:0001::",
        "2001:0000:4136:e378:8000:63bf:f5ff:fffe",
        "2001:4860::5efe:169.254.169.254",
    ]
    for target in blocked_targets:
        with pytest.raises(SecurityViolationError):
            validate_dns_and_ip(target)

    with patch(
        "geo_mcp.security.ssrf.socket.getaddrinfo",
        return_value=[(10, 1, 6, "", ("64:ff9b::169.254.169.254", 0, 0, 0))],
    ):
        with pytest.raises(SecurityViolationError, match="SSRF"):
            validate_dns_and_ip("tricky-nat64.example.org")

    assert validate_dns_and_ip("2001:4860:4860::8888") == ["2001:4860:4860::8888"]
    assert validate_dns_and_ip("93.184.216.34") == ["93.184.216.34"]


async def test_raster_layer_id_stac_item_and_multi_asset_resolution(settings, tmp_path):
    import json
    import shutil

    mcp, ctx = create_server(settings)
    small_aoi = {
        "type": "Polygon",
        "coordinates": [[[116.635, 39.91], [116.66, 39.91], [116.66, 39.93], [116.635, 39.93], [116.635, 39.91]]],
    }
    try:
        async with Client(mcp) as client:
            # 1. Resolve COG by configured layer_id
            insp_layer = (await client.call_tool("raster_inspect_stac_cog", {"asset_uri": "insar_velocity_cog"})).data
            assert insp_layer["layer_id"] == "insar_velocity_cog"
            assert insp_layer["band_count"] == 2
            assert insp_layer["pixels_downloaded"] == 0

            zonal_layer = (
                await client.call_tool(
                    "raster_zonal_stats_h3",
                    {"asset_uri": "insar_velocity_cog", "aoi_geojson": small_aoi, "band": 1, "h3_res": 10},
                )
            ).data
            assert zonal_layer["layer_id"] == "insar_velocity_cog"
            assert len(zonal_layer["cells"]) >= 1

            # 2. Resolve STAC item by stac:<item_id>
            insp_stac = (
                await client.call_tool("raster_inspect_stac_cog", {"asset_uri": "stac:S1_IW_INSAR_202610_BJ_CORRIDOR"})
            ).data
            assert insp_stac["stac_item_id"] == "stac:S1_IW_INSAR_202610_BJ_CORRIDOR"
            assert insp_stac["asset_key"] == "velocity"
            assert "velocity" in insp_stac["available_assets"]

            zonal_stac = (
                await client.call_tool(
                    "raster_zonal_stats_h3",
                    {"asset_uri": "stac:DEM_EGM2008_BJ_CORRIDOR", "aoi_geojson": small_aoi, "h3_res": 10, "apply_quality_mask": False},
                )
            ).data
            assert zonal_stac["stac_item_id"] == "stac:DEM_EGM2008_BJ_CORRIDOR"
            assert zonal_stac["asset_key"] == "elevation"
            assert len(zonal_stac["cells"]) >= 1

            # 3. Inspect STAC FeatureCollection by layer_id or .json path; zonal rejects ambiguous multi-item collection
            insp_cat = (await client.call_tool("raster_inspect_stac_cog", {"asset_uri": "stac_catalog"})).data
            assert insp_cat["driver"] == "STAC"
            assert insp_cat["item_count"] == 2
            assert insp_cat["pixels_downloaded"] == 0

            with pytest.raises(ToolError, match="stac:"):
                await client.call_tool(
                    "raster_zonal_stats_h3",
                    {"asset_uri": "stac_catalog", "aoi_geojson": small_aoi, "h3_res": 10},
                )
    finally:
        ctx.duckdb.close()

    # 4. Multi-asset STAC Item JSON + malicious href SSRF/VRT enforcement
    stac_dir = tmp_path / "stac_multi"
    stac_dir.mkdir()
    vel_copy = stac_dir / "vel.tif"
    dem_copy = stac_dir / "dem.tif"
    shutil.copy2(settings.readonly_data_dir / "insar_velocity_cog.tif", vel_copy)
    shutil.copy2(settings.readonly_data_dir / "dem_egm2008_cog.tif", dem_copy)

    multi_json = stac_dir / "multi_stac.json"
    multi_json.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "stac_version": "1.1.0",
                "features": [
                    {
                        "type": "Feature",
                        "stac_version": "1.1.0",
                        "id": "MULTI_ASSET_ITEM",
                        "bbox": [116.35, 39.80, 116.75, 40.05],
                        "properties": {"datetime": "2026-10-15T00:00:00Z"},
                        "assets": {
                            "velocity": {"href": "vel.tif", "roles": ["data"], "bands": [{"name": "vel"}]},
                            "elevation": {"href": "dem.tif", "roles": ["data"], "bands": [{"name": "elev"}]},
                            "evil_ssrf": {"href": "http://169.254.169.254/latest/meta-data/"},
                            "evil_escape": {"href": "/etc/passwd"},
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    layers_yaml = tmp_path / "multi_layers.yaml"
    layers_yaml.write_text(
        f"""
layers:
  - layer_id: multi_stac
    title: Multi Asset STAC
    source_type: stac
    backend: stac_catalog
    uri_or_table: "{multi_json}"
    crs: EPSG:4326
    bbox_wgs84: [116.35, 39.80, 116.75, 40.05]
    geometry_type: raster
""",
        encoding="utf-8",
    )
    multi_settings = GeoMCPSettings(
        readonly_data_dir=tmp_path / "empty_ro",
        duckdb_path=tmp_path / "none.duckdb",
        duckdb_extension_dir=settings.duckdb_extension_dir,
        layers_config=layers_yaml,
        spill_dir=tmp_path / "spill",
        handle_store_dir=tmp_path / "handles",
    )
    mcp2, ctx2 = create_server(multi_settings)
    try:
        async with Client(mcp2) as client2:
            cat2 = (await client2.call_tool("catalog_discover_layers", {})).data
            assert cat2["layers"][0]["asset_keys"] == ["velocity", "elevation", "evil_ssrf", "evil_escape"]

            elev_zonal = (
                await client2.call_tool(
                    "raster_zonal_stats_h3",
                    {
                        "asset_uri": "stac:MULTI_ASSET_ITEM",
                        "asset_key": "elevation",
                        "aoi_geojson": small_aoi,
                        "h3_res": 10,
                        "apply_quality_mask": False,
                    },
                )
            ).data
            assert elev_zonal["asset_key"] == "elevation"
            assert elev_zonal["vertical_datum"] == "1985 National Height Datum (Qingdao)"

            with pytest.raises(ToolError, match="Plaintext HTTP"):
                await client2.call_tool(
                    "raster_inspect_stac_cog",
                    {"asset_uri": "stac:MULTI_ASSET_ITEM", "asset_key": "evil_ssrf"},
                )

            with pytest.raises(ToolError, match="outside allowed"):
                await client2.call_tool(
                    "raster_inspect_stac_cog",
                    {"asset_uri": "stac:MULTI_ASSET_ITEM", "asset_key": "evil_escape"},
                )
    finally:
        ctx2.duckdb.close()
