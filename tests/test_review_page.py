"""Review: suggested transfers as pairs, confirmed together, apart from categories."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from spectra.db import BookmarkDB
from tests.test_web_server import client, seed_tx, web_settings  # noqa: F401


@pytest.fixture
def ids(web_settings) -> dict[str, str]:  # noqa: F811
    with BookmarkDB(web_settings.db_path) as db:
        db.set_app_setting("base_currency", "EUR")
        ids = {
            name: db.create_account({"name": name, "currency": "EUR"})["account"]["account_id"]
            for name in ("Bank", "Card", "Other")
        }
        for number, target in ((1, "Card"), (2, "Other")):
            for tx_id, account, amount in ((f"out{number}", "Bank", -50 * number), (f"in{number}", target, 50 * number)):
                seed_tx(
                    db, tx_id=tx_id, tx_date="2026-05-10", merchant="Top up", amount=amount, category="Transfer",
                    original_description=f"TOP UP {tx_id}", account_id=ids[account], needs_review=True,
                    transfer_status="suggested", transfer_group_id=f"g{number}", review_reason="transfer_candidate",
                )
        seed_tx(
            db, tx_id="shop", tx_date="2026-05-11", merchant="Shop", amount=-9, category="Shopping",
            original_description="SHOP", account_id=ids["Card"], needs_review=True,
            review_reason="low_confidence_category",
        )
    return ids


def _groups(client: TestClient, account: str = "") -> list[str]:  # noqa: F811
    items = client.get(f"/api/transfers/suggested?account_id={account}").json()["items"]
    return sorted(item["transfer_group_id"] for item in items)


def test_a_suggested_pair_is_one_entry(client: TestClient, ids: dict[str, str]) -> None:  # noqa: F811
    first = next(
        item for item in client.get("/api/transfers/suggested").json()["items"] if item["transfer_group_id"] == "g1"
    )
    assert (first["amount"], first["currency"]) == (50, "EUR")
    assert (first["from"]["account_name"], first["to"]["account_name"]) == ("Bank", "Card")
    assert _groups(client) == ["g1", "g2"]
    assert _groups(client, ids["Card"]) == ["g1"]

    queue = client.get("/api/review?exclude_transfers=true").json()
    assert [item["id"] for item in queue["items"]] == ["shop"] and queue["total"] == 1
    assert client.get("/api/review").json()["total"] == 5
    # The dashboard counts decisions, not rows.
    assert client.get("/api/summary").json()["needs_review_count"] == 3


def test_several_transfers_are_confirmed_together(client: TestClient, ids: dict[str, str]) -> None:  # noqa: F811
    for body in ({}, {"transfer_group_ids": []}, {"transfer_group_ids": "g1"}, {"transfer_group_ids": [1]}):
        assert client.post("/api/transfers/confirm-many", json=body).status_code == 400
    client.post("/api/transfers/confirm", json={"transfer_group_id": "g2", "action": "dismiss"})

    result = client.post("/api/transfers/confirm-many", json={"transfer_group_ids": ["g1", "g1", "g2", "", "no"]})
    assert result.json() == {"ok": True, "confirmed": 1}
    assert _groups(client) == []
    rows = {row["id"]: row for row in client.get("/api/transactions").json()["transactions"]}
    assert rows["out1"]["transfer_status"] == rows["in1"]["transfer_status"] == "confirmed"
    assert rows["out2"]["transfer_status"] == "dismissed"
    assert client.post("/api/transfers/confirm-many", json={"transfer_group_ids": ["g1"]}).json()["confirmed"] == 0
