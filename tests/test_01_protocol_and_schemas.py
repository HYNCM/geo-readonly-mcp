"""Item 1: Protocol consistency, stdio stdout cleanliness, and tool schema snapshot."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastmcp import Client

from geo_mcp.server import create_server

PROJECT_ROOT = Path(__file__).resolve().parents[1]

EXPECTED_TOOLS = {
    "catalog_discover_layers",
    "vector_query_nearby",
    "vector_spatial_summary",
    "h3_aggregate_region",
    "raster_inspect_stac_cog",
    "raster_zonal_stats_h3",
    "resource_fetch_handle",
}


async def test_all_7_tools_registered_with_readonly_annotations(settings):
    mcp, ctx = create_server(settings)
    try:
        async with Client(mcp) as client:
            tools = await client.list_tools()
            names = {t.name for t in tools}
            assert names == EXPECTED_TOOLS
            for t in tools:
                assert t.annotations is not None
                assert t.annotations.read_only_hint is True
                assert t.annotations.destructive_hint is False
            by_name = {t.name: t for t in tools}
            assert "filters" in (by_name["vector_query_nearby"].input_schema.get("properties") or {})
            assert "filters" in (by_name["vector_spatial_summary"].input_schema.get("properties") or {})
            assert "filters" in (by_name["h3_aggregate_region"].input_schema.get("properties") or {})
            assert "asset_key" in (by_name["raster_inspect_stac_cog"].input_schema.get("properties") or {})
            assert "asset_key" in (by_name["raster_zonal_stats_h3"].input_schema.get("properties") or {})

            cat = (await client.call_tool("catalog_discover_layers", {"source_type": "vector"})).data
            infra = next(l for l in cat["layers"] if l["layer_id"] == "infrastructure_assets")
            assert "asset_id" in infra["field_types"]
            assert "risk_level" in infra["sample_groups"]
    finally:
        ctx.duckdb.close()


def test_stdio_stdout_contains_only_valid_jsonrpc():
    proc = subprocess.Popen(
        [sys.executable, "-m", "geo_mcp.server", "--transport", "stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(PROJECT_ROOT),
        text=True,
    )
    init_msg = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
        }
    )
    notif_msg = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
    list_msg = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})

    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(init_msg + "\n")
    proc.stdin.flush()
    line1 = proc.stdout.readline()

    proc.stdin.write(notif_msg + "\n" + list_msg + "\n")
    proc.stdin.flush()
    line2 = proc.stdout.readline()

    proc.stdin.close()
    proc.wait(timeout=10)

    lines = [ln for ln in (line1, line2) if ln.strip()]
    assert len(lines) == 2
    for ln in lines:
        frame = json.loads(ln)
        assert frame.get("jsonrpc") == "2.0"
