"""Internal-network checks for the outbound alert API."""

from __future__ import annotations

import ipaddress

from fastapi import Request

_FORWARD_HEADERS = ("cf-connecting-ip", "x-forwarded-for", "x-real-ip", "forwarded")


def peer_is_private(host: str | None) -> bool:
    if not host:
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(address.is_private or address.is_loopback or address.is_link_local)


def is_direct_internal(request: Request) -> bool:
    """True only for a direct private peer with no proxy forwarding headers.

    Home Assistant automations reach the add-on over the hassio Docker network.
    A public tunnel adds forwarding headers even when the proxy itself is on a
    private address, and those requests are not treated as internal.
    """
    for header in _FORWARD_HEADERS:
        if header in request.headers:
            return False
    host = request.client.host if request.client else ""
    return peer_is_private(host)
