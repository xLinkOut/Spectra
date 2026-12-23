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
from typing import Any

# In order: a header that only contains a label goes to the first field it fits.
MAPPED_FIELDS = (
    "date", "description", "detail", "counterpart", "category",
    "amount", "credit", "debit", "currency", "account",
)
_AMOUNT_FIELDS = ("amount", "credit", "debit")
# In order of preference, after the one chosen in Settings.
DATE_FIELDS = ("date", "booking_date", "value_date")
DATE_SETTING = "statement_date"
# Values of the state column, not column names.
_VALUE_FIELD = "skipped_state"
# Columns the user does not want to read, even if they contain a known name.
IGNORED_FIELD = "ignored"
FIELDS = (*DATE_FIELDS, *MAPPED_FIELDS[1:], "balance", "fee", "state", IGNORED_FIELD, _VALUE_FIELD)
# What a column of a file can be.
COLUMN_FIELDS = tuple(field for field in FIELDS if field not in (IGNORED_FIELD, _VALUE_FIELD))
_DEFAULTS_PATH = Path(__file__).parent / "defaults" / "column_labels.json"
_MAX_LABEL_LENGTH = 60
_MAX_LABELS_PER_FIELD = 200
# Transaction date names that databases with a single date field lack.
_ADDED_DATE_LABELS = ("started date", "data e ora")


def normalize_label(value: str) -> str:
    """Compare names regardless of case, punctuation, and spacing."""
    text = unicodedata.normalize("NFC", str(value or "")).casefold()
    return re.sub(r"[\W_]+", " ", text).strip()


def _tidy(label: str) -> str:
    return re.sub(r"\s+", " ", label).strip()


def is_learnable(header: str) -> bool:
    """Whether a header can be remembered; a number or a date is not a name."""
    return len(_tidy(header)) <= _MAX_LABEL_LENGTH and any(char.isalpha() for char in header)


class ColumnLabels:
    """The labels of every field, ready to be matched with headers."""

    def __init__(
        self, labels: dict[str, list[str]], preferred_date: str | None = None,
        priorities: dict[str, int] | None = None,
    ) -> None:
        self._priorities = dict(priorities or {})
        self._preferred_date = preferred_date
        self._date_order = sorted(DATE_FIELDS, key=lambda field: field != preferred_date)
        self._labels = {field: {normalize_label(label) for label in labels.get(field, [])} for field in FIELDS}
        self._exact = {
            label: field for field in FIELDS if field != _VALUE_FIELD for label in self._labels[field]
        }

    def learning(self, choices: dict[str, str]) -> ColumnLabels:
        """These labels after ``learn_column_labels`` saves the same choices."""
        labels = {field: set(names) for field, names in self._labels.items()}
        priorities = dict(self._priorities)
        for header, field in choices.items():
            name = normalize_label(header)
            for other in FIELDS:
                if other != _VALUE_FIELD:
                    labels[other].discard(name)
            labels[field].add(name)
            priorities[name] = max(priorities.values(), default=0) + 1
        return ColumnLabels({field: list(names) for field, names in labels.items()}, self._preferred_date, priorities)

    def priority(self, name: str) -> int:
        """Among columns of the same field, the one chosen last in an import wins."""
        return self._priorities.get(name, 0)

    def exact_field(self, name: str) -> str:
        """The field whose label is exactly this normalized header."""
        return self._exact.get(name, "")

    def matches(self, field: str, name: str) -> bool:
        """Whether a normalized header starts or ends with a label of the field."""
        return bool(self._longest_match(field, name))

    def _longest_match(self, field: str, name: str) -> str:
        compact = name.replace(" ", "")
        return max((
            label for label in self._labels[field]
            if name == label or name.startswith(f"{label} ") or name.endswith(f" {label}")
            or compact == label.replace(" ", "")
        ), key=len, default="")

    def is_date(self, name: str) -> bool:
        """Whether a normalized header names any kind of date."""
        exact = self.exact_field(name)
        return exact in DATE_FIELDS if exact else any(self.matches(field, name) for field in DATE_FIELDS)

    def date_field(self, name: str) -> str:
        """Which date a normalized header names, when ``is_date`` is true."""
        return self.exact_field(name) or max(DATE_FIELDS, key=lambda field: len(self._longest_match(field, name)))

    def date_columns(self, names: list[str]) -> list[int]:
        """The date columns among normalized headers, the one to use first."""
        known: list[tuple[int, bool, int, int]] = []
        vague: list[int] = []
        for index, name in enumerate(names):
            if not self.is_date(name):
                continue
            exact = self.exact_field(name)
            field = self.date_field(name)
            if exact or " " in self._longest_match(field, name):
                known.append((self._date_order.index(field), not exact, -self.priority(name), index))
            else:
                # "Data scadenza" only contains "data": any known date is better.
                vague.append(index)
        return [index for *_rank, index in sorted(known)] or vague[:1]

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
            self._split_date_labels()
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(column_labels)")}
            if "priority" not in columns:
                self._conn.execute("ALTER TABLE column_labels ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
                self._conn.commit()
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
                       priority INTEGER NOT NULL DEFAULT 0,
                       UNIQUE (field, name)
                   )"""
            )
            self._insert_default_labels()
            self._mark_dates_split()

    def _split_date_labels(self) -> None:
        """Give booking and value dates their own field, once."""
        if self._conn.execute("SELECT 1 FROM app_settings WHERE key = ?", (DATE_SETTING,)).fetchone():
            return
        defaults = default_label_lists()
        self._conn.commit()
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            for field in DATE_FIELDS:
                for label in _ADDED_DATE_LABELS if field == "date" else defaults[field]:
                    name = normalize_label(label)
                    self._conn.execute(
                        "UPDATE column_labels SET field = ? WHERE field = 'date' AND name = ?", (field, name),
                    )
                    self._conn.execute(
                        """INSERT INTO column_labels (field, name, label) SELECT ?, ?, ?
                           WHERE NOT EXISTS (SELECT 1 FROM column_labels WHERE name = ? AND field != ?)""",
                        (field, name, label, name, _VALUE_FIELD),
                    )
            self._mark_dates_split()

    def _mark_dates_split(self) -> None:
        self._conn.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, 'date')", (DATE_SETTING,))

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
        label = _tidy(label)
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

    def column_label_priorities(self) -> dict[str, int]:
        """The names chosen while importing; the highest number is the latest."""
        return dict(self._conn.execute(
            "SELECT name, priority FROM column_labels WHERE priority > 0 AND field != ?", (_VALUE_FIELD,),
        ))

    def learn_column_labels(self, choices: dict[str, str]) -> dict[str, list[str]]:
        """Give each header of a statement the field chosen by the user."""
        self._conn.commit()
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            for header, field in choices.items():
                if field not in COLUMN_FIELDS and field != IGNORED_FIELD:
                    raise ValueError("Unknown field.")
                if not is_learnable(header):
                    raise ValueError("Enter a name of at most 60 characters, with at least one letter or digit.")
                name = normalize_label(header)
                self._conn.execute(
                    "DELETE FROM column_labels WHERE name = ? AND field != ?", (name, _VALUE_FIELD),
                )
                self._conn.execute(
                    """INSERT INTO column_labels (field, name, label, priority)
                       SELECT ?, ?, ?, COALESCE(MAX(priority), 0) + 1 FROM column_labels""",
                    (field, name, _tidy(header)),
                )
            labels = self.list_column_labels()
            if any(
                not any(labels[field] for field in group)
                for group in (DATE_FIELDS, _AMOUNT_FIELDS, ("description", "detail"))
            ):
                raise ValueError("Keep at least one name: without it no statement can be read.")
            if any(len(names) > _MAX_LABELS_PER_FIELD for names in labels.values()):
                raise ValueError("This field has too many names.")
        return labels

    def change_column_labels(self, change: str, *args: Any) -> dict[str, Any]:
        """Run one change for another service, which needs the reason of a refusal."""
        changes = {
            "add": self.add_column_label, "delete": self.delete_column_label, "learn": self.learn_column_labels,
        }
        try:
            return {"labels": changes[change](*args)}
        except ValueError as exc:
            return {"error": str(exc)}

    def delete_column_label(self, field: str, label: str) -> dict[str, list[str]]:
        labels = self.list_column_labels()
        required = next((group for group in (_AMOUNT_FIELDS, DATE_FIELDS) if field in group), (field,))
        if field in ("description", *DATE_FIELDS, *_AMOUNT_FIELDS) and sum(len(labels[item]) for item in required) <= 1:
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
