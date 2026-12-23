"""The configured provider, not the caller, decides whether data leaves the machine."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from spectra.services.enrichment import app as enrichment

URL = "/internal/v1/enrichment/categorize"
ROW = {
    "id": "1", "raw_description": "POS ESSELUNGA MILANO", "amount": -12.5,
    "currency": "EUR", "date": "2026-02-22",
}


@pytest.fixture
def cloud_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def fake_categorise(_rows, _categories, *, provider, **_kwargs):
        calls.append(provider)
        return []

    monkeypatch.setattr(enrichment, "categorise", fake_categorise)
    monkeypatch.setattr(enrichment, "train_classifier", lambda _data: None)
    # Keys left in the environment must not be enough to enable a provider.
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("SPECTRA_SERVICE_ROLE", "enrichment")
    return calls


def _configure(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    monkeypatch.setenv("AI_PROVIDER", provider)
    monkeypatch.setenv("AI_PrOVIDER", provider)


@pytest.mark.parametrize("requested", ["openai", "gemini", " OpenAI "])
def test_local_server_never_calls_cloud(monkeypatch, cloud_calls, requested) -> None:
    _configure(monkeypatch, "local")
    response = TestClient(enrichment.app).post(
        URL, json={"provider": requested, "transactions": [ROW]},
    )
    assert response.status_code == 403
    assert cloud_calls == []


def test_cloud_server_rejects_a_different_cloud_provider(monkeypatch, cloud_calls) -> None:
    _configure(monkeypatch, "openai")
    response = TestClient(enrichment.app).post(
        URL, json={"provider": "gemini", "transactions": [ROW]},
    )
    assert response.status_code == 403
    assert cloud_calls == []


@pytest.mark.parametrize("configured", ["local", "openai"])
def test_local_request_is_always_served_locally(monkeypatch, cloud_calls, configured) -> None:
    _configure(monkeypatch, configured)
    response = TestClient(enrichment.app).post(
        URL, json={"provider": "local", "transactions": [ROW]},
    )
    assert response.status_code == 200
    assert len(response.json()) == 1
    assert cloud_calls == []


def test_configured_cloud_provider_still_works(monkeypatch, cloud_calls) -> None:
    _configure(monkeypatch, "gemini")
    response = TestClient(enrichment.app).post(
        URL, json={"provider": "gemini", "transactions": [ROW]},
    )
    assert response.status_code == 200
    assert cloud_calls == ["gemini"]


def test_status_and_failures_do_not_reveal_details(monkeypatch, cloud_calls) -> None:
    client = TestClient(enrichment.app)
    for provider in ("local", "openai", "gemini"):
        _configure(monkeypatch, provider)
        status = client.get("/internal/v1/enrichment/provider-status").json()
        assert status == {"provider": provider, "ready": True}
    monkeypatch.setenv("GEMINI_API_KEY", "")
    assert client.get("/internal/v1/enrichment/provider-status").json()["ready"] is False
    assert client.post(URL, json={"provider": "gemini", "transactions": [ROW]}).status_code == 503

    def fail(*_args, **_kwargs):
        raise RuntimeError("POS ESSELUNGA")

    monkeypatch.setattr(enrichment, "categorise_local", fail)
    failed = client.post(URL, json={"provider": "local", "transactions": [ROW]})
    assert (failed.status_code, failed.json()["detail"]) == (503, "Categorization service failed")
    monkeypatch.setattr(enrichment, "convert_currency_result", fail)
    rate = {"amount": "1", "from_currency": "USD", "to_currency": "EUR", "rate_date": "2026-02-22", "persist_rate": False}
    failed = client.post("/internal/v1/enrichment/fx/convert", json=rate)
    assert (failed.status_code, "ESSELUNGA" in failed.text) == (503, False)
