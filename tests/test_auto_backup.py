"""Automatic backups: when they run, what they keep, and how failures show."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from spectra import auto_backup as module
from spectra.auto_backup import COPY_ERROR, FOLDER_ERROR, AutoBackup, run_periodically
from spectra.backup import replace_database, restore_backup
from spectra.config import Settings
from spectra.db import BookmarkDB
from spectra.web import server
from tests.test_web_server import client, seed_tx, web_settings  # noqa: F401

DAY = 86400


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    settings = Settings(db_path=tmp_path / "spectra.db", backup_dir=tmp_path / "copies")
    _set(settings, "note", "first")
    return settings


def _set(settings: Settings, key: str, value: str) -> None:
    with BookmarkDB(settings.db_path) as db:
        db.set_app_setting(key, value)


def _names(settings: Settings) -> list[str]:
    return sorted(path.name for path in settings.backup_dir.iterdir())


def _age(settings: Settings, days: float) -> None:
    """Move the newest copy back in time."""
    newest = settings.backup_dir / _names(settings)[-1]
    stamp = time.time() - days * DAY
    name = time.strftime("spectra-%Y%m%d-%H%M%S.db", time.gmtime(stamp))
    os.utime(newest, (stamp, stamp))
    newest.rename(settings.backup_dir / name)


def test_default_folder_is_next_to_the_database(tmp_path: Path) -> None:
    assert Settings(db_path=tmp_path / "x.db").backup_dir == tmp_path / "backups"


def test_copies_follow_the_frequency_and_changes(settings: Settings) -> None:
    backup = AutoBackup()
    backup.run_if_due(settings)
    assert len(_names(settings)) == 1
    copy = settings.backup_dir / _names(settings)[0]
    assert copy.stat().st_mode & 0o777 == 0o600

    _set(settings, "note", "second")
    backup.run_if_due(settings)
    assert len(_names(settings)) == 1, "not due yet"

    _age(settings, 1.1)
    backup.run_if_due(settings)
    assert len(_names(settings)) == 2

    _age(settings, 1.05)
    before = _names(settings)
    backup.run_if_due(settings)
    assert _names(settings) == before, "nothing changed"
    assert time.time() - (settings.backup_dir / before[-1]).stat().st_mtime < 60

    restored = restore_backup(settings.backup_dir / before[-1], settings.db_path.with_name("restored.db"))
    with BookmarkDB(restored) as db:
        assert db.get_app_setting("note") == "second"


def test_weekly_and_off(settings: Settings) -> None:
    backup = AutoBackup()
    _set(settings, "backup_every_days", "0")
    backup.run_if_due(settings)
    assert not settings.backup_dir.exists()

    _set(settings, "backup_every_days", "7")
    backup.run_if_due(settings)
    _set(settings, "note", "changed")
    _age(settings, 6)
    backup.run_if_due(settings)
    assert len(_names(settings)) == 1
    _age(settings, 7.1)
    backup.run_if_due(settings)
    assert len(_names(settings)) == 2


def test_only_old_copies_are_removed(settings: Settings) -> None:
    settings.backup_dir.mkdir()
    for index in range(1, 9):
        (settings.backup_dir / f"spectra-2020010{index}-000000.db").write_text("old")
    (settings.backup_dir / "spectra-mine.db").write_text("keep")
    _set(settings, "backup_keep", "5")
    status = AutoBackup().run(settings)
    names = _names(settings)
    assert status["copies"] == 5 and status["error"] == ""
    assert "spectra-mine.db" in names and "spectra-20200104-000000.db" not in names
    assert "spectra-20200105-000000.db" in names


def test_failures_keep_older_copies_and_clear_after_a_success(
    settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    backup = AutoBackup()
    backup.run(settings)
    _set(settings, "note", "changed")

    def full(*_args) -> None:
        raise OSError("No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(module.shutil, "copyfileobj", full)
        status = backup.run(settings)
        assert (status["error"], status["copies"]) == (FOLDER_ERROR, 1)
        assert len(_names(settings)) == 1, "no partial file is left"
    with monkeypatch.context() as patch:
        patch.setattr(module, "create_backup", lambda *_args: (_ for _ in ()).throw(ValueError("bad")))
        assert backup.run(settings)["error"] == COPY_ERROR
    assert backup.run(settings)["error"] == ""


def test_the_loop_survives_errors_and_stops(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "CHECK_SECONDS", 0.01)
    stop, loads = threading.Event(), []

    def load() -> Settings:
        loads.append(1)
        if len(loads) == 1:
            raise RuntimeError("temporary")
        return settings

    thread = threading.Thread(target=run_periodically, args=(AutoBackup(), load, stop))
    thread.start()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not AutoBackup().status(settings)["copies"]:
        time.sleep(0.01)
    stop.set()
    thread.join(10)
    assert not thread.is_alive()
    assert AutoBackup().status(settings)["copies"] == 1


def test_settings_page_and_dashboard_warning(client: TestClient, web_settings: Settings) -> None:  # noqa: F811
    with BookmarkDB(web_settings.db_path) as db:
        db.set_app_setting("base_currency", "EUR")
    assert client.get("/api/backups").json()["last_at"] is None
    for body in ({"backup_every_days": 2}, {"backup_every_days": True}, {"backup_keep": 0}, {"backup_keep": "x"}):
        assert client.patch("/api/settings/preferences", json=body).status_code == 400
    saved = client.patch("/api/settings/preferences", json={"backup_every_days": 7, "backup_keep": 20})
    assert (saved.json()["backup_every_days"], saved.json()["backup_keep"]) == (7, 20)
    page = client.get("/settings").text
    assert '<option value="7" selected>Every week' in page and '<option value="20" selected>' in page

    assert client.post("/api/backups").json()["copies"] == 1
    assert client.get("/api/reminders").json()["backup_error"] == ""

    for path in web_settings.backup_dir.iterdir():
        path.unlink()
    web_settings.backup_dir.rmdir()
    web_settings.backup_dir.write_text("not a folder")
    failed = client.post("/api/backups", headers={"accept-language": "it"})
    assert failed.status_code == 500 and failed.json()["error"].startswith("La cartella dei backup")
    assert client.get("/api/reminders").json()["backup_error"] == FOLDER_ERROR


def test_restore_goes_back_to_a_copy_after_a_backup(settings: Settings) -> None:
    backup = AutoBackup()
    backup.run(settings)
    first = backup.copies(settings)[0]
    assert first["transactions"] == 0 and first["bytes"] > 0
    _set(settings, "note", "second")
    _set(settings, "login", "current")

    # A page may be reading while the database is replaced.
    with BookmarkDB(settings.db_path) as reader:
        assert backup.restore(settings, first["name"], keep_settings=("login",)) == ""
        assert reader.get_app_setting("note") == "first"
    with BookmarkDB(settings.db_path) as db:
        assert (db.get_app_setting("note"), db.get_app_setting("login")) == ("first", "current")
    assert settings.db_path.stat().st_mode & 0o777 == 0o600

    # The state before the restore can be restored too.
    latest = backup.copies(settings)[0]
    assert latest["name"] != first["name"] and backup.restore(settings, latest["name"]) == ""
    with BookmarkDB(settings.db_path) as db:
        assert db.get_app_setting("note") == "second"


def test_restoring_the_oldest_copy_survives_its_removal(settings: Settings) -> None:
    backup = AutoBackup()
    _set(settings, "backup_keep", "5")
    for index in range(5):
        _set(settings, "note", str(index))
        backup.run(settings)
    oldest = backup.copies(settings)[-1]["name"]
    _set(settings, "note", "now")
    assert backup.restore(settings, oldest) == ""
    assert oldest not in _names(settings) and len(_names(settings)) == 5
    with BookmarkDB(settings.db_path) as db:
        assert db.get_app_setting("note") == "0"


def test_a_failed_restore_changes_nothing(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    backup = AutoBackup()
    backup.run(settings)
    good = _names(settings)[0]
    broken = "spectra-20200101-000000.db"
    (settings.backup_dir / broken).write_text("not a database")
    (settings.db_path.parent / "spectra-20200102-000000.db").write_bytes((settings.backup_dir / good).read_bytes())
    _set(settings, "note", "now")
    assert [copy["transactions"] for copy in backup.copies(settings)] == [0, None]

    for name in ("", "../spectra-20200102-000000.db", "spectra-20200102-000000.db", "/etc/passwd"):
        assert backup.restore(settings, name) == module.MISSING_ERROR
    assert backup.restore(settings, broken) == module.RESTORE_ERROR
    with monkeypatch.context() as patch:
        patch.setattr(module.AutoBackup, "_save_copy", lambda *_args: (_ for _ in ()).throw(OSError("full")))
        assert backup.restore(settings, good) == module.FIRST_BACKUP_ERROR
    # Another connection keeps writing.
    monkeypatch.setattr("spectra.backup._REPLACE_SECONDS", 0.2)
    writer = sqlite3.connect(settings.db_path)
    writer.execute("BEGIN IMMEDIATE")
    snapshot = settings.backup_dir / good
    with pytest.raises((TimeoutError, sqlite3.OperationalError)):
        replace_database(snapshot, settings.db_path)
    writer.rollback()
    writer.close()
    with BookmarkDB(settings.db_path) as db:
        assert db.get_app_setting("note") == "now"


def test_reset_and_restore_from_the_page(client: TestClient, web_settings: Settings) -> None:  # noqa: F811
    with BookmarkDB(web_settings.db_path) as db:
        db.set_app_setting("base_currency", "EUR")
        seed_tx(db, tx_id="t1", tx_date="2026-06-01", merchant="Shop", amount=-5, category="Shopping",
                original_description="SHOP")
    web_settings.backup_dir.write_text("not a folder")
    refused = client.post("/api/settings/reset-db", json={"confirm": "RESET"})
    assert refused.status_code == 500 and refused.json()["error"] == module.FIRST_BACKUP_ERROR
    assert client.get("/api/settings").json()["tx_count"] == 1

    web_settings.backup_dir.unlink()
    assert client.post("/api/settings/reset-db", json={"confirm": "RESET"}).status_code == 200
    assert client.get("/api/settings").json()["tx_count"] == 0
    copies = client.get("/api/backups/copies").json()["copies"]
    assert [copy["transactions"] for copy in copies] == [1]

    client.put("/api/settings/login", json={"new_password": "a long password"})
    assert client.post("/api/backups/restore", json={"name": copies[0]["name"]}).json() == {"ok": True}
    assert client.get("/api/settings").json()["tx_count"] == 1
    server.login.forget()
    client.cookies.clear()
    assert client.get("/api/backups/copies").status_code == 401, "the current password still protects the data"
    assert client.post("/api/backups/restore", json={"name": copies[0]["name"]}).status_code == 401
