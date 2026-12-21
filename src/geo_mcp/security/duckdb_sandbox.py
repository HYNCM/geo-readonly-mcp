"""DuckDB 2.0 irreversible 4-stage read-only sandbox & SQL template guard."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterable, List, Optional

import duckdb

from geo_mcp.security.ssrf import SecurityViolationError

_FORBIDDEN_SQL_PATTERNS = (
    re.compile(r"\bST_Read\b", re.IGNORECASE),
    re.compile(r"\bST_Read_Meta\b", re.IGNORECASE),
    re.compile(r"\bCOPY\b", re.IGNORECASE),
    re.compile(r"\bATTACH\b", re.IGNORECASE),
    re.compile(r"\bINSTALL\b", re.IGNORECASE),
    re.compile(r"\bLOAD\b", re.IGNORECASE),
    re.compile(r"\bSET\b", re.IGNORECASE),
    re.compile(r"\bPRAGMA\b", re.IGNORECASE),
)


def assert_safe_sql_template(sql: str) -> None:
    """Block GDAL-in-DuckDB bypasses (ST_Read/COPY) and config mutation statements."""
    for pat in _FORBIDDEN_SQL_PATTERNS:
        if pat.search(sql):
            raise SecurityViolationError(
                f"DuckDB SQL policy blocked forbidden statement/function matching '{pat.pattern}'"
            )


class DuckDBSandbox:
    """Creates a locked, read-only DuckDB connection following the 4-stage sequence."""

    def __init__(
        self,
        db_path: Optional[Path],
        allowed_dirs: Iterable[Path],
        spill_dir: Path,
        extension_dir: Optional[Path] = None,
        threads: int = 4,
        memory_limit: str = "2GB",
        max_temp_size: str = "1GB",
        allow_memory_fallback: bool = True,
    ) -> None:
        self.db_path = db_path
        self.allowed_dirs = list(allowed_dirs)
        self.spill_dir = spill_dir
        self.extension_dir = extension_dir
        self.threads = threads
        self.memory_limit = memory_limit
        self.max_temp_size = max_temp_size
        self.allow_memory_fallback = allow_memory_fallback
        self.has_h3_ext = False

    def connect_locked(self) -> duckdb.DuckDBPyConnection:
        self.spill_dir.mkdir(parents=True, exist_ok=True)

        # Stage 0: Open persistent DB strictly in read_only mode, or fall back to locked :memory:
        cfg = {}
        if self.extension_dir and self.extension_dir.exists():
            cfg["extension_directory"] = str(self.extension_dir)

        if self.db_path is not None and self.db_path.exists():
            con = duckdb.connect(str(self.db_path), read_only=True, config=cfg)
        elif self.allow_memory_fallback:
            # NOTE: DuckDB rejects read_only=True on :memory: connections.
            con = duckdb.connect(":memory:", config=cfg)
        else:
            raise FileNotFoundError(f"DuckDB database not found: {self.db_path}")

        # Inspect available settings before locking
        available_settings = {
            row[0] for row in con.execute("SELECT name FROM duckdb_settings()").fetchall()
        }

        # Stage 1: Load ONLY pre-installed signed extensions before disabling community/autoload
        try:
            con.execute("LOAD spatial;")
        except duckdb.Error as exc:
            raise RuntimeError(
                "DuckDB 'spatial' extension is not installed or could not be loaded. "
                "Run 'geo-readonly-mcp doctor' to inspect extension status, or pre-install via "
                "python -c \"import duckdb; duckdb.connect().execute('INSTALL spatial;')\"."
            ) from exc
        try:
            con.execute("LOAD h3;")
            self.has_h3_ext = True
        except duckdb.Error:
            self.has_h3_ext = False

        # Stage 2: Lock extension supply chain, secrets, axis order, and resource quotas
        stage2_settings = [
            ("autoload_known_extensions", "false"),
            ("autoinstall_known_extensions", "false"),
            ("allow_unsigned_extensions", "false"),
            ("allow_community_extensions", "false"),
            ("allow_extension_repositories", "'forbidden'"),
            ("allow_unredacted_secrets", "false"),
            ("allow_persistent_secrets", "false"),
            ("geometry_always_xy", "true"),
            ("threads", str(self.threads)),
            ("memory_limit", f"'{self.memory_limit}'"),
            ("temp_directory", f"'{self.spill_dir}'"),
            ("max_temp_directory_size", f"'{self.max_temp_size}'"),
        ]
        for name, val in stage2_settings:
            if name in available_settings:
                con.execute(f"SET {name} = {val};")

        # Stage 3: Allowlist readable directories + spill directory (include realpath for macOS /tmp)
        dir_entries: List[str] = []
        for d in [*self.allowed_dirs, self.spill_dir]:
            s_raw = str(d)
            s_real = os.path.realpath(d)
            for candidate in (s_raw, s_real):
                if candidate not in dir_entries:
                    dir_entries.append(candidate)

        quoted_dirs = ", ".join(f"'{p.replace(chr(39), chr(39) * 2)}'" for p in dir_entries)
        if "allowed_directories" in available_settings:
            con.execute(f"SET allowed_directories = [{quoted_dirs}];")

        # Stage 4 (Irreversible, MUST be last): disable external access & freeze configuration
        con.execute("SET enable_external_access = false;")
        con.execute("SET lock_configuration = true;")

        return con
