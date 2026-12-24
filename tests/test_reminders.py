"""Reminders for accounts whose statement has not been imported for a while."""

from __future__ import annotations

import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from spectra.ai import CategorisedTransaction
from spectra.db import BookmarkDB
from tests.test_web_server import client, web_settings  # noqa: F401


def _day(days_ago: int) -> str:
    return (date.today() - timedelta(days=days_ago)).isoformat()


def _tx(tx_id: str, account: str, days_ago: int) -> CategorisedTransaction:
    return CategorisedTransaction(
        id=tx_id, date=_day(days_ago), amount=-5, currency="EUR", clean_name="Bar", category="Bar",
        original_description="BAR", account_id=account, import_batch_id=tx_id,
    )


@pytest.fixture
def ids(web_settings) -> dict[str, str]:  # noqa: F811
    with BookmarkDB(web_settings.db_path) as db:
        db.set_app_setting("base_currency", "EUR")
        ids = {
            name: db.create_account({"name": name, "currency": "EUR"})["account"]["account_id"]
            for name in ("Bank", "Card", "Unused", "Closed")
        }
        db.save_history([_tx("b", ids["Bank"], 5), _tx("c", ids["Card"], 40), _tx("x", ids["Closed"], 300)])
        db.update_account(ids["Closed"], {"is_archived": True})
    return ids


def _stale(client: TestClient) -> list[tuple[str, int]]:  # noqa: F811
    return [(item["name"], item["days"]) for item in client.get("/api/reminders").json()["accounts"]]


def test_only_active_accounts_past_the_limit_are_listed(client: TestClient, ids: dict[str, str]) -> None:  # noqa: F811
    assert _stale(client) == [("Card", 40)]

    def limit(value) -> int:
        return client.patch("/api/settings/preferences", json={"account_reminder_days": value}).status_code

    assert limit(45) == 200
    assert _stale(client) == []
    assert limit(0) == 200
    assert client.get("/api/reminders").json() == {"after_days": 0, "accounts": [], "backup_error": ""}
    page = client.get("/settings").text
    assert not re.search(r'id="reminderSwitch"[^>]* checked', page) and re.search(r'id="reminderDays"[^>]* hidden', page)
    assert [limit(value) for value in (7, "30", True, None)] == [400] * 4


def test_nothing_new_clears_the_reminder(client: TestClient, ids: dict[str, str]) -> None:  # noqa: F811
    assert client.post("/api/accounts/missing/up-to-date").status_code == 404
    assert client.post(f"/api/accounts/{ids['Card']}/up-to-date").status_code == 200
    assert _stale(client) == []


def test_latest_statement_counts_even_without_recent_movements(
    client: TestClient, web_settings, ids: dict[str, str],  # noqa: F811
) -> None:
    with BookmarkDB(web_settings.db_path) as db:
        db.mark_accounts_updated({ids["Card"]: _day(90)})
        assert _stale(client) == [("Card", 40)]
        db.commit_import_once(
            "new", [_tx("new", ids["Card"], 35)], statement_dates={ids["Card"]: _day(35)},
        )
        assert _stale(client) == []
        # Once undone, the account needs that statement again.
        assert db.undo_import("new")["deleted"] == 1
        assert _stale(client) == [("Card", 40)]
        db.mark_accounts_updated({ids["Card"]: _day(40)})
        assert _stale(client) == []


def test_sidebar_status_follows_accounts_and_reviews(client: TestClient, web_settings, ids: dict[str, str]) -> None:  # noqa: F811
    def status() -> tuple[int | None, int, int]:
        data = client.get("/api/status").json()
        return data["updated_days_ago"], data["stale_accounts"], data["review_count"]

    assert status() == (5, 1, 0)
    client.patch("/api/settings/preferences", json={"account_reminder_days": 0})
    assert status() == (5, 0, 0)
    with BookmarkDB(web_settings.db_path) as db:
        db.save_history([_tx("r", ids["Card"], 1).model_copy(update={"needs_review": True})])
    assert status() == (1, 0, 1)


def test_sidebar_status_without_accounts(client: TestClient, web_settings) -> None:  # noqa: F811
    assert client.get("/api/status").json() == {"review_count": 0, "updated_days_ago": None, "stale_accounts": 0}
