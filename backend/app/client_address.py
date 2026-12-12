"""Resolve the address used for rate limiting.

X-Forwarded-For is honoured only when the TCP peer is a proxy listed in
M1_TRUSTED_PROXIES (IPs or CIDRs). Only the right-most entry is read: it is the
one the trusted proxy wrote, while anything to its left came from the client.
"""
from __future__ import annotations

import ipaddress
import os

_MAX_NETWORK_SIZE = 256


def _trusted_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    networks = []
    for item in os.getenv("M1_TRUSTED_PROXIES", "").split(","):
        try:
            network = ipaddress.ip_network(item.strip())
        except ValueError:
            continue
        # A broad range would let ordinary clients impersonate the proxy.
        if network.num_addresses <= _MAX_NETWORK_SIZE:
            networks.append(network)
    return networks


def client_address(peer: str, forwarded_for: list[bytes]) -> str:
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return peer
    if not any(address in network for network in _trusted_networks()):
        return peer
    if not forwarded_for:
        return peer
    last = forwarded_for[-1].decode("latin-1").rsplit(",", 1)[-1].strip()
    try:
        return ipaddress.ip_address(last).compressed
    except ValueError:
        return peer
