"""Sandboxed DuckDB 2.0 Lakehouse & Operational fallback spatial engine."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

import duckdb
import h3
import numpy as np
from shapely import wkb
from shapely.geometry import box

from geo_mcp.config import GeoMCPSettings
from geo_mcp.engines.handle_store import HandleStore
from geo_mcp.engines.spatial_math import (
    SpatialValidationError,
    apply_spatial_k_anonymity,
    check_polyfill_circuit_breaker,
    compress_geometry_geojson,
    geodesic_area_km2,
    geodesic_distance_m,
    h3_uint64_to_hex,
    polyfill_conservative_overlap,
    select_h3_resolution,
    validate_and_repair_geojson,
)
from geo_mcp.middleware.payload_guard import estimate_tokens
from geo_mcp.models import BBoxWGS84, LayerCatalogItem
from geo_mcp.security.duckdb_sandbox import DuckDBSandbox, assert_safe_sql_template


class DuckDBEngine:
    """Thread-safe locked DuckDB 2.0 spatial query engine."""

    def __init__(self, settings: GeoMCPSettings, handle_store: HandleStore) -> None:
        self.settings = settings
        self.handle_store = handle_store
        self._lock = threading.Lock()
        self._sandbox = DuckDBSandbox(
            db_path=settings.duckdb_path,
            allowed_dirs=[settings.readonly_data_dir],
            spill_dir=settings.spill_dir,
            extension_dir=settings.duckdb_extension_dir,
        )
        self._con: Optional[duckdb.DuckDBPyConnection] = None

    def get_connection(self) -> duckdb.DuckDBPyConnection:
        if self._con is None:
            self._con = self._sandbox.connect_locked()
        return self._con

    def close(self) -> None:
        if self._con is not None:
            self._con.close()
            self._con = None

    def explain_plan(self, sql: str, params: Optional[List[Any]] = None) -> str:
        assert_safe_sql_template(sql)
        with self._lock:
            con = self.get_connection()
            rows = con.execute(f"EXPLAIN {sql}", params or []).fetchall()
            return "\n".join(str(r[1]) for r in rows)

    def discover_layers(
        self,
        keyword: Optional[str] = None,
        bbox: Optional[BBoxWGS84] = None,
        source_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            con = self.get_connection()
            ps_cnt = con.execute("SELECT COUNT(*) FROM insar_ps_points").fetchone()[0]
            asset_cnt = con.execute("SELECT COUNT(*) FROM infrastructure_assets").fetchone()[0]
            zone_cnt = con.execute("SELECT COUNT(*) FROM monitoring_zones").fetchone()[0]

        data_dir = self.settings.readonly_data_dir
        catalog: List[LayerCatalogItem] = [
            LayerCatalogItem(
                layer_id="infrastructure_assets",
                title="Beijing Chaoyang-Tongzhou Infrastructure Assets",
                source_type="vector",
                engine="postgis_or_duckdb",
                crs="EPSG:4326",
                crs_epoch="CGCS2000 (ITRF97@2000.0)",
                vertical_datum="1985 National Height Datum (Qingdao)",
                row_count=int(asset_cnt),
                recommended_h3_res=9,
                bbox_wgs84=[116.35, 39.80, 116.75, 40.05],
                fields=["asset_id", "name", "asset_type", "risk_level", "design_limit_mm_yr", "latest_velocity_mm_yr", "elevation_m"],
                uri_or_table="infrastructure_assets",
            ),
            LayerCatalogItem(
                layer_id="monitoring_zones",
                title="InSAR Urban Subsidence Monitoring Zones",
                source_type="vector",
                engine="postgis_or_duckdb",
                crs="EPSG:4326",
                crs_epoch="CGCS2000 (ITRF97@2000.0)",
                vertical_datum="1985 National Height Datum (Qingdao)",
                row_count=int(zone_cnt),
                recommended_h3_res=8,
                bbox_wgs84=[116.35, 39.80, 116.75, 40.05],
                fields=["zone_id", "zone_name", "district"],
                uri_or_table="monitoring_zones",
            ),
            LayerCatalogItem(
                layer_id="insar_ps_points",
                title="Sentinel-1 IW InSAR PS/DS Velocity Points (2026-10)",
                source_type="lakehouse",
                engine="duckdb_geoparquet",
                crs="EPSG:4326",
                crs_epoch="CGCS2000 (ITRF97@2000.0)",
                vertical_datum="1985 National Height Datum (Qingdao)",
                row_count=int(ps_cnt),
                recommended_h3_res=9,
                bbox_wgs84=[116.35, 39.80, 116.75, 40.05],
                fields=["point_id", "velocity_mm_yr", "coherence", "elevation_m", "observed_month", "h3_r7", "h3_r9", "h3_r11"],
                uri_or_table=str(data_dir / "insar_ps_points.parquet"),
            ),
            LayerCatalogItem(
                layer_id="insar_velocity_cog",
                title="Sentinel-1 IW InSAR LOS Velocity COG + SCL Quality Mask",
                source_type="raster",
                engine="gdal_rasterio",
                crs="EPSG:4326",
                crs_epoch="CGCS2000 (ITRF97@2000.0)",
                vertical_datum="LOS_RELATIVE",
                recommended_h3_res=10,
                bbox_wgs84=[116.35, 39.80, 116.75, 40.05],
                fields=["band_1:los_velocity_mm_yr", "band_2:scl_quality_mask"],
                uri_or_table=str(data_dir / "insar_velocity_cog.tif"),
            ),
            LayerCatalogItem(
                layer_id="dem_egm2008_cog",
                title="Regional DEM COG (1985 National Height Datum / EGM2008)",
                source_type="raster",
                engine="gdal_rasterio",
                crs="EPSG:4326",
                crs_epoch="CGCS2000 (ITRF97@2000.0)",
                vertical_datum="1985 National Height Datum (Qingdao)",
                recommended_h3_res=10,
                bbox_wgs84=[116.35, 39.80, 116.75, 40.05],
                fields=["band_1:elevation_m"],
                uri_or_table=str(data_dir / "dem_egm2008_cog.tif"),
            ),
        ]

        stac_path = data_dir / "stac_catalog.json"
        if stac_path.exists():
            stac_data = json.loads(stac_path.read_text(encoding="utf-8"))
            for feat in stac_data.get("features", []):
                assets = feat.get("assets", {})
                first_asset = next(iter(assets.values()), {})
                catalog.append(
                    LayerCatalogItem(
                        layer_id=f"stac:{feat['id']}",
                        title=f"STAC Item {feat['id']}",
                        source_type="stac",
                        engine="gdal_stac_cog",
                        crs="EPSG:4326",
                        crs_epoch=feat["properties"].get("crs_epoch", "CGCS2000 (ITRF97@2000.0)"),
                        vertical_datum=feat["properties"].get("vertical_datum"),
                        recommended_h3_res=10,
                        bbox_wgs84=feat["bbox"],
                        fields=[b["name"] for b in first_asset.get("bands", [])],
                        uri_or_table=first_asset.get("href", ""),
                    )
                )

        filtered = []
        kw = keyword.lower().strip() if keyword else None
        for item in catalog:
            if source_type and item.source_type != source_type:
                continue
            if kw and kw not in item.layer_id.lower() and kw not in item.title.lower() and not any(kw in f.lower() for f in item.fields):
                continue
            if bbox:
                ib = item.bbox_wgs84
                if ib[2] < bbox.min_lon or ib[0] > bbox.max_lon or ib[3] < bbox.min_lat or ib[1] > bbox.max_lat:
                    continue
            filtered.append(item.model_dump())

        return {
            "layers": filtered,
            "total_matched": len(filtered),
            "ttlMs": 300_000,
            "cacheScope": "public",
            "notes": [
                "All coordinates are EPSG:4326 (lon, lat) in CGCS2000 (ITRF97@2000.0); do not mix with GCJ-02/BD-09.",
                "Elevation values carry explicit vertical_datum metadata (1985 National Height Datum vs LOS_RELATIVE).",
            ],
        }

    def query_nearby(
        self,
        layer: str,
        lon: float,
        lat: float,
        radius_m: float,
        limit: int = 20,
        include_geometry: bool = False,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if layer not in {"infrastructure_assets", "insar_ps_points"}:
            raise SpatialValidationError(
                f"Layer '{layer}' does not support point-radius nearby query. Use 'infrastructure_assets' or 'insar_ps_points'."
            )

        # Conservative degree envelope pre-filter (~1 deg lat = 111.32 km)
        d_lat = (radius_m / 111_000.0) * 1.15
        cos_lat = max(0.2, abs(np.cos(np.radians(lat))))
        d_lon = (radius_m / (111_000.0 * cos_lat)) * 1.15

        if layer == "infrastructure_assets":
            sql = """
                SELECT asset_id, name, asset_type, risk_level, latest_velocity_mm_yr, elevation_m, vertical_datum, lon, lat
                FROM infrastructure_assets
                WHERE lon BETWEEN ? AND ?
                  AND lat BETWEEN ? AND ?
                  AND (? IS NULL OR tenant_id = ?)
            """
        else:
            sql = """
                SELECT point_id, NULL AS name, 'insar_ps_point' AS asset_type,
                       CASE WHEN velocity_mm_yr <= -25 THEN 'critical'
                            WHEN velocity_mm_yr <= -15 THEN 'warning' ELSE 'normal' END AS risk_level,
                       velocity_mm_yr, elevation_m, vertical_datum, lon, lat
                FROM insar_ps_points
                WHERE lon BETWEEN ? AND ?
                  AND lat BETWEEN ? AND ?
                  AND (? IS NULL OR tenant_id = ?)
            """

        assert_safe_sql_template(sql)
        params = [lon - d_lon, lon + d_lon, lat - d_lat, lat + d_lat, tenant_id, tenant_id]
        with self._lock:
            rows = self.get_connection().execute(sql, params).fetchall()

        matched = []
        for r in rows:
            dist = geodesic_distance_m(lon, lat, float(r[7]), float(r[8]))
            if dist <= radius_m:
                item: Dict[str, Any] = {
                    "id": r[0],
                    "name": r[1],
                    "asset_type": r[2],
                    "risk_level": r[3],
                    "distance_m": round(dist, 2),
                    "velocity_mm_yr": round(float(r[4]), 2) if r[4] is not None else None,
                    "elevation_m": round(float(r[5]), 2) if r[5] is not None else None,
                    "vertical_datum": r[6],
                    "lon": round(float(r[7]), 5),
                    "lat": round(float(r[8]), 5),
                }
                if include_geometry:
                    item["geometry"] = {
                        "type": "Point",
                        "coordinates": [round(float(r[7]), 5), round(float(r[8]), 5)],
                    }
                matched.append(item)

        matched.sort(key=lambda x: x["distance_m"])
        matched = matched[:limit]
        tier = "Tier-2 (5-dec Geometry)" if include_geometry else "Tier-1 (Attribute+Distance)"
        result = {
            "layer": layer,
            "engine": "duckdb_locked",
            "crs": "EPSG:4326",
            "crs_epoch": "CGCS2000 (ITRF97@2000.0)",
            "vertical_datum": "1985 National Height Datum (Qingdao)",
            "query_center": {"lon": round(lon, 5), "lat": round(lat, 5)},
            "radius_m": radius_m,
            "count": len(matched),
            "payload_tier": tier,
            "features": matched,
        }
        result["token_estimate"] = estimate_tokens(result)
        return result

    def spatial_summary(
        self,
        layer: str,
        aoi_geojson: Dict[str, Any],
        group_by_fields: Optional[List[str]] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if layer not in {"infrastructure_assets", "insar_ps_points", "monitoring_zones"}:
            raise SpatialValidationError(f"Unknown vector layer '{layer}'")

        geom, warnings = validate_and_repair_geojson(aoi_geojson, max_vertices=self.settings.max_aoi_vertices)
        aoi_area_km2 = round(geodesic_area_km2(geom), 4)
        minx, miny, maxx, maxy = [round(v, 5) for v in geom.bounds]
        wkt_str = geom.wkt

        if layer == "monitoring_zones":
            sql = """
                SELECT zone_id, zone_name, district, ST_AsWKB(geom) AS geom_wkb
                FROM monitoring_zones
                WHERE ST_Intersects(geom, ST_GeomFromText(?))
                  AND (? IS NULL OR tenant_id = ?)
            """
            assert_safe_sql_template(sql)
            with self._lock:
                rows = self.get_connection().execute(sql, [wkt_str, tenant_id, tenant_id]).fetchall()

            records = []
            district_counts: Dict[str, int] = {}
            for r in rows:
                g = wkb.loads(bytes(r[3]))
                district_counts[r[2]] = district_counts.get(r[2], 0) + 1
                records.append(
                    {
                        "zone_id": r[0],
                        "zone_name": r[1],
                        "district": r[2],
                        "area_km2": round(geodesic_area_km2(g), 4),
                        "geometry": compress_geometry_geojson(g, decimals=5, simplify_tolerance=0.0001),
                    }
                )
            groups = [{"district": k, "count": v} for k, v in sorted(district_counts.items())]
            handle_id = self.handle_store.create_handle(records, owner_tenant=tenant_id) if records else None
            res = {
                "layer": layer,
                "engine": "duckdb_locked",
                "aoi_area_km2": aoi_area_km2,
                "aoi_bbox": [minx, miny, maxx, maxy],
                "total_matched": len(records),
                "groups": groups,
                "result_handle": f"geo://results/{handle_id}" if handle_id else None,
                "payload_tier": "Tier-4 (Summary + Handle)",
                "warnings": warnings,
            }
            res["token_estimate"] = estimate_tokens(res)
            return res

        # Point layers (infrastructure_assets / insar_ps_points) with Hilbert bbox pruning
        parquet_path = (
            self.settings.readonly_data_dir / "insar_ps_points.parquet"
            if layer == "insar_ps_points"
            else self.settings.readonly_data_dir / "infrastructure_assets.parquet"
        )
        allowed_groups = {"asset_type", "risk_level", "observed_month"}
        grp_col = None
        if group_by_fields:
            for g in group_by_fields:
                if g in allowed_groups:
                    grp_col = g
                    break

        if layer == "insar_ps_points":
            grp_expr = grp_col if grp_col in {"observed_month"} else "'all'"
            sql = f"""
                SELECT
                    {grp_expr} AS grp,
                    COUNT(*) AS cnt,
                    ROUND(AVG(velocity_mm_yr), 2) AS mean_vel,
                    ROUND(MIN(velocity_mm_yr), 2) AS min_vel,
                    ROUND(QUANTILE_CONT(velocity_mm_yr, 0.10), 2) AS p90_subsidence
                FROM read_parquet('{parquet_path}')
                WHERE bbox.xmin <= ? AND bbox.xmax >= ?
                  AND bbox.ymin <= ? AND bbox.ymax >= ?
                  AND ST_Intersects(geom, ST_GeomFromText(?))
                  AND (? IS NULL OR tenant_id = ?)
                GROUP BY 1
                ORDER BY cnt DESC
            """
            rec_sql = f"""
                SELECT point_id, lon, lat, velocity_mm_yr, coherence, elevation_m, vertical_datum
                FROM read_parquet('{parquet_path}')
                WHERE bbox.xmin <= ? AND bbox.xmax >= ?
                  AND bbox.ymin <= ? AND bbox.ymax >= ?
                  AND ST_Intersects(geom, ST_GeomFromText(?))
                  AND (? IS NULL OR tenant_id = ?)
                ORDER BY velocity_mm_yr ASC
                LIMIT 500
            """
        else:
            grp_expr = grp_col if grp_col in {"asset_type", "risk_level"} else "risk_level"
            sql = f"""
                SELECT
                    {grp_expr} AS grp,
                    COUNT(*) AS cnt,
                    ROUND(AVG(latest_velocity_mm_yr), 2) AS mean_vel,
                    ROUND(MIN(latest_velocity_mm_yr), 2) AS min_vel,
                    ROUND(QUANTILE_CONT(latest_velocity_mm_yr, 0.10), 2) AS p90_subsidence
                FROM read_parquet('{parquet_path}')
                WHERE bbox.xmin <= ? AND bbox.xmax >= ?
                  AND bbox.ymin <= ? AND bbox.ymax >= ?
                  AND ST_Intersects(geom, ST_GeomFromText(?))
                  AND (? IS NULL OR tenant_id = ?)
                GROUP BY 1
                ORDER BY cnt DESC
            """
            rec_sql = f"""
                SELECT asset_id, name, asset_type, risk_level, lon, lat, latest_velocity_mm_yr, elevation_m, vertical_datum
                FROM read_parquet('{parquet_path}')
                WHERE bbox.xmin <= ? AND bbox.xmax >= ?
                  AND bbox.ymin <= ? AND bbox.ymax >= ?
                  AND ST_Intersects(geom, ST_GeomFromText(?))
                  AND (? IS NULL OR tenant_id = ?)
                ORDER BY latest_velocity_mm_yr ASC
                LIMIT 500
            """

        assert_safe_sql_template(sql)
        assert_safe_sql_template(rec_sql)
        params = [maxx, minx, maxy, miny, wkt_str, tenant_id, tenant_id]
        with self._lock:
            con = self.get_connection()
            grp_rows = con.execute(sql, params).fetchall()
            sample_rows = con.execute(rec_sql, params).fetchall()

        groups = [
            {
                "group": r[0],
                "count": int(r[1]),
                "mean_velocity_mm_yr": float(r[2]) if r[2] is not None else None,
                "min_velocity_mm_yr": float(r[3]) if r[3] is not None else None,
                "p90_subsidence_mm_yr": float(r[4]) if r[4] is not None else None,
            }
            for r in grp_rows
        ]
        total_matched = sum(g["count"] for g in groups)

        handle_records = []
        for sr in sample_rows:
            if layer == "insar_ps_points":
                handle_records.append(
                    {
                        "point_id": sr[0],
                        "lon": round(float(sr[1]), 5),
                        "lat": round(float(sr[2]), 5),
                        "velocity_mm_yr": float(sr[3]),
                        "coherence": float(sr[4]),
                        "elevation_m": float(sr[5]),
                        "vertical_datum": sr[6],
                    }
                )
            else:
                handle_records.append(
                    {
                        "asset_id": sr[0],
                        "name": sr[1],
                        "asset_type": sr[2],
                        "risk_level": sr[3],
                        "lon": round(float(sr[4]), 5),
                        "lat": round(float(sr[5]), 5),
                        "latest_velocity_mm_yr": float(sr[6]),
                        "elevation_m": float(sr[7]),
                        "vertical_datum": sr[8],
                    }
                )

        handle_id = self.handle_store.create_handle(handle_records, owner_tenant=tenant_id) if handle_records else None
        res = {
            "layer": layer,
            "engine": "duckdb_geoparquet_hilbert",
            "aoi_area_km2": aoi_area_km2,
            "aoi_bbox": [minx, miny, maxx, maxy],
            "total_matched": total_matched,
            "groups": groups,
            "result_handle": f"geo://results/{handle_id}" if handle_id else None,
            "payload_tier": "Tier-4 (Summary + Handle)",
            "warnings": warnings,
        }
        res["token_estimate"] = estimate_tokens(res)
        return res

    def h3_aggregate_region(
        self,
        dataset: str = "insar_ps_points",
        bbox: Optional[BBoxWGS84] = None,
        aoi_geojson: Optional[Dict[str, Any]] = None,
        h3_res: Any = "auto",
        min_k: Optional[int] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if dataset != "insar_ps_points":
            raise SpatialValidationError("h3_aggregate_region currently supports dataset='insar_ps_points'")

        warnings: List[str] = []
        if aoi_geojson is not None:
            geom, w = validate_and_repair_geojson(aoi_geojson, max_vertices=self.settings.max_aoi_vertices)
            warnings.extend(w)
        elif bbox is not None:
            geom = box(bbox.min_lon, bbox.min_lat, bbox.max_lon, bbox.max_lat)
        else:
            raise SpatialValidationError("Provide either bbox_wgs84 or aoi_geojson")

        area_km2 = geodesic_area_km2(geom)
        if h3_res == "auto" or h3_res is None:
            resolved_res = select_h3_resolution(area_km2)
        else:
            resolved_res = int(h3_res)
            if not (3 <= resolved_res <= 12):
                raise SpatialValidationError("h3_res must be between 3 and 12 (or 'auto')")

        check_polyfill_circuit_breaker(area_km2, resolved_res, max_cells=self.settings.max_polyfill_cells)
        k_thresh = self.settings.default_min_k if min_k is None else int(min_k)

        minx, miny, maxx, maxy = geom.bounds
        wkt_str = geom.wkt
        parquet_path = self.settings.readonly_data_dir / "insar_ps_points.parquet"

        # Use UBIGINT precomputed H3 columns + native DuckDB h3_cell_to_parent when available
        if resolved_res in {7, 9, 11}:
            h3_expr = f"h3_r{resolved_res}"
        elif self._sandbox.has_h3_ext and resolved_res < 7:
            h3_expr = f"h3_cell_to_parent(h3_r7, {resolved_res})"
        elif self._sandbox.has_h3_ext and resolved_res < 9:
            h3_expr = f"h3_cell_to_parent(h3_r9, {resolved_res})"
        elif self._sandbox.has_h3_ext and resolved_res < 11:
            h3_expr = f"h3_cell_to_parent(h3_r11, {resolved_res})"
        else:
            h3_expr = "h3_r9"
            if resolved_res not in {7, 9, 11}:
                # Compute parent in Python after grouping on h3_r11 if needed
                h3_expr = "h3_r11" if resolved_res > 9 else "h3_r9"

        sql = f"""
            SELECT
                {h3_expr} AS h3_uint,
                COUNT(*) AS cnt,
                ROUND(AVG(velocity_mm_yr), 2) AS mean_vel,
                ROUND(MIN(velocity_mm_yr), 2) AS min_vel,
                ROUND(QUANTILE_CONT(velocity_mm_yr, 0.10), 2) AS p90_sub
            FROM read_parquet('{parquet_path}')
            WHERE bbox.xmin <= ? AND bbox.xmax >= ?
              AND bbox.ymin <= ? AND bbox.ymax >= ?
              AND ST_Intersects(geom, ST_GeomFromText(?))
              AND (? IS NULL OR tenant_id = ?)
            GROUP BY 1
        """
        assert_safe_sql_template(sql)
        params = [maxx, minx, maxy, miny, wkt_str, tenant_id, tenant_id]
        with self._lock:
            rows = self.get_connection().execute(sql, params).fetchall()

        # If target resolution wasn't directly materialized/parented in SQL, roll up cleanly
        agg: Dict[str, List[tuple]] = {}
        for r in rows:
            hex_id = h3_uint64_to_hex(int(r[0]))
            if h3.get_resolution(hex_id) != resolved_res:
                hex_id = h3.cell_to_parent(hex_id, resolved_res)
            agg.setdefault(hex_id, []).append(r)

        raw_cells: List[Dict[str, Any]] = []
        for hex_id, items in agg.items():
            total_cnt = sum(int(x[1]) for x in items)
            mean_v = sum(float(x[2]) * int(x[1]) for x in items) / total_cnt
            min_v = min(float(x[3]) for x in items)
            p90_v = min(float(x[4]) for x in items)
            cell_area = float(h3.cell_area(hex_id, unit="km^2"))
            raw_cells.append(
                {
                    "h3": hex_id,
                    "count": total_cnt,
                    "area_km2": round(cell_area, 5),
                    "density_per_km2": round(total_cnt / cell_area, 2) if cell_area > 0 else 0.0,
                    "mean_velocity_mm_yr": round(mean_v, 2),
                    "min_velocity_mm_yr": round(min_v, 2),
                    "p90_subsidence_mm_yr": round(p90_v, 2),
                }
            )

        # Enforce spatial k-anonymity
        kept_cells, suppressed = apply_spatial_k_anonymity(raw_cells, min_k=k_thresh)
        # Sort by most severe subsidence (lowest mean_velocity_mm_yr)
        kept_cells.sort(key=lambda c: c["mean_velocity_mm_yr"])

        # Keep response compact (<= 350 cells)
        if len(kept_cells) > 350:
            kept_cells = kept_cells[:350]
            warnings.append("Result truncated to top 350 highest-subsidence H3 cells.")

        warnings.append(
            "H3 Aperture-7 parent/child nesting is approximate (~19.1 deg rotation) and hex area varies globally; use density_per_km2 for cross-region comparison."
        )
        res = {
            "dataset": dataset,
            "engine": "duckdb_h3_ubigint",
            "h3_res": resolved_res,
            "min_k": k_thresh,
            "suppressed_cells": suppressed,
            "returned_cells": len(kept_cells),
            "cells": kept_cells,
            "payload_tier": "Tier-3 (H3 Hexagon Summary)",
            "warnings": warnings,
        }
        res["token_estimate"] = estimate_tokens(res)
        return res
