"""Items 10 & 11: 5-tier payload compression, response budget guard, and OTel isError=True telemetry."""

from __future__ import annotations

import json
import duckdb
import pytest
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from shapely import wkb

from geo_mcp.engines.spatial_math import compress_geometry_geojson
from geo_mcp.middleware.payload_guard import PayloadBudgetExceededError, enforce_response_budget, estimate_tokens
from geo_mcp.middleware.telemetry import init_tracer_provider, trace_mcp_tool


def test_five_tier_payload_compression_on_complex_polygon(settings):
    con = duckdb.connect(str(settings.duckdb_path), read_only=True, config={"extension_directory": str(settings.duckdb_extension_dir)})
    con.execute("LOAD spatial;")
    row = con.execute(
        "SELECT ST_AsGeoJSON(geom), ST_AsWKB(geom) FROM monitoring_zones WHERE zone_id = 'ZONE_COMPLEX_CORRIDOR'"
    ).fetchone()
    con.close()

    raw_geojson = json.loads(row[0])
    geom = wkb.loads(bytes(row[1]))
    compressed = compress_geometry_geojson(geom, decimals=5, simplify_tolerance=0.0005)

    raw_tokens = estimate_tokens(raw_geojson)
    comp_tokens = estimate_tokens(compressed)
    assert comp_tokens < raw_tokens * 0.5


def test_response_budget_guard_prevents_oversize():
    huge = {"rows": ["x" * 1000 for _ in range(200)]}
    with pytest.raises(PayloadBudgetExceededError, match="max_response_bytes"):
        enforce_response_budget(huge, max_bytes=100_000)


def test_otel_span_low_cardinality_and_error_interception():
    exporter = InMemorySpanExporter()
    provider = init_tracer_provider(exporter)
    try:
        with pytest.raises(RuntimeError):
            with trace_mcp_tool(
                "h3_aggregate_region",
                engine="duckdb_h3_ubigint",
                extra_attrs={"lon": 116.65, "lat": 39.92, "geo.h3_res": 9},
            ):
                raise RuntimeError("simulated isError=true")

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        sp = spans[0]
        assert sp.name == "tools/call h3_aggregate_region"
        assert sp.status.status_code == StatusCode.ERROR
        assert sp.attributes.get("error.type") == "tool_error"
        assert sp.attributes.get("gen_ai.tool.name") == "h3_aggregate_region"
        # Raw coordinates must be redacted
        assert "lon" not in sp.attributes
        assert "lat" not in sp.attributes
    finally:
        provider.shutdown()
