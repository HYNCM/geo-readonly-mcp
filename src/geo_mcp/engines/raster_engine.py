"""Hardened GDAL/Rasterio + exactextract read-only COG/Zarr pipeline."""

from __future__ import annotations

import json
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
import shapely
from pyproj import CRS, Transformer
from rasterio.windows import bounds as window_bounds
from rasterio.windows import from_bounds
from shapely import contains_xy
from shapely.geometry import Polygon, box

from geo_mcp.catalog import LayersCatalog
from geo_mcp.config import GeoMCPSettings
from geo_mcp.engines.spatial_math import (
    SpatialValidationError,
    check_polyfill_circuit_breaker,
    geodesic_area_km2,
    polyfill_conservative_overlap,
    validate_and_repair_geojson,
)
from geo_mcp.middleware.payload_guard import estimate_tokens
from geo_mcp.security.ssrf import (
    ALLOWED_GDAL_DRIVERS,
    DANGEROUS_PREFIXES,
    SecurityViolationError,
    _check_local_file_header,
    validate_raster_uri,
)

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


def _reproject_geom(geom: Any, transformer: Transformer) -> Any:
    """Reproject a Shapely geometry using shapely.transform without deprecated shapely.ops.transform."""
    if geom.is_empty:
        return geom
    return shapely.transform(
        geom,
        lambda coords: np.column_stack(transformer.transform(coords[:, 0], coords[:, 1])) if len(coords) else coords,
    )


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
        catalog: Optional[LayersCatalog] = None,
    ) -> None:
        self.settings = settings
        self.catalog = catalog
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

    def _validate_local_stac_json(self, raw_path: str) -> Path:
        raw = raw_path.strip()
        lower = raw.lower()
        for prefix in DANGEROUS_PREFIXES:
            if lower.startswith(prefix):
                raise SecurityViolationError(f"GDAL virtual/driver prefix '{prefix}' is blocked by security policy")
        if lower.startswith(("http://", "https://", "/vsicurl/")):
            raise SecurityViolationError("Remote STAC JSON URLs are not supported; configure a local STAC catalog")
        if ".." in Path(raw).parts:
            raise SecurityViolationError("Path traversal '..' is blocked by security policy")

        try:
            resolved = Path(raw).resolve(strict=True)
        except OSError as exc:
            raise SecurityViolationError(f"STAC path not found or inaccessible: {exc}") from exc

        allowed_roots = [Path(os.path.realpath(d)) for d in self._allowed_local_dirs]
        if not any(resolved == root or root in resolved.parents for root in allowed_roots):
            raise SecurityViolationError(f"Path '{resolved.name}' is outside allowed readonly data directories")

        _check_local_file_header(resolved)
        if resolved.stat().st_size > 5_000_000:
            raise SecurityViolationError("STAC JSON file exceeds 5 MB safety limit")
        return resolved

    @staticmethod
    def _pick_stac_asset(
        assets: Dict[str, Any],
        asset_key: Optional[str],
        stac_ref: str,
    ) -> tuple[str, Dict[str, Any]]:
        if not isinstance(assets, dict) or not assets:
            raise SpatialValidationError(f"STAC item '{stac_ref}' defines no assets")
        if asset_key is not None:
            if asset_key not in assets or not isinstance(assets[asset_key], dict):
                raise SpatialValidationError(
                    f"Asset key '{asset_key}' not found in STAC item '{stac_ref}'. "
                    f"Available assets: {list(assets.keys())}"
                )
            return asset_key, assets[asset_key]
        for key, asset_obj in assets.items():
            if not isinstance(asset_obj, dict):
                continue
            roles = asset_obj.get("roles") or []
            media = str(asset_obj.get("type", "")).lower()
            href = str(asset_obj.get("href", "")).lower()
            if "data" in roles or "geotiff" in media or href.endswith((".tif", ".tiff", ".zarr")):
                return key, asset_obj
        first_key = next(iter(assets.keys()))
        first_obj = assets[first_key]
        if not isinstance(first_obj, dict):
            raise SpatialValidationError(f"STAC item '{stac_ref}' has invalid asset '{first_key}'")
        return first_key, first_obj

    @staticmethod
    def _summarize_stac_assets(assets: Dict[str, Any]) -> Dict[str, Any]:
        summary: Dict[str, Any] = {}
        for key, obj in assets.items():
            if not isinstance(obj, dict):
                continue
            summary[key] = {
                "type": obj.get("type"),
                "roles": obj.get("roles") or [],
                "bands": [b.get("name") for b in (obj.get("bands") or []) if isinstance(b, dict) and b.get("name")],
            }
        return summary

    def _resolve_href(self, href: str, base_dir: Path) -> str:
        raw_href = (href or "").strip()
        if not raw_href:
            raise SpatialValidationError("Selected STAC asset has an empty 'href'")
        lower = raw_href.lower()
        if lower.startswith(("https://", "http://", "/vsicurl/")) or any(
            lower.startswith(prefix) for prefix in DANGEROUS_PREFIXES
        ):
            return self._validate_uri(raw_href)
        candidate = Path(raw_href)
        if ".." in candidate.parts:
            raise SecurityViolationError("Path traversal '..' is blocked by security policy")
        target = candidate if candidate.is_absolute() else (base_dir / candidate)
        return self._validate_uri(str(target))

    def _find_stac_item_by_id(self, item_id: str) -> tuple[Dict[str, Any], Path]:
        if self.catalog is None:
            raise SpatialValidationError(f"Unknown STAC item 'stac:{item_id}' (no layers catalog configured)")
        for lcfg in self.catalog.list_layers():
            if lcfg.backend != "stac_catalog":
                continue
            stac_path = self._validate_local_stac_json(lcfg.uri_or_table)
            try:
                data = json.loads(stac_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise SpatialValidationError(f"Failed to parse STAC JSON '{stac_path.name}': {exc}") from exc
            for feat in data.get("features", []) or []:
                if isinstance(feat, dict) and str(feat.get("id", "")) == item_id:
                    return feat, stac_path
        raise SpatialValidationError(f"Unknown STAC item 'stac:{item_id}' in configured stac_catalog layers")

    def _resolve_stac_feature(
        self,
        feat: Dict[str, Any],
        stac_path: Path,
        asset_key: Optional[str],
    ) -> Dict[str, Any]:
        item_id = str(feat.get("id", stac_path.stem))
        assets = feat.get("assets") or {}
        chosen_key, asset_obj = self._pick_stac_asset(assets, asset_key, f"stac:{item_id}")
        safe_uri = self._resolve_href(str(asset_obj.get("href", "")), stac_path.parent)
        return {
            "kind": "raster",
            "safe_uri": safe_uri,
            "stac_item_id": f"stac:{item_id}",
            "asset_key": chosen_key,
            "available_assets": self._summarize_stac_assets(assets),
        }

    def _resolve_asset_target(
        self,
        asset_uri: str,
        asset_key: Optional[str] = None,
        allow_collection: bool = False,
    ) -> Dict[str, Any]:
        if not asset_uri or not isinstance(asset_uri, str) or not asset_uri.strip():
            return {"kind": "raster", "safe_uri": self._validate_uri(asset_uri)}

        raw = asset_uri.strip()
        resolved_layer_id: Optional[str] = None

        if self.catalog is not None and raw in self.catalog.list_layer_ids():
            lcfg = self.catalog.get_layer(raw)
            if lcfg.backend == "cog":
                return {
                    "kind": "raster",
                    "safe_uri": self._validate_uri(lcfg.uri_or_table),
                    "resolved_layer_id": lcfg.layer_id,
                }
            if lcfg.backend == "stac_catalog":
                resolved_layer_id = lcfg.layer_id
                raw = lcfg.uri_or_table
            else:
                raise SpatialValidationError(
                    f"Layer '{raw}' has backend '{lcfg.backend}', which is not a raster or STAC layer."
                )

        if raw.startswith("stac:"):
            item_id = raw[len("stac:") :].strip()
            if not item_id:
                raise SpatialValidationError("STAC reference 'stac:' requires a non-empty item ID")
            feat, stac_path = self._find_stac_item_by_id(item_id)
            return self._resolve_stac_feature(feat, stac_path, asset_key)

        if raw.lower().endswith(".json") and not raw.lower().startswith(("http://", "https://", "/vsicurl/")):
            stac_path = self._validate_local_stac_json(raw)
            try:
                data = json.loads(stac_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise SpatialValidationError(f"Failed to parse STAC JSON '{stac_path.name}': {exc}") from exc

            if not isinstance(data, dict):
                raise SpatialValidationError(f"STAC JSON '{stac_path.name}' must be a JSON object")

            if data.get("type") == "Feature" and isinstance(data.get("assets"), dict):
                return self._resolve_stac_feature(data, stac_path, asset_key)

            if data.get("type") == "FeatureCollection" and isinstance(data.get("features"), list):
                features = [f for f in data["features"] if isinstance(f, dict)]
                if not features:
                    raise SpatialValidationError(f"STAC catalog '{stac_path.name}' contains no features")
                if allow_collection and asset_key is None:
                    return {
                        "kind": "stac_collection",
                        "stac_path": stac_path,
                        "data": data,
                        "resolved_layer_id": resolved_layer_id,
                    }
                if asset_key is not None:
                    matches = [f for f in features if asset_key in (f.get("assets") or {})]
                    if len(matches) == 1:
                        return self._resolve_stac_feature(matches[0], stac_path, asset_key)
                if len(features) == 1:
                    return self._resolve_stac_feature(features[0], stac_path, asset_key)
                item_ids = [f"stac:{f.get('id', '')}" for f in features]
                raise SpatialValidationError(
                    f"STAC catalog '{stac_path.name}' has {len(features)} items; pass one of {item_ids} as asset_uri"
                )

            raise SpatialValidationError(f"JSON file '{stac_path.name}' is not a valid STAC Item or FeatureCollection")

        return {"kind": "raster", "safe_uri": self._validate_uri(raw)}

    def inspect_stac_cog(
        self,
        asset_uri: str,
        bands: Optional[List[int]] = None,
        asset_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        target = self._resolve_asset_target(asset_uri, asset_key=asset_key, allow_collection=True)
        if target["kind"] == "stac_collection":
            stac_path = target["stac_path"]
            data = target["data"]
            items = []
            for feat in data.get("features", []):
                if not isinstance(feat, dict):
                    continue
                props = feat.get("properties") or {}
                assets = feat.get("assets") or {}
                items.append(
                    {
                        "stac_id": f"stac:{feat.get('id', '')}",
                        "bbox_wgs84": feat.get("bbox"),
                        "asset_keys": list(assets.keys()) if isinstance(assets, dict) else [],
                        "datetime": props.get("datetime"),
                        "vertical_datum": props.get("vertical_datum"),
                    }
                )
            res: Dict[str, Any] = {
                "asset_uri": str(stac_path),
                "driver": "STAC",
                "stac_version": data.get("stac_version", "1.1.0"),
                "item_count": len(items),
                "items": items,
                "pixels_downloaded": 0,
            }
            if target.get("resolved_layer_id"):
                res["layer_id"] = target["resolved_layer_id"]
            return res

        safe_uri = target["safe_uri"]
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
                res = {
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
                if target.get("resolved_layer_id"):
                    res["layer_id"] = target["resolved_layer_id"]
                if target.get("stac_item_id"):
                    res["stac_item_id"] = target["stac_item_id"]
                    res["asset_key"] = target["asset_key"]
                    res["available_assets"] = target["available_assets"]
                return res

    def zonal_stats_h3(
        self,
        asset_uri: str,
        aoi_geojson: Dict[str, Any],
        band: int = 1,
        h3_res: int = 10,
        stats: Optional[List[str]] = None,
        apply_quality_mask: bool = True,
        asset_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        target = self._resolve_asset_target(asset_uri, asset_key=asset_key, allow_collection=False)
        safe_uri = target["safe_uri"]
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

                geom_native = _reproject_geom(geom, fwd) if fwd else geom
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

                clipped_wgs = _reproject_geom(clipped_native, inv) if inv else clipped_native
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
                            cell_poly = _reproject_geom(cell_poly, fwd)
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
                if target.get("resolved_layer_id"):
                    res["layer_id"] = target["resolved_layer_id"]
                if target.get("stac_item_id"):
                    res["stac_item_id"] = target["stac_item_id"]
                    res["asset_key"] = target["asset_key"]
                res["token_estimate"] = estimate_tokens(res)
                return res
