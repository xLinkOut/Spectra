"""The configured provider, not the caller, decides whether data leaves the machine."""

from __future__ import annotations

import pytest

from spectra.config import load_settings
from spectra.services.contracts import CategorizeRequest, FxConvertRequest
from spectra.services.enrichment import service as enrichment
from spectra.services.errors import ServiceUnavailable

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
    return calls


def _configure(monkeypatch: pytest.MonkeyPatch, provider: str) -> enrichment.Enrichment:
    monkeypatch.setenv("AI_PROVIDER", provider)
    monkeypatch.setenv("AI_PrOVIDER", provider)
    return enrichment.Enrichment(load_settings())


@pytest.mark.parametrize(("configured", "requested"), [
    ("local", "openai"), ("local", "gemini"), ("local", " OpenAI "), ("openai", "gemini"),
])
def test_another_cloud_provider_is_never_called(monkeypatch, cloud_calls, configured, requested) -> None:
    with pytest.raises(ServiceUnavailable, match="not enabled"):
        _configure(monkeypatch, configured).categorize(CategorizeRequest(provider=requested, transactions=[ROW]))
    assert cloud_calls == []


@pytest.mark.parametrize("configured", ["local", "openai"])
def test_local_request_is_always_served_locally(monkeypatch, cloud_calls, configured) -> None:
    rows = _configure(monkeypatch, configured).categorize(CategorizeRequest(provider="local", transactions=[ROW]))
    assert [row.original_description for row in rows] == [ROW["raw_description"]]
    assert cloud_calls == []


def test_configured_cloud_provider_is_used_only_with_its_key(monkeypatch, cloud_calls) -> None:
    request = CategorizeRequest(provider="gemini", transactions=[ROW])
    assert _configure(monkeypatch, "gemini").categorize(request) == []
    assert cloud_calls == ["gemini"]
    monkeypatch.setenv("GEMINI_API_KEY", "")
    assert not load_settings().provider_ready
    with pytest.raises(ServiceUnavailable, match="no API key"):
        _configure(monkeypatch, "gemini").categorize(request)
    assert cloud_calls == ["gemini"]


def test_failures_do_not_reveal_details(monkeypatch, cloud_calls, caplog) -> None:
    def fail(*_args, **_kwargs):
        raise RuntimeError("POS ESSELUNGA")

    service = _configure(monkeypatch, "local")
    monkeypatch.setattr(enrichment, "categorise_local", fail)
    monkeypatch.setattr(enrichment, "convert_currency_result", fail)
    with pytest.raises(ServiceUnavailable) as failed:
        service.categorize(CategorizeRequest(transactions=[ROW]))
    with pytest.raises(ServiceUnavailable) as rate_failed:
        service.convert(FxConvertRequest(
            amount="1", from_currency="USD", to_currency="EUR", rate_date="2026-02-22", persist_rate=False,
        ))
    assert "ESSELUNGA" not in f"{failed.value}{rate_failed.value}{caplog.text}"
