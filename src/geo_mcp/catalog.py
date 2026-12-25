"""Config-driven layers.yaml catalog loader with strict SQL identifier validation."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

import yaml
from pydantic import BaseModel, Field, field_validator
from pyproj import CRS

from geo_mcp.engines.spatial_math import SpatialValidationError

_SAFE_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_SAFE_VIEW_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*(\.[a-zA-Z_][a-zA-Z0-9_]*)?$")
_SAFE_CRS_RE = re.compile(r"^[A-Za-z0-9_:./+\- ()]{1,128}$")

_DEFAULT_YAML = Path(__file__).resolve().parent / "default_layers.yaml"


def _validate_ident(v: Optional[str], field_name: str) -> Optional[str]:
    if v is None:
        return None
    if not _SAFE_IDENT_RE.match(v):
        raise ValueError(f"Unsafe SQL identifier in '{field_name}': '{v}'")
    return v


def _validate_view(v: Optional[str], field_name: str) -> Optional[str]:
    if v is None:
        return None
    if not _SAFE_VIEW_RE.match(v):
        raise ValueError(f"Unsafe SQL view/table name in '{field_name}': '{v}'")
    return v


class LayerConfig(BaseModel):
    layer_id: str
    title: str
    source_type: Literal["vector", "lakehouse", "raster", "stac"]
    backend: Literal["duckdb_table", "geoparquet", "postgis_view", "cog", "stac_catalog"]
    uri_or_table: str
    crs: str = "EPSG:4326"
    crs_epoch: str = "CGCS2000 (ITRF97@2000.0)"
    vertical_datum: Optional[str] = None
    bbox_wgs84: List[float] = Field(..., min_length=4, max_length=4)
    recommended_h3_res: Optional[int] = Field(default=9, ge=3, le=12)
    fields: List[str] = Field(default_factory=list)
    geometry_type: Literal["point", "polygon", "raster"] = "point"

    # Column mappings (strictly validated against SQL identifier regex)
    id_column: str = "id"
    name_column: Optional[str] = None
    type_column: Optional[str] = None
    risk_column: Optional[str] = None
    value_column: Optional[str] = None
    elevation_column: Optional[str] = None
    vertical_datum_column: Optional[str] = None
    lon_column: Optional[str] = "lon"
    lat_column: Optional[str] = "lat"
    geom_column: Optional[str] = "geom"
    geog_column: Optional[str] = None
    tenant_column: Optional[str] = "tenant_id"
    group_columns: List[str] = Field(default_factory=list)
    h3_columns: Dict[int, str] = Field(default_factory=dict)

    # Optional PostGIS 3.7 views
    postgis_view: Optional[str] = None
    postgis_subdivided_view: Optional[str] = None

    @field_validator("layer_id")
    @classmethod
    def check_layer_id(cls, v: str) -> str:
        if not re.match(r"^[a-zA-Z0-9_:-]+$", v):
            raise ValueError(f"Invalid layer_id '{v}'")
        return v

    @field_validator(
        "id_column",
        "name_column",
        "type_column",
        "risk_column",
        "value_column",
        "elevation_column",
        "vertical_datum_column",
        "lon_column",
        "lat_column",
        "geom_column",
        "geog_column",
        "tenant_column",
    )
    @classmethod
    def check_col_idents(cls, v: Optional[str], info) -> Optional[str]:
        return _validate_ident(v, info.field_name)

    @field_validator("group_columns")
    @classmethod
    def check_group_cols(cls, vals: List[str]) -> List[str]:
        for v in vals:
            _validate_ident(v, "group_columns")
        return vals

    @field_validator("h3_columns")
    @classmethod
    def check_h3_cols(cls, mapping: Dict[int, str]) -> Dict[int, str]:
        for res, col in mapping.items():
            if not (3 <= int(res) <= 12):
                raise ValueError(f"Invalid H3 resolution {res} in h3_columns")
            _validate_ident(col, f"h3_columns[{res}]")
        return mapping

    @field_validator("crs")
    @classmethod
    def check_crs(cls, v: str) -> str:
        cleaned = v.strip() if isinstance(v, str) else ""
        if not cleaned or not _SAFE_CRS_RE.match(cleaned):
            raise ValueError(f"Unsafe or malformed CRS '{v}'")
        try:
            CRS.from_user_input(cleaned)
        except Exception as exc:
            raise ValueError(f"Invalid or unsupported CRS '{v}': {exc}") from exc
        return cleaned

    @field_validator("postgis_view", "postgis_subdivided_view")
    @classmethod
    def check_pg_views(cls, v: Optional[str], info) -> Optional[str]:
        return _validate_view(v, info.field_name)

    def is_tenant_scoped(self) -> bool:
        """Return True when this layer enforces per-tenant row filtering."""
        return self.tenant_column is not None


def validate_layer_filters(lcfg: LayerConfig, filters: Optional[Dict[str, Any]]) -> List[Tuple[str, List[Any]]]:
    """Validate structured attribute filters against configured layer fields (fail-closed)."""
    if filters is None or filters == {}:
        return []
    if not isinstance(filters, dict):
        raise SpatialValidationError("filters must be a JSON object mapping field names to values.")
    if len(filters) > 10:
        raise SpatialValidationError("At most 10 filter keys are allowed per query.")

    excluded = {c for c in (lcfg.tenant_column, lcfg.geom_column, lcfg.geog_column) if c}
    candidate_cols = [
        *lcfg.fields,
        *lcfg.group_columns,
        lcfg.id_column,
        lcfg.name_column,
        lcfg.type_column,
        lcfg.risk_column,
        lcfg.value_column,
        lcfg.elevation_column,
        lcfg.vertical_datum_column,
    ]
    allowed_cols = {
        c for c in candidate_cols
        if isinstance(c, str) and _SAFE_IDENT_RE.match(c) and c not in excluded
    }

    validated: List[Tuple[str, List[Any]]] = []
    for col, raw_val in filters.items():
        if not isinstance(col, str) or col not in allowed_cols:
            raise SpatialValidationError(
                f"Filter column '{col}' is not allowed for layer '{lcfg.layer_id}'. "
                f"Allowed fields: {sorted(allowed_cols)}"
            )
        if isinstance(raw_val, list):
            if not (1 <= len(raw_val) <= 50) or not all(
                isinstance(v, (str, int, float, bool)) for v in raw_val
            ):
                raise SpatialValidationError(
                    f"Filter list for '{col}' must contain 1..50 scalar values (str, int, float, bool)."
                )
            validated.append((col, list(raw_val)))
        elif isinstance(raw_val, (str, int, float, bool)):
            validated.append((col, [raw_val]))
        else:
            raise SpatialValidationError(
                f"Filter value for '{col}' must be a scalar (str, int, float, bool) or non-empty list of scalars."
            )
    return validated


class LayersCatalog:
    """In-memory validated registry of configured spatial layers."""

    def __init__(self, layers: List[LayerConfig]) -> None:
        self._layers: Dict[str, LayerConfig] = {layer.layer_id: layer for layer in layers}

    def list_layers(self) -> List[LayerConfig]:
        return list(self._layers.values())

    def list_layer_ids(self, source_types: Optional[set[str]] = None) -> List[str]:
        if not source_types:
            return list(self._layers.keys())
        return [lid for lid, cfg in self._layers.items() if cfg.source_type in source_types]

    def has_backend(self, backend: str) -> bool:
        return any(layer.backend == backend for layer in self._layers.values())

    def local_data_dirs(self, backends: Optional[set[str]] = None) -> List[Path]:
        target_backends = backends or {"geoparquet", "cog", "stac_catalog"}
        dirs: List[Path] = []
        seen: set[Path] = set()
        for layer in self._layers.values():
            if layer.backend not in target_backends:
                continue
            raw = (layer.uri_or_table or "").strip()
            if not raw:
                continue
            lower = raw.lower()
            if lower.startswith(("http://", "https://", "/vsicurl/", "s3://", "gs://")):
                continue
            candidate = Path(raw)
            if ".." in candidate.parts:
                continue
            parent = candidate.expanduser().resolve(strict=False).parent
            if parent not in seen:
                seen.add(parent)
                dirs.append(parent)
        return dirs

    def get_layer(self, layer_id: str) -> LayerConfig:
        if layer_id not in self._layers:
            available = ", ".join(self._layers.keys())
            raise SpatialValidationError(
                f"Unknown layer '{layer_id}'. Configured layers: [{available}]"
            )
        return self._layers[layer_id]


def load_layers_catalog(config_path: Optional[Path], data_dir: Path) -> LayersCatalog:
    target = config_path if config_path is not None else _DEFAULT_YAML
    if not target.exists():
        raise FileNotFoundError(f"Layers configuration file not found: {target}")

    raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    raw_layers = raw.get("layers", [])
    if not isinstance(raw_layers, list) or not raw_layers:
        raise ValueError(f"'{target}' must define a non-empty 'layers' list")

    data_dir_str = str(data_dir)
    parsed: List[LayerConfig] = []
    for item in raw_layers:
        if isinstance(item, dict) and isinstance(item.get("uri_or_table"), str):
            item = dict(item)
            item["uri_or_table"] = item["uri_or_table"].replace("${DATA_DIR}", data_dir_str)
        if item.get("backend") in {"duckdb_table", "postgis_view"}:
            _validate_view(item.get("uri_or_table"), "uri_or_table")
        parsed.append(LayerConfig(**item))

    return LayersCatalog(parsed)
