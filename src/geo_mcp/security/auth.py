"""OAuth 2.1 Resource Server (RFC 9728, RFC 8707, RFC 9207, No Token Passthrough),
Host/Origin protection (421/403), and MCP 2026-07-28 protocol header consistency (-32020).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional
from urllib.parse import urlparse

import jwt


class AuthError(Exception):
    """HTTP 401/403 authentication or authorization failure."""

    def __init__(self, message: str, status_code: int = 401) -> None:
        super().__init__(message)
        self.status_code = status_code


class HostOriginError(Exception):
    """HTTP 421/403 Host or Origin validation failure."""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class HeaderMismatchError(Exception):
    """MCP 2026-07-28 HeaderMismatchError (-32020)."""

    code = -32020

    def __init__(self, message: str) -> None:
        super().__init__(message)


@dataclass(frozen=True)
class AuthenticatedPrincipal:
    subject: str
    tenant_id: str
    scopes: List[str]
    issuer: str
    audience: str


class OAuth2ResourceServer:
    """Stateless OAuth 2.1 Resource Server enforcing aud/iss/exp/tenant binding."""

    def __init__(
        self,
        issuer: str,
        audience: str,
        jwks_secret: str,
        algorithms: Iterable[str] = ("HS256",),
        max_ttl_seconds: int = 3600,
    ) -> None:
        self.issuer = issuer
        self.audience = audience
        self.jwks_secret = jwks_secret
        self.algorithms = list(algorithms)
        self.max_ttl_seconds = max_ttl_seconds

    def protected_resource_metadata(self) -> Dict[str, Any]:
        """RFC 9728 /.well-known/oauth-protected-resource metadata."""
        return {
            "resource": self.audience,
            "authorization_servers": [self.issuer],
            "scopes_supported": ["geo:read", "geo:raster:read", "geo:h3:aggregate"],
            "bearer_methods_supported": ["header"],
            "pkce_code_challenge_methods_supported": ["S256"],
        }

    def verify_bearer_token(self, auth_header: Optional[str], required_scope: Optional[str] = None) -> AuthenticatedPrincipal:
        if not auth_header or not auth_header.startswith("Bearer "):
            raise AuthError("Missing or malformed Bearer token", status_code=401)

        token = auth_header[len("Bearer ") :].strip()
        if not token:
            raise AuthError("Empty Bearer token", status_code=401)

        try:
            claims = jwt.decode(
                token,
                self.jwks_secret,
                algorithms=self.algorithms,
                audience=self.audience,
                issuer=self.issuer,
                options={"require": ["exp", "sub", "aud", "iss"]},
            )
        except jwt.ExpiredSignatureError as exc:
            raise AuthError("Access token expired", status_code=401) from exc
        except jwt.InvalidAudienceError as exc:
            raise AuthError("Token audience does not match MCP resource URI", status_code=401) from exc
        except jwt.InvalidIssuerError as exc:
            raise AuthError("Token issuer mismatch (RFC 9207)", status_code=401) from exc
        except jwt.PyJWTError as exc:
            raise AuthError(f"Invalid access token: {exc}", status_code=401) from exc

        iat = claims.get("iat")
        exp = claims.get("exp")
        if isinstance(iat, (int, float)) and isinstance(exp, (int, float)):
            if (exp - iat) > self.max_ttl_seconds:
                raise AuthError("Token lifetime exceeds max allowed TTL", status_code=401)
        elif isinstance(exp, (int, float)) and (exp - time.time()) > self.max_ttl_seconds:
            raise AuthError("Token expiration window exceeds max allowed TTL", status_code=401)

        tenant_id = claims.get("tenant_id") or claims.get("org_id")
        if not tenant_id or not isinstance(tenant_id, str):
            raise AuthError("Verified token missing required tenant_id/org_id claim", status_code=403)

        raw_scope = claims.get("scope", "")
        scopes = raw_scope.split() if isinstance(raw_scope, str) else list(raw_scope)
        if required_scope and required_scope not in scopes:
            raise AuthError(f"Insufficient scope: '{required_scope}' required", status_code=403)

        return AuthenticatedPrincipal(
            subject=str(claims["sub"]),
            tenant_id=tenant_id,
            scopes=scopes,
            issuer=str(claims["iss"]),
            audience=str(claims["aud"]),
        )

    @staticmethod
    def build_downstream_headers(
        inbound_headers: Mapping[str, str],
        principal: Optional[AuthenticatedPrincipal] = None,
        delegated_service_token: Optional[str] = None,
    ) -> Dict[str, str]:
        """Enforce No Token Passthrough: never forward client Authorization Bearer tokens downstream."""
        out: Dict[str, str] = {}
        for k, v in inbound_headers.items():
            if k.lower() in {"authorization", "cookie", "proxy-authorization"}:
                continue
            out[k] = v
        if delegated_service_token:
            out["Authorization"] = f"Bearer {delegated_service_token}"
        if principal:
            out["X-Audit-Sub"] = principal.subject
            out["X-Audit-Tenant"] = principal.tenant_id
        return out


def validate_host_origin(
    host: Optional[str],
    origin: Optional[str],
    allowed_hosts: Iterable[str],
    allowed_origins: Iterable[str],
    require_origin: bool = False,
) -> None:
    """Validate Host (421) and Origin (403) headers against allowlists (CVE-2025-49596 defense)."""
    host_norm = (host or "").strip().lower()
    allowed_host_set = {h.lower() for h in allowed_hosts}
    if not host_norm or host_norm not in allowed_host_set:
        raise HostOriginError(f"Misdirected or untrusted Host header: '{host}'", status_code=421)

    if origin is None:
        if require_origin:
            raise HostOriginError("Missing Origin header", status_code=403)
        return

    parsed = urlparse(origin.strip())
    origin_base = f"{parsed.scheme.lower()}://{parsed.hostname.lower()}" if parsed.scheme and parsed.hostname else ""
    allowed_origin_set = {o.lower().rstrip("/") for o in allowed_origins}
    if not origin_base or (origin_base not in allowed_origin_set and origin.strip().lower().rstrip("/") not in allowed_origin_set):
        raise HostOriginError(f"Untrusted Origin header: '{origin}'", status_code=403)


def check_mcp_protocol_headers(
    http_headers: Mapping[str, str],
    meta_protocol_version: Optional[str],
    expected_version: str = "2026-07-28",
) -> None:
    """Enforce MCP 2026-07-28 HTTP header vs _meta.protocolVersion consistency (-32020)."""
    header_ver = None
    for k, v in http_headers.items():
        if k.lower() == "mcp-protocol-version":
            header_ver = v.strip()
            break

    if header_ver and meta_protocol_version and header_ver != meta_protocol_version:
        raise HeaderMismatchError(
            f"MCP-Protocol-Version header '{header_ver}' != _meta.protocolVersion '{meta_protocol_version}'"
        )
    if header_ver and header_ver not in {expected_version, "2025-11-25", "2025-06-18", "2025-03-26"}:
        raise HeaderMismatchError(f"Unsupported MCP-Protocol-Version '{header_ver}'")
