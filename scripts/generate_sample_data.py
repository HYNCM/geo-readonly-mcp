"""Deterministic InSAR sample data generator for the Beijing Chaoyang-Tongzhou corridor.

Generates:
1. data/readonly/insar_ps_points.parquet (20,000 points, Hilbert-sorted with explicit bounds)
2. data/readonly/infrastructure_assets.parquet (300 infrastructure assets)
3. data/readonly/monitoring_zones.parquet (24 contiguous zones + 1 high-vertex stress polygon)
4. data/readonly/operational.duckdb (persistent DuckDB with RTREE indexes)
5. data/readonly/insar_velocity_cog.tif (512x512 tiled COG with velocity + SCL quality mask)
6. data/readonly/dem_egm2008_cog.tif (512x512 tiled COG with 1985 National Height Datum tags)
7. data/readonly/stac_catalog.json (STAC 1.1 ItemCollection)
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import duckdb
import h3
import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.transform import from_bounds
from shapely.geometry import Polygon

SEED = 42
MIN_LON, MIN_LAT, MAX_LON, MAX_LAT = 116.35, 39.80, 116.75, 40.05
HILBERT_BOUNDS = (116.30, 39.75, 116.80, 40.10)

TONGCHOU_CENTER = (116.65, 39.92)
CHAOYANG_CENTER = (116.52, 39.89)


def _subsidence_velocity(lon: np.ndarray, lat: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Compute realistic LOS velocity (mm/yr) with two subsidence funnels."""
    d_tz = ((lon - TONGCHOU_CENTER[0]) / 0.045) ** 2 + ((lat - TONGCHOU_CENTER[1]) / 0.032) ** 2
    d_cy = ((lon - CHAOYANG_CENTER[0]) / 0.040) ** 2 + ((lat - CHAOYANG_CENTER[1]) / 0.028) ** 2
    funnel_tz = -58.0 * np.exp(-d_tz)
    funnel_cy = -34.0 * np.exp(-d_cy)
    noise = rng.normal(-0.5, 1.2, size=lon.shape)
    return np.round(funnel_tz + funnel_cy + noise, 2)


def _terrain_elevation(lon: np.ndarray, lat: np.ndarray) -> np.ndarray:
    """Compute synthetic 1985 National Height Datum terrain elevation (m)."""
    slope = 42.0 - 38.0 * ((lon - MIN_LON) / (MAX_LON - MIN_LON))
    undulation = 2.5 * np.sin((lon - MIN_LON) * 35.0) * np.cos((lat - MIN_LAT) * 40.0)
    return np.round(slope + undulation, 2)


def generate_all(output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(SEED)

    db_path = output_dir / "operational.duckdb"
    if db_path.exists():
        db_path.unlink()

    ext_dir = Path(__file__).resolve().parents[1] / ".duckdb_extensions"
    cfg = {"extension_directory": str(ext_dir)} if ext_dir.exists() else {}
    con = duckdb.connect(str(db_path), config=cfg)
    try:
        con.execute("LOAD spatial;")
    except duckdb.Error:
        con.execute("INSTALL spatial; LOAD spatial;")

    # 1. InSAR PS/DS Points (20,000 rows)
    n_points = 20_000
    lons = np.round(rng.uniform(MIN_LON, MAX_LON, size=n_points), 6)
    lats = np.round(rng.uniform(MIN_LAT, MAX_LAT, size=n_points), 6)
    vels = _subsidence_velocity(lons, lats, rng)
    coherences = np.round(rng.uniform(0.35, 0.98, size=n_points), 3)
    elevs = _terrain_elevation(lons, lats)
    tenants = np.where(rng.random(n_points) < 0.55, "tenant_bj_metro", "tenant_bj_water")

    ps_rows = []
    for i in range(n_points):
        lon_i = float(lons[i])
        lat_i = float(lats[i])
        h7 = h3.str_to_int(h3.latlng_to_cell(lat_i, lon_i, 7))
        h9 = h3.str_to_int(h3.latlng_to_cell(lat_i, lon_i, 9))
        h11 = h3.str_to_int(h3.latlng_to_cell(lat_i, lon_i, 11))
        h12 = h3.str_to_int(h3.latlng_to_cell(lat_i, lon_i, 12))
        ps_rows.append(
            (
                f"PS_{i:06d}",
                str(tenants[i]),
                lon_i,
                lat_i,
                float(vels[i]),
                float(coherences[i]),
                float(elevs[i]),
                "1985 National Height Datum (Qingdao)",
                "CGCS2000 (ITRF97@2000.0)",
                "2026-10",
                h7,
                h9,
                h11,
                h12,
            )
        )

    con.execute(
        """
        CREATE TABLE raw_ps_points (
            point_id VARCHAR,
            tenant_id VARCHAR,
            lon DOUBLE,
            lat DOUBLE,
            velocity_mm_yr DOUBLE,
            coherence DOUBLE,
            elevation_m DOUBLE,
            vertical_datum VARCHAR,
            crs_epoch VARCHAR,
            observed_month VARCHAR,
            h3_r7 UBIGINT,
            h3_r9 UBIGINT,
            h3_r11 UBIGINT,
            h3_r12 UBIGINT
        );
        """
    )
    con.executemany("INSERT INTO raw_ps_points VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", ps_rows)

    # Sort by ST_Hilbert with explicit bounds per Doc 2.2
    con.execute(
        f"""
        CREATE TABLE insar_ps_points AS
        SELECT
            point_id,
            tenant_id,
            lon,
            lat,
            velocity_mm_yr,
            coherence,
            elevation_m,
            vertical_datum,
            crs_epoch,
            observed_month,
            h3_r7,
            h3_r9,
            h3_r11,
            h3_r12,
            {{'xmin': lon, 'ymin': lat, 'xmax': lon, 'ymax': lat}} AS bbox,
            ST_Point(lon, lat) AS geom
        FROM raw_ps_points
        ORDER BY ST_Hilbert(
            ST_Point(lon, lat),
            ST_Extent(ST_MakeEnvelope({HILBERT_BOUNDS[0]}, {HILBERT_BOUNDS[1]}, {HILBERT_BOUNDS[2]}, {HILBERT_BOUNDS[3]}))
        );
        DROP TABLE raw_ps_points;
        """
    )
    con.execute("CREATE INDEX idx_ps_rtree ON insar_ps_points USING RTREE (geom);")

    ps_parquet = output_dir / "insar_ps_points.parquet"
    con.execute(
        f"""
        COPY insar_ps_points TO '{ps_parquet}'
        (FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE 2000);
        """
    )

    # 2. Infrastructure Assets (300 rows)
    n_assets = 300
    a_lons = np.round(rng.uniform(MIN_LON + 0.01, MAX_LON - 0.01, size=n_assets), 6)
    a_lats = np.round(rng.uniform(MIN_LAT + 0.01, MAX_LAT - 0.01, size=n_assets), 6)
    a_vels = _subsidence_velocity(a_lons, a_lats, rng)
    a_elevs = _terrain_elevation(a_lons, a_lats)
    asset_types = ["subway_station", "viaduct_bridge", "water_pipeline_node", "substation"]

    asset_rows = []
    for i in range(n_assets):
        atype = asset_types[i % len(asset_types)]
        tenant = "tenant_bj_metro" if atype in {"subway_station", "viaduct_bridge"} else "tenant_bj_water"
        vel = float(a_vels[i])
        limit = -25.0 if atype == "subway_station" else -30.0
        if vel <= limit:
            risk = "critical"
        elif vel <= -15.0:
            risk = "warning"
        else:
            risk = "normal"
        lon_i = float(a_lons[i])
        lat_i = float(a_lats[i])
        h9 = h3.str_to_int(h3.latlng_to_cell(lat_i, lon_i, 9))
        asset_rows.append(
            (
                f"ASSET_{i:04d}",
                f"{atype.replace('_', ' ').title()} #{i:03d}",
                atype,
                tenant,
                risk,
                limit,
                vel,
                float(a_elevs[i]),
                "1985 National Height Datum (Qingdao)",
                lon_i,
                lat_i,
                h9,
            )
        )

    con.execute(
        """
        CREATE TABLE raw_assets (
            asset_id VARCHAR,
            name VARCHAR,
            asset_type VARCHAR,
            tenant_id VARCHAR,
            risk_level VARCHAR,
            design_limit_mm_yr DOUBLE,
            latest_velocity_mm_yr DOUBLE,
            elevation_m DOUBLE,
            vertical_datum VARCHAR,
            lon DOUBLE,
            lat DOUBLE,
            h3_r9 UBIGINT
        );
        """
    )
    con.executemany("INSERT INTO raw_assets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", asset_rows)
    con.execute(
        f"""
        CREATE TABLE infrastructure_assets AS
        SELECT
            *,
            {{'xmin': lon, 'ymin': lat, 'xmax': lon, 'ymax': lat}} AS bbox,
            ST_Point(lon, lat) AS geom
        FROM raw_assets
        ORDER BY ST_Hilbert(
            ST_Point(lon, lat),
            ST_Extent(ST_MakeEnvelope({HILBERT_BOUNDS[0]}, {HILBERT_BOUNDS[1]}, {HILBERT_BOUNDS[2]}, {HILBERT_BOUNDS[3]}))
        );
        DROP TABLE raw_assets;
        """
    )
    assets_parquet = output_dir / "infrastructure_assets.parquet"
    con.execute(f"COPY infrastructure_assets TO '{assets_parquet}' (FORMAT PARQUET, COMPRESSION ZSTD);")

    # 3. Monitoring Zones (24 contiguous grid zones + 1 high-vertex corridor polygon)
    zone_rows = []
    nx, ny = 6, 4
    dx = (MAX_LON - MIN_LON) / nx
    dy = (MAX_LAT - MIN_LAT) / ny
    zid = 0
    for ix in range(nx):
        for iy in range(ny):
            x0 = MIN_LON + ix * dx
            x1 = x0 + dx
            y0 = MIN_LAT + iy * dy
            y1 = y0 + dy
            # Build 80-vertex boundary around each rectangle
            pts = []
            for k in range(20):
                pts.append((x0 + (x1 - x0) * k / 20.0, y0))
            for k in range(20):
                pts.append((x1, y0 + (y1 - y0) * k / 20.0))
            for k in range(20):
                pts.append((x1 - (x1 - x0) * k / 20.0, y1))
            for k in range(20):
                pts.append((x0, y1 - (y1 - y0) * k / 20.0))
            pts.append(pts[0])
            poly = Polygon(pts)
            district = "Tongzhou" if x0 >= 116.55 else "Chaoyang"
            zone_rows.append(
                (
                    f"ZONE_{zid:02d}",
                    f"{district} Sector {ix}-{iy}",
                    district,
                    "tenant_bj_metro" if zid % 2 == 0 else "tenant_bj_water",
                    poly.wkt,
                    x0,
                    y0,
                    x1,
                    y1,
                )
            )
            zid += 1

    # High-vertex stress-test polygon (>600 vertices)
    cx, cy = TONGCHOU_CENTER
    ring = []
    for k in range(640):
        ang = 2.0 * math.pi * k / 640.0
        r_lon = 0.035 * (1.0 + 0.08 * math.sin(9 * ang))
        r_lat = 0.025 * (1.0 + 0.08 * math.cos(7 * ang))
        ring.append((cx + r_lon * math.cos(ang), cy + r_lat * math.sin(ang)))
    ring.append(ring[0])
    complex_poly = Polygon(ring)
    bx0, by0, bx1, by1 = complex_poly.bounds
    zone_rows.append(
        (
            "ZONE_COMPLEX_CORRIDOR",
            "Tongzhou North Complex Subsidence Corridor",
            "Tongzhou",
            "tenant_bj_metro",
            complex_poly.wkt,
            bx0,
            by0,
            bx1,
            by1,
        )
    )

    con.execute(
        """
        CREATE TABLE raw_zones (
            zone_id VARCHAR,
            zone_name VARCHAR,
            district VARCHAR,
            tenant_id VARCHAR,
            wkt VARCHAR,
            xmin DOUBLE,
            ymin DOUBLE,
            xmax DOUBLE,
            ymax DOUBLE
        );
        """
    )
    con.executemany("INSERT INTO raw_zones VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", zone_rows)
    con.execute(
        """
        CREATE TABLE monitoring_zones AS
        SELECT
            zone_id,
            zone_name,
            district,
            tenant_id,
            {'xmin': xmin, 'ymin': ymin, 'xmax': xmax, 'ymax': ymax} AS bbox,
            ST_GeomFromText(wkt) AS geom
        FROM raw_zones;
        DROP TABLE raw_zones;
        """
    )
    con.execute("CREATE INDEX idx_zones_rtree ON monitoring_zones USING RTREE (geom);")
    zones_parquet = output_dir / "monitoring_zones.parquet"
    con.execute(f"COPY monitoring_zones TO '{zones_parquet}' (FORMAT PARQUET, COMPRESSION ZSTD);")

    con.close()

    # 4. InSAR Velocity COG (512x512, 2 bands: velocity + SCL mask)
    width, height = 512, 512
    transform = from_bounds(MIN_LON, MIN_LAT, MAX_LON, MAX_LAT, width, height)
    xs = np.linspace(MIN_LON, MAX_LON, width, dtype=np.float32)
    ys = np.linspace(MAX_LAT, MIN_LAT, height, dtype=np.float32)
    grid_lon, grid_lat = np.meshgrid(xs, ys)

    vel_grid = _subsidence_velocity(grid_lon, grid_lat, rng).astype(np.float32)
    scl_grid = np.full((height, width), 4, dtype=np.uint8)
    # Mark ~8% pixels as decorrelated/cloud-shadow (classes 3, 8, 9, 10)
    mask_rand = rng.random((height, width))
    scl_grid[mask_rand < 0.03] = 3
    scl_grid[(mask_rand >= 0.03) & (mask_rand < 0.06)] = 8
    scl_grid[(mask_rand >= 0.06) & (mask_rand < 0.08)] = 9
    scl_grid[mask_rand >= 0.70] = 5

    vel_cog_path = output_dir / "insar_velocity_cog.tif"
    with rasterio.open(
        vel_cog_path,
        "w",
        driver="GTiff",
        height=height,
        width=width,
        count=2,
        dtype="float32",
        crs="EPSG:4326",
        transform=transform,
        tiled=True,
        blockxsize=256,
        blockysize=256,
        compress="DEFLATE",
        nodata=-9999.0,
    ) as dst:
        dst.write(vel_grid, 1)
        dst.write(scl_grid.astype(np.float32), 2)
        dst.set_band_description(1, "los_velocity_mm_yr")
        dst.set_band_description(2, "scl_quality_mask")
        dst.update_tags(
            VERTICAL_DATUM="LOS_RELATIVE",
            CRS_EPOCH="CGCS2000 (ITRF97@2000.0)",
            SENSOR="Sentinel-1 IW InSAR",
            OBSERVED_MONTH="2026-10",
            CLOUD_COVER_PCT="8.0",
        )
        dst.build_overviews([2, 4], Resampling.average)
        dst.update_tags(ns="rio_overview", resampling="average")

    # 5. DEM COG (512x512, 1 band)
    dem_grid = _terrain_elevation(grid_lon, grid_lat).astype(np.float32)
    dem_cog_path = output_dir / "dem_egm2008_cog.tif"
    with rasterio.open(
        dem_cog_path,
        "w",
        driver="GTiff",
        height=height,
        width=width,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=transform,
        tiled=True,
        blockxsize=256,
        blockysize=256,
        compress="DEFLATE",
        nodata=-9999.0,
    ) as dst:
        dst.write(dem_grid, 1)
        dst.set_band_description(1, "elevation_m")
        dst.update_tags(
            VERTICAL_DATUM="1985 National Height Datum (Qingdao)",
            GEOID_MODEL="EGM2008+LocalControl",
            CRS_EPOCH="CGCS2000 (ITRF97@2000.0)",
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
                "id": "S1_IW_INSAR_202610_BJ_CORRIDOR",
                "bbox": [MIN_LON, MIN_LAT, MAX_LON, MAX_LAT],
                "properties": {
                    "datetime": "2026-10-15T00:00:00Z",
                    "platform": "sentinel-1a",
                    "eo:cloud_cover": 8.0,
                    "proj:epsg": 4326,
                    "vertical_datum": "LOS_RELATIVE",
                    "crs_epoch": "CGCS2000 (ITRF97@2000.0)",
                },
                "assets": {
                    "velocity": {
                        "href": str(vel_cog_path),
                        "type": "image/tiff; application=geotiff; profile=cloud-optimized",
                        "roles": ["data"],
                        "bands": [{"name": "los_velocity_mm_yr"}, {"name": "scl_quality_mask"}],
                    }
                },
            },
            {
                "type": "Feature",
                "stac_version": "1.1.0",
                "id": "DEM_EGM2008_BJ_CORRIDOR",
                "bbox": [MIN_LON, MIN_LAT, MAX_LON, MAX_LAT],
                "properties": {
                    "datetime": "2026-01-01T00:00:00Z",
                    "proj:epsg": 4326,
                    "vertical_datum": "1985 National Height Datum (Qingdao)",
                    "crs_epoch": "CGCS2000 (ITRF97@2000.0)",
                },
                "assets": {
                    "elevation": {
                        "href": str(dem_cog_path),
                        "type": "image/tiff; application=geotiff; profile=cloud-optimized",
                        "roles": ["data"],
                        "bands": [{"name": "elevation_m"}],
                    }
                },
            },
        ],
    }
    (output_dir / "stac_catalog.json").write_text(json.dumps(stac_doc, indent=2), encoding="utf-8")
    print(f"Generated all 7 InSAR sample artifacts in {output_dir}")


if __name__ == "__main__":
    default_out = Path(__file__).resolve().parents[1] / "data" / "readonly"
    generate_all(default_out)
