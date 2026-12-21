"""5-tier spatial payload compression & response token/byte budget guard."""

from __future__ import annotations

import json
from typing import Any


class PayloadBudgetExceededError(ValueError):
    """Raised when structured output exceeds max_response_bytes (prevents corrupt JSON truncation)."""


def estimate_tokens(payload: Any) -> int:
    """Estimate BPE tokens for spatial JSON (~3.2 chars/token per Doc 5.2)."""
    serialized = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return max(1, int(round(len(serialized) / 3.2)))


def enforce_response_budget(payload: Any, max_bytes: int = 100_000) -> int:
    """Validate serialized byte size against max_bytes; return byte size or raise actionable error."""
    serialized = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    size_bytes = len(serialized.encode("utf-8"))
    if size_bytes > max_bytes:
        raise PayloadBudgetExceededError(
            f"Response size ({size_bytes:,} bytes) exceeds max_response_bytes={max_bytes:,}. "
            "Reduce limit, set include_geometry=false, or use h3_aggregate_region / resource_fetch_handle."
        )
    return size_bytes
