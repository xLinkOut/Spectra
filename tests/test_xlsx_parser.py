"""Excel statements: same rows, accounts, and duplicates as the CSV export."""

from __future__ import annotations

import io
import zipfile
from datetime import date, datetime
from pathlib import Path

import pytest
from openpyxl import Workbook

from spectra import xlsx_parser
from spectra.accounts import statement_signature
from spectra.csv_parser import parse_csv
from spectra.import_service import parse_file

HEADER = ["Data operazione", "Data valuta", "Causale", "Importo", "Saldo", "Divisa"]


def _book(*sheets: list[list], hidden: tuple[int, ...] = ()) -> bytes:
    book = Workbook()
    book.remove(book.active)
    for index, rows in enumerate(sheets):
        sheet = book.create_sheet(f"Sheet {index}")
        for row in rows:
            sheet.append(row)
        if index in hidden:
            sheet.sheet_state = "hidden"
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def _parse(tmp_path: Path, content: bytes):
    path = tmp_path / "statement.xlsx"
    path.write_bytes(content)
    return parse_file(path, "EUR")


def _facts(rows) -> list[tuple]:
    return [(row.date, row.raw_description, row.amount, row.currency) for row in rows]


def test_native_and_text_cells_are_read_below_a_title(tmp_path: Path) -> None:
    rows = _parse(tmp_path, _book([
        ["Lista movimenti"], ["Data export", "Conto corrente 123"], [],
        HEADER,
        [datetime(2026, 12, 3, 14, 30), date(2026, 12, 4), "ESSELUNGA", -12.100000000000001, 900, "EUR"],
        ["04/12/2026", "05/12/2026", "AFFITTO", "-1.234,50", None, "EUR"],
        [date(2026, 12, 5), None, "STIPENDIO", 1500],
        [None, None, "Totale", 253.4],
    ]))
    assert _facts(rows) == [
        ("2026-12-03", "ESSELUNGA", -12.1, "EUR"),
        ("2026-12-04", "AFFITTO", -1234.5, "EUR"),
        ("2026-12-05", "STIPENDIO", 1500, "EUR"),
    ]


def test_credit_and_debit_columns(tmp_path: Path) -> None:
    rows = _parse(tmp_path, _book([
        ["Data", "Descrizione", "Dare", "Avere"],
        [date(2026, 12, 1), "BAR", 3.5, None], [date(2026, 12, 2), "RIMBORSO", None, 20],
    ]))
    assert [row.amount for row in rows] == [-3.5, 20]


def test_plural_credit_and_debit_columns(tmp_path: Path) -> None:
    rows = _parse(tmp_path, _book([
        ["Data contabile", "Data valuta", "Addebiti (euro)", "Accrediti (euro)", "Descrizione operazioni"],
        [date(2026, 12, 1), date(2026, 12, 1), 3.5, None, "BAR"],
        [date(2026, 12, 2), date(2026, 12, 2), None, 20, "RIMBORSO"],
    ]))
    assert [row.amount for row in rows] == [-3.5, 20]


def test_the_same_statement_as_csv_has_the_same_identities(tmp_path: Path) -> None:
    text = tmp_path / "statement.csv"
    text.write_text("Data;Descrizione;Importo\n01/12/2026;CAFFE;-1,20\n01/12/2026;CAFFE;-1,20\n02/12/2026;BAR;-3,00\n")
    rows = _parse(tmp_path, _book([
        ["Data", "Descrizione", "Importo"],
        [date(2026, 12, 1), "CAFFE", -1.2], [date(2026, 12, 1), "CAFFE", -1.2], [date(2026, 12, 2), "BAR", -3],
    ]))
    assert [row.id for row in rows] == [row.id for row in parse_csv(text)]


def test_only_visible_sheets_with_the_statement_columns_are_read(tmp_path: Path) -> None:
    columns = ["Data", "Descrizione", "Importo"]
    rows = _parse(tmp_path, _book(
        [["Riepilogo", "Totale"], ["Spese", 10]],
        [columns, [date(2026, 11, 1), "NOVEMBRE", -1]],
        [["Titolo"], columns, [date(2026, 12, 1), "DICEMBRE", -2]],
        [columns, [date(2026, 12, 1), "NASCOSTO", -3]],
        [["Data", "Descrizione", "Importo", "Carta"], [date(2026, 12, 1), "ALTRO", -4, "x"]],
        hidden=(3,),
    ))
    assert [row.raw_description for row in rows] == ["NOVEMBRE", "DICEMBRE"]


def test_a_wrong_declared_size_hides_nothing(tmp_path: Path) -> None:
    source = _book([["Data", "Descrizione", "Importo"], [date(2026, 12, 1), "BAR", -3]])
    buffer = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(source)) as old, zipfile.ZipFile(buffer, "w") as new:
        for item in old.namelist():
            data = old.read(item)
            if item.endswith("sheet1.xml"):
                assert b'ref="A1:C2"' in data
                data = data.replace(b'ref="A1:C2"', b'ref="A1"')
            new.writestr(item, data)
    assert len(_parse(tmp_path, buffer.getvalue())) == 1


def test_unreadable_files_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="amount column"):
        _parse(tmp_path, _book([["Data", "Descrizione", "Note"], [date(2026, 12, 1), "BAR", "x"]]))
    with pytest.raises(ValueError, match="empty"):
        _parse(tmp_path, _book([["Riepilogo"]]))
    assert _parse(tmp_path, _book([[]])) == []
    with pytest.raises(ValueError, match="not a valid"):
        _parse(tmp_path, b"<html>old export</html>")
    monkeypatch.setattr(xlsx_parser, "_MAX_UNPACKED_BYTES", 100)
    with pytest.raises(ValueError, match="too large"):
        _parse(tmp_path, _book([["Data"]]))


def test_layouts_are_recognized_without_their_data() -> None:
    def signature(*rows) -> str:
        return statement_signature(_book(list(rows)), ".xlsx")

    first = signature(["Export"], HEADER, [date(2026, 12, 1), None, "BAR", -3])
    assert first.startswith("xlsx-")
    assert first == signature(HEADER, [date(2026, 11, 1), None, "SHOP", -9, 5, "EUR"])
    assert first != signature(["Data", "Descrizione", "Importo"])
    assert statement_signature(b"not a workbook", ".xlsx") == ""
