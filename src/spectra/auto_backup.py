"""Scheduled copies of the ledger, made by the ledger service itself.

The choices are app settings, so they are edited in the web page. A copy is
kept only when the ledger changed since the previous one: quiet periods never
push older, different copies out of the folder.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from spectra.backup import create_backup
from spectra.config import Settings
from spectra.db import BookmarkDB

logger = logging.getLogger("spectra.auto_backup")

EVERY_DAYS_SETTING = "backup_every_days"
KEEP_SETTING = "backup_keep"
VALID_EVERY_DAYS = (0, 1, 7, 30)
VALID_KEEP = (5, 10, 20, 50)
DEFAULT_EVERY_DAYS = 1
DEFAULT_KEEP = 10
CHECK_SECONDS = 600

FOLDER_ERROR = "The backup folder is not writable or the disk is full."
COPY_ERROR = "The database could not be copied."

# Only files with this exact name are ever removed.
_NAME_RE = re.compile(r"spectra-\d{8}-\d{6}\.db")
_TEMPORARY_NAME = ".spectra-backup.tmp"


def read_choices(db: Any) -> dict[str, int]:
    """Return the saved frequency and number of copies."""
    def choice(key: str, valid: tuple[int, ...], default: int) -> int:
        raw = str(db.get_app_setting(key, "") or "")
        return int(raw) if raw.isdigit() and int(raw) in valid else default

    return {
        EVERY_DAYS_SETTING: choice(EVERY_DAYS_SETTING, VALID_EVERY_DAYS, DEFAULT_EVERY_DAYS),
        KEEP_SETTING: choice(KEEP_SETTING, VALID_KEEP, DEFAULT_KEEP),
    }


def _digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


class AutoBackup:
    """Make, rotate, and describe the copies of one ledger."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._error = ""

    @staticmethod
    def _copies(directory: Path) -> list[Path]:
        """Existing copies, oldest first."""
        if not directory.is_dir():
            return []
        return sorted(path for path in directory.iterdir() if _NAME_RE.fullmatch(path.name) and path.is_file())

    def status(self, settings: Settings) -> dict[str, Any]:
        try:
            copies = self._copies(settings.backup_dir)
            latest = copies[-1].stat().st_mtime if copies else None
            size = sum(path.stat().st_size for path in copies)
        except OSError:
            return {"copies": 0, "bytes": 0, "last_at": None, "error": FOLDER_ERROR}
        return {
            "copies": len(copies),
            "bytes": size,
            # The time at which the newest copy was last equal to the ledger.
            "last_at": datetime.fromtimestamp(latest, timezone.utc).isoformat() if latest else None,
            "error": self._error,
        }

    def run(self, settings: Settings) -> dict[str, Any]:
        """Back up now, whatever the frequency."""
        with self._lock:
            self._back_up(settings)
        return self.status(settings)

    def run_if_due(self, settings: Settings) -> None:
        with self._lock:
            with BookmarkDB(settings.db_path) as db:
                every_days = read_choices(db)[EVERY_DAYS_SETTING]
            if not every_days:
                self._error = ""
                return
            last_at = self.status(settings)["last_at"]
            if last_at:
                age = time.time() - datetime.fromisoformat(last_at).timestamp()
                # A copy dated in the future means the clock was wrong.
                if 0 <= age < every_days * 86400:
                    return
            self._back_up(settings)

    def _back_up(self, settings: Settings) -> None:
        try:
            with BookmarkDB(settings.db_path) as db:
                keep = read_choices(db)[KEEP_SETTING]
            self._save_copy(settings.db_path, settings.backup_dir)
            for old in self._copies(settings.backup_dir)[:-keep]:
                old.unlink()
        except OSError as exc:
            self._error = FOLDER_ERROR
            logger.error("Ledger backup failed (%s)", type(exc).__name__)
        except Exception as exc:
            self._error = COPY_ERROR
            logger.error("Ledger backup failed (%s)", type(exc).__name__)
        else:
            self._error = ""

    def _save_copy(self, database: Path, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        # The snapshot is taken locally and then copied, because SQLite needs
        # file locks that network and removable disks may not offer.
        with tempfile.TemporaryDirectory(prefix="spectra-auto-backup-") as local:
            snapshot = create_backup(database, Path(local) / "snapshot.db")
            temporary = directory / _TEMPORARY_NAME
            copies = self._copies(directory)
            if copies and _digest(copies[-1]) == _digest(snapshot):
                os.utime(copies[-1])
                return
            try:
                descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with snapshot.open("rb") as source, os.fdopen(descriptor, "wb") as target:
                    shutil.copyfileobj(source, target, 1024 * 1024)
                    target.flush()
                    os.fsync(target.fileno())
                name = datetime.now(timezone.utc).strftime("spectra-%Y%m%d-%H%M%S.db")
                os.replace(temporary, directory / name)
            finally:
                temporary.unlink(missing_ok=True)


def run_periodically(backup: AutoBackup, load: Any, stop: threading.Event) -> None:
    """Check until ``stop`` is set; a failed check is tried again at the next one."""
    while True:
        try:
            backup.run_if_due(load())
        except Exception as exc:
            logger.error("Ledger backup check failed (%s)", type(exc).__name__)
        if stop.wait(CHECK_SECONDS):
            return
