"""Databases with financial data must not be readable by other local users."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from spectra.db import BookmarkDB
from spectra.services.enrichment.storage import FXRateCache
from spectra.services.importer.store import ImportJobStore

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX permissions only")

STORES = [BookmarkDB, FXRateCache, ImportJobStore]


def _open(store, path: Path) -> None:
    opened = store(path)
    if hasattr(opened, "close"):
        opened.close()


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


@pytest.mark.parametrize("store", STORES)
def test_new_database_is_private(tmp_path: Path, store) -> None:
    path = tmp_path / "new" / "data.sqlite"
    previous = os.umask(0o022)
    try:
        _open(store, path)
    finally:
        os.umask(previous)
    assert _mode(path) == 0o600


@pytest.mark.parametrize("store", STORES)
def test_existing_database_is_restricted_without_losing_data(tmp_path: Path, store) -> None:
    path = tmp_path / "data.sqlite"
    _open(store, path)
    size = path.stat().st_size
    path.chmod(0o644)
    _open(store, path)
    assert _mode(path) == 0o600
    assert path.stat().st_size == size > 0


def test_rejected_chmod_does_not_block_startup(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "data.sqlite"
    _open(BookmarkDB, path)
    path.chmod(0o644)

    def deny(*_args, **_kwargs):
        raise PermissionError

    monkeypatch.setattr(Path, "chmod", deny)
    _open(BookmarkDB, path)
