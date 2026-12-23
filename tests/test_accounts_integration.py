"""Accounts across the four running services, the web API, and the CLI."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx

from spectra.db import BookmarkDB
from spectra.pipeline import run_inbox
from tests.test_services_integration import LocalServiceStack, _events, service_stack  # noqa: F401

HEADER = "Data;Descrizione;Importo\n"
STATEMENT = HEADER + "01/12/2026;CANONE MENSILE;-2,00\n03/12/2026;ESSELUNGA MILANO;-30,00\n"


def _file(text: str) -> dict:
    return {"file": ("statement.csv", text.encode(), "text/csv")}


def test_statements_follow_their_account(service_stack: LocalServiceStack, tmp_path: Path) -> None:  # noqa: F811
    with httpx.Client(base_url=service_stack.urls["gateway"], timeout=60) as client:
        assert client.patch("/api/settings/preferences", json={"base_currency": "EUR"}).status_code == 200
        ids = {}
        for name, kind in (("Credit Generic", "checking"), ("Example", "digital")):
            created = client.post("/api/accounts", json={"name": name, "account_type": kind})
            assert created.status_code == 200, created.text
            ids[name] = created.json()["account"]["account_id"]
        assert client.post("/api/accounts", json={"name": "example"}).status_code == 400

        def upload(text: str, **data: str) -> dict:
            return _events(client.post("/api/upload", files=_file(text), data=data).text)[-1]

        assert "Choose the account" in upload(STATEMENT)["step"]
        for name in ids:
            staged = upload(STATEMENT, account_id=ids[name])
            assert len(staged["transactions"]) == 2, staged
            # Browsers send whole amounts back as integers (-2.0 becomes -2).
            rows = [
                {**row, "amount": int(row["amount"]) if row["amount"] == int(row["amount"]) else row["amount"]}
                for row in staged["transactions"]
            ]
            saved = client.post("/api/confirm", json={"job_id": staged["job_id"], "transactions": rows})
            assert saved.status_code == 200, saved.text
        assert client.get("/api/transactions").json()["total"] == 4
        assert client.get("/api/transactions", params={"account_id": ids["Example"]}).json()["total"] == 2

        # The same statement again saves nothing but shows the account is current.
        def updated() -> str:
            accounts = client.get("/api/accounts").json()["accounts"]
            return next(row["last_updated_on"] for row in accounts if row["account_id"] == ids["Example"])

        assert updated() == date.today().isoformat()
        with BookmarkDB(service_stack.settings().db_path) as db:
            db._conn.execute("UPDATE accounts SET last_updated_on = ''")
            db._conn.commit()
        assert upload(STATEMENT, account_id=ids["Example"])["transactions"] == []
        assert updated() == date.today().isoformat()

        inspection = client.post("/api/upload/inspect", files=_file(STATEMENT)).json()
        assert inspection["unidentified"] == 2
        assert inspection["suggested_account_id"] == ids["Example"]
        assert client.post("/api/upload/inspect", files=_file("nothing useful")).status_code == 400

        # A file naming its account is linked once, then recognized.
        named = "Data;Descrizione;Importo;IBAN\n05/12/2026;FARMACIA;-9,00;IT60X0542811101000000123456\n"
        identity = client.post("/api/upload/inspect", files=_file(named)).json()["identities"][0]
        assert identity["known"] is False and identity["label"] == "Account ••••3456"
        staged = upload(named, account_map=json.dumps({identity["key"]: ids["Credit Generic"]}))
        client.post("/api/confirm", json={"job_id": staged["job_id"], "transactions": staged["transactions"]})
        identity = client.post("/api/upload/inspect", files=_file(named)).json()["identities"][0]
        assert identity["known"] is True and identity["account_id"] == ids["Credit Generic"]

        latest = client.get("/api/imports").json()["imports"][0]
        assert latest["transaction_count"] == 1
        assert client.delete(f"/api/imports/{latest['import_id']}").json()["deleted"] == 1
        assert client.delete(f"/api/imports/{latest['import_id']}").status_code == 404

        # Inbox folders are named after accounts; unknown folders stay untouched.
        inbox = tmp_path / "inbox"
        for folder in ("credit-generic", "unknown-bank"):
            (inbox / folder).mkdir(parents=True)
            (inbox / folder / "december.csv").write_text(HEADER + "09/12/2026;TRENITALIA;-15,00\n")
        run_inbox(service_stack.settings(), str(inbox), "EUR", False)
        assert (tmp_path / "processed" / "credit-generic" / "december.csv").is_file()
        assert (inbox / "unknown-bank" / "december.csv").is_file()
        trains = client.get("/api/transactions", params={"search": "trenitalia"}).json()["transactions"]
        assert [row["account_id"] for row in trains] == [ids["Credit Generic"]]

        for page in ("/accounts", "/upload", "/transactions"):
            assert client.get(page).status_code == 200


def test_card_statement_completes_a_marked_transfer(service_stack: LocalServiceStack) -> None:  # noqa: F811
    with httpx.Client(base_url=service_stack.urls["gateway"], timeout=60) as client:
        assert client.patch("/api/settings/preferences", json={"base_currency": "EUR"}).status_code == 200
        ids = {
            kind: client.post("/api/accounts", json={"name": kind, "account_type": kind}).json()["account"]["account_id"]
            for kind in ("checking", "credit_card")
        }

        def save(kind: str, rows: str) -> None:
            events = _events(client.post(
                "/api/upload", files=_file(HEADER + rows), data={"account_id": ids[kind]},
            ).text)
            saved = client.post("/api/confirm", json={
                "job_id": events[-1]["job_id"], "transactions": events[-1]["transactions"],
            })
            assert saved.status_code == 200, saved.text

        save("checking", "10/12/2026;NEXI 555;-850,00\n")
        debit = client.get("/api/transactions").json()["transactions"][0]
        marked = client.post(f"/api/transactions/{debit['id']}/transfer", json={"account_id": ids["credit_card"]})
        assert marked.json()["paired"] is False

        save("credit_card", "11/12/2026;PAGAMENTO 777;850,00\n04/12/2026;ZARA MILANO;-850,00\n")
        rows = {row["amount"]: row for row in client.get(
            "/api/transactions", params={"account_id": ids["credit_card"]},
        ).json()["transactions"]}
        debit = client.get("/api/transactions", params={"account_id": ids["checking"]}).json()["transactions"][0]
        assert rows[850]["transfer_status"] == debit["transfer_status"] == "confirmed"
        assert rows[850]["transfer_group_id"] == debit["transfer_group_id"]
        assert debit["transfer_account_id"] == ""
        balances = {row["account_id"]: row["computed_balance"] for row in client.get("/api/accounts").json()["accounts"]}
        assert balances == {ids["checking"]: "-850.00", ids["credit_card"]: "0.00"}


def test_an_excel_statement_repeats_its_csv(service_stack: LocalServiceStack) -> None:  # noqa: F811
    from tests.test_xlsx_parser import _book

    book = _book([
        ["Data", "Descrizione", "Importo"],
        [date(2026, 12, 1), "CANONE MENSILE", -2], [date(2026, 12, 3), "ESSELUNGA MILANO", -30],
        [date(2026, 12, 4), "FARMACIA", -9.5],
    ])
    excel = {"file": ("Movimenti.XLSX", book, "application/octet-stream")}
    with httpx.Client(base_url=service_stack.urls["gateway"], timeout=60) as client:
        client.patch("/api/settings/preferences", json={"base_currency": "EUR"})
        account = client.post("/api/accounts", json={"name": "Example"}).json()["account"]["account_id"]
        staged = _events(client.post("/api/upload", files=_file(STATEMENT), data={"account_id": account}).text)[-1]
        client.post("/api/confirm", json={"job_id": staged["job_id"], "transactions": staged["transactions"]})

        assert client.post("/api/upload/inspect", files=excel).json()["transactions"] == 3
        staged = _events(client.post("/api/upload", files=excel, data={"account_id": account}).text)[-1]
        assert [row["amount"] for row in staged["transactions"]] == [-9.5]
        client.post("/api/confirm", json={"job_id": staged["job_id"], "transactions": staged["transactions"]})
        assert client.get("/api/transactions").json()["total"] == 3
        assert client.post("/api/upload/inspect", files=excel).json()["suggested_account_id"] == account
        old = {"file": ("old.xls", b"x", "application/vnd.ms-excel")}
        assert client.post("/api/upload", files=old).status_code == 400
