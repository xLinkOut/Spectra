"""The optional login: off by default, closed once a password is set."""

from __future__ import annotations

import sys

import pytest
from fastapi.testclient import TestClient

from spectra import pipeline
from spectra.db import BookmarkDB
from spectra.services.errors import ServiceUnavailable
from spectra.web import server
from spectra.web.login import LOGIN_SETTING_KEY, SESSION_COOKIE, Login, safe_next_path
from tests.test_web_server import client, web_settings  # noqa: F401

PASSWORD = "correct horse battery"


def _browser() -> TestClient:
    return TestClient(server.app, follow_redirects=False)


def _turn_on(browser: TestClient, password: str = PASSWORD, current: str = "") -> int:
    return browser.put(
        "/api/settings/login", json={"new_password": password, "current_password": current},
    ).status_code


def test_login_is_off_until_a_password_is_set(client: TestClient) -> None:  # noqa: F811
    assert client.get("/api/settings").status_code == 200
    client.patch("/api/settings/preferences", json={"base_currency": "EUR"})
    assert "const loginEnabled = false" in client.get("/settings").text
    assert _turn_on(client, "short") == 400
    assert client.get("/api/settings").status_code == 200


def test_everything_is_closed_without_a_session(client: TestClient, web_settings) -> None:  # noqa: F811
    assert _turn_on(client) == 200
    assert client.get("/api/settings").status_code == 200
    client.patch("/api/settings/preferences", json={"base_currency": "EUR"})
    page = client.get("/settings").text
    assert "Sign out" in page and "const loginEnabled = true" in page

    stranger = _browser()
    open_routes = {"/login", "/api/login", "/health/live", "/health/ready"}
    for route in server.app.routes:
        if route.path in open_routes or not getattr(route, "methods", None):
            continue
        for method in route.methods - {"HEAD"}:
            response = stranger.request(method, route.path.replace("{", "").replace("}", ""))
            expected = 303 if method == "GET" and not route.path.startswith("/api/") else 401
            assert response.status_code == expected, (method, route.path)
    assert stranger.get("/transactions?account_id=a").headers["location"] == "/login?next=/transactions%3Faccount_id%3Da"
    assert stranger.get("/health/live").status_code == 200
    assert stranger.get("/static/styles.css").status_code == 200

    with BookmarkDB(web_settings.db_path) as db:
        stored = db.get_app_setting(LOGIN_SETTING_KEY)
    assert PASSWORD not in stored
    assert client.cookies[SESSION_COOKIE] not in stored


def test_sign_in_sign_out_and_password_change(client: TestClient) -> None:  # noqa: F811
    _turn_on(client)
    phone = _browser()
    assert phone.post("/api/login", json={"password": "wrong"}).status_code == 401
    signed_in = phone.post("/api/login", json={"password": PASSWORD}, headers={"x-forwarded-proto": "https"})
    cookie = signed_in.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "secure" in cookie

    phone = _browser()
    phone.post("/api/login", json={"password": PASSWORD})
    page = phone.get("/api/settings")
    assert (page.status_code, page.headers["cache-control"]) == (200, "no-store")
    assert phone.get("/login?next=/budget").headers["location"] == "/budget"

    # The cookie stops working on the server, not only in the browser.
    token = phone.cookies[SESSION_COOKIE]
    assert phone.post("/api/logout").status_code == 200
    assert _browser().get("/api/settings", headers={"cookie": f"{SESSION_COOKIE}={token}"}).status_code == 401
    assert client.get("/api/settings").status_code == 200

    phone.post("/api/login", json={"password": PASSWORD})
    assert _turn_on(client, "another long password", "wrong") == 403
    assert _turn_on(client, "another long password", PASSWORD) == 200
    assert phone.get("/api/settings").status_code == 401
    assert client.get("/api/settings").status_code == 200

    assert client.post("/api/settings/login/disable", json={"current_password": PASSWORD}).status_code == 403
    assert client.post(
        "/api/settings/login/disable", json={"current_password": "another long password"},
    ).status_code == 200
    assert _browser().get("/api/settings").status_code == 200


def test_repeated_wrong_passwords_are_slowed_down(client: TestClient) -> None:  # noqa: F811
    _turn_on(client)
    stranger = _browser()
    codes = [stranger.post("/api/login", json={"password": "guess"}).status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]
    assert stranger.post("/api/login", json={"password": PASSWORD}).status_code == 429
    assert client.get("/api/settings").status_code == 200


def test_sessions_expire(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    _turn_on(client)
    now = __import__("time").time()
    monkeypatch.setattr("spectra.web.login.time.time", lambda: now + 31 * 24 * 3600)
    assert client.get("/api/settings").status_code == 401


def test_resetting_data_keeps_the_login(client: TestClient) -> None:  # noqa: F811
    _turn_on(client)
    assert client.post("/api/settings/reset-db", json={"confirm": "RESET"}).status_code == 200
    server.login.forget()
    assert _browser().get("/api/settings").status_code == 401


def test_unreachable_ledger_keeps_the_app_closed() -> None:
    def unavailable():
        raise ServiceUnavailable("down")

    with pytest.raises(ServiceUnavailable):
        Login(unavailable).allows(None)


def test_lost_password_can_be_reset_from_the_command_line(
    client: TestClient, web_settings, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    _turn_on(client)
    monkeypatch.setattr(pipeline, "load_settings", lambda: web_settings)
    monkeypatch.setattr(sys, "argv", ["spectra", "--reset-login"])
    pipeline.main()
    server.login.forget()
    assert _browser().get("/api/settings").status_code == 200


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("/budget?a=1", "/budget?a=1"), ("", "/"), (None, "/"), ("https://evil.example", "/"),
        ("//evil.example", "/"), ("/\\evil.example", "/"), ("/\t/evil.example", "/"), ("/login?next=/login", "/"),
    ],
)
def test_next_path_stays_inside_spectra(value: str | None, expected: str) -> None:
    assert safe_next_path(value) == expected
