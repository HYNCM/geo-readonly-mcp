"""GDAL/Rasterio URI validation, driver allowlist enforcement, and SSRF defense."""

from __future__ import annotations

import ipaddress
import os
import socket
from pathlib import Path
from typing import Iterable, List, Optional
from urllib.parse import urljoin, urlparse

import httpx


class SecurityViolationError(ValueError):
    """Raised when a raster URI or network target violates read-only SSRF/driver policy."""


DANGEROUS_PREFIXES = (
    "mem:",
    "/vsimem/",
    "/vsitar/",
    "/vsizip/",
    "/vsigzip/",
    "/vsisubfile/",
    "vrt:",
    "gti:",
    "wms:",
    "wfs:",
    "wcs:",
    "oapif:",
    "ogcapi:",
)

ALLOWED_GDAL_DRIVERS = ("GTiff", "COG", "Zarr")

_NAT64_WELL_KNOWN = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.IPv6Network("64:ff9b:1::/48")
_IPV4_TRANSLATED = ipaddress.IPv6Network("::ffff:0:0:0/96")


def _is_forbidden_ip_obj(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    ):
        return True

    if isinstance(ip, ipaddress.IPv6Address):
        embedded_v4: List[ipaddress.IPv4Address] = []
        if ip.ipv4_mapped is not None:
            embedded_v4.append(ip.ipv4_mapped)
        if ip.sixtofour is not None:
            embedded_v4.append(ip.sixtofour)
        if ip.teredo is not None:
            embedded_v4.extend(ip.teredo)
        if ip in _NAT64_WELL_KNOWN or ip in _NAT64_LOCAL or ip in _IPV4_TRANSLATED:
            embedded_v4.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        # ISATAP (RFC 5214): IID bits [63:32] equal 0x00005EFE (ignoring U/L bit)
        if ((int(ip) >> 32) & 0xFDFFFFFF) == 0x00005EFE:
            embedded_v4.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        if any(_is_forbidden_ip_obj(v4) for v4 in embedded_v4):
            return True

    return False


def _is_forbidden_ip(ip_str: str) -> bool:
    return _is_forbidden_ip_obj(ipaddress.ip_address(ip_str))


def validate_dns_and_ip(hostname: str) -> List[str]:
    """Resolve hostname and reject any private, loopback, link-local (169.254.169.254), or reserved IP."""
    try:
        ipaddress.ip_address(hostname)
        if _is_forbidden_ip(hostname):
            raise SecurityViolationError(f"SSRF blocked: forbidden IP literal '{hostname}'")
        return [hostname]
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise SecurityViolationError(f"DNS resolution failed for host '{hostname}': {exc}") from exc

    resolved_ips: List[str] = []
    for info in infos:
        ip_str = info[4][0]
        if _is_forbidden_ip(ip_str):
            raise SecurityViolationError(
                f"SSRF blocked: host '{hostname}' resolved to forbidden IP '{ip_str}'"
            )
        resolved_ips.append(ip_str)

    if not resolved_ips:
        raise SecurityViolationError(f"No valid public IP resolved for '{hostname}'")
    return resolved_ips


def _check_local_file_header(path: Path) -> None:
    """Reject disguised VRT/GTI XML files masquerading with a .tif extension."""
    try:
        with path.open("rb") as fh:
            head = fh.read(512).lstrip()
    except OSError as exc:
        raise SecurityViolationError(f"Cannot read raster file '{path.name}': {exc}") from exc

    head_lower = head.lower()
    if (
        head_lower.startswith(b"<vrtdataset")
        or head_lower.startswith(b"<?xml")
        or b"<vrtrawrasterband" in head_lower
        or b"<gdaltileindex" in head_lower
    ):
        raise SecurityViolationError(
            "Driver policy blocked: XML/VRT/GTI payload disguised as raster file is forbidden"
        )


def validate_remote_redirects(
    url: str,
    allowed_domains: Iterable[str],
    allow_redirects: bool = False,
    max_hops: int = 3,
    http_client: Optional[httpx.Client] = None,
) -> str:
    """Verify remote HTTPS URL does not redirect to forbidden internal IPs or untrusted domains."""
    allowed_set = {d.lower() for d in allowed_domains}
    current = url
    own_client = http_client is None
    client = http_client or httpx.Client(follow_redirects=False, timeout=5.0)
    try:
        for _ in range(max_hops + 1):
            resp = client.head(current)
            if resp.status_code not in {301, 302, 303, 307, 308}:
                return current
            if not allow_redirects:
                raise SecurityViolationError(
                    "SSRF blocked: HTTP redirects are disabled for remote raster URIs"
                )
            loc = resp.headers.get("location")
            if not loc:
                raise SecurityViolationError("SSRF blocked: redirect response missing Location header")
            next_url = urljoin(current, loc)
            parsed = urlparse(next_url)
            if parsed.scheme.lower() != "https":
                raise SecurityViolationError(
                    f"SSRF blocked: redirect target uses non-HTTPS scheme '{parsed.scheme}'"
                )
            host = (parsed.hostname or "").lower()
            if not host or host not in allowed_set:
                raise SecurityViolationError(
                    f"SSRF blocked: redirect target host '{host}' is not in allowed_raster_domains"
                )
            validate_dns_and_ip(host)
            current = next_url
        raise SecurityViolationError(f"SSRF blocked: exceeded max redirect hops ({max_hops})")
    finally:
        if own_client:
            client.close()


def validate_raster_uri(
    uri: str,
    allowed_local_dirs: Iterable[Path],
    allowed_domains: Iterable[str],
    allow_redirects: bool = False,
    check_redirects: bool = False,
    http_client: Optional[httpx.Client] = None,
) -> str:
    """Validate a local path or HTTPS URL before passing to GDAL/Rasterio."""
    if not uri or not isinstance(uri, str):
        raise SecurityViolationError("Empty or invalid raster URI")

    raw = uri.strip()
    lower = raw.lower()

    for prefix in DANGEROUS_PREFIXES:
        if lower.startswith(prefix):
            raise SecurityViolationError(
                f"GDAL virtual/driver prefix '{prefix}' is blocked by security policy"
            )

    if ".." in Path(raw).parts and not lower.startswith("https://"):
        raise SecurityViolationError("Path traversal '..' is blocked by security policy")

    if lower.startswith("http://"):
        raise SecurityViolationError("Plaintext HTTP raster URLs are blocked; only allowlisted HTTPS is permitted")

    if lower.startswith("https://"):
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower()
        allowed_set = {d.lower() for d in allowed_domains}
        if not host or host not in allowed_set:
            raise SecurityViolationError(
                f"SSRF blocked: remote host '{host}' is not in allowed_raster_domains"
            )
        validate_dns_and_ip(host)
        if check_redirects:
            return validate_remote_redirects(
                raw,
                allowed_domains=allowed_set,
                allow_redirects=allow_redirects,
                http_client=http_client,
            )
        return raw

    if lower.startswith("/vsicurl/"):
        inner = raw[len("/vsicurl/") :]
        return validate_raster_uri(
            inner,
            allowed_local_dirs,
            allowed_domains,
            allow_redirects=allow_redirects,
            check_redirects=check_redirects,
            http_client=http_client,
        )

    # Local filesystem path
    candidate = Path(raw)
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise SecurityViolationError(f"Raster path not found or inaccessible: {exc}") from exc

    allowed_roots = [Path(os.path.realpath(d)) for d in allowed_local_dirs]
    if not any(resolved == root or root in resolved.parents for root in allowed_roots):
        raise SecurityViolationError(
            f"Path '{resolved.name}' is outside allowed readonly data directories"
        )

    _check_local_file_header(resolved)
    return str(resolved)
