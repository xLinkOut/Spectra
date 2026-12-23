"""Keep ordinary tests isolated from a developer's Spectra data and desktop."""

from __future__ import annotations

import os
import pickle
import time
import webbrowser
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# Test workers already use every core.
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

from spectra import ml_classifier  # noqa: E402
from tests.service_stack import ServiceStack  # noqa: E402


def _train_once(folder: Path, train):
    """Train in the first worker that asks; the others read its result."""
    model, lock = folder / "seed-classifier.pickle", folder / "seed-classifier.lock"
    deadline = time.monotonic() + 120
    while not model.exists():
        try:
            lock.touch(exist_ok=False)
        except FileExistsError:
            if time.monotonic() > deadline:
                raise RuntimeError("The shared classifier was not trained in time") from None
            time.sleep(0.05)
            continue
        try:
            if not model.exists():
                partial = folder / "seed-classifier.partial"
                partial.write_bytes(pickle.dumps(train(None)))
                partial.replace(model)
        finally:
            lock.unlink()
    return pickle.loads(model.read_bytes())


@pytest.fixture(scope="session", autouse=True)
def share_seed_classifier(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Train the classifier without user data once per run instead of once per worker."""
    train = ml_classifier._train_classifier_uncached
    folder = tmp_path_factory.getbasetemp()
    if "PYTEST_XDIST_WORKER" in os.environ:
        folder = folder.parent
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            ml_classifier, "_train_classifier_uncached",
            lambda data=None: train(data) if data else _train_once(folder, train),
        )
        yield


@pytest.fixture(autouse=True)
def isolate_spectra_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path) -> MagicMock:
    """Route default runtime paths to this test's temporary directory."""
    monkeypatch.setenv("DB_PATH", str(tmp_path / "runtime" / "spectra.db"))
    monkeypatch.setenv("IMPORT_DB_PATH", str(tmp_path / "runtime" / "imports.sqlite"))
    monkeypatch.setenv("FX_DB_PATH", str(tmp_path / "runtime" / "fx-rates.sqlite"))
    monkeypatch.setenv("SPECTRA_SERVICE_ROLE", "gateway")
    # Starlette's TestClient sends "Host: testserver".
    monkeypatch.setenv("SPECTRA_ALLOWED_HOSTS", "testserver")
    monkeypatch.setenv("AI_PROVIDER", "local")
    monkeypatch.setenv("AI_PrOVIDER", "local")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("SPREADSHEET_ID", "")
    monkeypatch.setenv("GOOGLE_SHEETS_CREDENTIALS_B64", "")
    monkeypatch.setenv(
        "GOOGLE_SHEETS_CREDENTIALS_FILE",
        str(tmp_path / "credentials-not-present.json"),
    )
    browser_open = MagicMock(return_value=False)
    monkeypatch.setattr(webbrowser, "open", browser_open)
    return browser_open


@pytest.fixture
def service_stack(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Iterator[ServiceStack]:
    stack = ServiceStack(tmp_path / "services", monkeypatch)
    try:
        stack.start()
        yield stack
    finally:
        stack.close()


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Spread the tests that start services, so that no worker gets them all."""
    slow = [
        item for item in items
        if "service_stack" in getattr(item, "fixturenames", ()) or item.path.name == "test_services_integration.py"
    ]
    quick = [item for item in items if item not in slow]
    if not slow or not quick:
        return
    step = -(-len(quick) // len(slow))
    items[:] = [
        item for index, test in enumerate(slow) for item in (test, *quick[index * step:(index + 1) * step])
    ]
