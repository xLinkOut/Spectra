"""The four services in this process, talking over HTTP like the real ones.

They start in milliseconds and count towards coverage. What depends on separate
processes is checked with ``LocalServiceStack`` in ``test_services_integration``.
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
from spectra.services.enrichment import app as enrichment
from spectra.services.importer import app as importer
from spectra.services.ledger import app as ledger
from spectra.web import server as gateway

MODULES = {"ledger": ledger, "enrichment": enrichment, "importer": importer, "gateway": gateway}


class ServiceStack:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.paths = {
            "db": root / "ledger" / "spectra.db",
            "imports": root / "staging" / "imports.sqlite",
            "fx": root / "fx" / "rates.sqlite",
        }
        self._sockets = {name: socket.create_server(("127.0.0.1", 0)) for name in MODULES}
        self.urls = {
            name: f"http://127.0.0.1:{listener.getsockname()[1]}" for name, listener in self._sockets.items()
        }
        self._servers: list[tuple[uvicorn.Server, threading.Thread]] = []
        for name, module in MODULES.items():
            settings = self.settings(name)
            monkeypatch.setattr(module, "load_settings", lambda settings=settings: settings)
        monkeypatch.setattr(ledger, "auto_backup", AutoBackup())
        # Training takes seconds, so every test shares the model without user data.
        # Training with user data has its own tests.
        monkeypatch.setattr(enrichment, "train_classifier", lambda _data: train_classifier([]))
        gateway.login.forget()

    def settings(self, role: str = "gateway") -> Settings:
        return Settings(
            _env_file=None,
            service_role=role,
            ai_provider="local",
            db_path=self.paths["db"],
            import_db_path=self.paths["imports"],
            fx_db_path=self.paths["fx"],
            ledger_url=self.urls["ledger"],
            import_service_url=self.urls["importer"],
            enrichment_url=self.urls["enrichment"],
            google_sheets_credentials_file=str(self.root / "no-credentials.json"),
            internal_api_timeout_seconds=20,
            max_upload_bytes=1024 * 1024,
        )

    def start(self) -> None:
        for name, module in MODULES.items():
            server = uvicorn.Server(uvicorn.Config(module.app, log_config=None, log_level="error"))
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [self._sockets[name]]}, name=name, daemon=True,
            )
            thread.start()
            self._servers.append((server, thread))
        deadline = time.monotonic() + 20
        while not all(server.started for server, _thread in self._servers):
            if time.monotonic() > deadline or not all(thread.is_alive() for _server, thread in self._servers):
                raise RuntimeError("The services did not start")
            time.sleep(0.01)

    def close(self) -> None:
        # The gateway goes first: it keeps connections to the others.
        for server, _thread in reversed(self._servers):
            server.should_exit = True
        for _server, thread in self._servers:
            thread.join(timeout=10)
        for listener in self._sockets.values():
            listener.close()
        assert not any(thread.is_alive() for _server, thread in self._servers)


def upload_events(content: str) -> list[dict]:
    """The progress events of an upload."""
    return [json.loads(line[6:]) for line in content.splitlines() if line.startswith("data: ")]
