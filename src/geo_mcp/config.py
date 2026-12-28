"""Configuration settings for the Lightweight Read-Only Spatial MCP Server."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, List, Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _default_duckdb_extension_dir(project_root: Path = _PROJECT_ROOT) -> Path:
    """Use repo-local .duckdb_extensions in source checkouts; persistent user cache when installed."""
    if (project_root / "pyproject.toml").is_file():
        return project_root / ".duckdb_extensions"
    xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
    cache_root = Path(xdg_cache).expanduser() if xdg_cache else (Path.home() / ".cache")
    return cache_root / "geo-readonly-mcp" / "duckdb_extensions"


class GeoMCPSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="GEO_MCP_",
        env_file=".env",
        extra="ignore",
    )

    readonly_data_dir: Path = Field(default=_PROJECT_ROOT / "data" / "readonly")
    duckdb_path: Path = Field(default=_PROJECT_ROOT / "data" / "readonly" / "operational.duckdb")
    duckdb_extension_dir: Path = Field(default_factory=_default_duckdb_extension_dir)
    layers_config: Optional[Path] = Field(default=None)
    data_dir: Optional[Path] = Field(default=None)
    spill_dir: Path = Field(default=Path("/tmp/geo_mcp_spill"))
    handle_store_dir: Path = Field(default=Path("/tmp/geo_mcp_handles"))

    # Optional PostGIS 3.7 read-only replica DSN
    postgis_dsn: Optional[str] = Field(default=None)

    # Security & SSRF
    allowed_raster_domains: List[str] = Field(
        default_factory=lambda: ["data.example.org", "stac.example.org"]
    )
    raster_egress_proxy: Optional[str] = Field(default=None)
    allow_http_redirects: bool = Field(default=False)
    allowed_hosts: List[str] = Field(
        default_factory=lambda: ["127.0.0.1", "localhost", "127.0.0.1:8080", "localhost:8080"]
    )
    allowed_origins: List[str] = Field(
        default_factory=lambda: ["http://127.0.0.1", "http://localhost", "https://claude.ai"]
    )

    # Multi-tenant & OAuth 2.1 Resource Server (HTTP mode)
    default_stdio_tenant: Optional[str] = Field(default="tenant_bj_metro")
    oauth_required: bool = Field(default=False)
    oauth_issuer: str = Field(default="https://auth.example.com")
    oauth_audience: str = Field(default="https://geo-mcp.example.com/mcp")
    oauth_jwks_secret: str = Field(default="dev-only-replace-in-production-32bytes")
    oauth_max_ttl_seconds: int = Field(default=3600)

    # Guardrails & Budgets
    max_response_bytes: int = Field(default=100_000)
    max_polyfill_cells: int = Field(default=50_000)
    max_aoi_vertices: int = Field(default=2_000)
    max_raster_aoi_km2: float = Field(default=25.0)
    max_raster_window_px: int = Field(default=4096)
    default_min_k: int = Field(default=5)
    handle_ttl_seconds: int = Field(default=1800)
    protocol_version: str = Field(default="2026-07-28")

    @field_validator("layers_config", "data_dir", "postgis_dsn", "raster_egress_proxy", mode="before")
    @classmethod
    def _empty_str_to_none(cls, v: Any) -> Any:
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @field_validator("default_stdio_tenant", mode="before")
    @classmethod
    def _empty_tenant_to_default(cls, v: Any) -> Any:
        if isinstance(v, str) and not v.strip():
            return "tenant_bj_metro"
        return v
