"""The address of the visitor behind our own proxies.

Created On 31 December 2026
"""
import ipaddress

from fastapi import Request

from app.core.config import settings


def _valid(value: str) -> str | None:
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


def client_ip(request: Request) -> str:
    """X-Forwarded-For starts with whatever the visitor sent. Only the end, added by our proxies, can be trusted."""
    found = None
    if settings.client_ip_header:
        found = _valid(request.headers.get(settings.client_ip_header, ""))
    elif settings.trusted_proxy_hops > 0:
        chain = ",".join(request.headers.getlist("x-forwarded-for")).split(",")
        if len(chain) >= settings.trusted_proxy_hops:
            found = _valid(chain[-settings.trusted_proxy_hops])
    return found or (request.client.host if request.client else "unknown")
