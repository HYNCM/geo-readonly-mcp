"""Tests for Tencent WorkBuddy & DeepSeek Harness (DSH) packaging, CLI init, and env-var hardening."""

from __future__ import annotations

import importlib.util
import json
import shutil
import tarfile
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import yaml

from geo_mcp.cli import _CordisLoader, run_init
from geo_mcp.config import GeoMCPSettings
from geo_mcp.server import main as server_main

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _load_build_script():
    spec = importlib.util.spec_from_file_location(
        "build_platform_packages",
        PROJECT_ROOT / "scripts" / "build_platform_packages.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_settings_empty_env_coercion_and_server_main_env_precedence(settings, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GEO_MCP_DATA_DIR", "")
    monkeypatch.setenv("GEO_MCP_LAYERS_CONFIG", "   ")
    monkeypatch.setenv("GEO_MCP_POSTGIS_DSN", "")
    monkeypatch.setenv("GEO_MCP_RASTER_EGRESS_PROXY", "")
    monkeypatch.setenv("GEO_MCP_DEFAULT_STDIO_TENANT", "")

    coerced = GeoMCPSettings()
    assert coerced.data_dir is None
    assert coerced.layers_config is None
    assert coerced.postgis_dsn is None
    assert coerced.raster_egress_proxy is None
    assert coerced.default_stdio_tenant == "tenant_bj_metro"

    # Explicit None remains allowed
    explicit_none = GeoMCPSettings(default_stdio_tenant=None)
    assert explicit_none.default_stdio_tenant is None

    # GEO_MCP_DATA_DIR triggers zero-stdout auto-discovery when layers_config is unset
    user_data = tmp_path / "env_data"
    user_data.mkdir()
    shutil.copy2(settings.readonly_data_dir / "insar_ps_points.parquet", user_data / "insar_ps_points.parquet")
    monkeypatch.setenv("GEO_MCP_DATA_DIR", str(user_data))
    monkeypatch.setenv("GEO_MCP_LAYERS_CONFIG", "")

    captured_cfg = {}

    def fake_create_server(cfg, http_mode=False):
        captured_cfg["cfg"] = cfg
        return MagicMock(), MagicMock()

    capsys.readouterr()
    with patch("geo_mcp.server.create_server", side_effect=fake_create_server):
        server_main(["--transport", "stdio"])
    assert capsys.readouterr().out == ""
    assert captured_cfg["cfg"].layers_config is not None
    assert captured_cfg["cfg"].layers_config.exists()

    # GEO_MCP_LAYERS_CONFIG takes precedence over GEO_MCP_DATA_DIR
    custom_yaml = tmp_path / "explicit_layers.yaml"
    custom_yaml.write_text("layers: []\n", encoding="utf-8")
    monkeypatch.setenv("GEO_MCP_LAYERS_CONFIG", str(custom_yaml))
    with patch("geo_mcp.server.create_server", side_effect=fake_create_server):
        server_main(["--transport", "stdio"])
    assert captured_cfg["cfg"].layers_config == custom_yaml


def test_cli_init_workbuddy_stdio_and_http(settings, tmp_path, capsys):
    user_data = tmp_path / "wb_data"
    user_data.mkdir()
    shutil.copy2(settings.readonly_data_dir / "insar_ps_points.parquet", user_data / "insar_ps_points.parquet")

    wb_cfg = tmp_path / "workbuddy_mcp.json"
    original_payload = {"mcpServers": {"existing-tool": {"type": "stdio", "command": "node"}}}
    wb_cfg.write_text(json.dumps(original_payload), encoding="utf-8")

    # --dry-run must not mutate target file
    capsys.readouterr()
    rc_dry = run_init(
        [
            "--data-dir",
            str(user_data),
            "--client",
            "workbuddy",
            "--client-config",
            str(wb_cfg),
            "--dry-run",
        ]
    )
    assert rc_dry == 0
    assert json.loads(wb_cfg.read_text(encoding="utf-8")) == original_payload

    # Merge stdio config with .bak backup (resolves uvx path when available)
    with patch("geo_mcp.cli.shutil.which", return_value="/opt/homebrew/bin/uvx"):
        rc_stdio = run_init(
            [
                "--data-dir",
                str(user_data),
                "--client",
                "workbuddy",
                "--client-config",
                str(wb_cfg),
            ]
        )
    assert rc_stdio == 0
    merged = json.loads(wb_cfg.read_text(encoding="utf-8"))
    assert merged["mcpServers"]["existing-tool"] == {"type": "stdio", "command": "node"}
    wb_entry = merged["mcpServers"]["geo-readonly-mcp"]
    assert wb_entry["type"] == "stdio"
    assert wb_entry["command"] == "/opt/homebrew/bin/uvx"
    assert wb_entry["env"]["PROJ_NETWORK"] == "OFF"
    assert wb_cfg.with_name("workbuddy_mcp.json.bak").exists()

    # --no-resolve-command keeps bare 'uvx'
    with patch("geo_mcp.cli.shutil.which", return_value="/opt/homebrew/bin/uvx"):
        rc_bare = run_init(
            [
                "--data-dir",
                str(user_data),
                "--client",
                "workbuddy",
                "--client-config",
                str(wb_cfg),
                "--no-resolve-command",
            ]
        )
    assert rc_bare == 0
    assert json.loads(wb_cfg.read_text(encoding="utf-8"))["mcpServers"]["geo-readonly-mcp"]["command"] == "uvx"

    # Streamable HTTP without --data-dir
    rc_http = run_init(
        [
            "--client",
            "workbuddy",
            "--transport",
            "streamable-http",
            "--url",
            "https://geo.example.com/mcp",
            "--client-config",
            str(wb_cfg),
        ]
    )
    assert rc_http == 0
    merged_http = json.loads(wb_cfg.read_text(encoding="utf-8"))
    assert merged_http["mcpServers"]["geo-readonly-mcp"]["type"] == "streamable-http"
    assert merged_http["mcpServers"]["geo-readonly-mcp"]["url"] == "https://geo.example.com/mcp"

    # Corrupted JSON fails safely without overwriting
    bad_cfg = tmp_path / "bad_wb.json"
    bad_cfg.write_text("{broken", encoding="utf-8")
    rc_bad = run_init(
        [
            "--data-dir",
            str(user_data),
            "--client",
            "workbuddy",
            "--client-config",
            str(bad_cfg),
        ]
    )
    assert rc_bad == 1
    assert bad_cfg.read_text(encoding="utf-8") == "{broken"


def test_cli_init_dsh_cordis_patch_preserves_js_tags(settings, tmp_path, capsys):
    user_data = tmp_path / "dsh_data"
    user_data.mkdir()
    shutil.copy2(settings.readonly_data_dir / "insar_ps_points.parquet", user_data / "insar_ps_points.parquet")

    patch_path = tmp_path / "cordis.patch.yml"
    initial_patch = """- insert:
    - id: mcp-other
      name: "@deepseek-ai/dsh-mcp-client"
      config:
        serverName: other
        transport: stdio
        command: npx
        args: ["-y", "other-mcp"]
        env:
          API_KEY: !!js process.env.OTHER_KEY
"""
    patch_path.write_text(initial_patch, encoding="utf-8")

    # --dry-run must not mutate target file
    capsys.readouterr()
    rc_dry = run_init(
        [
            "--data-dir",
            str(user_data),
            "--client",
            "dsh",
            "--client-config",
            str(patch_path),
            "--dry-run",
        ]
    )
    assert rc_dry == 0
    assert patch_path.read_text(encoding="utf-8") == initial_patch

    # Actual merge writes .bak, adds mcp-geo-readonly (with resolved uvx), and preserves !!js tag on mcp-other
    with patch("geo_mcp.cli.shutil.which", return_value="/opt/homebrew/bin/uvx"):
        rc_merge = run_init(
            [
                "--data-dir",
                str(user_data),
                "--client",
                "dsh",
                "--client-config",
                str(patch_path),
            ]
        )
    assert rc_merge == 0
    assert patch_path.with_name("cordis.patch.yml.bak").exists()

    updated_text = patch_path.read_text(encoding="utf-8")
    assert "!!js" in updated_text
    parsed = yaml.load(updated_text, Loader=_CordisLoader)
    inserts = parsed[0]["insert"]
    assert len(inserts) == 2
    assert inserts[0]["id"] == "mcp-other"
    assert inserts[1]["id"] == "mcp-geo-readonly"
    assert inserts[1]["name"] == "@deepseek-ai/dsh-mcp-client"
    assert inserts[1]["config"]["serverName"] == "geo_readonly"
    assert inserts[1]["config"]["command"] == "/opt/homebrew/bin/uvx"

    # Re-running with --no-resolve-command is idempotent and keeps bare 'uvx'
    with patch("geo_mcp.cli.shutil.which", return_value="/opt/homebrew/bin/uvx"):
        rc_idempotent = run_init(
            [
                "--data-dir",
                str(user_data),
                "--client",
                "dsh",
                "--client-config",
                str(patch_path),
                "--no-resolve-command",
            ]
        )
    assert rc_idempotent == 0
    parsed_again = yaml.load(patch_path.read_text(encoding="utf-8"), Loader=_CordisLoader)
    assert len(parsed_again[0]["insert"]) == 2
    assert parsed_again[0]["insert"][1]["config"]["command"] == "uvx"

    # Streamable HTTP without --data-dir
    rc_http = run_init(
        [
            "--client",
            "dsh",
            "--transport",
            "streamable-http",
            "--url",
            "https://geo.example.com/mcp",
            "--client-config",
            str(patch_path),
        ]
    )
    assert rc_http == 0
    parsed_http = yaml.load(patch_path.read_text(encoding="utf-8"), Loader=_CordisLoader)
    http_row = next(r for r in parsed_http[0]["insert"] if r["id"] == "mcp-geo-readonly-http")
    assert http_row["config"]["transport"] == "streamable-http"
    assert http_row["config"]["url"] == "https://geo.example.com/mcp"

    # Invalid YAML structure (dict instead of list) fails safely
    bad_yaml = tmp_path / "bad_cordis.yml"
    bad_yaml.write_text("not_a_list: true\n", encoding="utf-8")
    rc_bad = run_init(
        [
            "--data-dir",
            str(user_data),
            "--client",
            "dsh",
            "--client-config",
            str(bad_yaml),
        ]
    )
    assert rc_bad == 1
    assert bad_yaml.read_text(encoding="utf-8") == "not_a_list: true\n"


def test_platform_packages_build_and_reference_configs(tmp_path):
    pkg_mod = _load_build_script()
    version = pkg_mod.validate_platform_packages(PROJECT_ROOT)
    wb_zip, dsh_tgz = pkg_mod.build_packages(PROJECT_ROOT, tmp_path)
    assert wb_zip.exists()
    assert dsh_tgz.exists()

    with zipfile.ZipFile(wb_zip, "r") as zf:
        names = set(zf.namelist())
        assert {
            "connector-meta.json",
            "mcp.json",
            "token-schema.json",
            "icon.svg",
            "skills/geo-readonly-spatial/SKILL.md",
        }.issubset(names)
        assert "README.md" not in names
        meta = json.loads(zf.read("connector-meta.json").decode("utf-8"))
        assert meta["version"] == version

    with tarfile.open(dsh_tgz, "r:gz") as tf:
        members = set(tf.getnames())
        assert {
            "package/package.json",
            "package/cordis.patch.yml",
            "package/cordis.patch.http.yml",
            "package/README.md",
        }.issubset(members)

    # Verify reference config templates in config/
    wb_ref = json.loads((PROJECT_ROOT / "config" / "workbuddy_mcp_config.json").read_text(encoding="utf-8"))
    assert wb_ref["mcpServers"]["geo-readonly-mcp"]["type"] == "stdio"
    wb_http_ref = json.loads((PROJECT_ROOT / "config" / "workbuddy_mcp_http_config.json").read_text(encoding="utf-8"))
    assert wb_http_ref["mcpServers"]["geo-readonly-mcp"]["type"] == "streamable-http"

    dsh_ref = yaml.load(
        (PROJECT_ROOT / "config" / "dsh_cordis_patch.yml").read_text(encoding="utf-8"),
        Loader=_CordisLoader,
    )
    assert dsh_ref[0]["insert"][0]["config"]["transport"] == "stdio"
    dsh_http_ref = yaml.load(
        (PROJECT_ROOT / "config" / "dsh_cordis_patch_http.yml").read_text(encoding="utf-8"),
        Loader=_CordisLoader,
    )
    assert dsh_http_ref[0]["insert"][0]["config"]["transport"] == "streamable-http"
