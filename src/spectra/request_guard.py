"""Request checks shared by the gateway and the private local services.

Spectra has no login, so a browser on the same machine is trusted by default.
These checks stop other websites from using that browser to reach Spectra.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from fastapi import FastAPI
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _same_origin(origin: str, host: str) -> bool:
    """Compare an Origin header with the Host the request was sent to."""
    try:
        source = urlsplit(origin)
        default_port = _DEFAULT_PORTS.get(source.scheme)
        if default_port is None or not source.hostname:
            return False
        target = urlsplit(f"//{host}")
        return (
            source.hostname == target.hostname
            and (source.port or default_port) == (target.port or default_port)
        )
    except ValueError:
        return False


def is_cross_site_write(method: str, headers: Headers) -> bool:
    """Return True for state-changing requests started by another website.

    Requests with neither header come from non-browser clients (the CLI, the
    other Spectra services, curl), which cannot be driven by a web page.
    """
    if method.upper() in _SAFE_METHODS:
        return False
    fetch_site = headers.get("sec-fetch-site")
    if fetch_site is not None:
        return fetch_site.strip().lower() not in {"same-origin", "none"}
    origin = headers.get("origin")
    if origin is not None:
        return not _same_origin(origin, headers.get("host", ""))
    return False


class RequestGuardMiddleware:
    """Reject browser requests that another website should not be able to make."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        if is_cross_site_write(scope["method"], headers):
            response = JSONResponse({"error": "Cross-site request rejected"}, status_code=403)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def install_request_guard(app: FastAPI) -> None:
    app.add_middleware(RequestGuardMiddleware)
