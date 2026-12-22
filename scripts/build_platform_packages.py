"""Validate and package WorkBuddy connector (.zip) and DSH bundle (.tar.gz)."""

from __future__ import annotations

import argparse
import json
import re
import sys
import tarfile
import tomllib
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Dict, List

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_DSH_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


class _CordisJsExpr(str):
    """YAML string tagged with !!js for DeepSeek Harness Cordis patch files."""


class _CordisLoader(yaml.SafeLoader):
    """SafeLoader that preserves DSH !!js expressions."""


def _construct_cordis_js(loader: yaml.Loader, node: yaml.Node) -> _CordisJsExpr:
    return _CordisJsExpr(loader.construct_scalar(node))


_CordisLoader.add_constructor("tag:yaml.org,2002:js", _construct_cordis_js)


def _read_version_from_init(init_path: Path) -> str:
    text = init_path.read_text(encoding="utf-8")
    m = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    if not m:
        raise ValueError(f"Could not find __version__ in {init_path}")
    return m.group(1)


def validate_platform_packages(root: Path = PROJECT_ROOT) -> str:
    """Validate version parity and schemas for WorkBuddy and DSH integration packages."""
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    version = str(pyproject["project"]["version"])

    init_ver = _read_version_from_init(root / "src" / "geo_mcp" / "__init__.py")
    if init_ver != version:
        raise ValueError(f"__init__.py version {init_ver} != pyproject.toml version {version}")

    server_json = json.loads((root / "server.json").read_text(encoding="utf-8"))
    if server_json.get("version") != version:
        raise ValueError(f"server.json version {server_json.get('version')} != {version}")

    mcpb_manifest = json.loads((root / "mcpb" / "manifest.json").read_text(encoding="utf-8"))
    if mcpb_manifest.get("version") != version:
        raise ValueError(f"mcpb/manifest.json version {mcpb_manifest.get('version')} != {version}")

    # 1. Validate WorkBuddy connector
    wb_dir = root / "integrations" / "workbuddy"
    wb_meta = json.loads((wb_dir / "connector-meta.json").read_text(encoding="utf-8"))
    for key in ("name", "version", "displayName", "displayNameEn", "description", "descriptionEn", "minWorkbuddyVersion"):
        if not wb_meta.get(key):
            raise ValueError(f"integrations/workbuddy/connector-meta.json missing required field '{key}'")
    if wb_meta["version"] != version:
        raise ValueError(f"WorkBuddy connector-meta.json version {wb_meta['version']} != {version}")

    wb_mcp = json.loads((wb_dir / "mcp.json").read_text(encoding="utf-8"))
    wb_servers = wb_mcp.get("mcpServers")
    if not isinstance(wb_servers, dict) or "geo-readonly-mcp" not in wb_servers:
        raise ValueError("integrations/workbuddy/mcp.json missing mcpServers['geo-readonly-mcp']")
    if wb_servers["geo-readonly-mcp"].get("type") != "stdio":
        raise ValueError("integrations/workbuddy/mcp.json must declare type='stdio'")

    wb_http = json.loads((wb_dir / "mcp.streamable-http.json").read_text(encoding="utf-8"))
    if wb_http.get("mcpServers", {}).get("geo-readonly-mcp", {}).get("type") != "streamable-http":
        raise ValueError("integrations/workbuddy/mcp.streamable-http.json must declare type='streamable-http'")

    wb_schema = json.loads((wb_dir / "token-schema.json").read_text(encoding="utf-8"))
    if wb_schema.get("type") != "object" or not isinstance(wb_schema.get("properties"), dict):
        raise ValueError("integrations/workbuddy/token-schema.json must be a JSON Schema object")

    svg_root = ET.fromstring((wb_dir / "icon.svg").read_text(encoding="utf-8"))
    if not svg_root.tag.endswith("svg") or not svg_root.attrib.get("viewBox"):
        raise ValueError("integrations/workbuddy/icon.svg must be valid SVG with viewBox")

    skill_path = wb_dir / "skills" / "geo-readonly-spatial" / "SKILL.md"
    skill_text = skill_path.read_text(encoding="utf-8")
    if not skill_text.startswith("---") or "catalog_discover_layers" not in skill_text:
        raise ValueError(f"{skill_path} must include YAML frontmatter and catalog_discover_layers guidance")

    # 2. Validate DSH bundle
    dsh_dir = root / "integrations" / "dsh"
    dsh_pkg = json.loads((dsh_dir / "package.json").read_text(encoding="utf-8"))
    if dsh_pkg.get("version") != version:
        raise ValueError(f"integrations/dsh/package.json version {dsh_pkg.get('version')} != {version}")
    patch_rel = dsh_pkg.get("dsh", {}).get("bundle", {}).get("patch")
    if patch_rel != "cordis.patch.yml":
        raise ValueError("integrations/dsh/package.json must set dsh.bundle.patch = 'cordis.patch.yml'")

    for patch_name, expected_transport in (("cordis.patch.yml", "stdio"), ("cordis.patch.http.yml", "streamable-http")):
        patch_data = yaml.load((dsh_dir / patch_name).read_text(encoding="utf-8"), Loader=_CordisLoader)
        if not isinstance(patch_data, list) or not patch_data:
            raise ValueError(f"integrations/dsh/{patch_name} must be a non-empty YAML list")
        inserts: List[Dict[str, Any]] = []
        for item in patch_data:
            if isinstance(item, dict) and isinstance(item.get("insert"), list):
                inserts.extend(item["insert"])
        if not inserts:
            raise ValueError(f"integrations/dsh/{patch_name} must contain an 'insert' list")
        entry = inserts[0]
        if entry.get("name") != "@deepseek-ai/dsh-mcp-client":
            raise ValueError(f"integrations/dsh/{patch_name} must use '@deepseek-ai/dsh-mcp-client'")
        cfg = entry.get("config", {})
        if cfg.get("transport") != expected_transport:
            raise ValueError(f"integrations/dsh/{patch_name} transport must be '{expected_transport}'")
        sname = str(cfg.get("serverName", ""))
        if not _DSH_SERVER_NAME_RE.match(sname):
            raise ValueError(f"integrations/dsh/{patch_name} invalid serverName '{sname}'")

    if not (dsh_dir / "README.md").is_file():
        raise ValueError("integrations/dsh/README.md is required")

    return version


def build_packages(root: Path = PROJECT_ROOT, output_dir: Path = PROJECT_ROOT / "dist") -> tuple[Path, Path]:
    """Validate and build WorkBuddy flat .zip and DSH .tar.gz archives."""
    validate_platform_packages(root)
    output_dir.mkdir(parents=True, exist_ok=True)

    wb_dir = root / "integrations" / "workbuddy"
    wb_zip_path = output_dir / "geo-readonly-mcp-workbuddy-connector.zip"
    wb_files = [
        "connector-meta.json",
        "mcp.json",
        "token-schema.json",
        "icon.svg",
        "skills/geo-readonly-spatial/SKILL.md",
    ]
    with zipfile.ZipFile(wb_zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel in wb_files:
            zf.write(wb_dir / rel, arcname=rel)

    dsh_dir = root / "integrations" / "dsh"
    dsh_tgz_path = output_dir / "geo-readonly-mcp-dsh-bundle.tar.gz"
    dsh_files = [
        "package.json",
        "cordis.patch.yml",
        "cordis.patch.http.yml",
        "README.md",
    ]
    with tarfile.open(dsh_tgz_path, "w:gz") as tf:
        for rel in dsh_files:
            tf.add(dsh_dir / rel, arcname=f"package/{rel}")

    return wb_zip_path, dsh_tgz_path


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate and package WorkBuddy and DSH integrations.")
    parser.add_argument("--check-only", action="store_true", help="Validate manifests without writing archives")
    parser.add_argument("--output-dir", type=Path, default=PROJECT_ROOT / "dist", help="Output directory for archives")
    args = parser.parse_args(argv)

    version = validate_platform_packages(PROJECT_ROOT)
    if args.check_only:
        print(f"Platform packages validated OK (version {version}).")
        return 0

    wb_zip, dsh_tgz = build_packages(PROJECT_ROOT, args.output_dir.resolve())
    print(f"Validated version {version} and built:")
    print(f"  - {wb_zip}")
    print(f"  - {dsh_tgz}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
