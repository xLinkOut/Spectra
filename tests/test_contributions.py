"""Joint accounts: who paid in, how much was expected, and what was spent."""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

from spectra.ai import CategorisedTransaction
from spectra.contributions import match_member
from spectra.db import BookmarkDB
from tests.test_web_server import client, web_settings  # noqa: F401

PEOPLE = [
    {"id": 1, "name": "Anna Rossi", "match_text": ""},
    {"id": 2, "name": "Marco Rossi", "match_text": "Marco Rossi, M. Rossi"},
]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("BONIFICO DA ROSSI ANNA CAUSALE SPESE", 1),
        ("BONIFICO DA M. ROSSI", 2),
        ("Bonifico da Marco Rossi per Anna", None),
        ("BONIFICO DA ROSSI ANNA E MARCO ROSSI", None),
        ("BONIFICO DA GIOVANNA ROSSINI", None),
    ],
)
def test_member_matching_never_guesses(text: str, expected: int | None) -> None:
    assert match_member(PEOPLE, text) == expected


@pytest.fixture
def joint(web_settings) -> str:  # noqa: F811
    today = date.today().isoformat()
    with BookmarkDB(web_settings.db_path) as db:
        db.set_app_setting("base_currency", "EUR")
        account = db.create_account({"name": "Joint", "currency": "EUR", "is_joint": True})["account"]["account_id"]
        db.save_history([
            CategorisedTransaction(
                id=tx_id, date=day, amount=amount, currency="EUR", clean_name=text, category="Other",
                original_description=text, account_id=account, account_name="Joint",
            )
            for tx_id, day, amount, text in (
                ("anna", today, 500, "BONIFICO DA ROSSI ANNA"), ("marco", today, 300, "BONIFICO DA MARCO ROSSI"),
                ("cash", today, 200, "VERSAMENTO CONTANTI"), ("rent", today, -700, "AFFITTO"),
                ("old", "2020-01-15", 400, "BONIFICO DA ROSSI ANNA"),
            )
        ])
    return account


def test_contributions_per_person_and_cycle(client: TestClient, joint: str) -> None:  # noqa: F811
    url = f"/api/accounts/{joint}"
    ids = {}
    for name, amount in (("Anna Rossi", "500"), ("Marco Rossi", 450.5)):
        created = client.post(f"{url}/members", json={"name": name, "expected": amount})
        assert created.status_code == 200, created.text
        ids[name] = created.json()["member"]["id"]
    anna, marco = str(ids["Anna Rossi"]), str(ids["Marco Rossi"])
    assert client.post(f"{url}/members", json={"name": "anna rossi"}).status_code == 400
    assert client.post(f"{url}/members", json={"name": "X", "expected": "-1"}).status_code == 400
    assert client.post("/api/accounts/missing/members", json={"name": "X"}).status_code == 404

    report = client.get(f"{url}/contributions").json()
    current = report["periods"][0]
    assert current["is_current"] is True
    assert current["members"] == {anna: "500.00", marco: "300.00"}
    assert (current["other"], current["spent"]) == ("200.00", "700.00")
    assert report["totals"]["members"][anna] == "900.00"
    assert [member["expected"] for member in report["members"]] == ["500.00", "450.50"]

    def assign(tx_id: str, member_id) -> int:
        return client.post(f"/api/transactions/{tx_id}/contributor", json={"member_id": member_id}).status_code

    assert assign("cash", int(marco)) == 200
    assert assign("anna", 0) == 200
    assert (assign("rent", int(anna)), assign("cash", 999), assign("none", 0), assign("cash", "1")) == (400, 400, 404, 400)
    current = client.get(f"{url}/contributions").json()["periods"][0]
    assert (current["members"], current["other"]) == ({anna: "0.00", marco: "500.00"}, "500.00")
    assert assign("anna", None) == 200

    assert client.patch(f"{url}/members/{anna}", json={"expected": 600}).json()["member"]["name"] == "Anna Rossi"
    assert client.delete(f"{url}/members/{marco}").status_code == 200
    current = client.get(f"{url}/contributions").json()["periods"][0]
    assert (current["members"], current["other"]) == ({anna: "500.00"}, "500.00")
    assert client.delete(f"{url}/members/{marco}").status_code == 404
    assert client.get("/api/accounts/missing/contributions").status_code == 404
