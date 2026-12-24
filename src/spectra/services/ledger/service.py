"""The one authoritative financial ledger, as the rest of Spectra uses it."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Any

from spectra.ai import CategorisedTransaction
from spectra.backup import create_backup
from spectra.config import Settings, migrate_legacy_database
from spectra.db import BookmarkDB
from spectra.services.contracts import CommitImportRequest
from spectra.services.errors import ServiceUnavailable

logger = logging.getLogger("spectra.services.ledger")


class Ledger(BookmarkDB):
    """The only way in for the web app, the importer, and the command line."""

    def __init__(self, settings: Settings) -> None:
        try:
            migrate_legacy_database(settings.db_path)
            super().__init__(settings.db_path)
        except (sqlite3.Error, OSError) as exc:
            logger.error("The database cannot be opened (%s)", type(exc).__name__)
            raise ServiceUnavailable("The database is unavailable") from exc

    def check(self) -> None:
        """Raise when the database is damaged or cannot be read."""
        try:
            result = self._conn.execute("PRAGMA quick_check").fetchone()
        except sqlite3.Error as exc:
            raise ServiceUnavailable("The database is unavailable") from exc
        if not result or result[0] != "ok":
            raise ServiceUnavailable("The database failed its integrity check")

    def commit_import(self, request: CommitImportRequest) -> dict[str, Any]:
        """Save one import completely or not at all; repeating it saves nothing twice."""
        return self.commit_import_once(
            request.idempotency_key,
            [CategorisedTransaction.model_validate(row) for row in request.transactions],
            learning_feedback=request.learning_feedback,
            merchant_mappings=request.merchant_mappings,
            overrides=request.overrides,
            existing_transfer_updates=request.existing_transfer_updates,
            account_links=request.account_links,
            import_format=request.import_format,
            statement_dates=request.statement_dates,
        )

    def backup_to(self, destination: str | Path) -> Path:
        """Write a consistent copy to a new file."""
        return create_backup(self._path, destination)
