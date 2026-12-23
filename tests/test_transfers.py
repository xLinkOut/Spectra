"""Transfers between the user's own accounts and cards."""

from __future__ import annotations


import pytest
from fastapi.testclient import TestClient

from spectra.ai import CategorisedTransaction
from spectra.db import BookmarkDB
from spectra.import_service import load_account_types, load_existing_transfer_candidates
from spectra.review import match_internal_transfers
from tests.test_web_server import client, web_settings  # noqa: F401

TYPES = {"bank": "checking", "bank2": "checking", "wallet": "digital", "visa": "credit_card"}


def _tx(tx_id: str, amount: float, text: str, account: str, date: str = "2026-12-10") -> CategorisedTransaction:
    return CategorisedTransaction(
        id=tx_id, date=date, amount=amount, currency="EUR", clean_name=text,
        original_description=text, category="Shopping", account_id=account, account_name=account,
    )


@pytest.mark.parametrize(
    ("outgoing", "incoming", "accounts", "expected"),
    [
        ("RICARICA CARTA PREPAGATA", "RICARICA", ("bank", "wallet"), "suggested"),
        ("PAGAMENTO POS REVOLUT**1234", "Payment from card", ("bank", "wallet"), "suggested"),
        ("ADDEBITO CARTA DI CREDITO", "PAGAMENTO RICEVUTO", ("bank", "visa"), "suggested"),
        ("BONIFICO A MARIO", "RIMBORSO", ("bank", "bank"), "none"),
        ("ESSELUNGA", "RIMBORSO ZALANDO", ("bank", "bank2"), "none"),
    ],
)
def test_pairs_need_two_accounts_and_a_reason(outgoing, incoming, accounts, expected) -> None:
    rows = [_tx("a", -50, outgoing, accounts[0]), _tx("b", 50, incoming, accounts[1], "2026-12-12")]
    match_internal_transfers(rows, account_types=TYPES)
    assert [row.transfer_status for row in rows] == [expected, expected]


def test_card_settlement_without_its_other_half_is_suggested() -> None:
    row = _tx("a", -850, "ADDEBITO SALDO CARTA DI CREDITO", "bank")
    match_internal_transfers([row], account_types=TYPES)
    assert (row.transfer_status, row.transfer_account_id) == ("suggested", "visa")
    assert row.transfer_group_id and row.excluded_from_spend is False

    without_card = _tx("a", -850, "ADDEBITO SALDO CARTA DI CREDITO", "bank")
    match_internal_transfers([without_card], account_types={"bank": "checking"})
    assert without_card.transfer_status == "none"


@pytest.fixture
def accounts(web_settings) -> dict[str, str]:  # noqa: F811
    with BookmarkDB(web_settings.db_path) as db:
        db.set_app_setting("base_currency", "EUR")
        ids = {
            name: db.create_account({"name": name, "currency": "EUR", "account_type": kind})["account"]["account_id"]
            for name, kind in (("Bank", "checking"), ("Visa", "credit_card"))
        }
        db.save_history([_tx("settle", -850, "ADDEBITO", ids["Bank"])])
    return ids


def test_marked_transfer_leaves_spending_and_links_later_statement(
    client: TestClient, web_settings, accounts: dict[str, str],  # noqa: F811
) -> None:
    url = "/api/transactions/settle/transfer"
    assert client.post(url, json={"account_id": accounts["Bank"]}).status_code == 400
    assert client.post(url, json={"account_id": "missing"}).status_code == 404
    marked = client.post(url, json={"account_id": accounts["Visa"]}).json()
    assert marked["paired"] is False
    assert marked["transaction"]["category"] == "Transfer"
    assert marked["transaction"]["excluded_from_spend"] is True

    # The card statement arrives later with the same payment.
    with BookmarkDB(web_settings.db_path) as db:
        rows = [_tx("card-side", 850, "PAGAMENTO", accounts["Visa"], "2026-12-11")]
        updates = match_internal_transfers(
            rows, existing_candidates=load_existing_transfer_candidates(db, rows),
            account_types=load_account_types(db),
        )
        assert rows[0].transfer_status == "confirmed" and rows[0].excluded_from_spend is True
        db.save_import_atomic(rows, existing_transfer_updates=updates)
        settle, card = db.get_transaction("settle"), db.get_transaction("card-side")
        assert settle["transfer_group_id"] == card["transfer_group_id"]
        assert settle["transfer_account_id"] == ""

    undone = client.post(url, json={"is_transfer": False}).json()["transaction"]
    assert (undone["category"], undone["excluded_from_spend"], undone["needs_review"]) == ("Uncategorized", False, True)
    with BookmarkDB(web_settings.db_path) as db:
        assert db.get_transaction("card-side")["excluded_from_spend"] is False


def test_marking_links_a_matching_row_already_saved(
    client: TestClient, web_settings, accounts: dict[str, str],  # noqa: F811
) -> None:
    with BookmarkDB(web_settings.db_path) as db:
        db.save_history([_tx("card-side", 850, "PAGAMENTO", accounts["Visa"])])
    marked = client.post("/api/transactions/settle/transfer", json={"account_id": accounts["Visa"]}).json()
    assert marked["paired"] is True
    assert marked["transaction"]["transfer_account_id"] == ""
    with BookmarkDB(web_settings.db_path) as db:
        assert db.get_transaction("card-side")["transfer_status"] == "confirmed"


def test_a_paired_row_is_not_offered_to_a_third_account(web_settings, accounts: dict[str, str]) -> None:  # noqa: F811
    with BookmarkDB(web_settings.db_path) as db:
        pair = [_tx("out", -20, "GIROCONTO", accounts["Bank"]), _tx("in", 20, "GIROCONTO", accounts["Visa"])]
        match_internal_transfers(pair, account_types=load_account_types(db))
        db.save_history(pair)
        assert db.find_transfer_candidates(tx_date="2026-12-10", amount=20, currency="EUR", account_id="third") == []
