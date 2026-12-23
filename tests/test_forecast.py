"""Cycle totals: forecast, budget warnings, and transfers waiting for a review."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from spectra.db import BookmarkDB
from spectra.forecast import forecast_spending
from spectra.web import i18n, server
from tests.test_web_server import client, seed_tx, web_settings  # noqa: F401

RULE = "fixed:1"


def _forecast(expenses, today=date(2026, 6, 10)):
    return forecast_spending(
        [(date.fromisoformat(day), merchant, Decimal(amount)) for day, merchant, amount in expenses],
        today=today, period_start=date(2026, 6, 1), period_end=date(2026, 7, 1), cycle_rule=RULE,
    )


def test_everyday_spending_is_projected() -> None:
    result = _forecast([("2026-06-02", "Market", "60"), ("2026-06-09", "Market", "40")])
    assert (result.spent, result.daily, result.projected) == (100, 10, 300)


def test_monthly_payments_count_once() -> None:
    history = [
        ("2026-04-02", "Rent", "650"), ("2026-05-02", "Rent", "650"),
        ("2026-04-20", "Gym", "50"), ("2026-05-20", "Gym", "52"),
        # Not once per cycle: an everyday merchant.
        ("2026-04-03", "Market", "10"), ("2026-05-03", "Market", "10"), ("2026-05-04", "Market", "10"),
        # Stopped before the last cycle.
        ("2026-03-05", "Old", "9"), ("2026-04-05", "Old", "9"),
    ]
    result = _forecast([*history, ("2026-06-02", "Rent", "650"), ("2026-06-03", "Market", "100")])
    assert result.spent == 750
    assert result.expected_regular == 51
    assert result.projected == 750 + 10 * 20 + 51


def test_one_large_payment_without_history_is_not_a_habit() -> None:
    assert _forecast([("2026-06-02", "Sofa", "900")]).projected == 900


def test_the_last_day_expects_nothing_more() -> None:
    history = [("2026-04-20", "Gym", "50"), ("2026-05-20", "Gym", "50")]
    result = _forecast([*history, ("2026-06-02", "Bar", "30")], today=date(2026, 6, 30))
    assert (result.remaining_days, result.projected) == (0, 30)


def _insight(rows, limits, today=date(2026, 6, 10)):
    return server._budget_insight(
        [(day, "Shop", Decimal(amount), category) for day, amount, category in rows],
        {name: Decimal(limit) for name, limit in limits.items()},
        lambda amount: f"{amount:.0f}", today=today,
        period_start=date(2026, 6, 1), period_end=date(2026, 7, 1), cycle_rule=RULE,
    )


def test_budget_warning_compares_a_category_with_its_own_limit() -> None:
    rent = ("2026-06-02", "-650", "Utilities")
    food = [("2026-06-02", "-20", "Groceries"), ("2026-06-03", "-20", "Groceries")]
    assert _insight([rent, *food], {"Groceries": "400"}) is None
    near = _insight([rent, *food], {"Groceries": "130"})
    assert (near["type"], near["title"]) == ("budget_watch", "Groceries is close to its budget")
    risk = _insight([rent, *food], {"Groceries": "100"})
    assert risk["title"] == "Groceries is likely to exceed its budget"
    assert risk["detail"] == "120 expected by the end of the cycle, with a limit of 100."
    over = _insight([rent, *food], {"Groceries": "100", "Utilities": "600"})
    assert (over["title"], over["detail"]) == ("Utilities is over its budget", "Spent 650 of 600.")


@pytest.mark.parametrize(
    ("language", "expected"), [("it", ["1.234,50\u00a0€", "-0,50\u00a0CHF"]), ("en", ["€1,234.50", "-CHF\u00a00.50"])],
)
def test_money_in_messages(language: str, expected: list[str]) -> None:
    i18n.set_language(language)
    try:
        assert [i18n.format_money(Decimal("1234.50"), "EUR"), i18n.format_money(Decimal("-0.50"), "CHF")] == expected
    finally:
        i18n.set_language("auto")


def test_suggested_transfers_wait_outside_the_totals(client: TestClient, web_settings) -> None:  # noqa: F811
    today = date.today().isoformat()
    with BookmarkDB(web_settings.db_path) as db:
        db.set_app_setting("base_currency", "EUR")
        for tx_id, amount in (("out", -100), ("in", 100), ("bar", -5)):
            seed_tx(
                db, tx_id=tx_id, tx_date=today, merchant=tx_id, amount=amount,
                category="Transfer" if tx_id != "bar" else "Bar", original_description=tx_id,
            )
        for tx_id in ("out", "in"):
            db.update_transaction(tx_id, transfer_status="suggested", transfer_group_id="g", needs_review=1)

    summary = client.get("/api/summary").json()
    assert (summary["total_spent"], summary["total_income"], summary["pending_transfers"]) == (5, 0, 1)
    assert [item["category"] for item in client.get("/api/budget").json()["items"]] == ["Bar"]
    year = client.get("/api/trends").json()["by_year"][today[:4]]
    assert (year["income"], year["expenses"]) == (0, 5)

    # Not a transfer after all: the money counts again.
    with BookmarkDB(web_settings.db_path) as db:
        db.update_transactions(["out", "in"], transfer_status="dismissed")
    summary = client.get("/api/summary").json()
    assert (summary["total_spent"], summary["total_income"], summary["pending_transfers"]) == (105, 100, 0)
