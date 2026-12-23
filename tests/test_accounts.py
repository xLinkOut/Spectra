"""Account rules: statement assignment, scoped identities, and ledger storage."""

from __future__ import annotations

from pathlib import Path

import pytest

from spectra.accounts import AccountSelectionError, assign_accounts, find_account, statement_signature
from spectra.ai import CategorisedTransaction
from spectra.csv_parser import parse_csv
from spectra.db import BookmarkDB
from spectra.import_service import _unseen_sources

FEE = "Data;Descrizione;Importo\n01/12/2026;CANONE MENSILE;-2,00\n01/12/2026;CANONE MENSILE;-2,00\n"
NAMED = "Data;Descrizione;Importo;Conto\n01/12/2026;CANONE MENSILE;-2,00;IT60X0542811101000000123456\n"


@pytest.fixture
def ledger(tmp_path: Path):
    with BookmarkDB(tmp_path / "ledger.db") as db:
        yield db


def _account(db: BookmarkDB, name: str, **fields) -> str:
    result = db.create_account({"name": name, "currency": "EUR", **fields})
    assert "error" not in result, result
    return result["account"]["account_id"]


def _parse(tmp_path: Path, text: str):
    path = tmp_path / "statement.csv"
    path.write_text(text, encoding="utf-8")
    return parse_csv(path)


def _import(db: BookmarkDB, tmp_path: Path, text: str, batch: str, account_id: str = "", account_map=None) -> int:
    """Run the account, deduplication, and commit steps without categorization."""
    parsed = _parse(tmp_path, text)
    links = assign_accounts(
        parsed, accounts=db.list_accounts(), aliases=db.get_account_aliases(),
        account_id=account_id, account_map=account_map,
    )
    fresh = _unseen_sources(db, parsed)
    db.commit_import_once(
        batch,
        [
            CategorisedTransaction(
                id=row.id, original_description=row.raw_description, clean_name=row.raw_description,
                category="Fees", amount=row.amount, currency=row.currency, date=row.date,
                account_id=row.account_id, account_name=row.account_name, import_batch_id=batch,
            )
            for row in fresh
        ],
        account_links=links,
        import_format={"signature": statement_signature(text.encode(), ".csv"), "account_id": account_id},
    )
    return len(fresh)


def test_identical_movements_are_kept_per_account(ledger: BookmarkDB, tmp_path: Path) -> None:
    first, second = _account(ledger, "Agricole"), _account(ledger, "Sella")

    assert _import(ledger, tmp_path, FEE, "a", first) == 2
    assert _import(ledger, tmp_path, FEE, "b", second) == 2
    assert _import(ledger, tmp_path, FEE, "c", first) == 0
    assert {item["name"]: item["transaction_count"] for item in ledger.list_accounts()} == {
        "Agricole": 2, "Sella": 2,
    }


def test_renaming_an_account_keeps_deduplication(ledger: BookmarkDB, tmp_path: Path) -> None:
    account = _account(ledger, "Agricole")
    _import(ledger, tmp_path, FEE, "a", account)

    assert ledger.update_account(account, {"name": "Main"})["account"]["name"] == "Main"
    assert _import(ledger, tmp_path, FEE, "b", account) == 0
    assert {row["account_name"] for row in ledger.list_all_transactions(account_id=account)} == {"Main"}


def test_account_named_in_file_is_remembered_and_guarded(ledger: BookmarkDB, tmp_path: Path) -> None:
    first, second = _account(ledger, "Agricole"), _account(ledger, "Sella")
    key = _parse(tmp_path, NAMED)[0].account_id

    assert _import(ledger, tmp_path, NAMED, "a", account_map={key: first}) == 1
    assert ledger.get_account_aliases() == {key: first}
    # The next statement needs no choice, and a wrong one is refused.
    assert _import(ledger, tmp_path, NAMED, "b") == 0
    with pytest.raises(AccountSelectionError, match="belongs to Agricole"):
        _import(ledger, tmp_path, NAMED, "c", second)


def test_statement_without_account_needs_a_choice_once_accounts_exist(
    ledger: BookmarkDB, tmp_path: Path,
) -> None:
    assert _import(ledger, tmp_path, FEE, "before") == 2
    account = _account(ledger, "Agricole")
    with pytest.raises(AccountSelectionError, match="Choose the account"):
        _import(ledger, tmp_path, FEE, "without")

    # Rows saved before accounts existed are not counted a second time.
    assert _import(ledger, tmp_path, FEE, "again", account) == 0
    assert ledger.move_account_transactions("", account)["moved"] == 2
    assert _import(ledger, tmp_path, FEE, "after", account) == 0
    # Once assigned, they no longer hide the same movement of another account.
    assert _import(ledger, tmp_path, FEE, "other", _account(ledger, "Sella")) == 2


def test_merged_account_still_recognizes_its_statements(ledger: BookmarkDB, tmp_path: Path) -> None:
    old, new = _account(ledger, "Old"), _account(ledger, "New")
    _import(ledger, tmp_path, FEE, "a", old)

    assert ledger.move_account_transactions(old, new) == {"ok": True, "moved": 2}
    assert ledger.delete_account(old) == {"ok": True}
    assert _import(ledger, tmp_path, FEE, "b", new) == 0


def test_undo_allows_the_same_statement_again(ledger: BookmarkDB, tmp_path: Path) -> None:
    wrong, right = _account(ledger, "Wrong"), _account(ledger, "Right")
    _import(ledger, tmp_path, FEE, "a", wrong)
    assert [item["import_id"] for item in ledger.list_imports()] == ["a"]

    assert ledger.undo_import("a") == {"ok": True, "deleted": 2}
    assert ledger.undo_import("a")["not_found"] is True
    assert ledger.undo_import("")["not_found"] is True
    assert _import(ledger, tmp_path, FEE, "a", right) == 2


def test_last_account_is_suggested_for_the_same_layout(ledger: BookmarkDB, tmp_path: Path) -> None:
    account = _account(ledger, "Agricole")
    _import(ledger, tmp_path, FEE, "a", account)
    signature = statement_signature(FEE.encode(), ".csv")

    assert ledger.last_account_for_format(signature) == account
    assert ledger.last_account_for_format(statement_signature(NAMED.encode(), ".csv")) == ""
    ledger.update_account(account, {"is_archived": True})
    assert ledger.last_account_for_format(signature) == ""


def test_account_validation(ledger: BookmarkDB, tmp_path: Path) -> None:
    account = _account(ledger, "Agricole", account_type="checking", last_digits="1234", is_joint=True)
    assert "already has this name" in ledger.create_account({"name": " agricole ", "currency": "EUR"})["error"]
    for fields in ({"name": ""}, {"account_type": "bond"}, {"currency": "euro"}, {"last_digits": "12345"}):
        assert ledger.update_account(account, fields)["error"]
    _import(ledger, tmp_path, FEE, "a", account)
    assert "currency cannot change" in ledger.update_account(account, {"currency": "USD"})["error"]
    assert "has transactions" in ledger.delete_account(account)["error"]


def test_reset_clears_accounts_and_import_receipts(ledger: BookmarkDB, tmp_path: Path) -> None:
    _import(ledger, tmp_path, FEE, "a", _account(ledger, "Agricole"))
    ledger.reset_all_data()
    assert ledger.list_accounts() == [] and ledger.get_account_aliases() == {}
    # The same file and key must import again after a reset.
    assert _import(ledger, tmp_path, FEE, "a") == 2
    assert ledger.list_transactions()["total"] == 2


def test_find_account_accepts_names_and_folder_slugs() -> None:
    accounts = [
        {"account_id": "1", "name": "Crédit Agricole", "is_archived": False},
        {"account_id": "2", "name": "Hype", "is_archived": True},
    ]
    assert find_account(accounts, "credit-agricole")["account_id"] == "1"
    assert find_account(accounts, "CRÉDIT AGRICOLE")["account_id"] == "1"
    assert find_account(accounts, "hype") is None
    assert find_account(accounts, "") is None
