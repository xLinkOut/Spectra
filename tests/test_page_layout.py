"""Dashboard history, and controls that work without a mouse."""

from __future__ import annotations

import json
import re
from datetime import date

import pytest
from fastapi.testclient import TestClient

from spectra.column_labels import default_label_lists
from spectra.db import BookmarkDB
from tests.test_web_server import client, seed_tx, web_settings  # noqa: F401


@pytest.fixture
def today(monkeypatch: pytest.MonkeyPatch) -> date:
    class FixedDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 6, 10)

    monkeypatch.setattr("datetime.date", FixedDate)
    return FixedDate.today()


def _seed(web_settings, rows) -> None:  # noqa: F811
    with BookmarkDB(web_settings.db_path) as db:
        db.set_app_setting("base_currency", "EUR")
        for index, (day, amount) in enumerate(rows):
            seed_tx(db, tx_id=f"t{index}", tx_date=day, merchant="Shop", amount=amount, category="Shopping",
                    original_description=f"SHOP {index}")


def test_history_covers_past_cycles_in_every_period(client: TestClient, web_settings, today) -> None:  # noqa: F811
    _seed(web_settings, [
        ("2025-06-30", -99), ("2026-03-31", -10), ("2026-04-01", -20), ("2026-04-30", -5), ("2026-04-15", 700),
        ("2026-06-09", -7),
    ])
    for scope in ("cycle", "90d", "ytd"):
        history = client.get(f"/api/summary?scope={scope}").json()["cycle_history"]
        # Starts at the first expense of the last 12 cycles; a cycle without expenses stays, at zero.
        assert [(item["start"], item["spent"]) for item in history] == [
            ("2026-03-01", 10), ("2026-04-01", 25), ("2026-05-01", 0), ("2026-06-01", 7),
        ]
    assert history[-1]["end"] == "2026-07-01"


def test_history_is_empty_without_expenses(client: TestClient, web_settings, today) -> None:  # noqa: F811
    _seed(web_settings, [])
    assert client.get("/api/summary").json()["cycle_history"] == []
    _seed(web_settings, [("2026-06-02", 50)])
    assert client.get("/api/summary").json()["cycle_history"] == []


@pytest.mark.parametrize("path", ["/", "/transactions", "/review", "/settings", "/upload", "/accounts", "/budget"])
def test_every_field_has_a_name(client: TestClient, web_settings, path: str) -> None:  # noqa: F811
    _seed(web_settings, [])
    page = client.get(path).text.split('<main class="main">')[1].split("<script>")[0]
    page = re.sub(r"<label\b.*?</label>", "", page, flags=re.S)
    fields = re.findall(r"<(?:select|input|textarea)\b[^>]*>", page)
    labelled = set(re.findall(r'<label[^>]*\bfor="([^"]+)"', client.get(path).text))
    unnamed = [
        field for field in fields
        if "aria-label" not in field and not re.search(r'type="(?:hidden|file)"', field)
        and (re.search(r'\bid="([^"]+)"', field) or [None, ""])[1] not in labelled
    ]
    assert unnamed == []


def test_transactions_are_edited_with_buttons(client: TestClient, web_settings) -> None:  # noqa: F811
    _seed(web_settings, [])
    page = client.get("/transactions").text
    assert page.count('<button type="button" class="editable"') == 1
    assert not re.search(r'<span[^>]*onclick="editField', page)


def test_setting_links_point_to_existing_groups(client: TestClient, web_settings) -> None:  # noqa: F811
    _seed(web_settings, [])
    page = client.get("/settings").text
    targets = set(re.findall(r'href="(#settings-[\w-]+)"', page))
    assert {"#settings-setup", "#settings-automation", "#settings-import", "#settings-data"} <= targets
    for target in targets | {"#settings-backups"}:
        assert f'id="{target[1:]}"' in page, target


def test_settings_save_on_change_and_languages_show_a_flag(client: TestClient, web_settings) -> None:  # noqa: F811
    client.patch("/api/settings/preferences", json={"base_currency": "EUR"})
    settings = client.get("/settings").text
    for control in ("baseCurrencySelect", "cycleMode", "cycleStartDay"):
        assert re.search(rf'<select[^>]*id="{control}"[^>]*onchange="save', settings)
    for page in (settings, client.get("/welcome").text):
        assert "🇬🇧 English" in page and "🇮🇹 Italiano" in page


def test_settings_know_the_original_column_names(client: TestClient, web_settings) -> None:  # noqa: F811
    client.patch("/api/settings/preferences", json={"base_currency": "EUR"})
    page = client.get("/settings").text
    found = re.search(r"const DEFAULT_LABELS = (\{.*\});", page)
    assert found and json.loads(found[1]) == default_label_lists()


@pytest.mark.parametrize("path", ["/", "/transactions", "/budget", "/trends", "/review", "/subscriptions"])
def test_pages_invite_to_import_only_before_the_first_import(client: TestClient, web_settings, path: str) -> None:  # noqa: F811
    _seed(web_settings, [])
    page = client.get(path).text
    invitation = page.split('<div class="first-run">')[1].split("</main>")[0]
    assert "is-first-run" in page
    assert "No data yet" in invitation and '<a class="btn btn-primary" href="/upload">Import</a>' in invitation
    _seed(web_settings, [("2026-06-09", -7)])
    page = client.get(path).text
    assert "is-first-run" not in page and '<div class="first-run">' not in page
