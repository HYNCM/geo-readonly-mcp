"""Deterministic mock data generator for the Agriculture Index Insurance & Drought Loss Assessment case.

Generates 6 artifacts in examples/agriculture_drought_insurance/data/:
1. crop_ndvi_samples.parquet (15,000 Hilbert-sorted points with H3 UBIGINT columns & insurer tenants)
2. agromet_stations.parquet (180 shared public agromet / irrigation / soil moisture stations)
3. insured_farmland_parcels.parquet (120 multi-tenant farmland polygons across Shangshui/Xiangcheng/Chuanhui)
4. sentinel2_ndvi_cog.tif (512x512 projected EPSG:32650 tiled COG: NDVI + SCL cloud mask)
5. soil_moisture_cog.tif (512x512 EPSG:4326 tiled COG: surface soil moisture %)
6. stac_catalog.json (STAC 1.1 ItemCollection)
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import duckdb
import h3
import numpy as np
import rasterio
from pyproj import Transformer
from rasterio.enums import Resampling
from rasterio.transform import from_bounds
from shapely.geometry import Polygon

SEED = 2026
MIN_LON, MIN_LAT, MAX_LON, MAX_LAT = 114.60, 33.40, 115.00, 33.65
HILBERT_BOUNDS = (114.55, 33.35, 115.05, 33.70)

SHANGSHUI_WEST = (114.72, 33.54)   # Severe drought epicenter
XIANGCHENG_EAST = (114.88, 33.49)  # Moderate drought epicenter


def _ndvi_field(lon: np.ndarray, lat: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Compute synthetic crop NDVI (healthy ~0.72, severe drought ~0.18, moderate ~0.34)."""
    d_sw = ((lon - SHANGSHUI_WEST[0]) / 0.042) ** 2 + ((lat - SHANGSHUI_WEST[1]) / 0.030) ** 2
    d_xc = ((lon - XIANGCHENG_EAST[0]) / 0.038) ** 2 + ((lat - XIANGCHENG_EAST[1]) / 0.028) ** 2
    drop_sw = 0.54 * np.exp(-d_sw)
    drop_xc = 0.38 * np.exp(-d_xc)
    noise = rng.normal(0.0, 0.025, size=lon.shape)
    return np.clip(np.round(0.72 - drop_sw - drop_xc + noise, 3), 0.05, 0.92)


def _soil_moisture_field(lon: np.ndarray, lat: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Compute synthetic surface soil moisture % (healthy ~32%, severe drought ~10%, moderate ~16%)."""
    d_sw = ((lon - SHANGSHUI_WEST[0]) / 0.045) ** 2 + ((lat - SHANGSHUI_WEST[1]) / 0.032) ** 2
    d_xc = ((lon - XIANGCHENG_EAST[0]) / 0.040) ** 2 + ((lat - XIANGCHENG_EAST[1]) / 0.030) ** 2
    drop_sw = 22.0 * np.exp(-d_sw)
    drop_xc = 16.0 * np.exp(-d_xc)
    noise = rng.normal(0.0, 0.9, size=lon.shape)
    return np.clip(np.round(32.0 - drop_sw - drop_xc + noise, 2), 4.0, 45.0)


def _terrain_elevation(lon: np.ndarray, lat: np.ndarray) -> np.ndarray:
    """Compute synthetic North China Plain elevation (~46-56 m, 1985 National Height Datum)."""
    slope = 54.0 - 7.5 * ((lon - MIN_LON) / (MAX_LON - MIN_LON))
    undulation = 0.9 * np.sin((lon - MIN_LON) * 28.0) * np.cos((lat - MIN_LAT) * 32.0)
    return np.round(slope + undulation, 2)


def generate_all(output_dir: Path) -> None:
    """Generate all 6 agriculture drought insurance mock datasets into output_dir."""
    output_dir.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(SEED)

    ext_dir = Path(__file__).resolve().parents[2] / ".duckdb_extensions"
    cfg = {"extension_directory": str(ext_dir)} if ext_dir.exists() else {}
    con = duckdb.connect(":memory:", config=cfg)
    try:
        try:
            con.execute("LOAD spatial;")
        except duckdb.Error:
            con.execute("INSTALL spatial; LOAD spatial;")

        # 1. Crop NDVI Samples (15,000 points, Hilbert-sorted)
        n_samples = 15_000
        s_lons = np.round(rng.uniform(MIN_LON, MAX_LON, size=n_samples), 6)
        s_lats = np.round(rng.uniform(MIN_LAT, MAX_LAT, size=n_samples), 6)
        s_ndvi = _ndvi_field(s_lons, s_lats, rng)
        s_sm = _soil_moisture_field(s_lons, s_lats, rng)
        s_elev = _terrain_elevation(s_lons, s_lats)
        s_tenants = np.where(rng.random(n_samples) < 0.60, "insurer_picc", "insurer_cpic")

        sample_rows = []
        for i in range(n_samples):
            lon_i = float(s_lons[i])
            lat_i = float(s_lats[i])
            sample_rows.append(
                (
                    f"NDVI_{i:06d}",
                    str(s_tenants[i]),
                    lon_i,
                    lat_i,
                    float(s_ndvi[i]),
                    float(s_sm[i]),
                    float(s_elev[i]),
                    "1985 National Height Datum (Qingdao)",
                    "2026-05-12",
                    h3.str_to_int(h3.latlng_to_cell(lat_i, lon_i, 7)),
                    h3.str_to_int(h3.latlng_to_cell(lat_i, lon_i, 9)),
                    h3.str_to_int(h3.latlng_to_cell(lat_i, lon_i, 11)),
                    h3.str_to_int(h3.latlng_to_cell(lat_i, lon_i, 12)),
                )
            )

        con.execute(
            """
            CREATE TABLE raw_ndvi_samples (
                sample_id VARCHAR,
                insurer_tenant_id VARCHAR,
                lon DOUBLE,
                lat DOUBLE,
                ndvi DOUBLE,
                soil_moisture_pct DOUBLE,
                elevation_m DOUBLE,
                vertical_datum VARCHAR,
                observed_date VARCHAR,
                h3_r7 UBIGINT,
                h3_r9 UBIGINT,
                h3_r11 UBIGINT,
                h3_r12 UBIGINT
            );
            """
        )
        con.executemany(
            "INSERT INTO raw_ndvi_samples VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            sample_rows,
        )
        ndvi_parquet = output_dir / "crop_ndvi_samples.parquet"
        con.execute(
            f"""
            COPY (
                SELECT
                    sample_id,
                    insurer_tenant_id,
                    lon,
                    lat,
                    ndvi,
                    soil_moisture_pct,
                    elevation_m,
                    vertical_datum,
                    observed_date,
                    h3_r7,
                    h3_r9,
                    h3_r11,
                    h3_r12,
                    {{'xmin': lon, 'ymin': lat, 'xmax': lon, 'ymax': lat}} AS bbox,
                    ST_Point(lon, lat) AS geom
                FROM raw_ndvi_samples
                ORDER BY ST_Hilbert(
                    ST_Point(lon, lat),
                    ST_Extent(ST_MakeEnvelope({HILBERT_BOUNDS[0]}, {HILBERT_BOUNDS[1]}, {HILBERT_BOUNDS[2]}, {HILBERT_BOUNDS[3]}))
                )
            ) TO '{ndvi_parquet}' (FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE 2000);
            """
        )

        # 2. Shared Public Agromet & Irrigation Stations (180 points, no tenant column)
        n_stations = 180
        st_lons = np.round(rng.uniform(MIN_LON + 0.01, MAX_LON - 0.01, size=n_stations), 6)
        st_lats = np.round(rng.uniform(MIN_LAT + 0.01, MAX_LAT - 0.01, size=n_stations), 6)
        st_sm = _soil_moisture_field(st_lons, st_lats, rng)
        st_elev = _terrain_elevation(st_lons, st_lats)
        st_types = ["soil_moisture_station", "irrigation_well", "weather_station"]

        station_rows = []
        for i in range(n_stations):
            stype = st_types[i % len(st_types)]
            sm = float(st_sm[i])
            if sm <= 14.0:
                risk = "critical"
            elif sm <= 22.0:
                risk = "warning"
            else:
                risk = "normal"
            lon_i = float(st_lons[i])
            lat_i = float(st_lats[i])
            station_rows.append(
                (
                    f"AGRO_{i:04d}",
                    f"{stype.replace('_', ' ').title()} #{i:03d}",
                    stype,
                    risk,
                    sm,
                    float(st_elev[i]),
                    "1985 National Height Datum (Qingdao)",
                    lon_i,
                    lat_i,
                    h3.str_to_int(h3.latlng_to_cell(lat_i, lon_i, 9)),
                )
            )

        con.execute(
            """
            CREATE TABLE raw_stations (
                station_id VARCHAR,
                name VARCHAR,
                station_type VARCHAR,
                drought_risk VARCHAR,
                soil_moisture_pct DOUBLE,
                elevation_m DOUBLE,
                vertical_datum VARCHAR,
                lon DOUBLE,
                lat DOUBLE,
                h3_r9 UBIGINT
            );
            """
        )
        con.executemany(
            "INSERT INTO raw_stations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            station_rows,
        )
        stations_parquet = output_dir / "agromet_stations.parquet"
        con.execute(
            f"""
            COPY (
                SELECT
                    *,
                    {{'xmin': lon, 'ymin': lat, 'xmax': lon, 'ymax': lat}} AS bbox,
                    ST_Point(lon, lat) AS geom
                FROM raw_stations
                ORDER BY ST_Hilbert(
                    ST_Point(lon, lat),
                    ST_Extent(ST_MakeEnvelope({HILBERT_BOUNDS[0]}, {HILBERT_BOUNDS[1]}, {HILBERT_BOUNDS[2]}, {HILBERT_BOUNDS[3]}))
                )
            ) TO '{stations_parquet}' (FORMAT PARQUET, COMPRESSION ZSTD);
            """
        )

        # 3. Insured Farmland Parcels (120 polygons across 3 counties, 2 insurer tenants)
        nx, ny = 12, 10
        dx = (MAX_LON - MIN_LON) / nx
        dy = (MAX_LAT - MIN_LAT) / ny
        crops = ["winter_wheat", "summer_corn", "soybean"]
        parcel_rows = []
        pid = 0
        for ix in range(nx):
            for iy in range(ny):
                x0 = MIN_LON + ix * dx + 0.001
                x1 = MIN_LON + (ix + 1) * dx - 0.001
                y0 = MIN_LAT + iy * dy + 0.001
                y1 = MIN_LAT + (iy + 1) * dy - 0.001
                # Slight deterministic irregularity on polygon corners
                pts = [
                    (x0, y0),
                    ((x0 + x1) / 2.0, y0 + 0.0004 * math.sin(pid)),
                    (x1, y0),
                    (x1 - 0.0004 * math.cos(pid), (y0 + y1) / 2.0),
                    (x1, y1),
                    ((x0 + x1) / 2.0, y1 - 0.0004 * math.sin(pid)),
                    (x0, y1),
                    (x0 + 0.0004 * math.cos(pid), (y0 + y1) / 2.0),
                    (x0, y0),
                ]
                poly = Polygon(pts)
                if x0 < 114.76:
                    county = "Shangshui"
                elif x0 < 114.88:
                    county = "Chuanhui"
                else:
                    county = "Xiangcheng"
                crop = crops[pid % len(crops)]
                insurer = "insurer_picc" if pid % 5 < 3 else "insurer_cpic"
                area_mu = round(float(rng.uniform(420.0, 980.0)), 1)
                parcel_rows.append(
                    (
                        f"PARCEL_{pid:04d}",
                        f"{county} {crop.replace('_', ' ').title()} #{pid:03d}",
                        crop,
                        county,
                        insurer,
                        area_mu,
                        poly.wkt,
                        x0,
                        y0,
                        x1,
                        y1,
                    )
                )
                pid += 1

        con.execute(
            """
            CREATE TABLE raw_parcels (
                parcel_id VARCHAR,
                parcel_name VARCHAR,
                crop_type VARCHAR,
                county_name VARCHAR,
                insurer_tenant_id VARCHAR,
                insured_area_mu DOUBLE,
                wkt VARCHAR,
                xmin DOUBLE,
                ymin DOUBLE,
                xmax DOUBLE,
                ymax DOUBLE
            );
            """
        )
        con.executemany(
            "INSERT INTO raw_parcels VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            parcel_rows,
        )
        parcels_parquet = output_dir / "insured_farmland_parcels.parquet"
        con.execute(
            f"""
            COPY (
                SELECT
                    parcel_id,
                    parcel_name,
                    crop_type,
                    county_name,
                    insurer_tenant_id,
                    insured_area_mu,
                    {{'xmin': xmin, 'ymin': ymin, 'xmax': xmax, 'ymax': ymax}} AS bbox,
                    ST_GeomFromText(wkt) AS geom
                FROM raw_parcels
            ) TO '{parcels_parquet}' (FORMAT PARQUET, COMPRESSION ZSTD);
            """
        )
    finally:
        con.close()

    # 4. Sentinel-2 L2A NDVI + SCL Cloud Mask COG in projected EPSG:32650 (UTM Zone 50N)
    width, height = 512, 512
    fwd = Transformer.from_crs("EPSG:4326", "EPSG:32650", always_xy=True)
    inv = Transformer.from_crs("EPSG:32650", "EPSG:4326", always_xy=True)
    utm_bounds = fwd.transform_bounds(MIN_LON, MIN_LAT, MAX_LON, MAX_LAT, densify_pts=21)
    utm_transform = from_bounds(*utm_bounds, width, height)

    uxs = np.linspace(utm_bounds[0], utm_bounds[2], width, dtype=np.float64)
    uys = np.linspace(utm_bounds[3], utm_bounds[1], height, dtype=np.float64)
    u_x, u_y = np.meshgrid(uxs, uys)
    wgs_lon, wgs_lat = inv.transform(u_x, u_y)

    ndvi_grid = _ndvi_field(wgs_lon, wgs_lat, rng).astype(np.float32)
    scl_grid = np.full((height, width), 4, dtype=np.uint8)  # 4 = Vegetation
    mask_rand = rng.random((height, width))
    scl_grid[mask_rand < 0.04] = 3   # Cloud shadow
    scl_grid[(mask_rand >= 0.04) & (mask_rand < 0.08)] = 8   # Cloud medium prob
    scl_grid[(mask_rand >= 0.08) & (mask_rand < 0.11)] = 9   # Cloud high prob
    scl_grid[(mask_rand >= 0.11) & (mask_rand < 0.12)] = 10  # Thin cirrus
    scl_grid[mask_rand >= 0.72] = 5  # Bare soil / dry crop

    # Contaminate cloud/shadow pixels toward ~0.02 so SCL masking produces measurable correction
    bad_pixels = np.isin(scl_grid, [3, 8, 9, 10])
    ndvi_grid[bad_pixels] = 0.02

    ndvi_cog_path = output_dir / "sentinel2_ndvi_cog.tif"
    with rasterio.open(
        ndvi_cog_path,
        "w",
        driver="GTiff",
        height=height,
        width=width,
        count=2,
        dtype="float32",
        crs="EPSG:32650",
        transform=utm_transform,
        tiled=True,
        blockxsize=256,
        blockysize=256,
        compress="DEFLATE",
        nodata=-9999.0,
    ) as dst:
        dst.write(ndvi_grid, 1)
        dst.write(scl_grid.astype(np.float32), 2)
        dst.set_band_description(1, "ndvi")
        dst.set_band_description(2, "scl_mask")
        dst.update_tags(
            VERTICAL_DATUM="N/A",
            CRS_EPOCH="CGCS2000 (ITRF97@2000.0)",
            SENSOR="Sentinel-2 L2A",
            OBSERVED_DATE="2026-05-12",
            CLOUD_COVER_PCT="12.0",
        )
        dst.build_overviews([2, 4], Resampling.average)
        dst.update_tags(ns="rio_overview", resampling="average")

    # 5. Soil Moisture COG in EPSG:4326
    wgs_transform = from_bounds(MIN_LON, MIN_LAT, MAX_LON, MAX_LAT, width, height)
    xs = np.linspace(MIN_LON, MAX_LON, width, dtype=np.float32)
    ys = np.linspace(MAX_LAT, MIN_LAT, height, dtype=np.float32)
    grid_lon, grid_lat = np.meshgrid(xs, ys)
    sm_grid = _soil_moisture_field(grid_lon, grid_lat, rng).astype(np.float32)

    sm_cog_path = output_dir / "soil_moisture_cog.tif"
    with rasterio.open(
        sm_cog_path,
        "w",
        driver="GTiff",
        height=height,
        width=width,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=wgs_transform,
        tiled=True,
        blockxsize=256,
        blockysize=256,
        compress="DEFLATE",
        nodata=-9999.0,
    ) as dst:
        dst.write(sm_grid, 1)
        dst.set_band_description(1, "soil_moisture_pct")
        dst.update_tags(
            VERTICAL_DATUM="N/A",
            CRS_EPOCH="CGCS2000 (ITRF97@2000.0)",
            SENSOR="SMAP L3 Downscaled",
            OBSERVED_DATE="2026-05-12",
        )
        dst.build_overviews([2, 4], Resampling.average)

    # 6. STAC 1.1 ItemCollection
    stac_doc = {
        "type": "FeatureCollection",
        "stac_version": "1.1.0",
        "features": [
            {
                "type": "Feature",
                "stac_version": "1.1.0",
                "id": "S2_L2A_NDVI_20260512_ZHOUKOU",
                "bbox": [MIN_LON, MIN_LAT, MAX_LON, MAX_LAT],
                "properties": {
                    "datetime": "2026-05-12T03:00:00Z",
                    "platform": "sentinel-2a",
                    "eo:cloud_cover": 12.0,
                    "proj:epsg": 32650,
                    "vertical_datum": "N/A",
                    "crs_epoch": "CGCS2000 (ITRF97@2000.0)",
                },
                "assets": {
                    "ndvi": {
                        "href": str(ndvi_cog_path.resolve()),
                        "type": "image/tiff; application=geotiff; profile=cloud-optimized",
                        "roles": ["data"],
                        "bands": [{"name": "ndvi"}, {"name": "scl_mask"}],
                    }
                },
            },
            {
                "type": "Feature",
                "stac_version": "1.1.0",
                "id": "SMAP_SOIL_MOISTURE_20260512_ZHOUKOU",
                "bbox": [MIN_LON, MIN_LAT, MAX_LON, MAX_LAT],
                "properties": {
                    "datetime": "2026-05-12T06:00:00Z",
                    "proj:epsg": 4326,
                    "vertical_datum": "N/A",
                    "crs_epoch": "CGCS2000 (ITRF97@2000.0)",
                },
                "assets": {
                    "soil_moisture": {
                        "href": str(sm_cog_path.resolve()),
                        "type": "image/tiff; application=geotiff; profile=cloud-optimized",
                        "roles": ["data"],
                        "bands": [{"name": "soil_moisture_pct"}],
                    }
                },
            },
        ],
    }
    (output_dir / "stac_catalog.json").write_text(json.dumps(stac_doc, indent=2), encoding="utf-8")
    print(f"Generated all 6 agriculture drought insurance artifacts in {output_dir}")


if __name__ == "__main__":
    default_out = Path(__file__).resolve().parent / "data"
    generate_all(default_out)
