"""Spectra in a thread of this process, answering real HTTP requests.

It starts in milliseconds and counts towards coverage. What depends on a
separate process is in ``test_process``.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from spectra.auto_backup import AutoBackup
from spectra.config import Settings
from spectra.ml_classifier import train_classifier
from spectra.services.enrichment import service as enrichment
from spectra.web import server


class RunningApp:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.settings = Settings(
            _env_file=None,
            ai_provider="local",
            db_path=root / "spectra.db",
            import_db_path=root / "imports.sqlite",
            fx_db_path=root / "rates.sqlite",
            google_sheets_credentials_file=str(root / "no-credentials.json"),
            max_upload_bytes=1024 * 1024,
        )
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._socket.getsockname()[1]}"
        monkeypatch.setattr(server, "load_settings", lambda: self.settings)
        monkeypatch.setattr(server, "auto_backup", AutoBackup())
        # Training takes seconds, so every test shares the model without user data.
        # Training with user data has its own tests.
        monkeypatch.setattr(enrichment, "train_classifier", lambda _data: train_classifier([]))
        server.login.forget()
        self._server = uvicorn.Server(uvicorn.Config(server.app, log_config=None, log_level="error"))
        self._thread = threading.Thread(target=self._server.run, kwargs={"sockets": [self._socket]}, daemon=True)

    def start(self) -> None:
        self._thread.start()
        deadline = time.monotonic() + 20
        while not self._server.started:
            if time.monotonic() > deadline or not self._thread.is_alive():
                raise RuntimeError("Spectra did not start")
            time.sleep(0.01)

    def close(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)
        self._socket.close()
        assert not self._thread.is_alive()


def upload_events(content: str) -> list[dict]:
    """The progress events of an upload."""
    return [json.loads(line[6:]) for line in content.splitlines() if line.startswith("data: ")]
