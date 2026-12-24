"""Other websites must not be able to drive Spectra through the user's browser."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import Headers

from spectra.config import Settings
from spectra.request_guard import allowed_hostnames, is_allowed_host, is_cross_site_write
from spectra.web.server import app, login


@pytest.mark.parametrize(
    ("headers", "blocked"),
    [
        ({}, False),
        ({"sec-fetch-site": "same-origin"}, False),
        ({"sec-fetch-site": "none"}, False),
        ({"sec-fetch-site": "cross-site"}, True),
        ({"sec-fetch-site": "same-site"}, True),
        ({"origin": "http://localhost:8080"}, False),
        ({"origin": "http://LOCALHOST:8080"}, False),
        ({"origin": "http://localhost:3000"}, True),
        ({"origin": "https://evil.example"}, True),
        ({"origin": "null"}, True),
        ({"origin": "http://localhost:notaport"}, True),
        # The browser's own verdict wins, e.g. behind a proxy that rewrites Host.
        ({"origin": "https://spectra.example", "sec-fetch-site": "same-origin"}, False),
    ],
)
def test_cross_site_write_detection(headers: dict[str, str], blocked: bool) -> None:
    request_headers = Headers({"host": "localhost:8080", **headers})
    assert is_cross_site_write("POST", request_headers) is blocked
    assert is_cross_site_write("GET", request_headers) is False


def test_default_ports_match_an_origin_without_a_port() -> None:
    headers = Headers({"host": "spectra.example", "origin": "https://spectra.example"})
    assert is_cross_site_write("POST", headers) is False


def test_cross_site_writes_are_rejected() -> None:
    client = TestClient(app)
    response = client.post("/any-path", headers={"origin": "https://evil.example"})
    assert response.status_code == 403
    assert client.get("/health/live", headers={"origin": "https://evil.example"}).status_code == 200


def test_confirm_requires_a_json_content_type(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(login, "allows", lambda _token: True)
    response = TestClient(app).post(
        "/api/confirm", content='{"transactions": [{"id": "1"}]}',
        headers={"content-type": "text/plain"},
    )
    assert response.status_code == 415


@pytest.mark.parametrize(
    ("host", "accepted"),
    [
        ("localhost:8080", True),
        ("127.0.0.1:8080", True),
        ("192.168.1.20:8080", True),
        ("[::1]:8080", True),
        ("ledger:8081", False),
        ("Spectra.Home.Example", True),
        ("spectra.home.example.", True),
        ("evil.example", False),
        ("127.0.0.1.evil.example", False),
        ("localhost.evil.example:8080", False),
        ("sub.spectra.home.example", False),
        ("", False),
        ("[bad", False),
    ],
)
def test_host_validation(host: str, accepted: bool) -> None:
    settings = Settings(
        _env_file=None,
        SPECTRA_ALLOWED_HOSTS="spectra.home.example, other.example:8443",
    )
    assert is_allowed_host(host, allowed_hostnames(settings)) is accepted


def test_wildcard_disables_host_validation() -> None:
    settings = Settings(_env_file=None, SPECTRA_ALLOWED_HOSTS="*")
    assert is_allowed_host("anything.example", allowed_hostnames(settings))


def test_unknown_hosts_are_rejected() -> None:
    client = TestClient(app)
    response = client.get("/health/live", headers={"host": "evil.example"})
    assert response.status_code == 400
    assert "SPECTRA_ALLOWED_HOSTS" in response.json()["error"]
