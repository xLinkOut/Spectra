"""Command line: imports without the web app, web app start, and restore checks."""

from __future__ import annotations

import socket
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from spectra import pipeline
from spectra.config import load_settings
from spectra.db import BookmarkDB


@pytest.fixture
def spectra(monkeypatch: pytest.MonkeyPatch):
    def run(*arguments: str) -> None:
        monkeypatch.setattr("sys.argv", ["spectra", *arguments])
        pipeline.main()

    return run


@pytest.fixture
def csv_file(tmp_path: Path) -> str:
    path = tmp_path / "synthetic.csv"
    path.write_text(
        "Data Operazione;Descrizione;Importo\n22/02/2026;POS STARBUCKS;-4,50\n", encoding="utf-8",
    )
    return str(path)


def test_import_needs_no_running_app_and_uses_the_saved_currency(
    spectra, csv_file: str, isolate_spectra_runtime: MagicMock,
) -> None:
    settings = load_settings()
    with BookmarkDB(settings.db_path) as db:
        db.set_app_setting("base_currency", "USD")

    spectra("--file", csv_file, "--dry-run")
    report = settings.db_path.parent / "dry_run_report.html"
    isolate_spectra_runtime.assert_called_once_with(report.as_uri())
    with BookmarkDB(settings.db_path) as db:
        assert db.count() == 0

    spectra("--file", csv_file)
    with BookmarkDB(settings.db_path) as db:
        assert [row["currency"] for row in db.list_all_transactions()] == ["USD"]


def test_a_failed_import_ends_with_an_error(spectra, tmp_path: Path) -> None:
    wrong = tmp_path / "wrong.csv"
    wrong.write_text("nothing here", encoding="utf-8")
    with pytest.raises(SystemExit) as stopped:
        spectra("--file", str(wrong))
    assert stopped.value.code == 1


def test_serve_starts_the_web_app_only_on_this_computer(spectra, monkeypatch: pytest.MonkeyPatch) -> None:
    started = MagicMock()
    monkeypatch.setattr("uvicorn.run", started)
    spectra("--serve", "--port", "8099")
    assert started.call_args.args == ("spectra.web.server:app",)
    assert (started.call_args.kwargs["host"], started.call_args.kwargs["port"]) == ("127.0.0.1", 8099)


def test_restore_is_refused_while_the_configured_port_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        monkeypatch.setenv("SPECTRA_PORT", str(listener.getsockname()[1]))
        with pytest.raises(RuntimeError, match="Stop Spectra"):
            pipeline._assert_stopped()
