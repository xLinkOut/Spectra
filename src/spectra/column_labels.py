"""Names of statement columns: which header means which field.

The names live in the ledger and are edited in Settings. A new database starts
from ``defaults/column_labels.json``.
"""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from functools import lru_cache
from pathlib import Path

# In order: a header that only contains a label goes to the first field it fits.
MAPPED_FIELDS = (
    "date", "description", "detail", "counterpart", "category",
    "amount", "credit", "debit", "currency", "account",
)
_AMOUNT_FIELDS = ("amount", "credit", "debit")
# Values of the state column, not column names.
_VALUE_FIELD = "skipped_state"
FIELDS = (*MAPPED_FIELDS, "balance", "fee", "state", _VALUE_FIELD)
_DEFAULTS_PATH = Path(__file__).parent / "defaults" / "column_labels.json"
_MAX_LABEL_LENGTH = 60
_MAX_LABELS_PER_FIELD = 200


def normalize_label(value: str) -> str:
    """Compare names regardless of case, punctuation, and spacing."""
    text = unicodedata.normalize("NFC", str(value or "")).casefold()
    return re.sub(r"[\W_]+", " ", text).strip()


class ColumnLabels:
    """The labels of every field, ready to be matched with headers."""

    def __init__(self, labels: dict[str, list[str]]) -> None:
        self._labels = {field: {normalize_label(label) for label in labels.get(field, [])} for field in FIELDS}
        self._exact = {
            label: field for field in FIELDS if field != _VALUE_FIELD for label in self._labels[field]
        }

    def exact_field(self, name: str) -> str:
        """The field whose label is exactly this normalized header."""
        return self._exact.get(name, "")

    def matches(self, field: str, name: str) -> bool:
        """Whether a normalized header starts or ends with a label of the field."""
        compact = name.replace(" ", "")
        return any(
            name == label or name.startswith(f"{label} ") or name.endswith(f" {label}")
            or compact == label.replace(" ", "")
            for label in self._labels[field]
        )

    def is_balance(self, name: str) -> bool:
        """A running balance is never the amount, even in "Importo saldo"."""
        return any(f" {label} " in f" {name} " for label in self._labels["balance"])

    def is_skipped_state(self, value: str) -> bool:
        """Rows that never moved money, or have not yet."""
        return normalize_label(value) in self._labels[_VALUE_FIELD]


@lru_cache
def _read_defaults() -> str:
    return _DEFAULTS_PATH.read_text(encoding="utf-8")


def default_label_lists() -> dict[str, list[str]]:
    return json.loads(_read_defaults())


@lru_cache
def default_labels() -> ColumnLabels:
    return ColumnLabels(default_label_lists())


class ColumnLabelStore:
    """Column label operations mixed into the ledger database wrapper."""

    _conn: sqlite3.Connection

    def _migrate_column_labels(self) -> None:
        exists = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'column_labels'"
        ).fetchone()
        if exists:
            return
        self._conn.commit()
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS column_labels (
                       id    INTEGER PRIMARY KEY,
                       field TEXT NOT NULL,
                       name  TEXT NOT NULL,
                       label TEXT NOT NULL,
                       UNIQUE (field, name)
                   )"""
            )
            self._insert_default_labels()

    def _insert_default_labels(self) -> None:
        self._conn.executemany(
            "INSERT OR IGNORE INTO column_labels (field, name, label) VALUES (?, ?, ?)",
            [
                (field, normalize_label(label), label)
                for field, labels in default_label_lists().items() for label in labels
            ],
        )

    def list_column_labels(self) -> dict[str, list[str]]:
        labels: dict[str, list[str]] = {field: [] for field in FIELDS}
        for field, label in self._conn.execute("SELECT field, label FROM column_labels ORDER BY id"):
            if field in labels:
                labels[field].append(label)
        return labels

    def add_column_label(self, field: str, label: str) -> dict[str, list[str]]:
        if field not in FIELDS:
            raise ValueError("Unknown field.")
        label = re.sub(r"\s+", " ", label).strip()
        name = normalize_label(label)
        if not name or len(label) > _MAX_LABEL_LENGTH:
            raise ValueError("Enter a name of at most 60 characters, with at least one letter or digit.")
        for other, used in self._conn.execute("SELECT field, label FROM column_labels WHERE name = ?", (name,)):
            if other == field or _VALUE_FIELD not in (other, field):
                raise ValueError(f"“{used}” is already in the list. Remove it first.")
        count = self._conn.execute("SELECT COUNT(*) FROM column_labels WHERE field = ?", (field,)).fetchone()[0]
        if count >= _MAX_LABELS_PER_FIELD:
            raise ValueError("This field has too many names.")
        self._conn.execute(
            "INSERT INTO column_labels (field, name, label) VALUES (?, ?, ?)", (field, name, label),
        )
        self._conn.commit()
        return self.list_column_labels()

    def delete_column_label(self, field: str, label: str) -> dict[str, list[str]]:
        labels = self.list_column_labels()
        required = _AMOUNT_FIELDS if field in _AMOUNT_FIELDS else (field,)
        if field in ("date", "description", *_AMOUNT_FIELDS) and sum(len(labels[item]) for item in required) <= 1:
            raise ValueError("Keep at least one name: without it no statement can be read.")
        self._conn.execute(
            "DELETE FROM column_labels WHERE field = ? AND name = ?", (field, normalize_label(label)),
        )
        self._conn.commit()
        return self.list_column_labels()

    def reset_column_labels(self) -> dict[str, list[str]]:
        with self._conn:
            self._conn.execute("DELETE FROM column_labels")
            self._insert_default_labels()
        return self.list_column_labels()
