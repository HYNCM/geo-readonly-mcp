# Contributing to `geo-readonly-mcp`

Thank you for your interest in contributing!

## Local Development Setup

```bash
git clone https://github.com/HYNCM/geo-readonly-mcp.git
cd geo-readonly-mcp
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev,raster]"
.venv/bin/python scripts/generate_sample_data.py
.venv/bin/pytest -v
```

## Pull Request Checklist

- All 23+ pytest security, geodesy, and golden QA tests pass without warnings.
- Any new YAML/SQL/GDAL feature includes fail-closed validation and regression tests.
- Never log to `stdout` in server modules (`stdio` transport requires clean JSON-RPC frames).
