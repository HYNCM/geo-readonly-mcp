"""Hardened GDAL/Rasterio + exactextract read-only COG/Zarr pipeline."""

from __future__ import annotations

import os
from pathlib import Path

# Enforce GDAL/PROJ hardening BEFORE importing rasterio so driver registration skips unsafe drivers
os.environ.setdefault("PROJ_NETWORK", "OFF")
os.environ.setdefault("GDAL_SKIP", "VRT,GTI,MEM,PDF,WMS,WFS,WCS,OAPIF,OGCAPI,KMLSuperOverlay,HDF4")
os.environ.setdefault("GDAL_DRIVER_PATH", "disable")
os.environ.setdefault("CPL_ENABLE_PATH_TRAVERSAL_DETECTION", "YES")

from typing import Any, Dict, Iterable, List, Optional

import h3
import numpy as np
import rasterio
from pyproj import CRS, Transformer
from rasterio.windows import bounds as window_bounds
from rasterio.windows import from_bounds
from shapely import contains_xy
from shapely.geometry import Polygon, box
from shapely.ops import transform as shp_transform

from geo_mcp.config import GeoMCPSettings
from geo_mcp.engines.spatial_math import (
    SpatialValidationError,
    check_polyfill_circuit_breaker,
    geodesic_area_km2,
    polyfill_conservative_overlap,
    validate_and_repair_geojson,
)
from geo_mcp.middleware.payload_guard import estimate_tokens
from geo_mcp.security.ssrf import ALLOWED_GDAL_DRIVERS, SecurityViolationError, validate_raster_uri

try:
    from exactextract import exact_extract  # type: ignore
    from exactextract.feature import JSONFeatureSource  # type: ignore
    from exactextract.raster import NumPyRasterSource  # type: ignore

    HAS_EXACTEXTRACT = True
except ImportError:
    HAS_EXACTEXTRACT = False


def build_gdal_env_options(settings: Optional[GeoMCPSettings] = None) -> Dict[str, Any]:
    """Production GDAL /vsicurl/ & security config matrix per Doc 4.2 & 6.2."""
    opts: Dict[str, Any] = {
        "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
        "GDAL_HTTP_MERGE_CONSECUTIVE_RANGES": "YES",
        "GDAL_HTTP_MULTIPLEX": "YES",
        "GDAL_INGESTED_BYTES_AT_OPEN": 32768,
        "VSI_CACHE": "TRUE",
        "VSI_CACHE_SIZE": 10_000_000,
        "CPL_VSIL_CURL_CACHE_SIZE": 200_000_000,
        "GDAL_CACHEMAX": 200,  # MUST be Python int for rasterio.Env
        "GDAL_HTTP_TIMEOUT": 15,
        "GDAL_HTTP_MAX_RETRY": 2,
        "GDAL_HTTP_UNSAFESSL": "NO",
        "GDAL_HTTP_NETRC": "NO",
        "PROJ_NETWORK": "OFF",
        "GDAL_SKIP": "VRT,GTI,MEM,PDF,WMS,WFS,WCS,OAPIF,OGCAPI,KMLSuperOverlay,HDF4",
        "CPL_ENABLE_PATH_TRAVERSAL_DETECTION": "YES",
    }
    if settings and settings.raster_egress_proxy:
        opts["GDAL_HTTP_PROXY"] = settings.raster_egress_proxy
    return opts


def _select_driver(safe_uri: str) -> str:
    lower = safe_uri.lower()
    if lower.endswith(".zarr") or lower.endswith("zarr.json") or lower.endswith(".zmetadata"):
        return "Zarr"
    return "GTiff"


def _needs_reproject(src_crs: Any) -> bool:
    if src_crs is None:
        return False
    try:
        return CRS.from_user_input(src_crs).to_epsg() != 4326
    except Exception:
        return False


def _check_dataset_limits(src: rasterio.DatasetReader) -> None:
    if src.driver not in ALLOWED_GDAL_DRIVERS:
        raise SecurityViolationError(
            f"GDAL driver '{src.driver}' is not in allowlist {ALLOWED_GDAL_DRIVERS}"
        )
    if src.width > 100_000 or src.height > 100_000 or src.count > 64:
        raise SecurityViolationError(
            f"Decompression bomb guard: raster dimensions ({src.width}x{src.height}x{src.count}) exceed safety limits"
        )


class RasterEngine:
    """Read-only COG/STAC inspector and Raster-to-H3 zonal statistics engine."""

    def __init__(
        self,
        settings: GeoMCPSettings,
        extra_allowed_dirs: Optional[Iterable[Path]] = None,
    ) -> None:
        self.settings = settings
        allowed_dirs: List[Path] = [settings.readonly_data_dir]
        if extra_allowed_dirs:
            for d in extra_allowed_dirs:
                if d not in allowed_dirs:
                    allowed_dirs.append(d)
        self._allowed_local_dirs = allowed_dirs

    def _validate_uri(self, asset_uri: str) -> str:
        is_remote = asset_uri.strip().lower().startswith(("https://", "http://", "/vsicurl/"))
        return validate_raster_uri(
            asset_uri,
            allowed_local_dirs=self._allowed_local_dirs,
            allowed_domains=self.settings.allowed_raster_domains,
            allow_redirects=self.settings.allow_http_redirects,
            check_redirects=is_remote,
        )

    def inspect_stac_cog(
        self,
        asset_uri: str,
        bands: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        safe_uri = self._validate_uri(asset_uri)
        driver = _select_driver(safe_uri)
        with rasterio.Env(**build_gdal_env_options(self.settings)):
            with rasterio.open(safe_uri, "r", driver=driver) as src:
                _check_dataset_limits(src)
                target_bands = bands or list(range(1, src.count + 1))
                overviews = [src.overviews(b) for b in target_bands if 1 <= b <= src.count]
                tags = dict(src.tags())
                bounds_native = [round(float(v), 5) for v in src.bounds]
                if _needs_reproject(src.crs):
                    wgs_bounds = Transformer.from_crs(src.crs, "EPSG:4326", always_xy=True).transform_bounds(
                        *src.bounds, densify_pts=21
                    )
                    bounds_wgs84 = [round(float(v), 5) for v in wgs_bounds]
                else:
                    bounds_wgs84 = bounds_native
                return {
                    "asset_uri": safe_uri,
                    "driver": src.driver,
                    "crs": str(src.crs),
                    "crs_is_geographic": bool(src.crs.is_geographic) if src.crs else True,
                    "crs_epoch": tags.get("CRS_EPOCH", "CGCS2000 (ITRF97@2000.0)"),
                    "vertical_datum": tags.get("VERTICAL_DATUM", "UNSPECIFIED"),
                    "width": int(src.width),
                    "height": int(src.height),
                    "band_count": int(src.count),
                    "pixel_size_deg": [round(abs(src.transform.a), 6), round(abs(src.transform.e), 6)],
                    "bounds_wgs84": bounds_wgs84,
                    "bounds_native": bounds_native,
                    "nodata": float(src.nodata) if src.nodata is not None else None,
                    "overviews": overviews,
                    "tags": tags,
                    "pixels_downloaded": 0,
                }

    def zonal_stats_h3(
        self,
        asset_uri: str,
        aoi_geojson: Dict[str, Any],
        band: int = 1,
        h3_res: int = 10,
        stats: Optional[List[str]] = None,
        apply_quality_mask: bool = True,
    ) -> Dict[str, Any]:
        safe_uri = self._validate_uri(asset_uri)
        if not (8 <= h3_res <= 12):
            raise SpatialValidationError("h3_res for raster_zonal_stats_h3 must be between 8 and 12")

        geom, warnings = validate_and_repair_geojson(aoi_geojson, max_vertices=self.settings.max_aoi_vertices)
        aoi_area_km2 = round(geodesic_area_km2(geom), 4)
        if aoi_area_km2 > self.settings.max_raster_aoi_km2:
            raise SpatialValidationError(
                f"AOI area ({aoi_area_km2:.2f} km^2) exceeds max_raster_aoi_km2={self.settings.max_raster_aoi_km2} km^2. "
                "Use h3_aggregate_region on pre-aggregated tables first, then inspect <=25 km^2 hotspots."
            )

        check_polyfill_circuit_breaker(aoi_area_km2, h3_res, max_cells=self.settings.max_polyfill_cells)
        requested_stats = stats or ["mean", "min", "max", "p50", "p90"]
        driver = _select_driver(safe_uri)

        with rasterio.Env(**build_gdal_env_options(self.settings)):
            with rasterio.open(safe_uri, "r", driver=driver) as src:
                _check_dataset_limits(src)
                if band < 1 or band > src.count:
                    raise SpatialValidationError(f"Requested band {band} out of range (1..{src.count})")

                if _needs_reproject(src.crs):
                    fwd = Transformer.from_crs("EPSG:4326", src.crs, always_xy=True)
                    inv = Transformer.from_crs(src.crs, "EPSG:4326", always_xy=True)
                else:
                    fwd = None
                    inv = None

                geom_native = shp_transform(fwd.transform, geom) if fwd else geom
                raster_box = box(*src.bounds)
                if not geom_native.intersects(raster_box):
                    raise SpatialValidationError("AOI does not intersect raster bounds")

                clipped_native = geom_native.intersection(raster_box)
                win = from_bounds(*clipped_native.bounds, transform=src.transform).round_offsets().round_lengths()
                if win.width > self.settings.max_raster_window_px or win.height > self.settings.max_raster_window_px:
                    raise SpatialValidationError(
                        f"Raster window ({win.width}x{win.height}) exceeds {self.settings.max_raster_window_px}px limit"
                    )

                arr = src.read(band, window=win).astype(np.float64)
                win_transform = src.window_transform(win)
                tags = dict(src.tags())

                valid_mask = np.ones(arr.shape, dtype=bool)
                if src.nodata is not None:
                    valid_mask &= arr != src.nodata
                valid_mask &= ~np.isnan(arr)

                scl_applied = False
                if apply_quality_mask and src.count >= 2:
                    scl_arr = src.read(2, window=win)
                    # Exclude cloud shadow (3), cloud medium/high (8, 9), cirrus (10) per Doc 4.3
                    bad_scl = np.isin(scl_arr.astype(np.int32), [3, 8, 9, 10])
                    valid_mask &= ~bad_scl
                    scl_applied = True

                clipped_wgs = shp_transform(inv.transform, clipped_native) if inv else clipped_native
                h3_cells = polyfill_conservative_overlap(clipped_wgs, h3_res)
                if len(h3_cells) > 350:
                    h3_cells = h3_cells[:350]
                    warnings.append("Truncated H3 zonal output to 350 cells.")

                zone_results: List[Dict[str, Any]] = []
                if HAS_EXACTEXTRACT and h3_cells:
                    engine_name = "gdal_rasterio_exactextract"
                    w_xmin, w_ymin, w_xmax, w_ymax = window_bounds(win, src.transform)
                    nodata_sentinel = -9999.0
                    valid_arr = np.where(valid_mask, arr, nodata_sentinel).astype(np.float64)
                    ones_arr = np.ones(arr.shape, dtype=np.float32)

                    feats = []
                    for idx, hex_id in enumerate(h3_cells):
                        ring = [[lon, lat] for lat, lon in h3.cell_to_boundary(hex_id)]
                        ring.append(ring[0])
                        if fwd:
                            xs, ys = fwd.transform([p[0] for p in ring], [p[1] for p in ring])
                            ring = [[float(x), float(y)] for x, y in zip(xs, ys)]
                        feats.append(
                            {
                                "type": "Feature",
                                "id": idx,
                                "properties": {"h3": hex_id},
                                "geometry": {"type": "Polygon", "coordinates": [ring]},
                            }
                        )

                    rs_val = NumPyRasterSource(
                        valid_arr, xmin=w_xmin, ymin=w_ymin, xmax=w_xmax, ymax=w_ymax, nodata=nodata_sentinel
                    )
                    rs_tot = NumPyRasterSource(
                        ones_arr, xmin=w_xmin, ymin=w_ymin, xmax=w_xmax, ymax=w_ymax, nodata=nodata_sentinel
                    )
                    ops = ["mean", "min", "max", "quantile(q=0.5)", "quantile(q=0.9)", "count"]
                    ee_val = exact_extract(rs_val, JSONFeatureSource(feats), ops, include_cols=["h3"])
                    ee_tot = exact_extract(rs_tot, JSONFeatureSource(feats), ["count"], include_cols=["h3"])
                    tot_by_h3 = {
                        item["properties"]["h3"]: float(item["properties"].get("count") or 0.0)
                        for item in ee_tot
                    }

                    for item in ee_val:
                        props = item["properties"]
                        hex_id = props["h3"]
                        total_cov = tot_by_h3.get(hex_id, 0.0)
                        if total_cov <= 0.0:
                            continue
                        valid_cov = float(props.get("count") or 0.0)
                        valid_frac = round(min(1.0, valid_cov / total_cov), 3)
                        entry: Dict[str, Any] = {
                            "h3": hex_id,
                            "area_km2": round(float(h3.cell_area(hex_id, unit="km^2")), 5),
                            "valid_frac": valid_frac,
                        }
                        if valid_cov > 0.0:
                            stat_map = {
                                "mean": props.get("mean"),
                                "min": props.get("min"),
                                "max": props.get("max"),
                                "p50": props.get("quantile_50"),
                                "p90": props.get("quantile_90"),
                            }
                            for sname in requested_stats:
                                val = stat_map.get(sname)
                                if val is not None and not np.isnan(val):
                                    entry[sname] = round(float(val), 3)
                        zone_results.append(entry)
                else:
                    engine_name = "gdal_rasterio_pixel_center_fallback"
                    rows_idx, cols_idx = np.meshgrid(np.arange(arr.shape[0]), np.arange(arr.shape[1]), indexing="ij")
                    px_lons = win_transform.c + (cols_idx + 0.5) * win_transform.a + (rows_idx + 0.5) * win_transform.b
                    px_lats = win_transform.f + (cols_idx + 0.5) * win_transform.d + (rows_idx + 0.5) * win_transform.e

                    for hex_id in h3_cells:
                        boundary_lonlat = [(lon, lat) for lat, lon in h3.cell_to_boundary(hex_id)]
                        cell_poly = Polygon(boundary_lonlat)
                        if fwd:
                            cell_poly = shp_transform(fwd.transform, cell_poly)
                        cell_mask = contains_xy(cell_poly, px_lons, px_lats)
                        total_cell_px = int(np.count_nonzero(cell_mask))
                        if total_cell_px == 0:
                            continue
                        cell_valid = cell_mask & valid_mask
                        valid_px = int(np.count_nonzero(cell_valid))
                        valid_frac = round(valid_px / total_cell_px, 3)

                        vals = arr[cell_valid]
                        entry = {
                            "h3": hex_id,
                            "area_km2": round(float(h3.cell_area(hex_id, unit="km^2")), 5),
                            "valid_frac": valid_frac,
                        }
                        if vals.size > 0:
                            if "mean" in requested_stats:
                                entry["mean"] = round(float(np.mean(vals)), 3)
                            if "min" in requested_stats:
                                entry["min"] = round(float(np.min(vals)), 3)
                            if "max" in requested_stats:
                                entry["max"] = round(float(np.max(vals)), 3)
                            if "p50" in requested_stats:
                                entry["p50"] = round(float(np.percentile(vals, 50)), 3)
                            if "p90" in requested_stats:
                                entry["p90"] = round(float(np.percentile(vals, 90)), 3)
                        zone_results.append(entry)

                res = {
                    "asset_uri": safe_uri,
                    "engine": engine_name,
                    "raster_crs": str(src.crs),
                    "band": band,
                    "h3_res": h3_res,
                    "aoi_area_km2": aoi_area_km2,
                    "vertical_datum": tags.get("VERTICAL_DATUM", "UNSPECIFIED"),
                    "crs_epoch": tags.get("CRS_EPOCH", "CGCS2000 (ITRF97@2000.0)"),
                    "scl_mask_applied": scl_applied,
                    "cells": zone_results,
                    "warnings": warnings,
                }
                res["token_estimate"] = estimate_tokens(res)
                return res
