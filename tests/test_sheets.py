"""Google Sheets export against an in-memory spreadsheet."""

from __future__ import annotations

import base64
import json
import tempfile
from types import SimpleNamespace

import pytest

from spectra.ai import CategorisedTransaction
from spectra.dashboard import refresh_dashboard
from spectra.sheets import SheetsClient


class Worksheet:
    def __init__(self, sheet_id: int, title: str, rows: list[list] | None = None) -> None:
        self.id, self.title = sheet_id, title
        self.rows = rows or []
        self.tables: dict[str, list[list]] = {}

    def get_all_values(self) -> list[list[str]]:
        return [[str(cell) for cell in row] for row in self.rows]

    def update_title(self, title: str) -> None:
        self.title = title

    def insert_row(self, row: list, index: int) -> None:
        self.rows.insert(index - 1, list(row))

    def append_rows(self, rows: list[list], value_input_option: str) -> None:
        assert value_input_option == "USER_ENTERED"
        self.rows += rows

    def update(self, cell: str, rows: list[list]) -> None:
        self.tables[cell] = rows
        if cell == "A1":
            self.rows = [list(row) for row in rows]

    def clear(self) -> None:
        self.rows, self.tables = [], {}


class Spreadsheet:
    title = "Synthetic"

    def __init__(self) -> None:
        self.sheets: list[Worksheet] = []
        self.requests: list[dict] = []

    def worksheets(self) -> list[Worksheet]:
        return list(self.sheets)

    def worksheet(self, title: str) -> Worksheet:
        return next(sheet for sheet in self.sheets if sheet.title == title)

    def add_worksheet(self, title: str, rows: int, cols: int, data: list[list] | None = None) -> Worksheet:
        self.sheets.append(Worksheet(len(self.sheets) + 1, title, data))
        return self.sheets[-1]

    # The part of the Google API client used for formats and charts.
    def spreadsheets(self) -> Spreadsheet:
        return self

    def get(self, **_kwargs) -> SimpleNamespace:
        charts: dict[int, list[dict]] = {}
        for request in self.requests:
            if chart := request.get("addChart"):
                sheet_id = chart["chart"]["position"]["overlayPosition"]["anchorCell"]["sheetId"]
                charts.setdefault(sheet_id, []).append({"chartId": len(charts)})
        return SimpleNamespace(execute=lambda: {"sheets": [
            {
                "properties": {"sheetId": sheet.id, "title": sheet.title},
                "charts": charts.get(sheet.id, []), "conditionalFormats": [{}],
            }
            for sheet in self.sheets
        ]})

    def batchUpdate(self, spreadsheetId: str, body: dict) -> SimpleNamespace:  # noqa: N802,N803
        assert spreadsheetId == "sheet-id"
        return SimpleNamespace(execute=lambda: self.requests.extend(body["requests"]))

    def kinds(self) -> list[str]:
        return [next(iter(request)) for request in self.requests]


@pytest.fixture
def spreadsheet(monkeypatch: pytest.MonkeyPatch) -> Spreadsheet:
    book = Spreadsheet()
    monkeypatch.setattr(SheetsClient, "_load_credentials", staticmethod(lambda *_args: "credentials"))
    monkeypatch.setattr(
        "spectra.sheets.gspread.authorize", lambda _creds: SimpleNamespace(open_by_key=lambda _key: book),
    )
    monkeypatch.setattr("googleapiclient.discovery.build", lambda *_args, **_kwargs: book)
    return book


def _transaction(number: int, date: str, amount: float, category: str, **extra) -> CategorisedTransaction:
    return CategorisedTransaction(**{
        "id": str(number), "original_description": f"ROW {number}", "clean_name": f"Shop {number}",
        "category": category, "amount": amount, "currency": "EUR", "date": date, **extra,
    })


def test_transactions_go_to_the_sheet_of_their_year(spreadsheet: Spreadsheet) -> None:
    client = SheetsClient("sheet-id")
    assert client.append_transactions([]) == 0
    saved = client.append_transactions([
        _transaction(1, "2025-12-31", -5, "Food"),
        _transaction(2, "2026-01-02", -7.5, "Travel", original_description="=HYPERLINK(1)"),
        _transaction(3, "2026-01-03", 100, "Salary"),
    ])
    assert saved == 3
    assert [sheet.title for sheet in spreadsheet.sheets] == ["Transactions 2025", "Transactions 2026"]
    header, first, _second = spreadsheet.worksheet("Transactions 2026").rows
    assert header[:5] == ["Date", "Original Description", "Merchant", "Category", "Amount"]
    assert first[1] == "'=HYPERLINK(1)" and first[4] == -7.5
    client.append_transactions([_transaction(4, "2026-01-04", -1, "Food")])
    rows = client.get_all_rows()
    assert [row[0] for row in rows] == ["Date", "2025-12-31", "2026-01-02", "2026-01-03", "2026-01-04"]
    assert client.get_existing_categories() == ["Food", "Salary", "Travel"]


@pytest.mark.parametrize(("rows", "title"), [
    ([["Date"], [""], ["2024-05-01"]], "Transactions 2024"),
    ([["Date"], ["soon"]], "Transactions 2026"),
])
def test_a_sheet_without_a_year_is_renamed(spreadsheet: Spreadsheet, rows, title) -> None:
    spreadsheet.add_worksheet("Transactions", 1, 1, rows)
    SheetsClient("sheet-id")
    assert [sheet.title for sheet in spreadsheet.sheets] == [title]


def test_overrides_typed_in_the_sheet_are_read(spreadsheet: Spreadsheet) -> None:
    header = ["Original Description", "Merchant", "Category", "Override Name", "Override Category"]
    spreadsheet.add_worksheet("Transactions 2026", 1, 1, [
        header, ["A", "a", "Food", "Better", ""], ["B", "b", "Food", "", "Travel"],
        ["C", "c", "Food", "", ""], ["", "d", "Food", "x", "y"], ["short"],
    ])
    spreadsheet.add_worksheet("Transactions 2025", 1, 1, [header[:3], ["Z", "z", "Food"]])
    spreadsheet.add_worksheet("Transactions 2024", 1, 1, [["Other"]])
    spreadsheet.add_worksheet("Transactions 2023", 1, 1)
    spreadsheet.add_worksheet("Notes", 1, 1, [header, ["N", "n", "Food", "x", "y"]])
    assert SheetsClient("sheet-id").fetch_overrides() == {
        "A": {"clean_name": "Better", "category": "Food"}, "B": {"clean_name": "b", "category": "Travel"},
    }


def test_dashboard_budget_and_trends_are_written_and_refreshed(spreadsheet: Spreadsheet) -> None:
    client = SheetsClient("sheet-id")
    refresh_dashboard(client)
    assert spreadsheet.sheets == []

    client.append_transactions([
        _transaction(1, "2025-01-10", -50, "Food"), _transaction(2, "2026-01-10", -90, "Food"),
        _transaction(3, "2026-01-11", -10, "Fun", recurring="Subscription"),
        _transaction(4, "2026-01-27", 200, "Salary", recurring="Salary/Income"),
    ])
    refresh_dashboard(client, "USD")
    assert len(spreadsheet.sheets) == 2, "No transaction is in dollars"

    refresh_dashboard(client, "eur")
    dashboard, budget, trends = (spreadsheet.worksheet(title) for title in ("Dashboard", "Budget", "Trends"))
    assert dashboard.tables["A1"] == [["Category", "Total Spent (EUR)"], ["Food", 140.0], ["Fun", 10.0]]
    assert dashboard.tables["D1"][1:] == [["2025-01", 0.0, 50.0, -50.0], ["2026-01", 200.0, 100.0, 100.0]]
    assert ["Total Subscriptions/mo", "", -10.0] in dashboard.tables["I1"]
    assert "L1" not in dashboard.tables, "A new budget has no limits yet"
    assert budget.rows == [["Category", "Monthly Budget (EUR)"], ["Food", 0], ["Fun", 0]]
    assert trends.tables["A1"][:2] == [["Month", "2025", "2026"], ["Jan", 50.0, 100.0]]
    assert trends.tables["A57"][:3] == [["Month", "2026 vs 2025 (Δ%)"], ["Jan", 100.0], ["Feb", ""]]
    assert spreadsheet.kinds().count("addChart") == 5
    assert "deleteEmbeddedObject" not in spreadsheet.kinds()

    # A second export keeps the limits typed by the user and replaces the charts.
    budget.rows[1][1] = "100"
    refresh_dashboard(client, "EUR")
    assert budget.rows[1:] == [["Food", "100"], ["Fun", 0]]
    assert dashboard.tables["L1"][1:] == [["Food", 140.0, 100.0, 140.0, "🔴 Over budget"]]
    assert spreadsheet.kinds().count("deleteEmbeddedObject") == 5


def test_failed_formatting_does_not_lose_the_data(spreadsheet: Spreadsheet, monkeypatch) -> None:
    def refuse(*_args, **_kwargs):
        raise OSError("offline")

    monkeypatch.setattr("googleapiclient.discovery.build", refuse)
    client = SheetsClient("sheet-id")
    assert client.append_transactions([_transaction(1, "2026-01-10", -50, "Food")]) == 1
    refresh_dashboard(client)
    assert spreadsheet.worksheet("Dashboard").tables["A1"][1] == ["Food", 50.0]
    assert spreadsheet.worksheet("Trends").tables["A1"][1] == ["Jan", 50.0]


def test_missing_credentials_are_reported(tmp_path) -> None:
    with pytest.raises(FileNotFoundError, match="credentials file not found"):
        SheetsClient("sheet-id", credentials_file=str(tmp_path / "missing.json"))


def test_encoded_credentials_are_never_written_to_disk(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    read: list[dict] = []
    monkeypatch.setattr(
        "spectra.sheets.Credentials.from_service_account_info", lambda info, scopes: read.append(info) or "credentials",
    )
    encoded = base64.b64encode(json.dumps({"private_key": "secret"}).encode()).decode()
    assert SheetsClient._load_credentials(encoded, "missing.json") == "credentials"
    assert read == [{"private_key": "secret"}] and list(tmp_path.iterdir()) == []
