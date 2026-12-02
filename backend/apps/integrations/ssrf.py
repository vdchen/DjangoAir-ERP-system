"""Outbound webhook SSRF protection and DNS-rebinding-safe HTTP transport."""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse, urlunparse

import requests
from django.conf import settings
from requests.adapters import HTTPAdapter


class SSRFBlockedError(ValueError):
    """Raised when an outbound webhook target URL violates SSRF protections."""


_BLOCKED_NETWORKS = (
    # IPv4 non-public / special-use ranges (RFC 1918, RFC 6598 CGNAT, IMDS, loopback, etc.)
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.0.0.0/24"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("224.0.0.0/4"),
    ipaddress.ip_network("240.0.0.0/4"),
    # IPv6 non-public / special-use ranges
    ipaddress.ip_network("::/128"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("100::/64"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("ff00::/8"),
)

_IMDS_NETWORKS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fd00:ec2::/32"),
)

_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
        "metadata",
        "instance-data",
    }
)


def is_ip_blocked(ip_str: str) -> bool:
    """Return True if the given IPv4/IPv6 address (including IPv4-mapped IPv6) is non-public."""
    ip = ipaddress.ip_address(ip_str)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    return any(ip in net for net in _BLOCKED_NETWORKS)


def _is_imds_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip in net for net in _IMDS_NETWORKS)


def _is_explicitly_allowlisted(url: str) -> bool:
    allowlist = getattr(settings, "WEBHOOK_ALLOWED_INTERNAL_URLS", []) or []
    return url.strip() in allowlist


def validate_webhook_url(url: str, *, resolve_dns: bool = True) -> list[str]:
    """Validate an outbound webhook URL against SSRF rules.

    Returns a list of validated resolved IP strings (empty when DNS resolution is skipped
    in dev/test private-URL mode or for explicitly allowlisted internal mock URLs).
    """
    raw = (url or "").strip()
    if not raw:
        raise SSRFBlockedError("Webhook target URL must not be empty.")

    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise SSRFBlockedError("Webhook target URL must use http or https.")

    if parsed.username or parsed.password:
        raise SSRFBlockedError("Webhook target URL must not contain embedded credentials.")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise SSRFBlockedError("Webhook target URL must specify a valid hostname.")

    if _is_explicitly_allowlisted(raw):
        return []

    allow_private = bool(getattr(settings, "WEBHOOK_ALLOW_PRIVATE_URLS", False))

    # Block cloud metadata endpoints in ALL environments (including dev/test)
    if hostname in ("metadata.google.internal", "metadata", "instance-data"):
        raise SSRFBlockedError("Cloud instance metadata URLs are forbidden.")
    parsed_ip = None
    try:
        parsed_ip = ipaddress.ip_address(hostname)
    except ValueError:
        parsed_ip = None
    if parsed_ip is not None and _is_imds_ip(hostname):
        raise SSRFBlockedError("Link-local / cloud metadata IP addresses are forbidden.")

    if allow_private:
        return []

    if scheme != "https":
        raise SSRFBlockedError("Production webhook URLs must use https://.")

    if (
        hostname in _BLOCKED_HOSTNAMES
        or hostname.endswith(".local")
        or hostname.endswith(".internal")
        or hostname.endswith(".localhost")
    ):
        raise SSRFBlockedError(f"Webhook target hostname '{hostname}' is not publicly routable.")

    # Direct IP literal check
    if parsed_ip is not None:
        if is_ip_blocked(hostname):
            raise SSRFBlockedError(f"Webhook target IP '{hostname}' is in a blocked range.")
        return [hostname]

    if not resolve_dns:
        return []

    port = parsed.port or 443
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SSRFBlockedError(f"Could not resolve webhook hostname '{hostname}': {exc}") from exc

    resolved_ips: list[str] = []
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        ip_str = str(sockaddr[0])
        if is_ip_blocked(ip_str):
            raise SSRFBlockedError(
                f"Webhook hostname '{hostname}' resolved to blocked address '{ip_str}'."
            )
        if ip_str not in resolved_ips:
            resolved_ips.append(ip_str)

    if not resolved_ips:
        raise SSRFBlockedError(f"Webhook hostname '{hostname}' resolved to no addresses.")

    return resolved_ips


class _PinnedIPHTTPSAdapter(HTTPAdapter):
    """Requests HTTPAdapter that enforces TLS SNI + certificate hostname verification
    while connecting directly to a pre-validated IP address (prevents DNS rebinding)."""

    def __init__(self, target_hostname: str, *args, **kwargs):
        self._target_hostname = target_hostname
        super().__init__(*args, **kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pool_kwargs["server_hostname"] = self._target_hostname
        pool_kwargs["assert_hostname"] = self._target_hostname
        return super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)


def build_pinned_url(url: str, pinned_ip: str) -> tuple[str, str]:
    """Rewrite a validated URL to connect directly to `pinned_ip`, returning (pinned_url, host_header)."""
    parsed = urlparse(url)
    host_header = parsed.hostname or ""
    if parsed.port:
        host_header = f"{host_header}:{parsed.port}"
    ip_host = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    netloc = f"{ip_host}:{parsed.port}" if parsed.port else ip_host
    pinned_url = urlunparse(parsed._replace(netloc=netloc))
    return pinned_url, host_header


def post_pinned_webhook(
    url: str,
    *,
    pinned_ip: str,
    data: bytes,
    headers: dict[str, str],
    timeout: int | float,
) -> requests.Response:
    """Send an outbound webhook POST pinned to a pre-validated public IP with no redirects."""
    parsed = urlparse(url)
    target_hostname = parsed.hostname or ""
    pinned_url, host_header = build_pinned_url(url, pinned_ip)
    req_headers = {**headers, "Host": host_header}

    session = requests.Session()
    try:
        if parsed.scheme == "https":
            session.mount("https://", _PinnedIPHTTPSAdapter(target_hostname=target_hostname))
        resp = session.post(
            pinned_url,
            data=data,
            headers=req_headers,
            timeout=timeout,
            allow_redirects=False,
            stream=True,
        )
        # Never drain unbounded bodies from untrusted targets; close immediately after headers/status.
        resp.close()
        return resp
    finally:
        session.close()
