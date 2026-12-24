"""Pages and API routes of a running Spectra."""

from __future__ import annotations

import time
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from spectra import pipeline
from spectra.db import BookmarkDB
from spectra.fx import ConversionResult, FXConversionError
from spectra.services.enrichment import service as enrichment
from spectra.services.errors import ImportRejected
from spectra.services.importer import service as importer
from spectra.services.ledger.service import Ledger
from spectra.web.login import LOGIN_SETTING_KEY
from tests.running_app import RunningApp, upload_events

STATEMENT = "Data;Descrizione;Importo\n01/12/2026;NEGOZIO ZQX;-2,00\n03/12/2026;ESSELUNGA MILANO;-30,00\n"


def _file(text: str, name: str = "statement.csv") -> dict:
    return {"file": (name, text.encode(), "text/csv")}


@pytest.fixture
def web(running_app: RunningApp):
    with httpx.Client(base_url=running_app.url, timeout=30) as client:
        client.patch("/api/settings/preferences", json={"base_currency": "EUR"})
        yield client


def _import(web: httpx.Client, text: str = STATEMENT) -> list[dict]:
    staged = upload_events(web.post("/api/upload", files=_file(text)).text)[-1]
    saved = web.post("/api/confirm", json={"job_id": staged["job_id"], "transactions": staged["transactions"]})
    assert saved.status_code == 200, saved.text
    return web.get("/api/transactions").json()["transactions"]


def test_every_page_and_summary_answers(web: httpx.Client) -> None:
    _import(web)
    for path in (
        "/", "/transactions", "/accounts", "/budget", "/trends", "/subscriptions", "/review", "/upload", "/settings",
        "/health/ready", "/api/summary", "/api/budget", "/api/review", "/api/accounts", "/api/imports",
        "/api/categories/options", "/api/settings/learning", "/api/settings/legacy-currency", "/api/backups",
    ):
        assert web.get(path).status_code == 200, path


def test_a_reviewed_transaction_teaches_its_merchant(web: httpx.Client) -> None:
    row = next(row for row in _import(web) if "ZQX" in row["original_description"])
    changed = web.patch(f"/api/review/{row['id']}", json={
        "category": "Hobbies", "merchant": "Zqx", "apply_to_future": True, "mark_reviewed": True,
    }).json()["transaction"]
    assert (changed["category"], changed["merchant"], bool(changed["needs_review"])) == ("Hobbies", "Zqx", False)
    assert web.get("/api/settings/learning").json()["events"][0]["category"] == "Hobbies"
    assert web.patch("/api/review/missing", json={"category": "x"}).status_code == 404

    staged = upload_events(web.post(
        "/api/upload", files=_file("Data;Descrizione;Importo\n09/12/2026;NEGOZIO ZQX;-4,00\n"),
    ).text)[-1]
    assert staged["transactions"][0]["category"] == "Hobbies"


def test_one_category_for_several_transactions(web: httpx.Client) -> None:
    ids = [row["id"] for row in _import(web)]
    url = "/api/transactions/bulk-category"
    for wrong in ({}, {"ids": ids}, {"ids": [" "], "category": "Gifts"}, {"ids": "x", "category": "Gifts"}):
        assert web.post(url, json=wrong).status_code == 400
    assert web.post(url, json={"ids": ids, "category": "Gifts", "apply_to_future": "no"}).json()["updated"] == 2
    assert {row["category"] for row in web.get("/api/transactions").json()["transactions"]} == {"Gifts"}


def test_rules_are_created_tried_reordered_and_used(web: httpx.Client) -> None:
    url = "/api/settings/rules"
    for wrong in (
        {}, {"pattern": "x"}, {"pattern": "x", "category": "y", "rule_type": "other"},
        {"pattern": "(", "category": "y", "rule_type": "regex"},
    ):
        assert web.post(url, json=wrong).status_code == 400, wrong
        assert web.post(f"{url}/test", json={**wrong, "pattern": wrong.get("pattern", "")}).status_code == (
            200 if wrong == {"pattern": "x"} else 400
        )
    first, second = (
        web.post(url, json={"pattern": pattern, "category": "Pets", "rule_type": kind}).json()["rule"]["id"]
        for pattern, kind in (("zqx", "contains"), ("^ESSE", "regex"))
    )
    assert web.patch(f"{url}/{second}", json={"move": "up"}).status_code == 200
    assert [rule["id"] for rule in web.get(url).json()["rules"]] == [second, first]
    assert web.patch(f"{url}/{second}", json={"is_active": False}).json()["rule"]["is_active"] is False
    assert web.get(url).json()["summary"] == {"total": 2, "active": 1, "inactive": 1}

    categories = {row["original_description"]: row["category"] for row in _import(web)}
    assert categories["NEGOZIO ZQX"] == "Pets" and categories["ESSELUNGA MILANO"] != "Pets"
    assert web.post(f"{url}/test", json={"pattern": "zqx", "sample_text": "a ZQX b"}).json()["ok"] is True
    assert web.delete(f"{url}/{first}").status_code == 200
    assert web.delete(f"{url}/{first}").status_code == 404


def test_uploads_that_cannot_be_read_are_refused(web: httpx.Client, running_app: RunningApp) -> None:
    large = "x" * (1024 * 1024 + 1)
    for path in ("/api/upload", "/api/upload/inspect"):
        for text, name, status in (("", "a.csv", 400), (large, "a.csv", 413), ("x", "a.txt", 400)):
            assert web.post(path, files=_file(text, name)).status_code == status, (path, name)
    assert "could not be processed" in upload_events(web.post("/api/upload", files=_file("nothing")).text)[-1]["step"]
    assert web.post("/api/confirm", json={"job_id": "missing", "transactions": [{"id": "x"}]}).status_code == 404
    with pytest.raises(ImportRejected, match="account selection"):
        importer.start_review(running_app.settings, "a.csv", b"x", "EUR", account_map="[")


def test_wrong_choices_are_explained(web: httpx.Client) -> None:
    rules = "/api/settings/rules"
    rule = web.post(rules, json={"pattern": "x", "category": "Pets", "rule_type": "contains"}).json()["rule"]["id"]
    wrong = web.patch(f"{rules}/{rule}", json={"move": "sideways"})
    assert (wrong.status_code, wrong.json()["error"]) == (400, "direction must be 'up' or 'down'")
    assert web.patch(f"{rules}/99", json={"move": "up"}).status_code == 404
    confirmed = web.patch("/api/settings/legacy-currency", json={"items": [{"id": "x", "currency": "zz"}]})
    assert confirmed.status_code == 400 and "3-letter currency code" in confirmed.json()["error"]


def test_a_damaged_database_is_reported_and_keeps_the_page_closed(
    web: httpx.Client, running_app: RunningApp,
) -> None:
    from spectra.web import server

    running_app.settings.db_path.write_bytes(b"not a database" * 1000)
    ready = web.get("/health/ready")
    assert (ready.status_code, ready.json()["databases"]) == (
        503, {"ledger": "unavailable", "import_drafts": "ready", "exchange_rates": "ready"},
    )
    summary = web.get("/api/summary")
    assert (summary.status_code, summary.json()["service_unavailable"]) == (503, True)
    server.login.forget()
    assert web.get("/api/settings").status_code == 503


def test_backup_copies_are_made_while_running(web: httpx.Client, running_app: RunningApp) -> None:
    deadline = time.monotonic() + 20
    while not (status := web.get("/api/backups").json())["copies"] and time.monotonic() < deadline:
        time.sleep(0.1)
    assert (status["copies"], status["error"]) == (1, "")


def test_api_keys_never_reach_the_browser(web: httpx.Client, running_app: RunningApp) -> None:
    secrets = {
        "openai_api_key": "synthetic-openai", "gemini_api_key": "synthetic-gemini",
        "google_sheets_credentials_b64": "synthetic-sheets",
    }
    running_app.settings = running_app.settings.model_copy(update=secrets)
    for path in ("/settings", "/api/settings", "/health/ready", "/upload"):
        assert "synthetic-" not in web.get(path).text


def test_foreign_amounts_are_converted_or_kept_for_review(
    web: httpx.Client, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def convert(amount, source, target, day, *, rate_store):
        assert rate_store is not None and target == "EUR"
        if source != "USD":
            raise FXConversionError("No verified rate")
        return ConversionResult(Decimal(amount) / 2, Decimal("0.5"), day, day, "test")

    monkeypatch.setattr(enrichment, "convert_currency_result", convert)
    rows = {row["original_description"]: row for row in _import(
        web, "Data;Descrizione;Importo;Divisa\n01/12/2026;HOTEL;-10,00;USD\n02/12/2026;TAXI;-7,00;GBP\n",
    )}
    assert (rows["HOTEL"]["amount"], rows["HOTEL"]["currency"], rows["HOTEL"]["original_currency"]) == (-5, "EUR", "USD")
    assert (rows["TAXI"]["amount"], rows["TAXI"]["currency"], bool(rows["TAXI"]["needs_review"])) == (-7, "GBP", True)


def test_command_line_import_preview_backup_and_login_reset(
    web: httpx.Client, running_app: RunningApp, tmp_path, capsys,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pipeline, "load_settings", lambda: running_app.settings)
    account = web.post("/api/accounts", json={"name": "Example"}).json()["account"]["account_id"]
    statement = tmp_path / "movements.csv"
    statement.write_text(STATEMENT, encoding="utf-8")

    def spectra(*arguments: str) -> None:
        monkeypatch.setattr("sys.argv", ["spectra", *arguments])
        pipeline.main()

    spectra("--file", str(statement), "--account", "example", "--dry-run")
    assert (running_app.settings.db_path.parent / "dry_run_report.html").is_file()
    assert web.get("/api/transactions").json()["total"] == 0
    for _again in range(2):
        spectra("--file", str(statement), "--account", "example", "--currency", "eur")
    rows = web.get("/api/transactions").json()["transactions"]
    assert [row["account_id"] for row in rows] == [account, account]
    for wrong in (("--file", str(tmp_path / "missing.csv")), ("--file", str(statement), "--account", "other")):
        with pytest.raises(SystemExit) as stopped:
            spectra(*wrong)
        assert stopped.value.code == 1

    backup = tmp_path / "copy.db"
    spectra("--backup-db", str(backup))
    with BookmarkDB(backup) as copy:
        assert copy.count() == 2
    with pytest.raises(FileExistsError):
        spectra("--backup-db", str(backup))

    with Ledger(running_app.settings) as ledger:
        ledger.set_app_setting(LOGIN_SETTING_KEY, "saved")
        spectra("--reset-login")
        assert ledger.get_app_setting(LOGIN_SETTING_KEY) == ""
    with pytest.raises(SystemExit):
        spectra("--restore-db", str(tmp_path / "missing.db"))
    # Spectra is running, so a restore must not touch the database.
    monkeypatch.setenv("SPECTRA_PORT", running_app.url.rpartition(":")[2])
    with pytest.raises(SystemExit):
        spectra("--restore-db", str(backup))
    assert "Stop Spectra" in capsys.readouterr().err


def test_google_sheets_export_never_blocks_a_command_line_import(
    web: httpx.Client, running_app: RunningApp, monkeypatch: pytest.MonkeyPatch,
) -> None:
    exported: list[int] = []

    class Sheets:
        def __init__(self, **_kwargs) -> None:
            pass

        def get_existing_categories(self) -> list[str]:
            raise OSError("offline")

        def append_transactions(self, rows: list) -> None:
            exported.append(len(rows))

    monkeypatch.setattr(importer, "_sheets_configured", lambda _settings: True)
    monkeypatch.setattr(importer, "SheetsClient", Sheets)
    monkeypatch.setattr(importer, "refresh_dashboard", lambda *_args: None)

    def save(text: str) -> dict:
        return importer.import_file(running_app.settings, "statement.csv", text.encode(), "EUR")

    assert (save(STATEMENT)["sheets_synced"], exported) == (True, [2])
    assert (save(STATEMENT)["sheets_synced"], exported) == (False, [2])

    monkeypatch.setattr(importer, "refresh_dashboard", lambda *_args: SimpleNamespace().missing)
    assert save("Data;Descrizione;Importo\n09/12/2026;BAR;-4,00\n")["sheets_synced"] is False
    assert web.get("/api/transactions").json()["total"] == 3
