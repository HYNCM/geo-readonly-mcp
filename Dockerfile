# Multi-stage hardened Python 3.12-slim production image (~530 MB)
FROM python:3.12-slim AS builder

WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends gcc g++ && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml .
COPY src ./src
RUN python -m venv /opt/venv && \
    /opt/venv/bin/pip install --no-cache-dir --upgrade pip && \
    /opt/venv/bin/pip install --no-cache-dir .

FROM python:3.12-slim AS runtime

# libexpat1 is required by rasterio wheels at runtime (~1 MB)
RUN apt-get update && apt-get install -y --no-install-recommends libexpat1 && rm -rf /var/lib/apt/lists/* && \
    groupadd -g 10001 geomcp && useradd -u 10001 -g geomcp -m -s /usr/sbin/nologin geomcp

COPY --from=builder /opt/venv /opt/venv
WORKDIR /app
COPY src ./src

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    MALLOC_ARENA_MAX=2 \
    PROJ_NETWORK=OFF \
    GDAL_DISABLE_READDIR_ON_OPEN=EMPTY_DIR \
    GDAL_HTTP_MERGE_CONSECUTIVE_RANGES=YES \
    GDAL_HTTP_MULTIPLEX=YES \
    GDAL_INGESTED_BYTES_AT_OPEN=32768 \
    GDAL_HTTP_TIMEOUT=15 \
    GDAL_HTTP_MAX_RETRY=2 \
    GDAL_HTTP_UNSAFESSL=NO \
    GDAL_HTTP_NETRC=NO \
    GDAL_SKIP=VRT,GTI,MEM,PDF,WMS,WFS,WCS,OAPIF,OGCAPI,KMLSuperOverlay,HDF4 \
    CPL_ENABLE_PATH_TRAVERSAL_DETECTION=YES

USER 10001:10001
EXPOSE 8080

ENTRYPOINT ["python", "-m", "geo_mcp.server", "--transport", "streamable-http", "--host", "0.0.0.0", "--port", "8080"]
