"""Keep local financial databases readable only by the account running Spectra."""

from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger("spectra.files")


def prepare_private_file(path: str | Path) -> Path:
    """Create ``path`` if needed and restrict it to its owner.

    SQLite gives its ``-wal``, ``-shm`` and ``-journal`` files the permissions of
    the database, so securing the main file before opening it covers them too.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.close(os.open(target, os.O_CREAT | os.O_RDWR, 0o600))
        if target.stat().st_mode & 0o077:
            target.chmod(0o600)
    except OSError as exc:
        # Some mounts and ownership setups reject chmod. SQLite reports the
        # real problem if the file is not usable.
        logger.warning("Could not restrict access to %s (%s)", target.name, type(exc).__name__)
    return target
