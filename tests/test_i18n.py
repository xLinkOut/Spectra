"""The interface in Italian: complete catalog, safe insertion, stored values kept."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jinja2 import nodes

from spectra.accounts import ACCOUNT_TYPES
from spectra.db import BookmarkDB
from spectra.ml_classifier import build_seed_data
from spectra.web import i18n, server
from tests.test_web_server import client, seed_tx, web_settings  # noqa: F401

TEMPLATES = Path(server.__file__).parent / "templates"
CATALOG = i18n.load_catalog("it")
PAGES = ("/", "/transactions", "/accounts", "/budget", "/trends", "/review", "/subscriptions", "/upload", "/settings")


@pytest.fixture(autouse=True)
def _restore_language():
    yield
    i18n.set_language("auto")


def _marked_texts() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for path in TEMPLATES.glob("*.html"):
        tree = server.templates.env.parse(path.read_text(encoding="utf-8"))
        for call in tree.find_all(nodes.Call):
            if isinstance(call.node, nodes.Name) and call.node.name in {"_", "_js"}:
                found[call.args[0].as_const()] = {item.key for item in call.kwargs}
    return found


def test_every_marked_text_is_translated_with_the_same_placeholders() -> None:
    marked = _marked_texts()
    assert set(marked) - set(CATALOG["ui"]) == set()
    assert set(CATALOG["ui"]) - set(marked) == set()
    for source, values in marked.items():
        assert set(re.findall(r"\{(\w+)\}", source)) == values, source
    for section in ("ui", "messages"):
        for source, target in CATALOG[section].items():
            assert target.strip(), source
            assert sorted(re.findall(r"\{(\w+)\}", source)) == sorted(re.findall(r"\{(\w+)\}", target)), source


def test_stored_values_have_labels() -> None:
    assert {row[1] for row in build_seed_data()} <= set(CATALOG["categories"])
    assert set(ACCOUNT_TYPES.values()) <= set(CATALOG["messages"])
    # An edited label must lead back to one category.
    labels = [label.casefold() for label in CATALOG["categories"].values()]
    assert len(labels) == len(set(labels))


def test_translations_cannot_break_out_of_scripts(monkeypatch: pytest.MonkeyPatch) -> None:
    hostile = "'\"`$</script>\\ {name}"
    monkeypatch.setattr(i18n, "_ui_text", lambda _text: hostile)
    literal = str(i18n.js_text("any", name="value"))
    assert "</script>" not in literal and "'" not in literal
    assert literal.count("`") == 2 and literal.count("${") == 1
    assert "<" not in str(i18n.html_text("any", name="n"))


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("", "en"), ("it-IT,it;q=0.9,en;q=0.8", "it"), ("en-US,en;q=0.9,it;q=0.8", "en"),
        ("fr,it;q=0.5", "it"), ("de", "en"), ("it;q=0", "en"), ("it;q=x", "en"),
    ],
)
def test_browser_language(header: str, expected: str) -> None:
    assert i18n.preferred_language(header) == expected


def test_pages_follow_the_browser_or_the_saved_choice(client: TestClient, web_settings) -> None:  # noqa: F811
    with BookmarkDB(web_settings.db_path) as db:
        db.set_app_setting("base_currency", "EUR")
    italian = {"accept-language": "it-IT,it;q=0.9"}
    for page in PAGES:
        assert '<html lang="en"' in client.get(page).text
        text = client.get(page, headers=italian).text
        assert '<html lang="it"' in text and "Impostazioni" in text and "{{" not in text

    assert client.patch("/api/settings/preferences", json={"language": "fr"}).status_code == 400
    assert client.patch("/api/settings/preferences", json={"language": "en"}).status_code == 200
    assert '<html lang="en"' in client.get("/", headers=italian).text
    assert client.patch("/api/settings/preferences", json={"language": "it"}).json()["language"] == "it"
    assert '<html lang="it"' in client.get("/").text


def test_service_texts_are_translated_and_data_is_not(client: TestClient, web_settings) -> None:  # noqa: F811
    from datetime import date

    with BookmarkDB(web_settings.db_path) as db:
        db.set_app_setting("base_currency", "EUR")
        seed_tx(
            db, tx_id="1", tx_date=date.today().isoformat(), merchant="Wrong password", amount=-400,
            category="Shopping", original_description="Wrong password",
        )
    italian = {"accept-language": "it"}
    missing = client.patch("/api/transactions/none", json={"category": "X"}, headers=italian)
    assert missing.json() == {"error": "Movimento non trovato"}
    assert client.post("/api/accounts", json={"name": ""}, headers=italian).json()["error"].startswith("Inserisci")
    assert client.get("/api/accounts", headers=italian).json()["account_types"]["checking"] == "Conto corrente"

    summary = client.get("/api/summary", headers=italian).json()
    details = " ".join(item["title"] + item["detail"] for item in summary["insights"])
    assert "Acquisti è la voce" in details and "Wrong password è un esercente nuovo" in details
    assert summary["by_category"] == {"Shopping": 400}
    row = client.get("/api/transactions", headers=italian).json()["transactions"][0]
    assert (row["merchant"], row["category"]) == ("Wrong password", "Shopping")
    steps = client.get("/api/settings", headers=italian).json()["steps"]
    assert steps[0]["label"] == "Scegli la valuta base"


def test_import_progress_is_translated() -> None:
    i18n.set_language("it")
    event = "data: " + json.dumps({"pct": 32, "step": "Categorizing 12 transaction(s)"}) + "\n\n"
    assert json.loads(server._translate_event(event)[6:]) == {"pct": 32, "step": "Categorizzazione di 12 movimenti"}
    assert server._translate_event(": keep-alive\n\n") == ": keep-alive\n\n"
    assert i18n.translate_dates("01 May 2026 -> 31 May 2026") == "01 mag 2026 -> 31 mag 2026"
