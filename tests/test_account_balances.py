"""Account balances from movements, single-sided transfers, and bank checks."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from spectra.ai import CategorisedTransaction
from spectra.db import BookmarkDB
from tests.test_web_server import client, web_settings  # noqa: F401


def _tx(tx_id: str, amount: float, account: str, day: str = "2026-12-01", **fields) -> CategorisedTransaction:
    return CategorisedTransaction(**{
        "id": tx_id, "date": day, "amount": amount, "currency": "EUR", "clean_name": tx_id,
        "original_description": tx_id, "category": "Shopping", "account_id": account, **fields,
    })


@pytest.fixture
def ids(web_settings) -> dict[str, str]:  # noqa: F811
    with BookmarkDB(web_settings.db_path) as db:
        db.set_app_setting("base_currency", "EUR")
        return {
            name: db.create_account({"name": name, "currency": code, "account_type": kind})["account"]["account_id"]
            for name, code, kind in (
                ("Bank", "EUR", "checking"), ("Visa", "EUR", "credit_card"), ("Pounds", "GBP", "digital"),
            )
        }


def _balances(client: TestClient) -> tuple[dict, dict]:  # noqa: F811
    body = client.get("/api/accounts").json()
    return {item["name"]: item for item in body["accounts"]}, body["totals"]


def test_balances_include_single_sided_transfers_and_original_currency(
    client: TestClient, web_settings, ids: dict[str, str],  # noqa: F811
) -> None:
    with BookmarkDB(web_settings.db_path) as db:
        db.save_history([
            _tx("salary", 1000.10, ids["Bank"]), _tx("settle", -300, ids["Bank"]),
            _tx("shoes", -300, ids["Visa"]),
            _tx("tea", -11.5, ids["Pounds"], original_amount=-10, original_currency="GBP"),
            _tx("odd", -5, ids["Pounds"]),
        ])
    assert client.patch(f"/api/accounts/{ids['Bank']}", json={"opening_balance": "50.25"}).status_code == 200
    client.post("/api/transactions/settle/transfer", json={"account_id": ids["Visa"]})

    accounts, totals = _balances(client)
    assert accounts["Bank"]["computed_balance"] == "750.35"
    assert accounts["Visa"]["computed_balance"] == "0.00"
    assert accounts["Pounds"]["computed_balance"] == "-10.00"
    assert accounts["Pounds"]["other_currency_count"] == 1
    assert totals == {"EUR": "750.35", "GBP": "-10.00"}


def test_bank_check_finds_and_absorbs_a_difference(
    client: TestClient, web_settings, ids: dict[str, str],  # noqa: F811
) -> None:
    url = f"/api/accounts/{ids['Bank']}"
    with BookmarkDB(web_settings.db_path) as db:
        db.save_history([_tx("a", -20, ids["Bank"]), _tx("later", -7, ids["Bank"], "2026-12-20")])
    assert client.post(f"{url}/align-balance").status_code == 400
    assert client.patch(url, json={"bank_balance": "80"}).status_code == 400
    assert client.patch(url, json={"bank_balance": "nope", "bank_balance_date": "2026-12-10"}).status_code == 400
    assert client.patch(url, json={"bank_balance": "80", "bank_balance_date": "2026-12-10"}).status_code == 200

    # The movement after the check date does not affect the comparison.
    assert _balances(client)[0]["Bank"]["bank_difference"] == "100.00"
    assert client.post(f"{url}/align-balance").status_code == 200
    bank = _balances(client)[0]["Bank"]
    assert (bank["opening_balance"], bank["bank_difference"], bank["computed_balance"]) == ("100.00", "0.00", "73.00")
    client.patch(url, json={"bank_balance": ""})
    assert _balances(client)[0]["Bank"]["bank_difference"] is None


def test_older_statement_does_not_replace_a_newer_bank_balance(web_settings, ids: dict[str, str]) -> None:  # noqa: F811
    with BookmarkDB(web_settings.db_path) as db:
        for tx_id, balance, day in (("new", 90, "2026-12-31 00:00:00"), ("old", 40, "2026-11-30 00:00:00")):
            db.save_history([_tx(tx_id, -1, ids["Bank"], account_balance=balance, account_balance_date=day)])
        account = db.get_account(ids["Bank"])
        assert (account["balance"], account["balance_as_of"]) == (90, "2026-12-31")
