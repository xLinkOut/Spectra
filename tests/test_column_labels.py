"""Column names of statements: stored in the ledger, edited in Settings, used by imports."""

from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from spectra.column_labels import DATE_FIELDS, FIELDS, ColumnLabels, default_label_lists, normalize_label
from spectra.csv_parser import (
    MissingColumnError, _choices_to_learn, _column_uses, _map_columns, describe_columns, parse_csv,
)
from spectra.db import BookmarkDB
from spectra.pdf_parser import _first_table, _rows_to_transactions, _table_rows
from tests.test_services_integration import LocalServiceStack, _events, service_stack  # noqa: F401
from tests.test_web_server import client, web_settings  # noqa: F401


def _labels(**extra: list[str]) -> ColumnLabels:
    lists = default_label_lists()
    return ColumnLabels({field: [*lists[field], *extra.get(field, [])] for field in FIELDS})


def _statement(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "statement.csv"
    path.write_text(text, encoding="utf-8")
    return path


def test_defaults_cover_every_field_without_conflicts() -> None:
    lists = default_label_lists()
    assert set(lists) == set(FIELDS) and all(names for field, names in lists.items() if field != "ignored")
    names = [normalize_label(label) for field in FIELDS if field != "skipped_state" for label in lists[field]]
    assert len(names) == len(set(names))


def test_an_added_name_wins_over_a_partial_match() -> None:
    headers = ["Data", "Importo operazione", "Negozio"]
    assert _map_columns(headers) == {"date": 0, "description": 1}
    labels = _labels(amount=["Importo operazione"], description=["negozio"])
    assert _map_columns(headers, labels) == {"date": 0, "amount": 1, "description": 2}


def test_names_in_other_alphabets(tmp_path: Path) -> None:
    labels = _labels(date=["Дата"], description=["Attività"], amount=["金额"])
    path = _statement(tmp_path, "ДАТА;ATTIVITÀ;金额\n01/12/2026;BAR;-3,00\n")
    assert [(row.date, row.amount) for row in parse_csv(path, labels=labels)] == [("2026-12-01", -3)]


def test_fee_state_and_balance_follow_the_labels(tmp_path: Path) -> None:
    path = _statement(
        tmp_path,
        "Data;Descrizione;Giacenza importo;Importo;Costo;Esito\n"
        "01/12/2026;BAR;90,00;-3,00;0,50;OK\n02/12/2026;HOTEL;40,00;-50,00;0,00;Da Confermare\n",
    )
    assert [row.amount for row in parse_csv(path)] == [-3, -50]
    labels = _labels(fee=["costo"], state=["esito"], skipped_state=["da confermare"], balance=["giacenza"])
    assert [row.amount for row in parse_csv(path, labels=labels)] == [-3.5]


def test_details_alone_are_the_description() -> None:
    assert _map_columns(["Date", "Transaction Details", "Amount"]) == {"date": 0, "description": 1, "amount": 2}


def test_missing_columns_are_named(tmp_path: Path) -> None:
    with pytest.raises(MissingColumnError) as error:
        parse_csv(_statement(tmp_path, "Data;Descrizione;Somma\n01/12/2026;BAR;-3,00\n"))
    assert (error.value.field, error.value.headers) == ("amount", ["Data", "Descrizione", "Somma"])


def test_labels_are_seeded_once_and_survive_a_reset(tmp_path: Path) -> None:
    path = tmp_path / "ledger.db"
    with BookmarkDB(path) as db:
        assert db.list_column_labels() == default_label_lists()
        db.add_column_label("amount", "  Somma   spesa ")
        db.delete_column_label("amount", "IMPORTO")
        db.reset_all_data()
    with BookmarkDB(path) as db:
        amounts = db.list_column_labels()["amount"]
        assert "Somma spesa" in amounts and "importo" not in amounts
        assert db.reset_column_labels() == default_label_lists()
    # A database from an older version gets the original names.
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE column_labels")
    with BookmarkDB(path) as db:
        assert db.list_column_labels() == default_label_lists()


def test_settings_api(client: TestClient, web_settings) -> None:  # noqa: F811
    url = "/api/settings/column-labels"
    assert client.get(url).json()["labels"] == default_label_lists()
    added = client.post(url, json={"field": "description", "label": "Esercente"})
    assert added.status_code == 200 and "Esercente" in added.json()["labels"]["description"]
    # A status value may equal a column name; two columns may not share one.
    assert client.post(url, json={"field": "skipped_state", "label": "Esercente"}).status_code == 200
    for field, label in (
        ("amount", "ESERCENTE!"), ("description", "esercente"), ("amount", " - "), ("amount", "x" * 61), ("other", "x"),
    ):
        assert client.post(url, json={"field": field, "label": label}).status_code == 400, label
    italian = {"accept-language": "it"}
    error = client.post(url, json={"field": "amount", "label": "Esercente"}, headers=italian).json()["error"]
    assert error == "“Esercente” è già presente. Prima rimuovilo."

    def delete(field: str, label: str) -> int:
        return client.request("DELETE", url, json={"field": field, "label": label}).status_code

    # One kind of date is enough.
    dates = [(field, label) for field in DATE_FIELDS for label in default_label_lists()[field]]
    assert [delete(field, label) for field, label in dates] == [200] * (len(dates) - 1) + [400]
    # One way to read amounts is enough.
    assert {delete("amount", label) for label in default_label_lists()["amount"]} == {200}
    assert client.post(f"{url}/reset", json={}).json()["labels"] == default_label_lists()

    page = client.get("/settings").text
    assert all(f'data-field="{field}"' in page for field in FIELDS)


def _uses(headers: list[str], labels: ColumnLabels) -> list[str]:
    return [field for field, _replaced in _column_uses(headers, labels)]


def test_choices_keep_only_what_changes_the_reading() -> None:
    headers = ["Data", "Causale", "Importo", "Importo EUR", "Saldo"]
    labels = ColumnLabels(default_label_lists())
    assert _uses(headers, labels) == ["date", "description", "amount", "", "balance"]
    # The replaced column needs no rule: other files may only have that one.
    assert _choices_to_learn(headers, labels, {"Importo EUR": "amount"}) == {"Importo EUR": "amount"}
    assert _choices_to_learn(headers, labels, {"Importo": "", "Importo EUR": "amount"}) == {"Importo EUR": "amount"}
    assert _choices_to_learn(headers, labels, {"Importo EUR": "amount", "Importo": "amount"}) == {}
    assert _choices_to_learn(headers, labels, {"Importo": "amount", "Other": "date", "Saldo": "bogus"}) == {}
    assert _choices_to_learn(headers, labels, {"Saldo": ""}) == {"Saldo": "ignored"}
    learned = labels.learning({"Importo EUR": "amount"})
    assert _uses(headers, learned) == ["date", "description", "", "amount", "balance"]
    assert _map_columns(["Data", "Causale", "Importo"], learned)["amount"] == 2
    # Two columns with one name cannot be told apart.
    assert _choices_to_learn(["Data", "Nota", "nota"], labels, {"Nota": "detail"}) == {}


def test_learned_names_are_saved_like_the_preview(tmp_path: Path) -> None:
    headers = ["Data", "Causale", "Note", "Importo", "Importo EUR"]
    choices = {"Note": "detail", "Importo EUR": "amount", "Causale": "ignored"}
    path = tmp_path / "ledger.db"
    with BookmarkDB(path) as db:
        before = db.list_column_labels()
        for wrong in ({"Note": "detail", "Data": "bogus"}, {"Note": "detail", "12/12/2026": "date"}):
            with pytest.raises(ValueError):
                db.learn_column_labels(wrong)
        assert db.list_column_labels() == before and db.column_label_priorities() == {}
        db.learn_column_labels(choices)
    with BookmarkDB(path) as db:
        saved = ColumnLabels(db.list_column_labels(), None, db.column_label_priorities())
        preview = ColumnLabels(before).learning(choices)
        assert _uses(headers, saved) == _uses(headers, preview) == ["date", "", "description", "", "amount"]
        db.reset_column_labels()
        assert db.column_label_priorities() == {}
    # A database from the previous version has no priorities.
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE column_labels DROP COLUMN priority")
    with BookmarkDB(path) as db:
        db.learn_column_labels({"Importo EUR": "amount"})
        assert db.column_label_priorities() == {"importo eur": 1}


def test_columns_that_are_only_a_fallback_say_so() -> None:
    rows = [
        ["Data contabile", "Data operazione", "Causale", "Importo", "Uscite", ""],
        ["02/12/2026", "01/12/2026", "BAR", "-1,00", "1,00", "x"],
        ["03/12/2026", "01/12/2026", "BAR", "-2,00", "2,00", ""],
    ]
    columns = describe_columns(rows, ColumnLabels(default_label_lists()))
    assert [(item["field"], item["replaced_by"]) for item in columns] == [
        ("booking_date", "Data operazione"), ("date", ""), ("description", ""), ("amount", ""), ("debit", "Importo"), ("", ""),
    ]
    assert columns[1]["samples"] == ["01/12/2026"] and columns[0]["samples"] == ["02/12/2026", "03/12/2026"]
    assert [item["editable"] for item in columns] == [True] * 5 + [False]


@pytest.mark.parametrize("excel", [False, True])
def test_columns_are_chosen_while_importing(service_stack: LocalServiceStack, excel: bool) -> None:  # noqa: F811
    rows = [["Quando", "Negozio", "Somma"], ["01/12/2026", "ESSELUNGA", "-30,00"]]
    if excel:
        workbook = Workbook()
        for row in rows:
            workbook.active.append(row)
        buffer = io.BytesIO()
        workbook.save(buffer)
        files = {"file": ("statement.xlsx", buffer.getvalue(), "application/octet-stream")}
    else:
        files = {"file": ("statement.csv", "\n".join(";".join(row) for row in rows).encode(), "text/csv")}
    url = "/api/settings/column-labels"
    with httpx.Client(base_url=service_stack.urls["gateway"], timeout=60) as web:
        web.patch("/api/settings/preferences", json={"base_currency": "EUR"})
        account = web.post("/api/accounts", json={"name": "Example"}).json()["account"]["account_id"]

        def inspect(choices: dict[str, str]) -> dict:
            return web.post("/api/upload/inspect", files=files, data={"columns": json.dumps(choices)}).json()

        first = inspect({})
        assert first["transactions"] == 0 and [item["field"] for item in first["columns"]] == ["", "", ""]
        choices = {"Quando": "date", "Negozio": "description", "Somma": "amount"}
        preview = inspect(choices)
        assert preview["transactions"] == 1 and preview["learn"] == choices
        # Nothing is remembered until the user continues.
        assert web.get(url).json()["labels"] == default_label_lists()
        assert web.post("/api/upload/inspect", files=files, data={"columns": "[1]"}).status_code == 400
        assert web.post(f"{url}/learn", json={"columns": [1]}).status_code == 400
        assert web.post(f"{url}/learn", json={"columns": {"Quando": "bogus"}}).status_code == 400
        # The reason of a refusal reaches the page.
        refused = web.post(url, json={"field": "amount", "label": "Causale"}, headers={"accept-language": "it"})
        assert (refused.status_code, refused.json()["error"]) == (400, "“causale” è già presente. Prima rimuovilo.")
        assert web.post(f"{url}/learn", json={"columns": preview["learn"]}).status_code == 200
        again = inspect({})
        assert again["columns"] == preview["columns"] and again["learn"] == {}
        staged = _events(web.post("/api/upload", files=files, data={"account_id": account}).text)[-1]
        assert [row["amount"] for row in staged["transactions"]] == [-30], json.dumps(staged)


class _Pdf:
    def __init__(self, *tables: list[list[str]]) -> None:
        self.pages = [self]
        self.extract_tables = lambda: list(tables)


def test_pdf_tables_offer_their_columns() -> None:
    known = [["Data", "Causale", "Importo"], ["01/12/2026", "BAR", "-1,00"]]
    unknown = [["Quando", "Negozio", "Somma"], ["01/12/2026", "BAR", "-1,00"]]
    assert _table_rows(_Pdf([["a", "b"], ["c", "d"]], known)) == known
    assert _table_rows(_Pdf(unknown)) == [] and _first_table(_Pdf(unknown)) == unknown
    learned = ColumnLabels(default_label_lists()).learning({"Quando": "date", "Negozio": "description", "Somma": "amount"})
    assert _table_rows(_Pdf(unknown), learned) == unknown


@pytest.mark.parametrize(("headers", "preferred", "expected"), [
    (["Data contabile", "Data operazione"], None, 1),
    (["Data operazione", "Data contabile"], "booking_date", 1),
    (["Data valuta", "Data contabile"], None, 1),
    (["Data contabile", "Data valuta"], "value_date", 1),
    # The chosen date is missing: transaction, booking, then value.
    (["Data valuta", "Data contabile", "Data"], "other", 2),
    (["Data valuta", "Data contabile"], "date", 1),
    (["Data contabile (gg/mm/aaaa)", "Data operazione (gg/mm/aaaa)"], None, 1),
    (["Completed Date", "Started Date"], None, 1),
    (["Started Date", "Completed Date"], "booking_date", 1),
    # "Data scadenza" only contains a name.
    (["Data scadenza", "Data contabile"], None, 1),
    (["Data scadenza", "Data chiusura"], None, 0),
])
def test_the_date_does_not_depend_on_the_column_order(headers, preferred, expected) -> None:
    labels = ColumnLabels(default_label_lists(), preferred)
    mapping = _map_columns([*headers, "Causale", "Importo"], labels)
    assert mapping == {"date": expected, "description": len(headers), "amount": len(headers) + 1}


def test_a_row_without_the_preferred_date_uses_the_next_one(tmp_path: Path) -> None:
    path = _statement(
        tmp_path,
        "Data valuta;Data contabile;Causale;Importo;Data operazione\n"
        "03/12/2026;02/12/2026;BAR;-1,00;01/12/2026\n"
        "03/12/2026;02/12/2026;PANE;-2,00;\n"
        "03/12/2026;;LATTE;-3,00\n"
        "03/12/2026;02/12/2026;CAFFE;-4,00;n.d.\n"
        ";;SALDO;-5,00;\n",
    )

    def dates(preferred: str) -> list[str]:
        return [row.date[-2:] for row in parse_csv(path, labels=ColumnLabels(default_label_lists(), preferred))]

    assert dates("date") == ["01", "02", "03", "02"]
    assert dates("booking_date") == ["02", "02", "03", "02"]
    assert dates("value_date") == ["03"] * 4


def test_pdf_tables_follow_the_same_dates() -> None:
    header = ["Data contabile", "Data operazione", "Causale", "Importo"]
    rows = [["02/12/2026", "01/12/2026", "BAR", "-1,00"], ["02/12/2026", "", "PANE", "-2,00"]]
    assert [row.date for row in _rows_to_transactions(header, rows, "EUR")] == ["2026-12-01", "2026-12-02"]


def test_a_single_date_list_is_split_once(tmp_path: Path) -> None:
    path = tmp_path / "ledger.db"
    with BookmarkDB(path) as db:
        db.add_column_label("date", "Quando")
        db.delete_column_label("booking_date", "posting date")
        db.add_column_label("description", "Posting date")
        db.delete_column_label("date", "data operazione")
    with sqlite3.connect(path) as connection:
        connection.execute("DELETE FROM app_settings WHERE key = 'statement_date'")
        connection.execute("DELETE FROM column_labels WHERE name IN ('started date', 'value date')")
        connection.execute("UPDATE column_labels SET field = 'date' WHERE field IN ('booking_date', 'value_date')")
    with BookmarkDB(path) as db:
        labels = db.list_column_labels()
        assert "Quando" in labels["date"] and "started date" in labels["date"]
        assert "data operazione" not in labels["date"] and "data contabile" not in labels["date"]
        assert "data contabile" in labels["booking_date"] and "posting date" not in labels["booking_date"]
        assert "Posting date" in labels["description"]
        assert set(labels["value_date"]) == {"data valuta", "value date"}
        db.set_app_setting("statement_date", "booking_date")
        db.delete_column_label("value_date", "value date")
    with BookmarkDB(path) as db:
        assert db.list_column_labels()["value_date"] == ["data valuta"]
        assert db.get_app_setting("statement_date") == "booking_date"


def test_the_chosen_date_is_used_by_imports(service_stack: LocalServiceStack) -> None:  # noqa: F811
    text = "Data operazione;Data contabile;Causale;Importo\n30/11/2026;02/12/2026;ESSELUNGA;-30,00\n"
    files = {"file": ("statement.csv", text.encode(), "text/csv")}
    with httpx.Client(base_url=service_stack.urls["gateway"], timeout=60) as web:
        web.patch("/api/settings/preferences", json={"base_currency": "EUR"})
        account = web.post("/api/accounts", json={"name": "Example"}).json()["account"]["account_id"]

        def imported_date() -> str:
            events = _events(web.post("/api/upload", files=files, data={"account_id": account}).text)
            return events[-1]["transactions"][0]["date"]

        assert imported_date() == "2026-11-30"
        assert web.patch("/api/settings/preferences", json={"statement_date": "other"}).status_code == 400
        saved = web.patch("/api/settings/preferences", json={"statement_date": "booking_date"})
        assert saved.json()["statement_date"] == "booking_date"
        assert '<option value="booking_date" selected>' in web.get("/settings").text
        assert imported_date() == "2026-12-02"
