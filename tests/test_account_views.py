"""Every analytics view can be limited to one account."""

from __future__ import annotations

import base64
from datetime import date

import pytest
from fastapi.testclient import TestClient

from spectra.ai import CategorisedTransaction
from spectra.db import BookmarkDB
from tests.test_web_server import client, web_settings  # noqa: F401


@pytest.fixture
def ids(web_settings) -> dict[str, str]:  # noqa: F811
    today = date.today().isoformat()
    with BookmarkDB(web_settings.db_path) as db:
        db.set_app_setting("base_currency", "EUR")
        accounts = {
            name: db.create_account({"name": name, "currency": "EUR"})["account"]["account_id"]
            for name in ("Bank", "Example")
        }
        db.save_budget_limit("Groceries", 100, currency="EUR")
        db.save_history([
            CategorisedTransaction(
                id=f"{name}-{category}", date=today, amount=amount, currency="EUR", clean_name=merchant,
                original_description=merchant, category=category, account_id=accounts[name],
                account_name=name, needs_review=name == "Example",
            )
            for name, category, merchant, amount in (
                ("Bank", "Groceries", "Coop", -30), ("Bank", "Salary", "Employer", 1000),
                ("Example", "Groceries", "Conad", -12), ("Example", "Digital Subscriptions", "Netflix", -9),
            )
        ])
    return accounts


def test_views_filter_by_account(client: TestClient, ids: dict[str, str]) -> None:  # noqa: F811
    def get(path: str, account: str = "") -> dict:
        response = client.get(path, params={"account_id": ids.get(account, account)})
        assert response.status_code == 200, response.text
        return response.json()

    def view(account: str) -> tuple:
        summary, trends = get("/api/summary", account), get("/api/trends", account)
        spent = {item["category"]: item["spent"] for item in get("/api/budget", account)["items"]}
        return (
            summary["total_spent"], summary["total_income"], summary["needs_review_count"],
            sum(year["expenses"] for year in trends["by_year"].values()),
            spent["Groceries"], get("/api/subscriptions", account)["summary"]["active_count"],
            get("/api/review", account)["total"],
        )

    assert view("") == (51, 1000, 2, 51, 42, 1, 2)
    assert view("Bank") == (30, 1000, 0, 30, 30, 0, 0)
    assert view("Example") == (21, 0, 2, 21, 12, 1, 2)
    assert get("/api/summary", "unknown")["has_data"] is False


def test_accounts_keep_a_small_png_logo_only(client: TestClient, ids: dict[str, str]) -> None:  # noqa: F811
    url = f"/api/accounts/{next(iter(ids.values()))}"

    def saved() -> str:
        accounts = client.get("/api/accounts").json()["accounts"]
        return next(item["logo"] for item in accounts if url.endswith(item["account_id"]))

    def data_url(content: bytes, kind: str = "png") -> str:
        return f"data:image/{kind};base64,{base64.b64encode(content).decode()}"

    png = b"\x89PNG\r\n\x1a\n"
    assert saved() == ""
    assert client.patch(url, json={"logo": data_url(png + b"x")}).status_code == 200
    for wrong in ("https://example.com/a.png", data_url(b"<svg/>", "svg+xml"), data_url(b"<svg/>"),
                  data_url(png) + '"', data_url(png + b"x" * 100_000)):
        assert client.patch(url, json={"logo": wrong}).status_code == 400
    # Other changes leave the logo alone; an empty one removes it.
    client.patch(url, json={"is_joint": True})
    assert saved() == data_url(png + b"x")
    client.patch(url, json={"logo": ""})
    assert saved() == ""


def test_currency_lists_show_symbols(client: TestClient, ids: dict[str, str]) -> None:  # noqa: F811
    for path in ("/accounts", "/settings"):
        page = client.get(path).text
        assert "EUR (€)</option>" in page and "CHF</option>" in page
