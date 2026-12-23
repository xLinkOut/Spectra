"""Unit tests for PDF parser text fallback."""

from pathlib import Path

import pytest

from spectra.pdf_parser import _extract_from_text_with_pypdf, _rows_to_transactions, parse_pdf, read_pdf


def test_extract_from_text_with_pypdf_parses_valid_lines(tmp_path: Path) -> None:
    pdf_path = tmp_path / "statement.pdf"
    pdf_path.write_bytes(b"%PDF-1.4")

    class _Page:
        def __init__(self, text: str) -> None:
            self._text = text

        def extract_text(self) -> str:
            return self._text

    class _Reader:
        def __init__(self, _: str) -> None:
            self.pages = [
                _Page("22/02/2026 POS STARBUCKS -4,50 EUR"),
                _Page("2026-02-21 STIPENDIO ACME +1.500,00"),
            ]

    txns = _extract_from_text_with_pypdf(pdf_path, _Reader, "EUR")

    assert len(txns) == 2
    assert txns[0].date == "2026-02-22"
    assert txns[0].amount == -4.5
    assert txns[0].raw_description == "POS STARBUCKS"
    assert txns[1].date == "2026-02-21"
    assert txns[1].amount == 1500.0


def test_extract_from_text_with_pypdf_skips_non_matching_lines(tmp_path: Path) -> None:
    pdf_path = tmp_path / "statement.pdf"
    pdf_path.write_bytes(b"%PDF-1.4")

    class _Page:
        def __init__(self, text: str) -> None:
            self._text = text

        def extract_text(self) -> str:
            return self._text

    class _Reader:
        def __init__(self, _: str) -> None:
            self.pages = [
                _Page("header that should be ignored"),
                _Page("22-02-2026 AMAZON -19,99 EUR"),
                _Page("invalid 2026-02-22 line without amount"),
            ]

    txns = _extract_from_text_with_pypdf(pdf_path, _Reader, "EUR")

    assert len(txns) == 1
    assert txns[0].date == "2026-02-22"
    assert txns[0].amount == -19.99
    assert txns[0].raw_description == "AMAZON"


def test_extract_from_text_with_pypdf_parses_wrapped_transactions(tmp_path: Path) -> None:
    pdf_path = tmp_path / "statement.pdf"
    pdf_path.write_bytes(b"%PDF-1.4")

    class _Page:
        def __init__(self, text: str) -> None:
            self._text = text

        def extract_text(self) -> str:
            return self._text

    class _Reader:
        def __init__(self, _: str) -> None:
            self.pages = [
                _Page(
                    "30.04.2026 Stipendio O Pensione SI Stipendi e\n"
                    "pensioni € 1.029,00\n"
                    "29.04.2026 Openai NO Altre uscite € -5,22"
                ),
            ]

    txns = _extract_from_text_with_pypdf(pdf_path, _Reader, "EUR")

    assert len(txns) == 2
    assert txns[0].date == "2026-04-30"
    assert txns[0].amount == 1029.0
    assert "Stipendio" in txns[0].raw_description
    assert txns[0].statement_category.lower() == "stipendi e pensioni"
    assert txns[1].date == "2026-04-29"
    assert txns[1].amount == -5.22


def test_extract_from_text_with_pypdf_ignores_noise_between_wrapped_rows(tmp_path: Path) -> None:
    pdf_path = tmp_path / "statement.pdf"
    pdf_path.write_bytes(b"%PDF-1.4")

    class _Page:
        def __init__(self, text: str) -> None:
            self._text = text

        def extract_text(self) -> str:
            return self._text

    class _Reader:
        def __init__(self, _: str) -> None:
            self.pages = [
                _Page(
                    "Statement summary page 1\n"
                    "14.02.2026 Coffee Shop NO Food & Dining € -3,50\n"
                    "Random footer that should be ignored\n"
                    "15.02.2026 Salary SI Income € 1.800,00"
                ),
            ]

    txns = _extract_from_text_with_pypdf(pdf_path, _Reader, "EUR")

    assert len(txns) == 2
    assert txns[0].statement_category == "Food & Dining"
    assert txns[1].statement_category == "Income"


def test_table_identity_includes_account_currency_and_repeated_rows() -> None:
    transactions = _rows_to_transactions(
        ["Date", "Description", "Amount", "Currency", "Account"],
        [
            ["22/02/2026", "MARKET", "-10.00", "EUR", "Checking A"],
            ["22/02/2026", "MARKET", "-10.00", "EUR", "Checking A"],
            ["22/02/2026", "MARKET", "-10.00", "EUR", "Checking B"],
            ["22/02/2026", "MARKET", "-10.00", "USD", "Checking A"],
        ],
        "EUR",
    )

    assert len({tx.id for tx in transactions}) == 4
    assert transactions[0].id != transactions[1].id
    assert transactions[0].id != transactions[2].id
    assert transactions[0].id != transactions[3].id
    assert transactions[0].account_id != transactions[2].account_id
    assert transactions[0].legacy_id == transactions[2].legacy_id


def test_text_identity_includes_currency_and_repeated_rows(tmp_path: Path) -> None:
    pdf_path = tmp_path / "statement.pdf"
    pdf_path.write_bytes(b"%PDF-1.4")

    class _Page:
        def extract_text(self) -> str:
            return "\n".join([
                "22/02/2026 MARKET -10.00 EUR",
                "22/02/2026 MARKET -10.00 EUR",
            ])

    class _Reader:
        def __init__(self, _: str) -> None:
            self.pages = [_Page()]

    transactions = _extract_from_text_with_pypdf(pdf_path, _Reader, "USD")
    assert len(transactions) == 2
    assert transactions[0].id != transactions[1].id
    assert transactions[0].currency == "EUR"
    assert transactions[0].legacy_id == transactions[1].legacy_id


def _pdf(path: Path, rows: list[list[str]], ruled: bool = True) -> Path:
    """Write a one-page PDF with a table, with or without its lines."""
    left, content = [40, 140, 340, 440], []
    for line, row in enumerate(rows):
        bottom = 680 - 20 * line
        for column, text in enumerate(row):
            if ruled:
                content.append(f"{left[column]} {bottom} {left[column + 1] - left[column]} 20 re S")
            content.append(f"BT /F1 9 Tf {left[column] + 4} {bottom + 6} Td ({text}) Tj ET")
    stream = "\n".join(content).encode()
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
        b"<</Length %d>>stream\n%b\nendstream" % (len(stream), stream),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    data, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(data))
        data += b"%d 0 obj\n%b\nendobj\n" % (number, body)
    table = b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    path.write_bytes(
        data + b"xref\n0 6\n0000000000 65535 f \n" + table
        + b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % len(data)
    )
    return path


HEADER = ["Data", "Causale", "Importo"]
ROWS = [["01/12/2026", "BAR", "-1,00"], ["02/12/2026", "PANE", "-2,50"]]


def test_the_most_complete_reading_of_a_pdf_is_used(tmp_path: Path) -> None:
    path = tmp_path / "statement.pdf"
    # Both readings are complete: the text one is used, which has no columns.
    transactions, table = read_pdf(_pdf(path, [HEADER, *ROWS]))
    assert [(row.date, row.amount) for row in transactions] == [("2026-12-01", -1), ("2026-12-02", -2.5)]
    assert table == []
    transactions, table = read_pdf(_pdf(path, [HEADER, *ROWS], ruled=False))
    assert len(transactions) == 2 and table == []
    # Text rows start with a date: with another first column only the table is read.
    turned = [["Causale", "Data", "Importo"], *([name, day, amount] for day, name, amount in ROWS)]
    transactions, table = read_pdf(_pdf(path, turned))
    assert [row.raw_description for row in transactions] == ["BAR", "PANE"] and table == turned
    # One row out of two is readable as text.
    mixed = [["Data", "Causale", "Importo"], ROWS[0], ["2 12 2026", "PANE", "-2,50"]]
    transactions, table = read_pdf(_pdf(path, mixed))
    assert len(transactions) == 2 and table == mixed


def test_a_pdf_without_transactions_shows_its_table(tmp_path: Path) -> None:
    unknown = [["Negozio", "Quando", "Somma"], ["BAR", "01/12/2026", "-1,00"]]
    assert read_pdf(_pdf(tmp_path / "unknown.pdf", unknown)) == ([], unknown)
    assert parse_pdf(_pdf(tmp_path / "empty.pdf", [["Buongiorno"]])) == []
    with pytest.raises(FileNotFoundError):
        parse_pdf(tmp_path / "missing.pdf")
