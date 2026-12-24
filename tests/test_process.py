"""Spectra as a process of its own: start, import, command line, and stop."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from spectra.config import Settings
from spectra.db import BookmarkDB
from spectra.pipeline import run as run_cli_import
from spectra.services.importer.store import ImportJobStore
from tests.running_app import upload_events

ROOT = Path(__file__).resolve().parents[1]


# Every test worker has its own ports, below the ones the system assigns by itself,
# so a port that is free now is not taken by another test before its process starts.
_WORKER = int(os.environ.get("PYTEST_XDIST_WORKER", "gw0").removeprefix("gw"))
_PORTS = iter(range(20000 + _WORKER * 100, 20100 + _WORKER * 100))


def _unused_port() -> int:
    for port in _PORTS:
        with socket.socket() as listener:
            try:
                listener.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("No free port for this test worker")


@pytest.fixture
def process() -> Iterator[tuple[subprocess.Popen, httpx.Client]]:
    """``spectra --serve`` with the databases of ``isolate_spectra_runtime``."""
    port = _unused_port()
    running = subprocess.Popen(
        [sys.executable, "-m", "spectra", "--serve", "--port", str(port)],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as client:
            deadline = time.monotonic() + 30
            while True:
                try:
                    if client.get("/health/ready").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                if running.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("Spectra did not start")
                time.sleep(0.05)
            yield running, client
    finally:
        if running.poll() is None:
            running.kill()
        running.wait(timeout=5)


def test_upload_review_commit_retry_and_command_line(process, tmp_path: Path) -> None:
    running, client = process
    settings = Settings()
    assert client.patch("/api/settings/preferences", json={"base_currency": "EUR"}).status_code == 200
    statement = b"Data Operazione;Descrizione;Importo;Valuta\n22/02/2026;POS STARBUCKS;-4,50;EUR\n"
    final = upload_events(client.post("/api/upload", files={"file": ("synthetic.csv", statement, "text/csv")}).text)[-1]
    assert final["done"] is True and len(final["transactions"]) == 1
    payload = {"job_id": final["job_id"], "transactions": final["transactions"]}

    changed = {**final["transactions"][0], "amount": 1}
    rejected = client.post("/api/confirm", json={**payload, "transactions": [changed]})
    assert rejected.status_code == 409
    assert "source field cannot be changed" in rejected.json()["message"]
    assert ImportJobStore(settings.import_db_path).get(final["job_id"])["status"] == "ready"
    with BookmarkDB(settings.db_path) as ledger:
        assert ledger.count() == 0

    for _again in range(2):
        saved = client.post("/api/confirm", json=payload)
        assert (saved.status_code, saved.json()["ok"]) == (200, True)
    transactions = client.get("/api/transactions?search=STARBUCKS").json()["transactions"]
    assert [(row["amount_decimal"], row["currency"]) for row in transactions] == [("-4.50", "EUR")]

    # The command line writes to the same database while the web app runs.
    other = tmp_path / "cli-statement.csv"
    other.write_bytes(b"Data Operazione;Descrizione;Importo;Valuta\n23/02/2026;POS BOOKSHOP;-8,00;EUR\n")
    for _again in range(2):
        run_cli_import(settings, str(other), "EUR", False)
    assert client.get("/api/transactions?search=BOOKSHOP").json()["total"] == 1
    with BookmarkDB(settings.db_path) as ledger:
        assert ledger.count() == 2

    running.send_signal(signal.SIGINT)
    assert running.wait(timeout=15) == 0


def test_web_and_command_line_do_not_know_the_ledger_schema() -> None:
    for name in ("web/server.py", "pipeline.py", "import_service.py", "services/importer/service.py"):
        source = (ROOT / "src/spectra" / name).read_text(encoding="utf-8")
        assert "spectra.db" not in source
        assert "._conn" not in source
        assert "SELECT " not in source
