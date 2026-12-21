"""CLI subcommands (`init` and `doctor`) for zero-config onboarding and diagnostics."""

from __future__ import annotations

import argparse
import importlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import duckdb
import rasterio
import yaml
from pyproj import Transformer

from geo_mcp.catalog import LayerConfig, load_layers_catalog
from geo_mcp.config import GeoMCPSettings
from geo_mcp.engines.duckdb_engine import DuckDBEngine
from geo_mcp.engines.handle_store import HandleStore
from geo_mcp.engines.raster_engine import build_gdal_env_options
from geo_mcp.security.ssrf import _check_local_file_header

_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_H3_COL_RE = re.compile(r"^h3_r(\d+)$")


def _sanitize_layer_id(stem: str, used: set[str]) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_:-]+", "_", stem).strip("_") or "layer"
    candidate = cleaned
    idx = 2
    while candidate in used:
        candidate = f"{cleaned}_{idx}"
        idx += 1
    used.add(candidate)
    return candidate


def _first_matching(cols: List[str], candidates: List[str]) -> Optional[str]:
    lower_map = {c.lower(): c for c in cols}
    for cand in candidates:
        if cand in lower_map and _IDENT_RE.match(lower_map[cand]):
            return lower_map[cand]
    return None


def _inspect_parquet(
    file_path: Path,
    layer_id: str,
    default_tenant_col: str,
    ext_dir: Optional[Path],
) -> Dict[str, Any]:
    cfg: Dict[str, str] = {}
    if ext_dir and ext_dir.exists():
        cfg["extension_directory"] = str(ext_dir)

    escaped_path = str(file_path.resolve()).replace("'", "''")
    con = duckdb.connect(":memory:", config=cfg)
    try:
        try:
            con.execute("LOAD spatial;")
        except duckdb.Error:
            pass

        desc_rows = con.execute(f"DESCRIBE SELECT * FROM read_parquet('{escaped_path}')").fetchall()
        cols = [str(r[0]) for r in desc_rows if _IDENT_RE.match(str(r[0]))]
        col_types = {str(r[0]): str(r[1]).upper() for r in desc_rows}

        id_col = _first_matching(cols, ["asset_id", "point_id", "zone_id", "id", "fid", "ogc_fid"]) or (
            cols[0] if cols else "id"
        )
        name_col = _first_matching(cols, ["name", "zone_name", "title"])
        type_col = _first_matching(cols, ["asset_type", "district", "category", "type"])
        risk_col = _first_matching(cols, ["risk_level", "severity"])
        value_col = _first_matching(cols, ["velocity_mm_yr", "latest_velocity_mm_yr", "value", "elevation_m"])
        elev_col = _first_matching(cols, ["elevation_m", "elev"])
        vdatum_col = _first_matching(cols, ["vertical_datum"])
        lon_col = _first_matching(cols, ["lon", "longitude", "x"])
        lat_col = _first_matching(cols, ["lat", "latitude", "y"])

        geom_col = None
        for c in cols:
            if "GEOMETRY" in col_types.get(c, ""):
                geom_col = c
                break
        if not geom_col:
            geom_col = _first_matching(cols, ["geom", "geometry"]) or "geom"

        tenant_col = _first_matching(cols, [default_tenant_col.lower(), "tenant_id", "org_id"]) or default_tenant_col

        group_cols: List[str] = []
        for c in [type_col, risk_col, _first_matching(cols, ["observed_month"])]:
            if c and c not in group_cols:
                group_cols.append(c)

        h3_cols: Dict[int, str] = {}
        for c in cols:
            m = _H3_COL_RE.match(c.lower())
            if m:
                res = int(m.group(1))
                if 3 <= res <= 12:
                    h3_cols[res] = c

        has_geom_col = any("GEOMETRY" in col_types.get(c, "") or c.lower() in {"geom", "geometry"} for c in cols)
        geometry_type = "polygon" if (not lon_col and not lat_col and has_geom_col) else "point"
        source_type = "lakehouse" if h3_cols else "vector"

        bbox_wgs84 = [-180.0, -90.0, 180.0, 90.0]
        if lon_col and lat_col:
            row = con.execute(
                f"SELECT MIN({lon_col}), MIN({lat_col}), MAX({lon_col}), MAX({lat_col}) "
                f"FROM read_parquet('{escaped_path}')"
            ).fetchone()
            if row and all(v is not None for v in row):
                bbox_wgs84 = [round(float(v), 5) for v in row]
        elif "bbox" in col_types:
            row = con.execute(
                f"SELECT MIN(bbox.xmin), MIN(bbox.ymin), MAX(bbox.xmax), MAX(bbox.ymax) "
                f"FROM read_parquet('{escaped_path}')"
            ).fetchone()
            if row and all(v is not None for v in row):
                bbox_wgs84 = [round(float(v), 5) for v in row]

        fields = [
            c
            for c in cols
            if c != "bbox" and "GEOMETRY" not in col_types.get(c, "") and c.lower() not in {"geom", "geometry"}
        ][:20]

        entry: Dict[str, Any] = {
            "layer_id": layer_id,
            "title": f"GeoParquet {file_path.stem}",
            "source_type": source_type,
            "backend": "geoparquet",
            "uri_or_table": str(file_path.resolve()),
            "crs": "EPSG:4326",
            "bbox_wgs84": bbox_wgs84,
            "geometry_type": geometry_type,
            "id_column": id_col,
            "geom_column": geom_col,
            "tenant_column": tenant_col,
            "fields": fields,
        }
        if lon_col and lat_col:
            entry["lon_column"] = lon_col
            entry["lat_column"] = lat_col
        if name_col:
            entry["name_column"] = name_col
        if type_col:
            entry["type_column"] = type_col
        if risk_col:
            entry["risk_column"] = risk_col
        if value_col:
            entry["value_column"] = value_col
        if elev_col:
            entry["elevation_column"] = elev_col
        if vdatum_col:
            entry["vertical_datum_column"] = vdatum_col
        if group_cols:
            entry["group_columns"] = group_cols
        if h3_cols:
            entry["h3_columns"] = dict(sorted(h3_cols.items()))
        return entry
    finally:
        con.close()


def _inspect_cog(file_path: Path, layer_id: str) -> Dict[str, Any]:
    _check_local_file_header(file_path)
    with rasterio.Env(**build_gdal_env_options()):
        with rasterio.open(file_path, "r", driver="GTiff") as src:
            crs_str = str(src.crs) if src.crs else "EPSG:4326"
            bounds = src.bounds
            if src.crs and crs_str.upper() != "EPSG:4326":
                transformer = Transformer.from_crs(src.crs, "EPSG:4326", always_xy=True)
                wgs_bounds = transformer.transform_bounds(bounds.left, bounds.bottom, bounds.right, bounds.top)
            else:
                wgs_bounds = (bounds.left, bounds.bottom, bounds.right, bounds.top)
            bbox_wgs84 = [round(float(v), 5) for v in wgs_bounds]
            tags = dict(src.tags())
            entry: Dict[str, Any] = {
                "layer_id": layer_id,
                "title": f"COG Raster {file_path.stem}",
                "source_type": "raster",
                "backend": "cog",
                "uri_or_table": str(file_path.resolve()),
                "crs": crs_str,
                "bbox_wgs84": bbox_wgs84,
                "recommended_h3_res": 10,
                "geometry_type": "raster",
                "fields": [f"band_{i}" for i in range(1, src.count + 1)],
            }
            if tags.get("VERTICAL_DATUM"):
                entry["vertical_datum"] = tags["VERTICAL_DATUM"]
            return entry


def _inspect_stac_json(file_path: Path, layer_id: str) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    is_stac = "stac_version" in data or (
        data.get("type") == "FeatureCollection"
        and isinstance(data.get("features"), list)
        and any(isinstance(f, dict) and "assets" in f for f in data["features"])
    )
    if not is_stac:
        return None

    bboxes: List[List[float]] = []
    for feat in data.get("features", []):
        if isinstance(feat, dict) and isinstance(feat.get("bbox"), list) and len(feat["bbox"]) == 4:
            bboxes.append([float(x) for x in feat["bbox"]])
    if bboxes:
        bbox_wgs84 = [
            round(min(b[0] for b in bboxes), 5),
            round(min(b[1] for b in bboxes), 5),
            round(max(b[2] for b in bboxes), 5),
            round(max(b[3] for b in bboxes), 5),
        ]
    else:
        bbox_wgs84 = [-180.0, -90.0, 180.0, 90.0]

    return {
        "layer_id": layer_id,
        "title": f"STAC Catalog {file_path.stem}",
        "source_type": "stac",
        "backend": "stac_catalog",
        "uri_or_table": str(file_path.resolve()),
        "crs": "EPSG:4326",
        "bbox_wgs84": bbox_wgs84,
        "recommended_h3_res": 10,
        "geometry_type": "raster",
    }


def run_init(argv: List[str]) -> int:
    """Scan a local spatial data directory and generate layers.yaml + host config snippet."""
    parser = argparse.ArgumentParser(
        prog="geo-readonly-mcp init",
        description="Auto-generate layers.yaml from local GeoParquet, COG, and STAC files.",
    )
    parser.add_argument("--data-dir", required=True, type=Path, help="Directory containing spatial files")
    parser.add_argument(
        "--output",
        default=None,
        help="Output YAML file path (default: <data-dir>/layers.yaml; use '-' for stdout)",
    )
    parser.add_argument("--tenant-column", default="tenant_id", help="Default tenant column name")
    parser.add_argument("--recursive", action="store_true", help="Scan subdirectories recursively")
    args = parser.parse_args(argv)

    data_dir = args.data_dir.expanduser().resolve()
    if not data_dir.is_dir():
        print(f"Error: --data-dir is not a directory: {data_dir}", file=sys.stderr)
        return 1

    settings = GeoMCPSettings()
    pattern = "**/*" if args.recursive else "*"
    candidates = sorted(p for p in data_dir.glob(pattern) if p.is_file())

    used_ids: set[str] = set()
    layers: List[Dict[str, Any]] = []
    for path in candidates:
        suffix = path.suffix.lower()
        if suffix == ".parquet":
            lid = _sanitize_layer_id(path.stem, used_ids)
            layers.append(_inspect_parquet(path, lid, args.tenant_column, settings.duckdb_extension_dir))
        elif suffix in {".tif", ".tiff"}:
            lid = _sanitize_layer_id(path.stem, used_ids)
            layers.append(_inspect_cog(path, lid))
        elif suffix == ".json":
            stac_entry = _inspect_stac_json(path, f"stac_{path.stem}")
            if stac_entry is not None:
                stac_entry["layer_id"] = _sanitize_layer_id(path.stem, used_ids)
                layers.append(stac_entry)

    if not layers:
        print(f"Error: No supported .parquet, .tif/.tiff, or STAC .json files found in {data_dir}", file=sys.stderr)
        return 1

    yaml_text = yaml.safe_dump({"layers": layers}, sort_keys=False, allow_unicode=True)

    write_stdout = args.output == "-"
    if write_stdout:
        for item in layers:
            LayerConfig(**item)
        sys.stdout.write(yaml_text)
        config_ref = "<path/to/layers.yaml>"
        info_stream = sys.stderr
    else:
        output_path = Path(args.output).expanduser().resolve() if args.output else (data_dir / "layers.yaml")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(yaml_text, encoding="utf-8")
        load_layers_catalog(output_path, data_dir)
        config_ref = str(output_path)
        info_stream = sys.stdout
        print(f"Generated {output_path} with {len(layers)} layer(s).", file=info_stream)

    snippet = {
        "mcpServers": {
            "geo-readonly-mcp": {
                "command": "uvx",
                "args": ["geo-readonly-mcp", "--config", config_ref, "--transport", "stdio"],
            }
        }
    }
    print("\nClaude Desktop / Cursor (.mcp.json) snippet:", file=info_stream)
    print(json.dumps(snippet, indent=2), file=info_stream)
    return 0


def run_doctor(argv: List[str]) -> int:
    """Run read-only environment, catalog, DuckDB sandbox, and GDAL hardening checks."""
    parser = argparse.ArgumentParser(
        prog="geo-readonly-mcp doctor",
        description="Verify dependencies, layers.yaml catalog, DuckDB sandbox, and GDAL hardening.",
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to layers.yaml")
    parser.add_argument("--json", action="store_true", help="Output structured JSON report")
    args = parser.parse_args(argv)

    cfg = GeoMCPSettings()
    if args.config:
        cfg.layers_config = args.config

    checks: List[Dict[str, str]] = []

    # 1. Dependencies
    core_pkgs = ["fastmcp", "mcp", "duckdb", "rasterio", "h3", "shapely", "pyproj"]
    missing_core = []
    for pkg in core_pkgs:
        try:
            importlib.import_module(pkg)
        except ImportError:
            missing_core.append(pkg)
    has_exactextract = True
    try:
        importlib.import_module("exactextract")
    except ImportError:
        has_exactextract = False

    if missing_core:
        checks.append(
            {
                "name": "dependencies",
                "status": "FAIL",
                "detail": f"Missing core packages: {', '.join(missing_core)}",
                "remediation": "Install with: pip install geo-readonly-mcp[raster]",
            }
        )
    elif not has_exactextract:
        checks.append(
            {
                "name": "dependencies",
                "status": "WARN",
                "detail": "Core packages OK; optional 'exactextract' not installed (raster_zonal_stats_h3 uses fallback)",
                "remediation": "Install optional extra: pip install 'geo-readonly-mcp[raster]'",
            }
        )
    else:
        checks.append(
            {
                "name": "dependencies",
                "status": "PASS",
                "detail": "All core packages and exactextract are available.",
                "remediation": "",
            }
        )

    # 2. Catalog
    catalog_ok = True
    try:
        catalog = load_layers_catalog(cfg.layers_config, cfg.readonly_data_dir)
        missing_paths: List[str] = []
        for lcfg in catalog.list_layers():
            if lcfg.backend in {"geoparquet", "cog", "stac_catalog"}:
                raw = lcfg.uri_or_table.strip()
                if not raw.lower().startswith(("http://", "https://", "/vsicurl/", "s3://", "gs://")):
                    if not Path(raw).exists():
                        missing_paths.append(f"{lcfg.layer_id}:{raw}")
            elif lcfg.backend == "duckdb_table" and not cfg.duckdb_path.exists():
                missing_paths.append(f"{lcfg.layer_id}:duckdb_path={cfg.duckdb_path}")

        if missing_paths:
            catalog_ok = False
            checks.append(
                {
                    "name": "catalog",
                    "status": "FAIL",
                    "detail": f"Missing layer files/databases: {', '.join(missing_paths)}",
                    "remediation": "Generate sample data (scripts/generate_sample_data.py) or pass --config with valid paths.",
                }
            )
        else:
            checks.append(
                {
                    "name": "catalog",
                    "status": "PASS",
                    "detail": f"Loaded {len(catalog.list_layers())} valid layer(s).",
                    "remediation": "",
                }
            )
    except Exception as exc:
        catalog_ok = False
        checks.append(
            {
                "name": "catalog",
                "status": "FAIL",
                "detail": f"Failed to load layers.yaml: {exc}",
                "remediation": "Run 'geo-readonly-mcp init --data-dir <dir>' to generate a valid layers.yaml.",
            }
        )

    # 3. DuckDB Sandbox
    engine: Optional[DuckDBEngine] = None
    try:
        engine = DuckDBEngine(cfg, HandleStore(cfg.handle_store_dir))
        engine.get_connection()
        if engine._sandbox.has_h3_ext:
            checks.append(
                {
                    "name": "duckdb_sandbox",
                    "status": "PASS",
                    "detail": "DuckDB locked sandbox active with 'spatial' and 'h3' extensions.",
                    "remediation": "",
                }
            )
        else:
            checks.append(
                {
                    "name": "duckdb_sandbox",
                    "status": "WARN",
                    "detail": "DuckDB locked sandbox active with 'spatial'; 'h3' extension missing (using Python h3 fallback).",
                    "remediation": "Optional: INSTALL h3 FROM community; in your DuckDB extension directory.",
                }
            )
    except Exception as exc:
        checks.append(
            {
                "name": "duckdb_sandbox",
                "status": "FAIL",
                "detail": f"DuckDB sandbox initialization failed: {exc}",
                "remediation": "Pre-install spatial extension or verify duckdb_path / layers.yaml.",
            }
        )
    finally:
        if engine is not None:
            engine.close()

    # 4. GDAL Hardening
    try:
        with rasterio.Env(**build_gdal_env_options(cfg)) as env:
            drivers = env.drivers()
        forbidden_present = [d for d in ("VRT", "MEM", "PDF", "HDF4") if d in drivers]
        if "GTiff" not in drivers or forbidden_present:
            checks.append(
                {
                    "name": "gdal_hardening",
                    "status": "FAIL",
                    "detail": f"GDAL driver check failed (GTiff={'GTiff' in drivers}, forbidden={forbidden_present}).",
                    "remediation": "Ensure GDAL_SKIP=VRT,GTI,MEM,PDF,WMS,WFS,WCS,OAPIF,OGCAPI,KMLSuperOverlay,HDF4 before importing rasterio.",
                }
            )
        else:
            checks.append(
                {
                    "name": "gdal_hardening",
                    "status": "PASS",
                    "detail": "GDAL GTiff enabled; VRT/MEM/PDF/HDF4 drivers skipped.",
                    "remediation": "",
                }
            )
    except Exception as exc:
        checks.append(
            {
                "name": "gdal_hardening",
                "status": "FAIL",
                "detail": f"GDAL environment check failed: {exc}",
                "remediation": "Verify rasterio installation.",
            }
        )

    has_fail = any(c["status"] == "FAIL" for c in checks) or not catalog_ok
    if args.json:
        print(json.dumps({"ok": not has_fail, "checks": checks}, indent=2, ensure_ascii=False))
    else:
        for c in checks:
            line = f"[{c['status']}] {c['name']}: {c['detail']}"
            if c["remediation"]:
                line += f" -> {c['remediation']}"
            print(line)

    return 1 if has_fail else 0
