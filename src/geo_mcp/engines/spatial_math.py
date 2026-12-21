"""Geodesic math, GeoJSON validation/repair, 5-decimal compression, and H3 safety helpers."""

from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Tuple

import h3
from pyproj import Geod
from shapely import make_valid
from shapely.geometry import GeometryCollection, MultiPolygon, Polygon, mapping, shape
from shapely.geometry.base import BaseGeometry

_WGS84_GEOD = Geod(ellps="WGS84")


class SpatialValidationError(ValueError):
    """Raised when geometry, AOI size, or H3 resolution violates safety/accuracy guardrails."""


def geodesic_area_km2(geom: BaseGeometry) -> float:
    """Compute exact WGS84 ellipsoidal area in km^2 (never EPSG:3857)."""
    if geom.is_empty:
        return 0.0
    area_m2, _ = _WGS84_GEOD.geometry_area_perimeter(geom)
    return abs(area_m2) / 1_000_000.0


def geodesic_distance_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """Compute exact WGS84 ellipsoidal distance in meters."""
    _, _, dist_m = _WGS84_GEOD.inv(lon1, lat1, lon2, lat2)
    return float(dist_m)


def count_vertices(geom: BaseGeometry) -> int:
    if geom.is_empty:
        return 0
    if isinstance(geom, Polygon):
        n = len(geom.exterior.coords)
        for interior in geom.interiors:
            n += len(interior.coords)
        return n
    if isinstance(geom, (MultiPolygon, GeometryCollection)):
        return sum(count_vertices(g) for g in geom.geoms)
    if hasattr(geom, "coords"):
        return len(geom.coords)
    return 0


def validate_and_repair_geojson(
    geojson_dict: Dict[str, Any],
    max_vertices: int = 2000,
) -> Tuple[BaseGeometry, List[str]]:
    """Validate GeoJSON Polygon/MultiPolygon, repair invalid rings, and reject antipodal edges."""
    warnings: List[str] = []
    if not isinstance(geojson_dict, dict):
        raise SpatialValidationError("aoi_geojson must be a GeoJSON object")

    gtype = geojson_dict.get("type")
    if gtype == "Feature":
        geojson_dict = geojson_dict.get("geometry") or {}
        gtype = geojson_dict.get("type")

    if gtype not in {"Polygon", "MultiPolygon"}:
        raise SpatialValidationError(
            f"Unsupported AOI geometry type '{gtype}'; expected Polygon or MultiPolygon"
        )

    try:
        geom = shape(geojson_dict)
    except Exception as exc:
        raise SpatialValidationError(f"Invalid GeoJSON geometry: {exc}") from exc

    if geom.is_empty:
        raise SpatialValidationError("AOI geometry is empty")

    n_verts = count_vertices(geom)
    if n_verts > max_vertices:
        raise SpatialValidationError(
            f"AOI has {n_verts} vertices, exceeding max_aoi_vertices={max_vertices}. "
            "Simplify the AOI or pass a bounding box."
        )

    minx, miny, maxx, maxy = geom.bounds
    if minx < -180.0 or maxx > 180.0 or miny < -90.0 or maxy > 90.0:
        raise SpatialValidationError(
            f"AOI coordinates out of WGS84 bounds: {geom.bounds} (verify lon/lat order)"
        )
    if (maxx - minx) >= 180.0:
        raise SpatialValidationError(
            "AOI spans >= 180 degrees longitude (antipodal edge risk); split across antimeridian"
        )

    if not geom.is_valid:
        geom = make_valid(geom)
        warnings.append("AOI geometry was invalid and repaired via ST_MakeValid/make_valid")

    return geom, warnings


def _round_coords(coords: Any, decimals: int) -> Any:
    if isinstance(coords, (list, tuple)):
        if coords and isinstance(coords[0], (int, float)):
            return [round(float(c), decimals) for c in coords]
        return [_round_coords(c, decimals) for c in coords]
    return coords


def compress_geometry_geojson(
    geom: BaseGeometry,
    decimals: int = 5,
    simplify_tolerance: float = 0.0001,
) -> Dict[str, Any]:
    """Tier-2 compression: topology-preserving simplify + 5-decimal truncation (~1.11m at equator)."""
    simplified = geom.simplify(simplify_tolerance, preserve_topology=True) if simplify_tolerance > 0 else geom
    raw = mapping(simplified)
    return {
        "type": raw["type"],
        "coordinates": _round_coords(raw["coordinates"], decimals),
    }


# Dynamic BBox-to-Res table targeting 50-350 cells (center ~150) per Doc 3.3
_RES_AREA_RANGES: List[Tuple[int, float, float]] = [
    (3, 620_000.0, float("inf")),
    (4, 88_520.0, 620_000.0),
    (5, 12_650.0, 88_520.0),
    (6, 1_806.0, 12_650.0),
    (7, 258.0, 1_806.0),
    (8, 36.9, 258.0),
    (9, 5.27, 36.9),
    (10, 0.75, 5.27),
    (11, 0.11, 0.75),
    (12, 0.0, 0.11),
]


def select_h3_resolution(area_km2: float) -> int:
    """Select H3 resolution (3..12) targeting 50-350 hexagons for the query area."""
    if area_km2 <= 0:
        return 9
    for res, lo, hi in _RES_AREA_RANGES:
        if lo <= area_km2 < hi:
            return res
    return 9


def check_polyfill_circuit_breaker(area_km2: float, res: int, max_cells: int = 50_000) -> int:
    """Estimate H3 cell count before polyfill and raise actionable error if > max_cells."""
    avg_area_km2 = h3.average_hexagon_area(res, unit="km^2")
    est_cells = int(math.ceil(area_km2 / avg_area_km2)) if avg_area_km2 > 0 else max_cells + 1
    if est_cells > max_cells:
        suggested_res = select_h3_resolution(area_km2)
        raise SpatialValidationError(
            f"Polyfill circuit breaker triggered: AOI ({area_km2:.2f} km^2) at h3_res={res} "
            f"would generate ~{est_cells:,} cells (limit: {max_cells:,}). "
            f"Retry with h3_res={suggested_res} or a smaller AOI."
        )
    return est_cells


def _polygon_to_latlng_poly(poly: Polygon) -> h3.LatLngPoly:
    # H3 LatLngPoly strictly expects (lat, lon) tuples!
    outer = [(float(y), float(x)) for x, y in poly.exterior.coords]
    holes = [[(float(y), float(x)) for x, y in ring.coords] for ring in poly.interiors]
    return h3.LatLngPoly(outer, *holes)


def polyfill_conservative_overlap(geom: BaseGeometry, res: int) -> List[str]:
    """Conservative overlapping polyfill (zero false negatives for small/thin geometries)."""
    cells: set[str] = set()
    polys: List[Polygon] = []
    if isinstance(geom, Polygon):
        polys = [geom]
    elif isinstance(geom, MultiPolygon):
        polys = list(geom.geoms)
    elif isinstance(geom, GeometryCollection):
        polys = [g for g in geom.geoms if isinstance(g, Polygon)]

    for poly in polys:
        h3_poly = _polygon_to_latlng_poly(poly)
        try:
            res_cells = h3.polygon_to_cells_experimental(h3_poly, res, contain="overlap")
        except Exception:
            res_cells = h3.polygon_to_cells(h3_poly, res)
        if not res_cells:
            c = poly.representative_point()
            res_cells = [h3.latlng_to_cell(float(c.y), float(c.x), res)]
        cells.update(res_cells)

    return sorted(cells)


def latlon_to_h3_uint64(lat: float, lon: float, res: int) -> int:
    """Enforce explicit (lat, lon) order and return 64-bit unsigned int for storage."""
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
        raise SpatialValidationError(f"Coordinates out of range: lat={lat}, lon={lon}")
    return int(h3.str_to_int(h3.latlng_to_cell(lat, lon, res)))


def h3_uint64_to_hex(val: int) -> str:
    """Serialize UBIGINT H3 index to 15-char hex string at JSON boundary (avoid IEEE-754 >2^53 truncation)."""
    return h3.int_to_str(int(val))


def apply_spatial_k_anonymity(
    rows: Iterable[Dict[str, Any]],
    min_k: int,
    count_key: str = "count",
) -> Tuple[List[Dict[str, Any]], int]:
    """Suppress sparse H3 cells with count < min_k for spatial privacy."""
    kept: List[Dict[str, Any]] = []
    suppressed = 0
    for row in rows:
        if int(row.get(count_key, 0)) < min_k:
            suppressed += 1
        else:
            kept.append(row)
    return kept, suppressed
