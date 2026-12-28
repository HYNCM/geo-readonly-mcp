"""Strict Pydantic v2 input/output contracts for the 7 atomic spatial tools."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field, model_validator


class BBoxWGS84(BaseModel):
    """WGS84 / CGCS2000 bounding box in strict (lon, lat) order."""

    min_lon: float = Field(..., ge=-180.0, le=180.0, description="Minimum longitude in EPSG:4326")
    min_lat: float = Field(..., ge=-90.0, le=90.0, description="Minimum latitude in EPSG:4326")
    max_lon: float = Field(..., ge=-180.0, le=180.0, description="Maximum longitude in EPSG:4326")
    max_lat: float = Field(..., ge=-90.0, le=90.0, description="Maximum latitude in EPSG:4326")

    @model_validator(mode="after")
    def validate_order(self) -> "BBoxWGS84":
        if self.min_lon >= self.max_lon:
            raise ValueError(f"min_lon ({self.min_lon}) must be strictly less than max_lon ({self.max_lon})")
        if self.min_lat >= self.max_lat:
            raise ValueError(f"min_lat ({self.min_lat}) must be strictly less than max_lat ({self.max_lat})")
        return self


class LayerCatalogItem(BaseModel):
    layer_id: str
    title: str
    source_type: Literal["vector", "lakehouse", "raster", "stac"]
    engine: str
    crs: str = "EPSG:4326"
    crs_epoch: str = "CGCS2000 (ITRF97@2000.0)"
    vertical_datum: Optional[str] = None
    row_count: Optional[int] = None
    recommended_h3_res: Optional[int] = None
    bbox_wgs84: List[float]
    fields: List[str]
    field_types: Dict[str, str] = Field(default_factory=dict)
    sample_groups: Dict[str, List[Any]] = Field(default_factory=dict)
    asset_keys: List[str] = Field(default_factory=list)
    uri_or_table: str


class CatalogDiscoverResponse(BaseModel):
    layers: List[LayerCatalogItem]
    total_matched: int
    ttlMs: int = 300_000
    cacheScope: Literal["public", "tenant"] = "public"
    notes: List[str] = Field(default_factory=list)


class NearbyFeature(BaseModel):
    id: str
    name: Optional[str] = None
    asset_type: Optional[str] = None
    risk_level: Optional[str] = None
    distance_m: float
    velocity_mm_yr: Optional[float] = None
    elevation_m: Optional[float] = None
    vertical_datum: Optional[str] = None
    lon: float
    lat: float
    geometry: Optional[Dict[str, Any]] = None


class VectorNearbyResponse(BaseModel):
    layer: str
    engine: str
    crs: str = "EPSG:4326"
    crs_epoch: str = "CGCS2000 (ITRF97@2000.0)"
    vertical_datum: str = "1985 National Height Datum (Qingdao)"
    query_center: Dict[str, float]
    radius_m: float
    count: int
    payload_tier: str
    token_estimate: int
    features: List[NearbyFeature]


class VectorSummaryResponse(BaseModel):
    layer: str
    engine: str
    crs: str = "EPSG:4326"
    crs_epoch: str = "CGCS2000 (ITRF97@2000.0)"
    aoi_area_km2: float
    aoi_bbox: List[float]
    total_matched: int
    groups: List[Dict[str, Any]]
    result_handle: Optional[str] = None
    payload_tier: str
    token_estimate: int
    warnings: List[str] = Field(default_factory=list)


class H3CellMetric(BaseModel):
    h3: str = Field(..., description="15-char hex H3 index (serialized from UBIGINT at JSON boundary)")
    count: int
    area_km2: float
    density_per_km2: float
    mean_velocity_mm_yr: float
    min_velocity_mm_yr: float
    p10_velocity_mm_yr: float


class H3AggregateResponse(BaseModel):
    dataset: str
    engine: str
    h3_res: int
    min_k: int
    suppressed_cells: int
    returned_cells: int
    cells: List[H3CellMetric]
    payload_tier: str = "Tier-3 (H3 Hexagon Summary)"
    token_estimate: int
    warnings: List[str] = Field(default_factory=list)


class RasterInspectResponse(BaseModel):
    asset_uri: str
    driver: str
    crs: str
    crs_epoch: str
    vertical_datum: str
    width: int
    height: int
    band_count: int
    pixel_size_deg: List[float]
    bounds_wgs84: List[float]
    nodata: Optional[float] = None
    overviews: List[List[int]]
    tags: Dict[str, str]
    pixels_downloaded: int = 0


class RasterH3ZoneStat(BaseModel):
    h3: str
    area_km2: float
    valid_frac: float
    mean: Optional[float] = None
    min: Optional[float] = None
    max: Optional[float] = None
    p50: Optional[float] = None
    p90: Optional[float] = None


class RasterZonalStatsResponse(BaseModel):
    asset_uri: str
    engine: str
    band: int
    h3_res: int
    aoi_area_km2: float
    vertical_datum: str
    crs_epoch: str
    scl_mask_applied: bool
    cells: List[RasterH3ZoneStat]
    token_estimate: int
    warnings: List[str] = Field(default_factory=list)


class ResourceFetchResponse(BaseModel):
    handle_id: str
    format: str
    total_records: int
    offset: int
    limit: int
    returned_records: int
    data: Any
    token_estimate: int
