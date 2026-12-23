"""Request checks shared by the gateway and the private local services.

Spectra has no login, so a browser on the same machine is trusted by default.
These checks stop other websites from using that browser to reach Spectra.
"""

from __future__ import annotations

from ipaddress import ip_address
from urllib.parse import urlsplit

from fastapi import FastAPI
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from spectra.config import Settings, load_settings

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


def _hostname(value: str) -> str:
    try:
        return (urlsplit(f"//{value.strip()}").hostname or "").rstrip(".")
    except ValueError:
        return ""


def allowed_hostnames(settings: Settings) -> frozenset[str]:
    """Names this installation answers to, besides localhost and IP addresses."""
    internal = (settings.ledger_url, settings.import_service_url, settings.enrichment_url)
    names = {_hostname(urlsplit(url).netloc) for url in internal}
    names.update(
        "*" if entry.strip() == "*" else _hostname(entry)
        for entry in settings.allowed_hosts.split(",")
    )
    return frozenset({"localhost", *names} - {""})


def is_allowed_host(host: str, allowed: frozenset[str]) -> bool:
    """Reject unknown domain names, which is how DNS rebinding reaches Spectra.

    IP addresses are always accepted: rebinding needs a domain name that the
    attacker controls, and the browser puts that name in the Host header.
    """
    if "*" in allowed:
        return True
    name = _hostname(host)
    if not name:
        return False
    if name in allowed:
        return True
    try:
        ip_address(name)
    except ValueError:
        return False
    return True


class RequestGuardMiddleware:
    """Reject browser requests that another website should not be able to make."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._allowed: frozenset[str] | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        if self._allowed is None:
            self._allowed = allowed_hostnames(load_settings())
        if not is_allowed_host(headers.get("host", ""), self._allowed):
            response = JSONResponse(
                {"error": "Unknown host name. Add it to SPECTRA_ALLOWED_HOSTS to allow it."},
                status_code=400,
            )
            await response(scope, receive, send)
            return
        if is_cross_site_write(scope["method"], headers):
            response = JSONResponse({"error": "Cross-site request rejected"}, status_code=403)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def install_request_guard(app: FastAPI) -> None:
    app.add_middleware(RequestGuardMiddleware)
