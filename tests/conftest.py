"""Shared pytest fixtures for geo-readonly-mcp."""

from __future__ import annotations

from pathlib import Path
import pytest

from geo_mcp.config import GeoMCPSettings

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def settings(tmp_path: Path) -> GeoMCPSettings:
    return GeoMCPSettings(
        readonly_data_dir=PROJECT_ROOT / "data" / "readonly",
        duckdb_path=PROJECT_ROOT / "data" / "readonly" / "operational.duckdb",
        duckdb_extension_dir=PROJECT_ROOT / ".duckdb_extensions",
        spill_dir=tmp_path / "spill",
        handle_store_dir=tmp_path / "handles",
    )
