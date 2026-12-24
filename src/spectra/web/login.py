"""Optional password login for the web app.

Off by default. When a password is set, Spectra asks for it once per
browser and remembers the browser with a random session cookie. Only a slow
hash of the password and hashes of the cookies are stored.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
import time
from base64 import b64decode, b64encode
from typing import Any, Callable
from urllib.parse import quote, urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from spectra.services.errors import ServiceUnavailable

LOGIN_SETTING_KEY = "login"
SESSION_COOKIE = "spectra_session"
SESSION_SECONDS = 30 * 24 * 3600
MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_LENGTH = 200
_MAX_SESSIONS = 50
_CACHE_SECONDS = 10
_MAX_FAILURES = 5
_FAILURE_WINDOW_SECONDS = 60
_SCRYPT = {"n": 2**15, "r": 8, "p": 1}
_OPEN_PATHS = frozenset({"/login", "/api/login", "/health/live", "/health/ready"})


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, maxmem=2**26, **_SCRYPT)
    return "$".join([
        "scrypt", *(str(_SCRYPT[key]) for key in ("n", "r", "p")),
        b64encode(salt).decode(), b64encode(digest).decode(),
    ])


def verify_password(password: str, stored: str) -> bool:
    _name, n, r, p, salt, digest = stored.split("$")
    computed = hashlib.scrypt(
        password.encode(), salt=b64decode(salt), n=int(n), r=int(r), p=int(p), maxmem=2**26,
    )
    return hmac.compare_digest(computed, b64decode(digest))


def safe_next_path(value: str | None) -> str:
    """Return a path inside Spectra, so that a link cannot redirect elsewhere."""
    target = str(value or "")
    if (
        not target.startswith("/") or target.startswith("//") or "\\" in target
        or any(ord(char) < 32 for char in target)
    ):
        return "/"
    return "/" if urlsplit(target).path in _OPEN_PATHS else target


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class TooManyAttempts(Exception):
    """The same address entered too many wrong passwords."""


class Login:
    """Password and sessions, stored as one ledger setting."""

    def __init__(self, open_ledger: Callable[[], Any]) -> None:
        self._open_ledger = open_ledger
        self._lock = threading.RLock()
        self._password_lock = threading.Lock()
        self._state: dict[str, Any] | None = None
        self._loaded_at = 0.0
        self._failures: dict[str, list[float]] = {}

    def forget(self) -> None:
        """Drop everything held in memory."""
        with self._lock:
            self._state = None
            self._failures.clear()

    def _load(self, *, fresh: bool = False) -> dict[str, Any]:
        with self._lock:
            age = time.monotonic() - self._loaded_at
            if self._state is not None and not fresh and age < _CACHE_SECONDS:
                return self._state
            try:
                with self._open_ledger() as ledger:
                    raw = ledger.get_app_setting(LOGIN_SETTING_KEY, "")
            except (ServiceUnavailable, sqlite3.OperationalError):
                if self._state is None or fresh:
                    raise
                return self._state
            self._state = json.loads(raw) if raw else {}
            self._loaded_at = time.monotonic()
            return self._state

    def _save(self, state: dict[str, Any]) -> None:
        with self._open_ledger() as ledger:
            ledger.set_app_setting(LOGIN_SETTING_KEY, json.dumps(state) if state else "")
        self._state = state
        self._loaded_at = time.monotonic()

    def enabled(self) -> bool:
        return bool(self._load().get("password"))

    def allows(self, token: str | None) -> bool:
        """Return True when login is off or the cookie belongs to a live session."""
        state = self._load()
        if not state.get("password"):
            return True
        return bool(token) and state["sessions"].get(_token_hash(str(token)), 0) > time.time()

    def _check_password(self, password: str, address: str) -> bool:
        # One check at a time: it keeps the count exact and bounds the memory
        # used by the slow hash.
        with self._password_lock:
            now = time.monotonic()
            self._failures = {
                key: recent for key, times in self._failures.items()
                if (recent := [moment for moment in times if now - moment < _FAILURE_WINDOW_SECONDS])
            }
            if len(self._failures.get(address, [])) >= _MAX_FAILURES:
                raise TooManyAttempts
            stored = str(self._load(fresh=True).get("password") or "")
            if stored and len(password) <= MAX_PASSWORD_LENGTH and verify_password(password, stored):
                self._failures.pop(address, None)
                return True
            self._failures.setdefault(address, []).append(now)
            return False

    def _with_new_session(self, state: dict[str, Any]) -> tuple[dict[str, Any], str]:
        token = secrets.token_urlsafe(32)
        now = time.time()
        live = {key: expiry for key, expiry in state.get("sessions", {}).items() if expiry > now}
        live[_token_hash(token)] = now + SESSION_SECONDS
        newest = sorted(live.items(), key=lambda item: item[1])[-_MAX_SESSIONS:]
        return {**state, "sessions": dict(newest)}, token

    def sign_in(self, password: str, address: str) -> str | None:
        """Return a new session token, or None when the password is wrong."""
        if not self._check_password(password, address):
            return None
        with self._lock:
            state, token = self._with_new_session(self._load(fresh=True))
            self._save(state)
            return token

    def sign_out(self, token: str | None) -> None:
        with self._lock:
            state = self._load(fresh=True)
            if token and _token_hash(token) in state.get("sessions", {}):
                sessions = {key: value for key, value in state["sessions"].items() if key != _token_hash(token)}
                self._save({**state, "sessions": sessions})

    def set_password(self, new: str, current: str, address: str) -> str | None:
        """Turn login on or change the password; other browsers are signed out."""
        if self._load(fresh=True).get("password") and not self._check_password(current, address):
            return None
        with self._lock:
            state, token = self._with_new_session({"password": hash_password(new)})
            self._save(state)
            return token

    def disable(self, current: str, address: str) -> bool:
        if self._load(fresh=True).get("password") and not self._check_password(current, address):
            return False
        with self._lock:
            self._save({})
        return True


def set_session_cookie(response: Response, connection: HTTPConnection, token: str) -> None:
    forwarded = connection.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    response.set_cookie(
        SESSION_COOKIE, token, max_age=SESSION_SECONDS, httponly=True, samesite="lax",
        secure="https" in {connection.url.scheme, forwarded},
    )


class LoginMiddleware:
    """Let only signed-in browsers through once a password is set."""

    def __init__(self, app: ASGIApp, login: Login) -> None:
        self.app = app
        self.login = login

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        if path in _OPEN_PATHS or path.startswith("/static/"):
            await self.app(scope, receive, send)
            return
        connection = HTTPConnection(scope)
        try:
            allowed = await run_in_threadpool(self.login.allows, connection.cookies.get(SESSION_COOKIE))
        except (ServiceUnavailable, sqlite3.OperationalError):
            response: Response = JSONResponse(
                {"error": "The database is unavailable", "service_unavailable": True}, status_code=503,
            )
            await response(scope, receive, send)
            return
        if not allowed:
            if path.startswith("/api/") or scope["method"] not in {"GET", "HEAD"}:
                response = JSONResponse({"error": "Sign in to continue", "login_required": True}, status_code=401)
            else:
                query = f"?{connection.url.query}" if connection.url.query else ""
                response = RedirectResponse(f"/login?next={quote(path + query, safe='/')}", status_code=303)
            await response(scope, receive, send)
            return

        async def send_uncached(message: Message) -> None:
            # Pages must not reappear from the browser cache after signing out.
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).setdefault("Cache-Control", "no-store")
            await send(message)

        await self.app(scope, receive, send_uncached)
