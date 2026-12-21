"""Explicit geo:// result handle store with CSPRNG IDs, TTL, and tenant binding."""

from __future__ import annotations

import json
import secrets
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


class HandleNotFoundError(KeyError):
    """Raised when a geo:// handle is missing, expired, or belongs to another tenant."""


class HandleStore:
    """Stores large query results out-of-band so LLM context stays compact."""

    def __init__(self, store_dir: Path, ttl_seconds: int = 1800) -> None:
        self.store_dir = store_dir
        self.ttl_seconds = ttl_seconds
        self.store_dir.mkdir(parents=True, exist_ok=True)

    def create_handle(
        self,
        records: List[Dict[str, Any]],
        owner_tenant: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> str:
        if not owner_tenant:
            raise ValueError("owner_tenant is required for multi-tenant handle isolation")
        handle_id = f"q_{secrets.token_hex(8)}"
        payload = {
            "handle_id": handle_id,
            "created_at": time.time(),
            "expires_at": time.time() + self.ttl_seconds,
            "owner_tenant": owner_tenant,
            "metadata": metadata or {},
            "records": records,
        }
        path = self.store_dir / f"{handle_id}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return handle_id

    def fetch(
        self,
        handle_id: str,
        fmt: str = "geojson_simplified",
        offset: int = 0,
        limit: int = 50,
        caller_tenant: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not handle_id.startswith("q_") or "/" in handle_id or ".." in handle_id:
            raise HandleNotFoundError(f"Invalid handle format: '{handle_id}'")

        path = self.store_dir / f"{handle_id}.json"
        if not path.exists():
            raise HandleNotFoundError(f"Handle '{handle_id}' not found")

        payload = json.loads(path.read_text(encoding="utf-8"))
        if time.time() > float(payload.get("expires_at", 0)):
            path.unlink(missing_ok=True)
            raise HandleNotFoundError(f"Handle '{handle_id}' has expired")

        owner = payload.get("owner_tenant")
        if not owner or not caller_tenant or owner != caller_tenant:
            raise HandleNotFoundError(f"Handle '{handle_id}' is not accessible to current tenant")

        records = payload.get("records", [])
        sliced = records[offset : offset + limit]

        if fmt == "geojson_simplified":
            features = []
            for rec in sliced:
                geom = rec.get("geometry")
                if not geom and "lon" in rec and "lat" in rec:
                    geom = {"type": "Point", "coordinates": [round(float(rec["lon"]), 5), round(float(rec["lat"]), 5)]}
                props = {k: v for k, v in rec.items() if k != "geometry"}
                features.append({"type": "Feature", "geometry": geom, "properties": props})
            data: Any = {"type": "FeatureCollection", "features": features}
        else:
            data = sliced

        return {
            "handle_id": handle_id,
            "format": fmt,
            "total_records": len(records),
            "offset": offset,
            "limit": limit,
            "returned_records": len(sliced),
            "data": data,
        }
