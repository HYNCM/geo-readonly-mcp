"""Item 2: OAuth 2.1 Resource Server (RFC 9728/8707/9207), No Token Passthrough, Host/Origin 421/403, -32020."""

from __future__ import annotations

import time
import jwt
from starlette.testclient import TestClient

from geo_mcp.config import GeoMCPSettings
from geo_mcp.security.auth import OAuth2ResourceServer
from geo_mcp.server import create_http_app


def _make_token(settings: GeoMCPSettings, **overrides) -> str:
    now = int(time.time())
    payload = {
        "sub": "analyst_01",
        "tenant_id": "tenant_bj_metro",
        "iss": settings.oauth_issuer,
        "aud": settings.oauth_audience,
        "scope": "geo:read geo:raster:read",
        "iat": now,
        "exp": now + 600,
    }
    payload.update(overrides)
    return jwt.encode(payload, settings.oauth_jwks_secret, algorithm="HS256")


def test_oauth_well_known_and_host_origin_and_header_mismatch(settings):
    settings.oauth_required = True
    app = create_http_app(settings)
    with TestClient(app) as client:
        # 1. RFC 9728 metadata
        r = client.get("/.well-known/oauth-protected-resource", headers={"Host": "127.0.0.1:8080"})
        assert r.status_code == 200
        assert r.json()["resource"] == settings.oauth_audience

        # 2. Invalid Host -> 421
        r_host = client.get("/.well-known/oauth-protected-resource", headers={"Host": "evil.attacker.com"})
        assert r_host.status_code == 421

        # 3. Untrusted Origin -> 403
        r_origin = client.get(
            "/.well-known/oauth-protected-resource",
            headers={"Host": "127.0.0.1:8080", "Origin": "https://evil.example.com"},
        )
        assert r_origin.status_code == 403

        # 4. Audience mismatch -> 401
        bad_aud = _make_token(settings, aud="https://other-service.example.com")
        r_aud = client.post(
            "/mcp",
            headers={"Host": "127.0.0.1:8080", "Authorization": f"Bearer {bad_aud}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert r_aud.status_code == 401

        # 5. Expired token -> 401
        expired = _make_token(settings, exp=int(time.time()) - 10, iat=int(time.time()) - 100)
        r_exp = client.post(
            "/mcp",
            headers={"Host": "127.0.0.1:8080", "Authorization": f"Bearer {expired}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert r_exp.status_code == 401

        # 6. MCP-Protocol-Version header mismatch -> -32020
        good_tok = _make_token(settings)
        r_ver = client.post(
            "/mcp",
            headers={
                "Host": "127.0.0.1:8080",
                "Authorization": f"Bearer {good_tok}",
                "MCP-Protocol-Version": "2026-07-28",
            },
            json={
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/list",
                "params": {"_meta": {"protocolVersion": "2025-11-25"}},
            },
        )
        assert r_ver.status_code == 400
        assert r_ver.json()["error"]["code"] == -32020


def test_no_token_passthrough(settings):
    oauth = OAuth2ResourceServer(settings.oauth_issuer, settings.oauth_audience, settings.oauth_jwks_secret)
    tok = _make_token(settings)
    principal = oauth.verify_bearer_token(f"Bearer {tok}")
    assert principal.tenant_id == "tenant_bj_metro"

    downstream = oauth.build_downstream_headers(
        {"Authorization": f"Bearer {tok}", "X-Request-Id": "req-1"},
        principal=principal,
    )
    assert "Authorization" not in downstream
    assert downstream["X-Audit-Tenant"] == "tenant_bj_metro"


def test_http_jwt_missing_tenant_claim_rejected(settings):
    settings.oauth_required = True
    app = create_http_app(settings)
    no_tenant_tok = _make_token(settings, tenant_id=None)
    with TestClient(app) as client:
        r = client.post(
            "/mcp",
            headers={"Host": "127.0.0.1:8080", "Authorization": f"Bearer {no_tenant_tok}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert r.status_code == 403
