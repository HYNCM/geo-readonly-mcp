"""Config-driven Sandboxed DuckDB 2.0 Lakehouse & Operational spatial engine."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import duckdb
import h3
import numpy as np
import shapely
from pyproj import CRS, Transformer
from shapely import wkb
from shapely.geometry import box

from geo_mcp.catalog import LayerConfig, LayersCatalog, load_layers_catalog, validate_layer_filters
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
    select_h3_resolution,
    validate_and_repair_geojson,
)
from geo_mcp.middleware.payload_guard import estimate_tokens
from geo_mcp.models import BBoxWGS84, LayerCatalogItem
from geo_mcp.security.duckdb_sandbox import DuckDBSandbox, assert_safe_sql_template
from geo_mcp.security.ssrf import SecurityViolationError


def _require_tenant_id(tenant_id: Optional[str]) -> str:
    if not tenant_id or not isinstance(tenant_id, str) or not tenant_id.strip():
        raise SecurityViolationError(
            "Missing tenant_id: DuckDB queries fail closed without an explicit tenant context"
        )
    return tenant_id.strip()


def _transform_geometry(geom: Any, transformer: Transformer) -> Any:
    """Transform a Shapely geometry using a pyproj Transformer (handles empty geometries safely)."""
    if geom.is_empty:
        return geom
    return shapely.transform(
        geom,
        lambda coords: np.column_stack(transformer.transform(coords[:, 0], coords[:, 1])) if len(coords) else coords,
    )


def _source_clause(layer_cfg: LayerConfig) -> str:
    if layer_cfg.backend == "geoparquet":
        return f"read_parquet('{layer_cfg.uri_or_table}')"
    if layer_cfg.backend == "duckdb_table":
        return layer_cfg.uri_or_table
    raise SpatialValidationError(
        f"Layer '{layer_cfg.layer_id}' has backend '{layer_cfg.backend}', which is not a DuckDB vector/lakehouse source"
    )


class DuckDBEngine:
    """Thread-safe locked DuckDB 2.0 spatial query engine driven by layers.yaml."""

    def __init__(
        self,
        settings: GeoMCPSettings,
        handle_store: HandleStore,
        catalog: Optional[LayersCatalog] = None,
    ) -> None:
        self.settings = settings
        self.handle_store = handle_store
        self.catalog = catalog or load_layers_catalog(settings.layers_config, settings.readonly_data_dir)
        allowed_dirs: List[Path] = [settings.readonly_data_dir]
        for extra_dir in self.catalog.local_data_dirs({"geoparquet", "stac_catalog"}):
            if extra_dir not in allowed_dirs:
                allowed_dirs.append(extra_dir)
        self._lock = threading.Lock()
        self._columns_cache: Dict[str, Dict[str, str]] = {}
        self._crs_cache: Dict[str, Tuple[Optional[Transformer], Optional[Transformer]]] = {}
        self._sandbox = DuckDBSandbox(
            db_path=settings.duckdb_path,
            allowed_dirs=allowed_dirs,
            spill_dir=settings.spill_dir,
            extension_dir=settings.duckdb_extension_dir,
            allow_memory_fallback=not self.catalog.has_backend("duckdb_table"),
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

    def _layer_columns(self, lcfg: LayerConfig) -> Dict[str, str]:
        """Inspect and cache {column_name: TYPE_UPPER} for a DuckDB/GeoParquet layer."""
        if lcfg.layer_id in self._columns_cache:
            return self._columns_cache[lcfg.layer_id]
        src = _source_clause(lcfg)
        sql = f"DESCRIBE SELECT * FROM {src}"
        assert_safe_sql_template(sql)
        try:
            with self._lock:
                rows = self.get_connection().execute(sql).fetchall()
        except Exception:
            return {}
        cols = {str(r[0]): str(r[1]).upper() for r in rows}
        self._columns_cache[lcfg.layer_id] = cols
        return cols

    def _bbox_filter(self, lcfg: LayerConfig) -> str:
        """Return GeoParquet bbox struct pruning predicate only when a STRUCT bbox column exists."""
        if lcfg.backend != "geoparquet":
            return ""
        cols = self._layer_columns(lcfg)
        bbox_type = cols.get("bbox", "")
        if bbox_type.startswith("STRUCT"):
            return "bbox.xmin <= ? AND bbox.xmax >= ? AND bbox.ymin <= ? AND bbox.ymax >= ? AND "
        return ""

    def _geom_expr(self, lcfg: LayerConfig) -> str:
        """Resolve a DuckDB GEOMETRY expression from geom_column (GEOMETRY or WKB BLOB) or lon/lat."""
        cols = self._layer_columns(lcfg)
        if lcfg.geom_column and (not cols or lcfg.geom_column in cols):
            ctype = cols.get(lcfg.geom_column, "")
            if "BLOB" in ctype and "GEOMETRY" not in ctype:
                return f"ST_GeomFromWKB({lcfg.geom_column})"
            return lcfg.geom_column
        if (
            lcfg.lon_column
            and lcfg.lat_column
            and (not cols or (lcfg.lon_column in cols and lcfg.lat_column in cols))
        ):
            return f"ST_Point({lcfg.lon_column}, {lcfg.lat_column})"
        raise SpatialValidationError(
            f"Layer '{lcfg.layer_id}' has neither geom_column '{lcfg.geom_column}' nor lon/lat columns."
        )

    def _xy_exprs(self, lcfg: LayerConfig) -> Tuple[str, str]:
        """Resolve (lon_expr, lat_expr) from scalar columns or GEOMETRY centroid."""
        cols = self._layer_columns(lcfg)
        if (
            lcfg.lon_column
            and lcfg.lat_column
            and (not cols or (lcfg.lon_column in cols and lcfg.lat_column in cols))
        ):
            return lcfg.lon_column, lcfg.lat_column
        geom_expr = self._geom_expr(lcfg)
        return (
            f"ST_X(ST_Centroid({geom_expr}))",
            f"ST_Y(ST_Centroid({geom_expr}))",
        )

    @staticmethod
    def _tenant_sql(lcfg: LayerConfig, resolved_tenant: str) -> Tuple[str, List[Any]]:
        """Build optional tenant predicate and parameter list."""
        if lcfg.tenant_column:
            return f" AND {lcfg.tenant_column} = ?", [resolved_tenant]
        return "", []

    @staticmethod
    def _filter_sql(lcfg: LayerConfig, filters: Optional[Dict[str, Any]]) -> Tuple[str, List[Any]]:
        """Build parameterized AND predicates from validated attribute filters."""
        validated = validate_layer_filters(lcfg, filters)
        if not validated:
            return "", []
        clauses: List[str] = []
        params: List[Any] = []
        for col, vals in validated:
            if len(vals) == 1:
                clauses.append(f" AND {col} = ?")
                params.append(vals[0])
            else:
                placeholders = ", ".join("?" for _ in vals)
                clauses.append(f" AND {col} IN ({placeholders})")
                params.extend(vals)
        return "".join(clauses), params

    def _crs_transformers(self, lcfg: LayerConfig) -> Tuple[Optional[Transformer], Optional[Transformer]]:
        """Return cached (wgs84_to_layer, layer_to_wgs84) transformers, or (None, None) for EPSG:4326."""
        key = lcfg.crs.strip()
        if key in self._crs_cache:
            return self._crs_cache[key]
        if key.upper() in {"EPSG:4326", "OGC:CRS84", "CRS84"}:
            self._crs_cache[key] = (None, None)
            return (None, None)
        src_crs = CRS.from_user_input(key)
        if src_crs.to_epsg() == 4326:
            self._crs_cache[key] = (None, None)
            return (None, None)
        pair = (
            Transformer.from_crs("EPSG:4326", src_crs, always_xy=True),
            Transformer.from_crs(src_crs, "EPSG:4326", always_xy=True),
        )
        self._crs_cache[key] = pair
        return pair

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
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        catalog_items: List[LayerCatalogItem] = []
        has_tenant_samples = False

        for lcfg in self.catalog.list_layers():
            if lcfg.backend == "stac_catalog":
                stac_path = Path(lcfg.uri_or_table)
                if stac_path.exists():
                    stac_data = json.loads(stac_path.read_text(encoding="utf-8"))
                    for feat in stac_data.get("features", []):
                        assets = feat.get("assets", {})
                        if not isinstance(assets, dict):
                            assets = {}
                        asset_keys = list(assets.keys())
                        preferred_asset = next(
                            (
                                a
                                for a in assets.values()
                                if isinstance(a, dict)
                                and (
                                    "data" in (a.get("roles") or [])
                                    or "geotiff" in str(a.get("type", "")).lower()
                                    or str(a.get("href", "")).lower().endswith((".tif", ".tiff", ".zarr"))
                                )
                            ),
                            next((a for a in assets.values() if isinstance(a, dict)), {}),
                        )
                        band_names: List[str] = []
                        for asset_obj in assets.values():
                            if not isinstance(asset_obj, dict):
                                continue
                            for b in asset_obj.get("bands", []) or []:
                                if isinstance(b, dict) and b.get("name") and b["name"] not in band_names:
                                    band_names.append(str(b["name"]))
                        catalog_items.append(
                            LayerCatalogItem(
                                layer_id=f"stac:{feat['id']}",
                                title=f"STAC Item {feat['id']}",
                                source_type="stac",
                                engine="gdal_stac_cog",
                                crs=lcfg.crs,
                                crs_epoch=feat["properties"].get("crs_epoch", lcfg.crs_epoch),
                                vertical_datum=feat["properties"].get("vertical_datum"),
                                recommended_h3_res=lcfg.recommended_h3_res,
                                bbox_wgs84=feat["bbox"],
                                fields=band_names,
                                asset_keys=asset_keys,
                                uri_or_table=preferred_asset.get("href", ""),
                            )
                        )
                continue

            row_count: Optional[int] = None
            field_types: Dict[str, str] = {}
            sample_groups: Dict[str, List[Any]] = {}
            can_count = (
                (lcfg.backend == "duckdb_table" and self.settings.duckdb_path.exists())
                or (lcfg.backend == "geoparquet" and Path(lcfg.uri_or_table).exists())
            )
            if can_count:
                src = _source_clause(lcfg)
                try:
                    with self._lock:
                        row_count = int(self.get_connection().execute(f"SELECT COUNT(*) FROM {src}").fetchone()[0])
                except Exception:
                    row_count = None

                cols = self._layer_columns(lcfg)
                field_types = {f: cols[f] for f in lcfg.fields if f in cols}

                resolved_tenant = tenant_id.strip() if isinstance(tenant_id, str) and tenant_id.strip() else None
                can_sample = (not lcfg.is_tenant_scoped()) or (resolved_tenant is not None)
                if can_sample and lcfg.group_columns:
                    t_sql, t_params = (
                        self._tenant_sql(lcfg, resolved_tenant)
                        if (lcfg.is_tenant_scoped() and resolved_tenant is not None)
                        else ("", [])
                    )
                    for gcol in lcfg.group_columns[:5]:
                        if gcol not in cols:
                            continue
                        sample_sql = (
                            f"SELECT DISTINCT {gcol} FROM {src} "
                            f"WHERE {gcol} IS NOT NULL{t_sql} ORDER BY 1 LIMIT 10"
                        )
                        try:
                            assert_safe_sql_template(sample_sql)
                            with self._lock:
                                s_rows = self.get_connection().execute(sample_sql, t_params).fetchall()
                        except Exception:
                            continue
                        vals: List[Any] = []
                        for sr in s_rows:
                            v = sr[0]
                            if isinstance(v, str):
                                vals.append(v[:64])
                            elif isinstance(v, (int, float, bool)):
                                vals.append(v)
                        if vals:
                            sample_groups[gcol] = vals
                    if sample_groups and lcfg.is_tenant_scoped():
                        has_tenant_samples = True

            engine_label = {
                "duckdb_table": "postgis_or_duckdb",
                "geoparquet": "duckdb_geoparquet",
                "postgis_view": "postgis_3_7",
                "cog": "gdal_rasterio",
            }.get(lcfg.backend, lcfg.backend)

            catalog_items.append(
                LayerCatalogItem(
                    layer_id=lcfg.layer_id,
                    title=lcfg.title,
                    source_type=lcfg.source_type,
                    engine=engine_label,
                    crs=lcfg.crs,
                    crs_epoch=lcfg.crs_epoch,
                    vertical_datum=lcfg.vertical_datum,
                    row_count=row_count,
                    recommended_h3_res=lcfg.recommended_h3_res,
                    bbox_wgs84=lcfg.bbox_wgs84,
                    fields=lcfg.fields,
                    field_types=field_types,
                    sample_groups=sample_groups,
                    uri_or_table=lcfg.uri_or_table,
                )
            )

        filtered = []
        kw = keyword.lower().strip() if keyword else None
        for item in catalog_items:
            if source_type and item.source_type != source_type:
                continue
            if kw and kw not in item.layer_id.lower() and kw not in item.title.lower() and not any(kw in f.lower() for f in item.fields):
                continue
            if bbox:
                ib = item.bbox_wgs84
                if ib[2] < bbox.min_lon or ib[0] > bbox.max_lon or ib[3] < bbox.min_lat or ib[1] > bbox.max_lat:
                    continue
            filtered.append(item.model_dump())

        notes = [
            "All coordinates are EPSG:4326 (lon, lat) in CGCS2000 (ITRF97@2000.0); do not mix with GCJ-02/BD-09.",
            "Elevation values carry explicit vertical_datum metadata (1985 National Height Datum vs LOS_RELATIVE).",
        ]
        shared_layers = [lcfg.layer_id for lcfg in self.catalog.list_layers() if not lcfg.is_tenant_scoped()]
        if shared_layers:
            notes.append(f"Shared (non-tenant-scoped) layers: {shared_layers}")

        return {
            "layers": filtered,
            "total_matched": len(filtered),
            "ttlMs": 300_000,
            "cacheScope": "tenant" if has_tenant_samples else "public",
            "notes": notes,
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
        filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        lcfg = self.catalog.get_layer(layer)
        if lcfg.geometry_type != "point":
            raise SpatialValidationError(
                f"Layer '{layer}' has geometry_type='{lcfg.geometry_type}' and does not support point-radius nearby query."
            )
        resolved_tenant = _require_tenant_id(tenant_id)
        src = _source_clause(lcfg)
        x_expr, y_expr = self._xy_exprs(lcfg)
        tenant_clause, tenant_params = self._tenant_sql(lcfg, resolved_tenant)
        filter_clause, filter_params = self._filter_sql(lcfg, filters)
        fwd, inv = self._crs_transformers(lcfg)
        warnings: List[str] = []
        if not lcfg.is_tenant_scoped():
            warnings.append("Layer has no tenant_column; data is shared across all tenants.")

        d_lat = (radius_m / 111_000.0) * 1.15
        cos_lat = max(0.2, abs(np.cos(np.radians(lat))))
        d_lon = (radius_m / (111_000.0 * cos_lat)) * 1.15
        min_lon = max(-180.0, lon - d_lon)
        max_lon = min(180.0, lon + d_lon)
        min_lat = max(-90.0, lat - d_lat)
        max_lat = min(90.0, lat + d_lat)
        if fwd is not None:
            q_minx, q_miny, q_maxx, q_maxy = fwd.transform_bounds(
                min_lon, min_lat, max_lon, max_lat, densify_pts=21
            )
        else:
            q_minx, q_miny, q_maxx, q_maxy = min_lon, min_lat, max_lon, max_lat

        name_sel = lcfg.name_column if lcfg.name_column else "NULL"
        type_sel = lcfg.type_column if lcfg.type_column else f"'{lcfg.layer_id}'"
        risk_sel = lcfg.risk_column if lcfg.risk_column else "'normal'"
        val_sel = lcfg.value_column if lcfg.value_column else "NULL"
        elev_sel = lcfg.elevation_column if lcfg.elevation_column else "NULL"
        vdatum_sel = lcfg.vertical_datum_column if lcfg.vertical_datum_column else f"'{lcfg.vertical_datum or 'UNSPECIFIED'}'"

        sql = f"""
            SELECT
                {lcfg.id_column},
                {name_sel} AS feat_name,
                {type_sel} AS feat_type,
                {risk_sel} AS feat_risk,
                {val_sel} AS feat_val,
                {elev_sel} AS feat_elev,
                {vdatum_sel} AS feat_vdatum,
                {x_expr} AS feat_lon,
                {y_expr} AS feat_lat
            FROM {src}
            WHERE {x_expr} BETWEEN ? AND ?
              AND {y_expr} BETWEEN ? AND ?{tenant_clause}{filter_clause}
        """
        assert_safe_sql_template(sql)
        params: List[Any] = [q_minx, q_maxx, q_miny, q_maxy, *tenant_params, *filter_params]
        with self._lock:
            rows = self.get_connection().execute(sql, params).fetchall()

        matched = []
        for r in rows:
            raw_x, raw_y = float(r[7]), float(r[8])
            if inv is not None:
                row_lon, row_lat = inv.transform(raw_x, raw_y)
            else:
                row_lon, row_lat = raw_x, raw_y
            dist = geodesic_distance_m(lon, lat, float(row_lon), float(row_lat))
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
                    "lon": round(float(row_lon), 5),
                    "lat": round(float(row_lat), 5),
                }
                if include_geometry:
                    item["geometry"] = {
                        "type": "Point",
                        "coordinates": [round(float(row_lon), 5), round(float(row_lat), 5)],
                    }
                matched.append(item)

        matched.sort(key=lambda x: x["distance_m"])
        matched = matched[:limit]
        tier = "Tier-2 (5-dec Geometry)" if include_geometry else "Tier-1 (Attribute+Distance)"
        result = {
            "layer": layer,
            "engine": "duckdb_locked",
            "crs": lcfg.crs,
            "crs_epoch": lcfg.crs_epoch,
            "vertical_datum": lcfg.vertical_datum or "UNSPECIFIED",
            "query_center": {"lon": round(lon, 5), "lat": round(lat, 5)},
            "radius_m": radius_m,
            "count": len(matched),
            "tenant_scoped": lcfg.is_tenant_scoped(),
            "payload_tier": tier,
            "features": matched,
            "warnings": warnings,
        }
        result["token_estimate"] = estimate_tokens(result)
        return result

    def spatial_summary(
        self,
        layer: str,
        aoi_geojson: Dict[str, Any],
        group_by_fields: Optional[List[str]] = None,
        tenant_id: Optional[str] = None,
        filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        lcfg = self.catalog.get_layer(layer)
        resolved_tenant = _require_tenant_id(tenant_id)
        src = _source_clause(lcfg)

        geom, warnings = validate_and_repair_geojson(aoi_geojson, max_vertices=self.settings.max_aoi_vertices)
        if not lcfg.is_tenant_scoped():
            warnings.append("Layer has no tenant_column; data is shared across all tenants.")
        tenant_clause, tenant_params = self._tenant_sql(lcfg, resolved_tenant)
        filter_clause, filter_params = self._filter_sql(lcfg, filters)
        fwd, inv = self._crs_transformers(lcfg)
        aoi_area_km2 = round(geodesic_area_km2(geom), 4)
        minx, miny, maxx, maxy = [round(v, 5) for v in geom.bounds]

        geom_query = _transform_geometry(geom, fwd) if fwd is not None else geom
        wkt_query = geom_query.wkt
        q_minx, q_miny, q_maxx, q_maxy = geom_query.bounds

        geom_expr = self._geom_expr(lcfg)

        if lcfg.geometry_type == "polygon":
            name_col = lcfg.name_column or lcfg.id_column
            type_col = lcfg.type_column or "'all'"
            sql = f"""
                SELECT {lcfg.id_column}, {name_col}, {type_col}, ST_AsWKB({geom_expr}) AS geom_wkb
                FROM {src}
                WHERE ST_Intersects({geom_expr}, ST_GeomFromText(?)){tenant_clause}{filter_clause}
            """
            assert_safe_sql_template(sql)
            with self._lock:
                rows = self.get_connection().execute(sql, [wkt_query, *tenant_params, *filter_params]).fetchall()

            records = []
            type_counts: Dict[str, int] = {}
            for r in rows:
                g = wkb.loads(bytes(r[3]))
                if inv is not None:
                    g = _transform_geometry(g, inv)
                type_counts[str(r[2])] = type_counts.get(str(r[2]), 0) + 1
                records.append(
                    {
                        lcfg.id_column: r[0],
                        "name": r[1],
                        "group": r[2],
                        "area_km2": round(geodesic_area_km2(g), 4),
                        "geometry": compress_geometry_geojson(g, decimals=5, simplify_tolerance=0.0001),
                    }
                )
            groups = [{"group": k, "count": v} for k, v in sorted(type_counts.items())]
            handle_id = self.handle_store.create_handle(records, owner_tenant=resolved_tenant) if records else None
            res = {
                "layer": layer,
                "engine": "duckdb_locked",
                "aoi_area_km2": aoi_area_km2,
                "aoi_bbox": [minx, miny, maxx, maxy],
                "total_matched": len(records),
                "tenant_scoped": lcfg.is_tenant_scoped(),
                "groups": groups,
                "result_handle": f"geo://results/{handle_id}" if handle_id else None,
                "payload_tier": "Tier-4 (Summary + Handle)",
                "warnings": warnings,
            }
            res["token_estimate"] = estimate_tokens(res)
            return res

        # Point layer with Hilbert bbox pruning
        grp_col = None
        if group_by_fields:
            for g in group_by_fields:
                if g in lcfg.group_columns:
                    grp_col = g
                    break
        grp_expr = grp_col if grp_col else (lcfg.group_columns[0] if lcfg.group_columns else "'all'")
        val_col = lcfg.value_column or "0.0"

        x_expr, y_expr = self._xy_exprs(lcfg)
        bbox_filter = self._bbox_filter(lcfg)

        sql = f"""
            SELECT
                {grp_expr} AS grp,
                COUNT(*) AS cnt,
                ROUND(AVG({val_col}), 2) AS mean_vel,
                ROUND(MIN({val_col}), 2) AS min_vel,
                ROUND(QUANTILE_CONT({val_col}, 0.10), 2) AS p10_velocity
            FROM {src}
            WHERE {bbox_filter}
              ST_Intersects({geom_expr}, ST_GeomFromText(?)){tenant_clause}{filter_clause}
            GROUP BY 1
            ORDER BY cnt DESC
        """
        elev_col = lcfg.elevation_column or "NULL"
        vdatum_col = lcfg.vertical_datum_column or f"'{lcfg.vertical_datum or 'UNSPECIFIED'}'"
        rec_sql = f"""
            SELECT {lcfg.id_column}, {x_expr}, {y_expr}, {val_col}, {elev_col}, {vdatum_col}
            FROM {src}
            WHERE {bbox_filter}
              ST_Intersects({geom_expr}, ST_GeomFromText(?)){tenant_clause}{filter_clause}
            ORDER BY {val_col} ASC
            LIMIT 500
        """
        assert_safe_sql_template(sql)
        assert_safe_sql_template(rec_sql)

        params: List[Any] = (
            [q_maxx, q_minx, q_maxy, q_miny, wkt_query, *tenant_params, *filter_params]
            if bbox_filter
            else [wkt_query, *tenant_params, *filter_params]
        )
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
                "p10_velocity_mm_yr": float(r[4]) if r[4] is not None else None,
            }
            for r in grp_rows
        ]
        total_matched = sum(g["count"] for g in groups)

        handle_records = []
        for sr in sample_rows:
            raw_x, raw_y = float(sr[1]), float(sr[2])
            if inv is not None:
                rec_lon, rec_lat = inv.transform(raw_x, raw_y)
            else:
                rec_lon, rec_lat = raw_x, raw_y
            handle_records.append(
                {
                    "id": sr[0],
                    "lon": round(float(rec_lon), 5),
                    "lat": round(float(rec_lat), 5),
                    "value": float(sr[3]) if sr[3] is not None else None,
                    "elevation_m": float(sr[4]) if sr[4] is not None else None,
                    "vertical_datum": sr[5],
                }
            )
        handle_id = self.handle_store.create_handle(handle_records, owner_tenant=resolved_tenant) if handle_records else None
        res = {
            "layer": layer,
            "engine": "duckdb_geoparquet_hilbert" if lcfg.backend == "geoparquet" else "duckdb_locked",
            "aoi_area_km2": aoi_area_km2,
            "aoi_bbox": [minx, miny, maxx, maxy],
            "total_matched": total_matched,
            "tenant_scoped": lcfg.is_tenant_scoped(),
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
        filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        lcfg = self.catalog.get_layer(dataset)
        if lcfg.geometry_type != "point" and not lcfg.h3_columns:
            raise SpatialValidationError(
                f"Dataset '{dataset}' has geometry_type='{lcfg.geometry_type}' and no precomputed h3_columns configured in layers.yaml"
            )
        resolved_tenant = _require_tenant_id(tenant_id)
        src = _source_clause(lcfg)
        val_col = lcfg.value_column or "0.0"

        warnings: List[str] = []
        if not lcfg.is_tenant_scoped():
            warnings.append("Layer has no tenant_column; data is shared across all tenants.")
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

        fwd, inv = self._crs_transformers(lcfg)
        geom_query = _transform_geometry(geom, fwd) if fwd is not None else geom
        q_minx, q_miny, q_maxx, q_maxy = geom_query.bounds
        wkt_query = geom_query.wkt
        bbox_filter = self._bbox_filter(lcfg)
        tenant_clause, tenant_params = self._tenant_sql(lcfg, resolved_tenant)
        filter_clause, filter_params = self._filter_sql(lcfg, filters)
        geom_expr = self._geom_expr(lcfg)
        x_expr, y_expr = (None, None) if lcfg.h3_columns else self._xy_exprs(lcfg)
        params: List[Any] = (
            [q_maxx, q_minx, q_maxy, q_miny, wkt_query, *tenant_params, *filter_params]
            if bbox_filter
            else [wkt_query, *tenant_params, *filter_params]
        )

        with self._lock:
            con = self.get_connection()

        # Find exact or nearest finer materialized H3 column, or compute dynamically for point layers
        direct_col = lcfg.h3_columns.get(resolved_res)
        finer_candidates = sorted(r for r in lcfg.h3_columns if r >= resolved_res)

        h3_expr: Optional[str] = None
        if direct_col:
            h3_expr = direct_col
        elif self._sandbox.has_h3_ext and finer_candidates:
            src_col = lcfg.h3_columns[finer_candidates[0]]
            h3_expr = f"h3_cell_to_parent({src_col}, {resolved_res})"
        elif self._sandbox.has_h3_ext and fwd is None:
            if x_expr is None or y_expr is None:
                x_expr, y_expr = self._xy_exprs(lcfg)
            h3_expr = f"h3_latlng_to_cell({y_expr}, {x_expr}, {resolved_res})"

        raw_cells: List[Dict[str, Any]] = []
        if h3_expr is not None:
            sql = f"""
                SELECT
                    {h3_expr} AS h3_uint,
                    COUNT(*) AS cnt,
                    ROUND(AVG({val_col}), 2) AS mean_vel,
                    ROUND(MIN({val_col}), 2) AS min_vel,
                    ROUND(QUANTILE_CONT({val_col}, 0.10), 2) AS p10_vel
                FROM {src}
                WHERE {bbox_filter}
                  ST_Intersects({geom_expr}, ST_GeomFromText(?)){tenant_clause}{filter_clause}
                GROUP BY 1
            """
            assert_safe_sql_template(sql)
            with self._lock:
                rows = con.execute(sql, params).fetchall()
            for r in rows:
                hex_id = h3_uint64_to_hex(int(r[0]))
                cell_area = float(h3.cell_area(hex_id, unit="km^2"))
                cnt = int(r[1])
                raw_cells.append(
                    {
                        "h3": hex_id,
                        "count": cnt,
                        "area_km2": round(cell_area, 5),
                        "density_per_km2": round(cnt / cell_area, 2) if cell_area > 0 else 0.0,
                        "mean_velocity_mm_yr": float(r[2]),
                        "min_velocity_mm_yr": float(r[3]),
                        "p10_velocity_mm_yr": float(r[4]),
                    }
                )
        else:
            if finer_candidates:
                src_col = lcfg.h3_columns[finer_candidates[0]]
                sql = f"""
                    SELECT {src_col} AS h3_uint, {val_col}
                    FROM {src}
                    WHERE {bbox_filter}
                      ST_Intersects({geom_expr}, ST_GeomFromText(?)){tenant_clause}{filter_clause}
                """
                assert_safe_sql_template(sql)
                with self._lock:
                    pt_rows = con.execute(sql, params).fetchall()
                grouped_vals: Dict[str, List[float]] = {}
                for r in pt_rows:
                    parent_hex = h3.cell_to_parent(h3_uint64_to_hex(int(r[0])), resolved_res)
                    grouped_vals.setdefault(parent_hex, []).append(float(r[1]))
            else:
                if x_expr is None or y_expr is None:
                    x_expr, y_expr = self._xy_exprs(lcfg)
                sql = f"""
                    SELECT {y_expr}, {x_expr}, {val_col}
                    FROM {src}
                    WHERE {bbox_filter}
                      ST_Intersects({geom_expr}, ST_GeomFromText(?)){tenant_clause}{filter_clause}
                    LIMIT 500000
                """
                assert_safe_sql_template(sql)
                with self._lock:
                    pt_rows = con.execute(sql, params).fetchall()
                if len(pt_rows) >= 500_000:
                    warnings.append("Point aggregation truncated at 500,000 rows.")
                grouped_vals = {}
                if pt_rows:
                    if inv is not None:
                        ys_arr = np.fromiter((float(r[0]) for r in pt_rows), dtype=np.float64, count=len(pt_rows))
                        xs_arr = np.fromiter((float(r[1]) for r in pt_rows), dtype=np.float64, count=len(pt_rows))
                        lons_wgs, lats_wgs = inv.transform(xs_arr, ys_arr)
                        for idx_pt, r in enumerate(pt_rows):
                            cell_hex = h3.latlng_to_cell(float(lats_wgs[idx_pt]), float(lons_wgs[idx_pt]), resolved_res)
                            grouped_vals.setdefault(cell_hex, []).append(float(r[2]))
                    else:
                        for r in pt_rows:
                            cell_hex = h3.latlng_to_cell(float(r[0]), float(r[1]), resolved_res)
                            grouped_vals.setdefault(cell_hex, []).append(float(r[2]))

            for hex_id, vals in grouped_vals.items():
                arr_v = np.asarray(vals, dtype=np.float64)
                cell_area = float(h3.cell_area(hex_id, unit="km^2"))
                cnt = int(arr_v.size)
                raw_cells.append(
                    {
                        "h3": hex_id,
                        "count": cnt,
                        "area_km2": round(cell_area, 5),
                        "density_per_km2": round(cnt / cell_area, 2) if cell_area > 0 else 0.0,
                        "mean_velocity_mm_yr": round(float(np.mean(arr_v)), 2),
                        "min_velocity_mm_yr": round(float(np.min(arr_v)), 2),
                        "p10_velocity_mm_yr": round(float(np.percentile(arr_v, 10)), 2),
                    }
                )

        kept_cells, suppressed = apply_spatial_k_anonymity(raw_cells, min_k=k_thresh)
        kept_cells.sort(key=lambda c: c["mean_velocity_mm_yr"])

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
            "tenant_scoped": lcfg.is_tenant_scoped(),
            "cells": kept_cells,
            "payload_tier": "Tier-3 (H3 Hexagon Summary)",
            "warnings": warnings,
        }
        res["token_estimate"] = estimate_tokens(res)
        return res
