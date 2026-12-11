"""HTTPS JSON requests to admin-configured public hosts."""
from __future__ import annotations

import ipaddress
import json
import socket
import urllib.error
import urllib.parse
import urllib.request

MAX_RESPONSE = 1_000_000


class OutboundError(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # a redirect could carry the key elsewhere
        return None


def check_url(url: str) -> str:
    """Require HTTPS to a host whose every address is public."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise OutboundError("public_https_url_required")
    try:
        addresses = socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)
    except (OSError, ValueError):
        raise OutboundError("host_not_resolvable") from None
    if not all(ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise OutboundError("private_address_refused")
    return url.rstrip("/")


def post_json(url: str, payload: dict, headers: dict[str, str], *, timeout: int = 30) -> dict:
    """Errors never include the URL or headers, which can hold secrets."""
    check_url(url)
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "m1/1.0", **headers})
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout) as response:
            body = response.read(MAX_RESPONSE + 1)
    except urllib.error.HTTPError as exc:
        raise OutboundError(f"http_{exc.code}") from None
    except (OSError, ValueError):
        raise OutboundError("connection_failed") from None
    if len(body) > MAX_RESPONSE:
        raise OutboundError("response_too_large")
    try:
        result = json.loads(body)
    except ValueError:
        raise OutboundError("invalid_json_response") from None
    if not isinstance(result, dict):
        raise OutboundError("invalid_json_response")
    return result
