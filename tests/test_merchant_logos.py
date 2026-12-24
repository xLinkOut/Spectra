"""Merchant logos: what is sent to Logo.dev, what is remembered, and how many credits are used."""

from __future__ import annotations

import time
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from spectra import merchant_logos
from spectra.db import BookmarkDB
from spectra.logos import LogoServiceError
from spectra.merchant_logos import MerchantLogoFinder, find_merchant, merchant_terms
from spectra.web import server
from tests.test_logos import KEY, PNG, data_url
from tests.test_web_server import client, seed_tx, web_settings  # noqa: F401

COMPANIES = {
    "Esselunga": ("Esselunga", "esselunga.it"), "Netflix": ("Netflix", "netflix.com"), "Zara": ("Zara", "zara.com"),
    "Rossi": ("Rossi Consulting", "consulting-r.com"), "Virgin Active": ("Virgin Active", "virginactive.it"),
}


def preview(domain: str) -> str:
    return f"https://img.logo.dev/{domain}?token=pk_x&size=128"


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch, web_settings) -> dict[str, list[str]]:  # noqa: F811
    """A simulated Logo.dev that records each search and each paid download."""
    seen: dict[str, list[str]] = {"search": [], "download": []}

    def search(key: str, name: str) -> list[dict]:
        assert key == KEY
        seen["search"].append(name)
        match = COMPANIES.get(name.title() if name.isupper() else name)
        return [{"name": match[0], "domain": match[1], "preview": preview(match[1]), "match": True}] if match else []

    def download(key: str, domain: str) -> tuple[str, int]:
        seen["download"].append(domain)
        return data_url(), 200

    monkeypatch.setattr(merchant_logos, "search_logos", search)
    monkeypatch.setattr(merchant_logos, "download_logo", download)
    monkeypatch.setattr(MerchantLogoFinder, "pause", 0)
    monkeypatch.setattr(server, "merchant_logo_finder", MerchantLogoFinder(lambda: server._get_db()))
    with BookmarkDB(web_settings.db_path) as db:
        for name, value in (("base_currency", "EUR"), ("logo_dev_enabled", "1"), ("logo_dev_key", KEY)):
            db.set_app_setting(name, value)
    return seen


def pay(settings, merchant: str, times: int = 1, amount: float = -10, description: str = "", **extra) -> None:
    with BookmarkDB(settings.db_path) as db:
        for number in range(times):
            seed_tx(
                db, tx_id=f"{merchant}-{description}-{number}", merchant=merchant, amount=amount,
                tx_date=(date.today() - timedelta(days=number)).isoformat(), category=extra.pop("category", "Shopping"),
                original_description=description or merchant.upper(), **extra,
            )


def finished(client: TestClient) -> dict[str, str]:  # noqa: F811
    for _ in range(200):
        answer = client.get("/api/merchant-logos").json()
        if not answer["pending"]:
            return answer["logos"]
        time.sleep(0.01)
    raise AssertionError("The search did not finish")


def test_off_by_default_and_needs_logo_dev(client: TestClient, web_settings, asked) -> None:  # noqa: F811
    pay(web_settings, "Esselunga", 3)
    assert client.get("/api/merchant-logos").json() == {"logos": {}, "pending": False}
    assert "const merchantLogosOn = false" in client.get("/transactions").text
    assert client.put("/api/settings/merchant-logos", json={"copies": 7}).status_code == 400
    client.put("/api/settings/logo-dev", json={"enabled": False})
    assert client.put("/api/settings/merchant-logos", json={"enabled": True}).status_code == 409
    assert asked == {"search": [], "download": []}


def test_each_merchant_is_searched_once_and_frequent_ones_are_kept(client: TestClient, web_settings, asked) -> None:  # noqa: F811
    pay(web_settings, "Esselunga", 4)
    pay(web_settings, "Netflix.Com", 3)
    pay(web_settings, "Zara", 1)
    pay(web_settings, "Unknown Thing", 5)
    assert client.put("/api/settings/merchant-logos", json={"enabled": True, "copies": 25}).json()["copies"] == 25
    for page in ("/transactions", "/subscriptions", "/", "/settings", "/accounts"):
        assert client.get(page).status_code == 200, page
    logos = finished(client)
    assert sorted(asked["search"]) == ["Esselunga", "Netflix", "Unknown Thing", "Zara"]
    assert asked["download"] == ["esselunga.it", "netflix.com"]
    assert logos["Zara"] == preview("zara.com") and set(logos) == {"Esselunga", "Netflix.Com", "Zara"}
    picture = client.get(logos["Esselunga"])
    assert (picture.content, picture.headers["content-type"]) == (PNG, "image/png")
    assert client.get("/api/merchant-logos/picture?name=Zara").status_code == 404
    # Nothing is asked again, and a new name of the same company costs no download.
    pay(web_settings, "Supermercato Esselunga", 3)
    assert finished(client)["Supermercato Esselunga"].startswith("/api/merchant-logos/picture?")
    assert len(asked["search"]) == 5 and len(asked["download"]) == 2
    # The pictures already paid for survive a reset, the merchants do not.
    with BookmarkDB(web_settings.db_path) as db:
        db.reset_all_data()
        assert db.merchant_logos() == {} and db.copies_in_month(date.today()) == 2


def test_the_monthly_limit_holds(client: TestClient, web_settings, asked, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(merchant_logos, "COPY_CHOICES", (0, 1, 50))
    pay(web_settings, "Esselunga", 4)
    pay(web_settings, "Zara", 3)
    with BookmarkDB(web_settings.db_path) as db:
        db.set_app_setting(merchant_logos.COPIES_SETTING, "1")
        db.set_app_setting(merchant_logos.MERCHANTS_SETTING, "1")
    assert finished(client)["Zara"] == preview("zara.com")
    assert asked["download"] == ["esselunga.it"]
    with BookmarkDB(web_settings.db_path) as db:
        last_month = date.today().replace(day=1) - timedelta(days=1)
        db.save_logo_copy("esselunga.it", data_url(), last_month)
    finished(client)
    assert asked["download"] == ["esselunga.it", "zara.com"]


@pytest.mark.parametrize(("merchant", "fields"), [
    ("Mario Bianchi", {"description": "BONIFICO A FAVORE DI MARIO BIANCHI"}),
    ("Mario Bianchi", {"description": "P2P MARIO BIANCHI"}),
    ("Mario Bianchi", {"description": "To Mario Bianchi", "counterpart": "Transfer to Mario Bianchi"}),
    ("Banca Mia", {"category": "Cash Withdrawal"}),
    ("Mia Carta", {"transfer_status": "suggested"}),
    ("Azienda", {"amount": 1500}),
    ("Bar Centrale", {}),
])
def test_people_own_accounts_and_local_shops_are_not_sent(
    client: TestClient, web_settings, asked, merchant: str, fields: dict,  # noqa: F811
) -> None:
    pay(web_settings, merchant, 1, **fields)
    client.put("/api/settings/merchant-logos", json={"enabled": True})
    assert finished(client) == {}
    assert asked["search"] == []


def test_a_choice_by_hand_wins(client: TestClient, web_settings, asked) -> None:  # noqa: F811
    pay(web_settings, "Esselunga", 3)

    def choose(**body) -> int:
        return client.put("/api/merchant-logos", json={"name": "Esselunga", **body}).status_code

    assert choose(domain="zara.com", preview=preview("zara.com")) == 200
    for bad in ("https://evil.example/zara.com", "javascript:alert(1)", "https://img.logo.dev/other.com",
                "https://img.logo.dev@evil.example/zara.com", "http://img.logo.dev/zara.com"):
        assert choose(domain="zara.com", preview=bad) == 400
    assert choose(logo="data:text/html;base64,AAAA") == 400
    client.put("/api/settings/merchant-logos", json={"enabled": True, "copies": 0})
    assert finished(client) == {"Esselunga": preview("zara.com")}
    assert choose(logo=data_url(PNG + b"mine")) == 200
    assert client.get(finished(client)["Esselunga"]).content == PNG + b"mine"
    assert choose(logo="") == 200
    assert finished(client) == {}
    with BookmarkDB(web_settings.db_path) as db:
        db.save_merchant_logo("Esselunga", domain="esselunga.it", preview=preview("esselunga.it"))
    assert finished(client) == {}
    assert asked == {"search": [], "download": []}


def test_a_failure_stops_the_run_and_waits(client: TestClient, web_settings, asked, monkeypatch) -> None:  # noqa: F811
    calls = []

    def fail(key: str, name: str) -> list:
        calls.append(name)
        raise LogoServiceError("The Logo.dev limit has been reached. Try again later.")

    monkeypatch.setattr(merchant_logos, "search_logos", fail)
    pay(web_settings, "Esselunga")
    pay(web_settings, "Zara")
    client.put("/api/settings/merchant-logos", json={"enabled": True})
    assert finished(client) == {} and finished(client) == {}
    assert len(calls) == 1


def test_names_are_cleaned_and_matches_are_strict(asked) -> None:
    assert merchant_terms("Supermercato Conad 0123") == "Conad"
    assert merchant_terms("Palestra Virgin Active abbonamento") == "Virgin Active"
    assert merchant_terms("H&M") == "H&M"
    assert merchant_terms("Q8") == "Q8"
    assert [merchant_terms(name) for name in ("Farmacia Comunale", "Caffè Roma", "Bolletta", "12345")] == [""] * 4
    assert find_merchant(KEY, "Virgin Active")["domain"] == "virginactive.it"
    assert find_merchant(KEY, "Rossi") == {}


def test_the_picker_searches_the_company_in_the_name(client: TestClient, asked, monkeypatch) -> None:  # noqa: F811
    names = []
    monkeypatch.setattr(server, "search_logos", lambda key, name: names.append(name) or [])
    for body in ({"merchant": True}, {}):
        client.post("/api/logo-search", json={"name": "Supermercato Conad", **body})
    assert names == ["Conad", "Supermercato Conad"]
