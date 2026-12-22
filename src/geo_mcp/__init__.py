"""Lightweight Read-Only Spatial MCP Server package.

Set GDAL/PROJ hardening environment variables BEFORE any submodule imports rasterio/GDAL,
because GDAL registers drivers once at library initialization time.
"""

import os

os.environ.setdefault("PROJ_NETWORK", "OFF")
os.environ.setdefault("GDAL_SKIP", "VRT,GTI,MEM,PDF,WMS,WFS,WCS,OAPIF,OGCAPI,KMLSuperOverlay,HDF4")
os.environ.setdefault("GDAL_DRIVER_PATH", "disable")
os.environ.setdefault("CPL_ENABLE_PATH_TRAVERSAL_DETECTION", "YES")

__version__ = "0.4.0"
