"""HTTPS JSON requests to admin-configured public hosts.

The destination is resolved once, every address must be public, and the
connection goes to that exact address. A second lookup (DNS rebinding) can
therefore never redirect the request, and the key is never sent to a private
network. TLS still verifies the certificate against the original hostname.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
import urllib.parse

MAX_RESPONSE = 1_000_000


class OutboundError(RuntimeError):
    pass


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def resolve_public(url: str) -> tuple[urllib.parse.SplitResult, str, int]:
    """Validate the URL and return (parts, pinned_ip, port)."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise OutboundError("public_https_url_required")
    try:
        port = parts.port or 443
        addresses = socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    except (OSError, ValueError):
        raise OutboundError("host_not_resolvable") from None
    if not addresses or not all(_is_public(a[4][0]) for a in addresses):
        raise OutboundError("private_address_refused")
    return parts, addresses[0][4][0], port


def check_url(url: str) -> str:
    resolve_public(url)
    return url.rstrip("/")


class _PinnedConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, ip: str, port: int, timeout: int):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._ip = ip

    def connect(self):
        raw = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


def post_json(url: str, payload: dict, headers: dict[str, str], *, timeout: int = 30) -> dict:
    """Errors never include the URL or headers, which can hold secrets."""
    parts, ip, port = resolve_public(url)
    connection = _PinnedConnection(parts.hostname, ip, port, timeout)
    try:
        connection.request(
            "POST", parts.path or "/", body=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "m1/1.0", **headers})
        response = connection.getresponse()
        body = response.read(MAX_RESPONSE + 1)
        status = response.status
    except (OSError, http.client.HTTPException, ValueError):
        raise OutboundError("connection_failed") from None
    finally:
        connection.close()
    if not 200 <= status < 300:  # includes redirects: they are never followed
        raise OutboundError(f"http_{status}")
    if len(body) > MAX_RESPONSE:
        raise OutboundError("response_too_large")
    try:
        result = json.loads(body)
    except ValueError:
        raise OutboundError("invalid_json_response") from None
    if not isinstance(result, dict):
        raise OutboundError("invalid_json_response")
    return result
