"""Unit tests for the CSV parser."""

from pathlib import Path
from textwrap import dedent

import pytest

from spectra.column_labels import default_labels
from spectra.csv_parser import (
    _clean_description,
    _map_columns,
    _parse_amount,
    _parse_date,
    parse_csv,
)


FIXTURES = Path(__file__).parent / "fixtures"


class TestParseAmount:
    """Test mixed amount parsing across bank formats."""

    def test_italian_negative(self) -> None:
        assert _parse_amount("-4,50") == -4.5

    def test_italian_thousands(self) -> None:
        assert _parse_amount("1.500,00") == 1500.0

    def test_english(self) -> None:
        assert _parse_amount("1,500.00") == 1500.0

    def test_amount_with_currency_code(self) -> None:
        assert _parse_amount("USD 2,450.00") == 2450.0

    def test_parentheses_negative(self) -> None:
        assert _parse_amount("(100.00)") == -100.0

    def test_trailing_minus(self) -> None:
        assert _parse_amount("42,10-") == -42.1


class TestParseDate:
    """Test date parsing and ambiguity handling."""

    def test_iso(self) -> None:
        assert _parse_date("2026-02-22") == "2026-02-22"

    def test_eu_short_defaults_day_first(self) -> None:
        assert _parse_date("03/02/26") == "2026-02-03"

    def test_us_short_can_be_forced(self) -> None:
        assert _parse_date("02/14/26", prefer_day_first=False) == "2026-02-14"

    def test_compact(self) -> None:
        assert _parse_date("20260222") == "2026-02-22"


class TestHeaderMapping:
    def test_aliases_and_punctuation_are_recognized(self) -> None:
        mapping = _map_columns(
            [
                "Booking Date",
                "Transaction Description",
                "Amount (EUR)",
                "Counterparty Name",
            ]
        )
        assert mapping["date"] == 0
        assert mapping["description"] == 1
        assert mapping["amount"] == 2
        assert mapping["counterpart"] == 3


class TestDescriptionCleanup:
    def test_banking_boilerplate_is_removed(self) -> None:
        cleaned = _clean_description(
            "Pagamento Effettuato Su Pos Estero | Effettuato Il 18/01/2026 Alle Ore 1338 Presso Porkbun.com Sherwood"
        )
        assert "Pagamento Effettuato Su Pos Estero" not in cleaned
        assert "Porkbun.com Sherwood" in cleaned


class TestParseCsv:
    """Test full CSV parsing with realistic bank fixtures."""

    def test_isybank_fixture_extracts_counterparts(self) -> None:
        txns = parse_csv(FIXTURES / "isybank_transfer_sample.csv")
        assert len(txns) == 2
        assert txns[0].amount == -141.0
        assert txns[0].counterpart == "Daniele Magri"
        assert txns[1].counterpart == "Porkbun.Com Sherwood"

    def test_revolut_fixture_handles_header_aliases_and_multiline_fields(self) -> None:
        txns = parse_csv(FIXTURES / "revolut_mixed_headers.csv", currency="EUR")
        assert len(txns) == 2
        assert txns[0].date == "2026-02-14"
        assert txns[0].currency == "USD"
        assert "WHOLE FOODS MARKET" in txns[0].raw_description
        assert txns[0].counterpart == "Whole Foods Market"
        assert txns[1].amount == 2450.0

    def test_eu_fixture_infers_day_first_and_skips_noise(self) -> None:
        txns = parse_csv(FIXTURES / "eu_aliases_multiline.csv")
        assert len(txns) == 3
        assert txns[0].date == "2026-02-03"
        assert txns[0].statement_category == "Transfers"
        assert txns[1].amount == 1800.0
        assert "Coffee Shop | City Center" in txns[2].raw_description

    def test_split_debit_credit(self, tmp_path: Path) -> None:
        csv = tmp_path / "test.csv"
        csv.write_text(
            dedent(
                """\
                Data;Descrizione;Addebito;Accredito
                22/02/2026;POS STARBUCKS;4,50;
                21/02/2026;STIPENDIO;;1500,00
                """
            )
        )
        txns = parse_csv(csv)
        assert len(txns) == 2
        assert txns[0].amount == -4.5
        assert txns[1].amount == 1500.0

    def test_explicit_counterparty_column_wins(self, tmp_path: Path) -> None:
        csv = tmp_path / "test.csv"
        csv.write_text(
            dedent(
                """\
                Date,Description,Payee,Amount,Currency
                2026-02-22,SEPA TRANSFER,Andre Silva,-42.50,EUR
                """
            )
        )
        txns = parse_csv(csv)
        assert len(txns) == 1
        assert txns[0].counterpart == "Andre Silva"

    def test_missing_amount_columns_raise_clear_error(self, tmp_path: Path) -> None:
        csv = tmp_path / "invalid.csv"
        csv.write_text(
            dedent(
                """\
                Date,Description,Currency
                2026-02-22,STARBUCKS,EUR
                """
            )
        )
        with pytest.raises(ValueError, match="Cannot find amount column"):
            parse_csv(csv)

    def test_corrupted_rows_are_skipped(self, tmp_path: Path) -> None:
        csv = tmp_path / "corrupted.csv"
        csv.write_text(
            dedent(
                """\
                Date,Description,Amount,Currency
                2026-02-22,STARBUCKS,-4.50,EUR
                broken-row-without-columns
                2026-02-21,NETFLIX,-9.99,EUR
                """
            )
        )
        txns = parse_csv(csv)
        assert len(txns) == 2

    def test_dedup_ids_are_stable_for_realistic_fixture(self) -> None:
        fixture = FIXTURES / "revolut_mixed_headers.csv"
        txns1 = parse_csv(fixture)
        txns2 = parse_csv(fixture)
        assert [tx.id for tx in txns1] == [tx.id for tx in txns2]

    def test_identity_scopes_accounts_currencies_and_repeated_postings(self, tmp_path: Path) -> None:
        statement = tmp_path / "all.csv"
        statement.write_text(
            "Date,Description,Amount,Currency,Account\n"
            "2026-02-22,MARKET,-10.00,EUR,Checking A\n"
            "2026-02-22,MARKET,-10.00,EUR,Checking A\n"
            "2026-02-22,MARKET,-10.00,EUR,Checking B\n"
            "2026-02-22,MARKET,-10.00,USD,Checking A\n"
        )

        first = parse_csv(statement)
        again = parse_csv(statement)
        assert len(first) == 4
        assert len({tx.id for tx in first}) == 4
        assert [tx.id for tx in first] == [tx.id for tx in again]
        assert first[0].account_id != first[2].account_id
        assert first[0].id != first[1].id
        assert first[0].id != first[3].id
        assert first[0].legacy_id == first[2].legacy_id

    def test_overlapping_duplicate_rows_keep_occurrence_identity(self, tmp_path: Path) -> None:
        full = tmp_path / "full.csv"
        overlap = tmp_path / "overlap.csv"
        header = "Date,Description,Amount,Currency,Account\n"
        duplicate = "2026-02-22,MARKET,-10.00,EUR,Checking A\n"
        full.write_text(header + duplicate + duplicate + "2026-02-23,COFFEE,-3.00,EUR,Checking A\n")
        overlap.write_text(header + duplicate + duplicate)

        full_rows = parse_csv(full)
        overlap_rows = parse_csv(overlap)
        assert [row.id for row in overlap_rows] == [row.id for row in full_rows[:2]]

    def test_file_not_found(self) -> None:
        with pytest.raises(FileNotFoundError):
            parse_csv("/nonexistent/file.csv")


class TestItalianStatementColumns:
    """Value-date and balance columns must not replace currency or amount."""

    @pytest.mark.parametrize(
        ("header", "row"),
        [
            ("Data contabile;Data valuta;Descrizione;Importo", "01/12/2026;02/12/2026;ESSELUNGA;-10,00"),
            ("Data contabile;Data valuta;Descrizione;Importo;Divisa", "01/12/2026;02/12/2026;ESSELUNGA;-10,00;EUR"),
            ("Data;Valuta;Descrizione;Importo", "01/12/2026;02/12/2026;ESSELUNGA;-10,00"),
            ("Booking date;Value date;Description;Amount", "01/12/2026;02/12/2026;ESSELUNGA;-10,00"),
            ("Data;Descrizione;Dare;Avere;Saldo", "01/12/2026;ESSELUNGA;10,00;;500,00"),
            ("Data;Descrizione;Saldo;Dare;Avere", "01/12/2026;ESSELUNGA;500,00;10,00;"),
            ("Data;Descrizione;Saldo;Importo", "01/12/2026;ESSELUNGA;500,00;-10,00"),
            ("Data;Descrizione;Importo saldo;Importo", "01/12/2026;ESSELUNGA;500,00;-10,00"),
            ("Data;Descrizione;Importo;Saldo contabile", "01/12/2026;ESSELUNGA;-10,00;500,00"),
        ],
    )
    def test_amount_date_and_currency(self, tmp_path: Path, header: str, row: str) -> None:
        statement = tmp_path / "statement.csv"
        statement.write_text(f"{header}\n{row}\n", encoding="utf-8")

        [transaction] = parse_csv(statement)

        assert transaction.date == "2026-12-01"
        assert transaction.amount == -10.0
        assert transaction.currency == "EUR"

    @pytest.mark.parametrize("value_date_header", ["Data valuta", "Valuta"])
    def test_explicit_foreign_currency_is_kept(self, tmp_path: Path, value_date_header: str) -> None:
        statement = tmp_path / "statement.csv"
        statement.write_text(
            f"Data contabile;{value_date_header};Descrizione;Importo;Divisa\n"
            "01/12/2026;02/12/2026;HOTEL;-10,00;USD\n",
            encoding="utf-8",
        )
        assert parse_csv(statement)[0].currency == "USD"

    def test_balance_alone_is_not_an_amount(self, tmp_path: Path) -> None:
        statement = tmp_path / "statement.csv"
        statement.write_text("Data;Descrizione;Saldo\n01/12/2026;ESSELUNGA;500,00\n", encoding="utf-8")
        with pytest.raises(ValueError, match="amount column"):
            parse_csv(statement)

    def test_pdf_table_uses_the_same_rules(self) -> None:
        from spectra.pdf_parser import _rows_to_transactions

        [transaction] = _rows_to_transactions(
            ["Data", "Valuta", "Descrizione", "Dare", "Avere", "Saldo"],
            [["01/12/2026", "02/12/2026", "ESSELUNGA", "10,00", "", "500,00"]],
            "EUR",
        )
        assert (transaction.amount, transaction.currency) == (-10.0, "EUR")


def test_revolut_statement_with_times_fees_and_states(tmp_path: Path) -> None:
    statement = tmp_path / "revolut.csv"
    statement.write_text(
        "Type,Product,Started Date,Completed Date,Description,Amount,Fee,Currency,State,Balance\n"
        "CARD_PAYMENT,Current,2026-12-01 23:59:00,2026-12-02 11:00:00,Esselunga,-20.00,0.00,EUR,COMPLETED,80.00\n"
        "TRANSFER,Current,2026-12-03 10:00:00,2026-12-03 10:00:01,To Anna,-10.00,0.50,EUR,COMPLETED,69.50\n"
        "CARD_PAYMENT,Current,2026-12-04 10:00:00,,Hotel,-50.00,0.00,EUR,REVERTED,\n"
        "CARD_PAYMENT,Current,2026-12-05 10:00:00,,Bar,-2.00,0.00,EUR,PENDING,\n",
        encoding="utf-8",
    )
    assert [(row.date, row.amount, row.currency) for row in parse_csv(statement)] == [
        ("2026-12-01", -20.0, "EUR"), ("2026-12-03", -10.5, "EUR"),
    ]


@pytest.mark.parametrize("raw", ["01/12/2026 09:30", "2026-12-01T09:30:00Z", "2026-12-01 09:30:00.123+01:00"])
def test_dates_with_a_time(raw: str) -> None:
    assert _parse_date(raw) == "2026-12-01"


class TestQuotedAmountsStatement:
    """An export that quotes the amounts and has both "Causale" and "Descrizione"."""

    HEADER = "Data Op.;Data Val.;Causale;Descrizione;Importo;Divisa"

    @pytest.mark.parametrize(("raw", "expected"), [
        ("'-12,30", -12.3), ("'12,30", 12.3), ("'-1.234,56", -1234.56), ("\u2019-12,30", -12.3), ("1'234.50", 1234.5),
    ])
    def test_a_leading_apostrophe_keeps_the_sign(self, raw: str, expected: float) -> None:
        assert _parse_amount(raw) == expected

    def test_rows_use_the_real_description(self, tmp_path: Path) -> None:
        path = tmp_path / "statement.csv"
        path.write_text("\r\n".join([
            self.HEADER,
            "05/03/2026;03/03/2026;PAGAMENTO TRAMITE POS;"
            "POS CARTA DEBIT VISA N. ****0000 DEL 03/03/26 ORE 10:15 C/O PANIFICIO ROSSI MILANO MI ITA;'-12,30;EUR",
            "06/03/2026;06/03/2026;PAGAMENTO UTENZE;"
            "SDD A : ESEMPIO ENERGIA SPA ADDEBITO SDD NUMERO 0000000000;'-45,00;EUR",
            "27/03/2026;27/03/2026;ACCREDITO EMOLUMENTI;ORD:DITTA ESEMPIO:000000 STIPENDIO MARZO;1.500,00;EUR",
        ]) + "\r\n", encoding="utf-8")

        rows = parse_csv(path)

        assert [row.amount for row in rows] == [-12.3, -45.0, 1500.0]
        assert [row.date for row in rows] == ["2026-03-05", "2026-03-06", "2026-03-27"]
        assert "PANIFICIO ROSSI" in rows[0].raw_description
        assert [row.counterpart for row in rows] == ["Panificio Rossi Milano", "Esempio Energia", "Ditta Esempio"]

    def test_the_kind_of_movement_is_used_when_it_is_alone_or_chosen(self) -> None:
        assert _map_columns(["Data", "Causale", "Importo"])["description"] == 1
        headers = ["Data", "Causale", "Descrizione", "Importo"]
        assert _map_columns(headers)["description"] == 2
        assert _map_columns(headers, default_labels().learning({"Causale": "description"}))["description"] == 1
