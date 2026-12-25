"""CLI subcommands (`init` and `doctor`) for zero-config onboarding and diagnostics."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import duckdb
import rasterio
import yaml
from pyproj import CRS, Transformer

from geo_mcp.catalog import LayerConfig, load_layers_catalog
from geo_mcp.config import GeoMCPSettings
from geo_mcp.engines.duckdb_engine import DuckDBEngine
from geo_mcp.engines.handle_store import HandleStore
from geo_mcp.engines.raster_engine import build_gdal_env_options
from geo_mcp.security.ssrf import _check_local_file_header

_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_H3_COL_RE = re.compile(r"^h3_r(\d+)$")
_GDAL_SKIP_DEFAULT = "VRT,GTI,MEM,PDF,WMS,WFS,WCS,OAPIF,OGCAPI,KMLSuperOverlay,HDF4"


class _CordisJsExpr(str):
    """YAML string tagged with !!js for DeepSeek Harness Cordis patch files."""


class _CordisLoader(yaml.SafeLoader):
    """SafeLoader that preserves DSH !!js expressions."""


class _CordisDumper(yaml.SafeDumper):
    """SafeDumper that emits DSH !!js expressions."""


def _construct_cordis_js(loader: yaml.Loader, node: yaml.Node) -> _CordisJsExpr:
    return _CordisJsExpr(loader.construct_scalar(node))


def _represent_cordis_js(dumper: yaml.Dumper, data: _CordisJsExpr) -> yaml.ScalarNode:
    return dumper.represent_scalar("tag:yaml.org,2002:js", str(data))


_CordisLoader.add_constructor("tag:yaml.org,2002:js", _construct_cordis_js)
_CordisDumper.add_representer(_CordisJsExpr, _represent_cordis_js)


def install_duckdb_extensions(ext_dir: Path, include_h3: bool = False) -> Dict[str, str]:
    """Pre-install DuckDB spatial (and optional h3) extensions into ext_dir before locked runtime."""
    target_dir = ext_dir.expanduser().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    status: Dict[str, str] = {"extension_dir": str(target_dir)}
    con = duckdb.connect(":memory:", config={"extension_directory": str(target_dir)})
    try:
        try:
            con.execute("LOAD spatial;")
            status["spatial"] = "already_installed"
        except duckdb.Error:
            con.execute("INSTALL spatial;")
            con.execute("LOAD spatial;")
            status["spatial"] = "installed"

        if include_h3:
            try:
                con.execute("LOAD h3;")
                status["h3"] = "already_installed"
            except duckdb.Error:
                con.execute("INSTALL h3 FROM community;")
                con.execute("LOAD h3;")
                status["h3"] = "installed"
    finally:
        con.close()
    return status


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
            geom_col = _first_matching(cols, ["geom", "geometry"])

        tenant_col = _first_matching(cols, [default_tenant_col.lower(), "tenant_id", "org_id"])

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

        has_geom_col = geom_col is not None
        is_blob_geom = bool(
            geom_col and "BLOB" in col_types.get(geom_col, "") and "GEOMETRY" not in col_types.get(geom_col, "")
        )
        geom_sql = f"ST_GeomFromWKB({geom_col})" if is_blob_geom else geom_col
        geometry_type = "polygon" if (not lon_col and not lat_col and has_geom_col) else "point"
        if has_geom_col and geom_sql:
            try:
                gtype_row = con.execute(
                    f"SELECT ST_GeometryType({geom_sql}) FROM read_parquet('{escaped_path}') "
                    f"WHERE {geom_col} IS NOT NULL LIMIT 1"
                ).fetchone()
                if gtype_row and gtype_row[0] is not None:
                    gtype_str = str(gtype_row[0]).upper()
                    if "POINT" in gtype_str:
                        geometry_type = "point"
                    elif "POLYGON" in gtype_str:
                        geometry_type = "polygon"
            except duckdb.Error:
                pass
        source_type = "lakehouse" if h3_cols else "vector"

        crs_str = "EPSG:4326"
        src_crs: Optional[CRS] = None
        try:
            meta_row = con.execute(
                f"SELECT value FROM parquet_kv_metadata('{escaped_path}') WHERE key = 'geo' LIMIT 1"
            ).fetchone()
            if meta_row and meta_row[0] is not None:
                raw_geo = meta_row[0].decode("utf-8") if isinstance(meta_row[0], (bytes, bytearray)) else str(meta_row[0])
                geo_meta = json.loads(raw_geo)
                primary_col = geo_meta.get("primary_column") or geom_col
                col_meta = (geo_meta.get("columns") or {}).get(primary_col or "", {})
                crs_obj = col_meta.get("crs")
                if isinstance(crs_obj, dict):
                    src_crs = CRS.from_json_dict(crs_obj)
                    epsg = src_crs.to_epsg()
                    crs_str = f"EPSG:{epsg}" if epsg else (src_crs.name or "EPSG:4326")
        except Exception:
            src_crs = None

        bbox_col = _first_matching(cols, ["bbox"])
        bbox_wgs84 = [-180.0, -90.0, 180.0, 90.0]
        if lon_col and lat_col:
            row = con.execute(
                f"SELECT MIN({lon_col}), MIN({lat_col}), MAX({lon_col}), MAX({lat_col}) "
                f"FROM read_parquet('{escaped_path}')"
            ).fetchone()
            if row and all(v is not None for v in row):
                bbox_wgs84 = [round(float(v), 5) for v in row]
        elif bbox_col and col_types.get(bbox_col, "").startswith("STRUCT"):
            row = con.execute(
                f"SELECT MIN({bbox_col}.xmin), MIN({bbox_col}.ymin), MAX({bbox_col}.xmax), MAX({bbox_col}.ymax) "
                f"FROM read_parquet('{escaped_path}')"
            ).fetchone()
            if row and all(v is not None for v in row):
                bbox_wgs84 = [round(float(v), 5) for v in row]
        elif has_geom_col and geom_sql:
            try:
                row = con.execute(
                    f"SELECT MIN(ST_XMin({geom_sql})), MIN(ST_YMin({geom_sql})), "
                    f"MAX(ST_XMax({geom_sql})), MAX(ST_YMax({geom_sql})) "
                    f"FROM read_parquet('{escaped_path}')"
                ).fetchone()
                if row and all(v is not None for v in row):
                    bbox_wgs84 = [round(float(v), 5) for v in row]
            except duckdb.Error:
                pass

        if src_crs is not None and src_crs.to_epsg() != 4326 and bbox_wgs84 != [-180.0, -90.0, 180.0, 90.0]:
            try:
                wgs_bounds = Transformer.from_crs(src_crs, "EPSG:4326", always_xy=True).transform_bounds(*bbox_wgs84)
                bbox_wgs84 = [round(float(v), 5) for v in wgs_bounds]
            except Exception:
                pass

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
            "crs": crs_str,
            "bbox_wgs84": bbox_wgs84,
            "geometry_type": geometry_type,
            "id_column": id_col,
            "geom_column": geom_col,
            "lon_column": lon_col,
            "lat_column": lat_col,
            "tenant_column": tenant_col,
            "fields": fields,
        }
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


def build_layers_from_dir(
    data_dir: Path,
    tenant_column: str = "tenant_id",
    recursive: bool = False,
    ext_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Scan a directory for GeoParquet, COG, and STAC files and build layer dicts."""
    pattern = "**/*" if recursive else "*"
    candidates = sorted(p for p in data_dir.glob(pattern) if p.is_file())

    used_ids: set[str] = set()
    layers: List[Dict[str, Any]] = []
    for path in candidates:
        suffix = path.suffix.lower()
        if suffix == ".parquet":
            lid = _sanitize_layer_id(path.stem, used_ids)
            layers.append(_inspect_parquet(path, lid, tenant_column, ext_dir))
        elif suffix in {".tif", ".tiff"}:
            lid = _sanitize_layer_id(path.stem, used_ids)
            layers.append(_inspect_cog(path, lid))
        elif suffix == ".json":
            stac_entry = _inspect_stac_json(path, f"stac_{path.stem}")
            if stac_entry is not None:
                stac_entry["layer_id"] = _sanitize_layer_id(path.stem, used_ids)
                layers.append(stac_entry)
    return layers


def _default_client_config_path(client: str) -> Path:
    if client == "cursor":
        return Path.cwd() / ".cursor" / "mcp.json"
    if client == "workbuddy":
        return Path.home() / ".workbuddy" / "mcp.json"
    if client == "dsh":
        dsh_home = Path(os.environ.get("DSH_HOME", str(Path.home() / ".dsh"))).expanduser()
        return dsh_home / "profiles" / "web" / "cordis.patch.yml"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))
        return Path(appdata) / "Claude" / "claude_desktop_config.json"
    return Path.home() / ".config" / "Claude" / "claude_desktop_config.json"


def _build_client_entry(
    client: str,
    transport: str,
    config_ref: str,
    url: str,
    resolve_command: bool = True,
) -> Dict[str, Any]:
    cmd = (shutil.which("uvx") or "uvx") if resolve_command else "uvx"
    if client == "dsh":
        if transport == "streamable-http":
            return {
                "id": "mcp-geo-readonly-http",
                "name": "@deepseek-ai/dsh-mcp-client",
                "config": {
                    "serverName": "geo_readonly",
                    "transport": "streamable-http",
                    "url": url,
                    "headers": {
                        "Authorization": _CordisJsExpr("`Bearer ${process.env.GEO_MCP_TOKEN || ''}`"),
                    },
                    "toolCallTimeoutMs": 120000,
                },
            }
        return {
            "id": "mcp-geo-readonly",
            "name": "@deepseek-ai/dsh-mcp-client",
            "config": {
                "serverName": "geo_readonly",
                "transport": "stdio",
                "command": cmd,
                "args": ["geo-readonly-mcp", "--config", config_ref, "--transport", "stdio"],
                "env": {
                    "PROJ_NETWORK": "OFF",
                    "GDAL_SKIP": _GDAL_SKIP_DEFAULT,
                },
                "toolCallTimeoutMs": 120000,
            },
        }

    if client == "workbuddy":
        if transport == "streamable-http":
            return {
                "type": "streamable-http",
                "url": url,
                "headers": {"Authorization": "Bearer ${GEO_MCP_TOKEN}"},
                "description": "Lightweight read-only spatial MCP server (remote Streamable HTTP)",
            }
        return {
            "type": "stdio",
            "command": cmd,
            "args": ["geo-readonly-mcp", "--config", config_ref, "--transport", "stdio"],
            "env": {
                "PROJ_NETWORK": "OFF",
                "GDAL_SKIP": _GDAL_SKIP_DEFAULT,
            },
            "description": "Lightweight read-only spatial MCP server (PostGIS/DuckDB/H3/COG/STAC)",
        }

    # cursor / claude-desktop
    if transport == "streamable-http":
        return {
            "url": url,
            "headers": {"Authorization": "Bearer ${GEO_MCP_TOKEN}"},
        }
    return {
        "command": cmd,
        "args": ["geo-readonly-mcp", "--config", config_ref, "--transport", "stdio"],
        "env": {
            "PROJ_NETWORK": "OFF",
            "GDAL_SKIP": _GDAL_SKIP_DEFAULT,
        },
    }


def _merge_dsh_patch(target_path: Path, entry: Dict[str, Any], dry_run: bool, info_stream: Any) -> int:
    if target_path.exists():
        raw_text = target_path.read_text(encoding="utf-8")
        if raw_text.strip():
            try:
                existing = yaml.load(raw_text, Loader=_CordisLoader)
            except (OSError, yaml.YAMLError) as exc:
                print(f"Error: Failed to parse existing DSH patch {target_path}: {exc}", file=sys.stderr)
                return 1
            if not isinstance(existing, list):
                print(f"Error: DSH patch {target_path} must be a YAML list.", file=sys.stderr)
                return 1
        else:
            existing = []
    else:
        existing = []

    merged: List[Any] = []
    replaced = False
    first_insert_idx: Optional[int] = None
    for item in existing:
        if isinstance(item, dict) and isinstance(item.get("insert"), list):
            if first_insert_idx is None:
                first_insert_idx = len(merged)
            new_insert: List[Any] = []
            for row in item["insert"]:
                if isinstance(row, dict) and row.get("id") == entry["id"]:
                    if not replaced:
                        new_insert.append(entry)
                        replaced = True
                else:
                    new_insert.append(row)
            merged.append({**item, "insert": new_insert})
        else:
            merged.append(item)

    if not replaced:
        if first_insert_idx is not None:
            merged[first_insert_idx]["insert"].append(entry)
        else:
            merged.append({"insert": [entry]})

    dumped = yaml.dump(merged, Dumper=_CordisDumper, sort_keys=False, allow_unicode=True)
    if dry_run:
        sys.stdout.write(dumped)
    else:
        if target_path.exists():
            shutil.copy2(target_path, target_path.with_name(target_path.name + ".bak"))
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(dumped, encoding="utf-8")
        print(f"Updated DSH Cordis patch: {target_path}", file=info_stream)
    return 0


def run_init(argv: List[str]) -> int:
    """Scan a local spatial data directory and generate layers.yaml + host config snippet."""
    parser = argparse.ArgumentParser(
        prog="geo-readonly-mcp init",
        description="Auto-generate layers.yaml from local GeoParquet, COG, and STAC files.",
    )
    parser.add_argument("--data-dir", default=None, type=Path, help="Directory containing spatial files")
    parser.add_argument(
        "--output",
        default=None,
        help="Output YAML file path (default: <data-dir>/layers.yaml; use '-' for stdout)",
    )
    parser.add_argument("--tenant-column", default="tenant_id", help="Default tenant column name")
    parser.add_argument("--recursive", action="store_true", help="Scan subdirectories recursively")
    parser.add_argument(
        "--client",
        choices=["cursor", "claude-desktop", "workbuddy", "dsh"],
        default=None,
        help="Merge geo-readonly-mcp entry into Cursor, Claude Desktop, WorkBuddy, or DSH config",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="Transport mode for generated client configuration (default: stdio)",
    )
    parser.add_argument(
        "--url",
        default="http://127.0.0.1:8080/mcp",
        help="Remote Streamable HTTP MCP endpoint URL (used with --transport streamable-http)",
    )
    parser.add_argument(
        "--client-config",
        type=Path,
        default=None,
        help="Override target MCP client config path",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print merged client config to stdout without modifying files",
    )
    parser.add_argument(
        "--no-resolve-command",
        action="store_true",
        help="Keep bare 'uvx' instead of resolving its absolute path for Cursor/Claude Desktop/WorkBuddy/DSH",
    )
    parser.add_argument(
        "--install-extensions",
        action="store_true",
        help="Pre-install DuckDB 'spatial' extension into GEO_MCP_DUCKDB_EXTENSION_DIR before scanning",
    )
    parser.add_argument(
        "--with-h3",
        action="store_true",
        help="Also install DuckDB community 'h3' extension when --install-extensions is set",
    )
    args = parser.parse_args(argv)

    if args.output == "-" and args.client:
        print("Error: --output '-' cannot be combined with --client.", file=sys.stderr)
        return 1

    if args.data_dir is None and not (args.transport == "streamable-http" and args.client):
        print("Error: --data-dir is required unless --transport streamable-http is used with --client.", file=sys.stderr)
        return 1

    write_stdout = args.output == "-"
    if args.install_extensions:
        ext_settings = GeoMCPSettings()
        try:
            ext_res = install_duckdb_extensions(ext_settings.duckdb_extension_dir, include_h3=args.with_h3)
            msg_stream = sys.stderr if (write_stdout or args.dry_run) else sys.stdout
            print(f"DuckDB extensions ready in {ext_res['extension_dir']}: spatial={ext_res['spatial']}", file=msg_stream)
        except Exception as exc:
            print(f"Error: Failed to pre-install DuckDB extensions: {exc}", file=sys.stderr)
            return 1
    if args.data_dir is not None:
        data_dir = args.data_dir.expanduser().resolve()
        if not data_dir.is_dir():
            print(f"Error: --data-dir is not a directory: {data_dir}", file=sys.stderr)
            return 1

        settings = GeoMCPSettings()
        layers = build_layers_from_dir(
            data_dir,
            tenant_column=args.tenant_column,
            recursive=args.recursive,
            ext_dir=settings.duckdb_extension_dir,
        )

        if not layers:
            print(f"Error: No supported .parquet, .tif/.tiff, or STAC .json files found in {data_dir}", file=sys.stderr)
            return 1

        yaml_text = yaml.safe_dump({"layers": layers}, sort_keys=False, allow_unicode=True)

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
    else:
        config_ref = "<path/to/layers.yaml>"
        info_stream = sys.stderr if args.dry_run else sys.stdout

    if args.client == "dsh":
        dsh_entry = _build_client_entry(
            "dsh",
            args.transport,
            config_ref,
            args.url,
            resolve_command=not args.no_resolve_command,
        )
        target_path = (
            args.client_config.expanduser().resolve()
            if args.client_config
            else _default_client_config_path("dsh")
        )
        return _merge_dsh_patch(target_path, dsh_entry, args.dry_run, info_stream)

    entry = _build_client_entry(
        args.client or "cursor",
        args.transport,
        config_ref,
        args.url,
        resolve_command=not args.no_resolve_command,
    )
    snippet = {"mcpServers": {"geo-readonly-mcp": entry}}

    if args.client:
        target_path = (
            args.client_config.expanduser().resolve()
            if args.client_config
            else _default_client_config_path(args.client)
        )
        if target_path.exists():
            try:
                existing = json.loads(target_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                print(f"Error: Failed to parse existing client config {target_path}: {exc}", file=sys.stderr)
                return 1
            if not isinstance(existing, dict):
                print(f"Error: Client config {target_path} must be a JSON object.", file=sys.stderr)
                return 1
        else:
            existing = {}

        servers = existing.get("mcpServers")
        if servers is None:
            servers = {}
        if not isinstance(servers, dict):
            print(f"Error: 'mcpServers' in {target_path} must be a JSON object.", file=sys.stderr)
            return 1

        merged = dict(existing)
        merged["mcpServers"] = {**servers, "geo-readonly-mcp": snippet["mcpServers"]["geo-readonly-mcp"]}
        merged_text = json.dumps(merged, indent=2, ensure_ascii=False) + "\n"

        if args.dry_run:
            sys.stdout.write(merged_text)
        else:
            if target_path.exists():
                shutil.copy2(target_path, target_path.with_name(target_path.name + ".bak"))
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(merged_text, encoding="utf-8")
            print(f"Updated client config: {target_path}", file=info_stream)
    else:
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
    parser.add_argument(
        "--fix",
        action="store_true",
        help="Pre-install missing DuckDB 'spatial' extension into GEO_MCP_DUCKDB_EXTENSION_DIR before checking sandbox",
    )
    parser.add_argument(
        "--with-h3",
        action="store_true",
        help="Also install DuckDB community 'h3' extension when --fix is set",
    )
    args = parser.parse_args(argv)

    cfg = GeoMCPSettings()
    if args.config:
        cfg.layers_config = args.config

    checks: List[Dict[str, str]] = []

    if args.fix:
        try:
            fix_res = install_duckdb_extensions(cfg.duckdb_extension_dir, include_h3=args.with_h3)
            detail_parts = [f"spatial={fix_res['spatial']}"]
            if "h3" in fix_res:
                detail_parts.append(f"h3={fix_res['h3']}")
            checks.append(
                {
                    "name": "duckdb_extension_fix",
                    "status": "PASS",
                    "detail": f"DuckDB extensions ready in {fix_res['extension_dir']} ({', '.join(detail_parts)}).",
                    "remediation": "",
                }
            )
        except Exception as exc:
            checks.append(
                {
                    "name": "duckdb_extension_fix",
                    "status": "FAIL",
                    "detail": f"Failed to install DuckDB extensions: {exc}",
                    "remediation": "Check network access or set GEO_MCP_DUCKDB_EXTENSION_DIR to a pre-populated directory.",
                }
            )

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
                "remediation": "Run 'geo-readonly-mcp doctor --fix' to pre-install spatial extension, or verify duckdb_path / layers.yaml.",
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

    # 5. Tenant Isolation
    try:
        catalog_for_tenant = load_layers_catalog(cfg.layers_config, cfg.readonly_data_dir)
        shared_layers = [
            lcfg.layer_id
            for lcfg in catalog_for_tenant.list_layers()
            if lcfg.backend in {"duckdb_table", "geoparquet"} and not lcfg.is_tenant_scoped()
        ]
        if shared_layers and cfg.oauth_required:
            checks.append(
                {
                    "name": "tenant_isolation",
                    "status": "WARN",
                    "detail": f"Shared (non-tenant-scoped) layers active under OAuth mode: {', '.join(shared_layers)}",
                    "remediation": "如需多租户隔离，请添加 tenant_column",
                }
            )
        else:
            checks.append(
                {
                    "name": "tenant_isolation",
                    "status": "PASS",
                    "detail": "Tenant isolation configuration OK.",
                    "remediation": "",
                }
            )
    except Exception:
        pass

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
