"""OpenTelemetry GenAI/MCP observability with low-cardinality spans and isError interception."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter
from opentelemetry.trace import Status, StatusCode


def init_tracer_provider(exporter: Optional[SpanExporter] = None) -> TracerProvider:
    provider = TracerProvider(resource=Resource.create({"service.name": "geo-readonly-mcp"}))
    if exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return provider


@contextmanager
def trace_mcp_tool(
    tool_name: str,
    engine: str,
    protocol_version: str = "2026-07-28",
    extra_attrs: Optional[Dict[str, Any]] = None,
) -> Iterator[trace.Span]:
    """Emit OTel span `tools/call <tool_name>` with redacted attributes and explicit ERROR on failure."""
    tracer = trace.get_tracer("geo_mcp")
    # Low-cardinality span name per Doc 7.2 (no coordinates or URIs in span name!)
    span_name = f"tools/call {tool_name}"
    with tracer.start_as_current_span(span_name) as span:
        span.set_attribute("mcp.method.name", "tools/call")
        span.set_attribute("gen_ai.tool.name", tool_name)
        span.set_attribute("mcp.protocol.version", protocol_version)
        span.set_attribute("geo.engine", engine)
        if extra_attrs:
            for k, v in extra_attrs.items():
                if k in {"lon", "lat", "aoi_geojson", "coordinates"}:
                    continue
                span.set_attribute(k, v)
        try:
            yield span
        except Exception as exc:
            # Intercept ToolError / isError=True so HTTP 200 doesn't mask failures
            span.set_attribute("error.type", "tool_error")
            span.set_status(Status(StatusCode.ERROR, str(exc)))
            raise
