"""Item 6: GDAL/Rasterio malicious sample & SSRF red-team defense + COG/SCL zonal stats."""

from __future__ import annotations

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from geo_mcp.engines.raster_engine import RasterEngine
from geo_mcp.security.ssrf import SecurityViolationError
from geo_mcp.server import create_server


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
