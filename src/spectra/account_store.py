"""Ledger persistence for accounts, their file identities, and import batches."""

from __future__ import annotations

import re
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from spectra.accounts import ACCOUNT_TYPES, DEFAULT_ACCOUNT_TYPE

_ACCOUNT_COLUMN_DEFS = {
    "account_type": f"TEXT NOT NULL DEFAULT '{DEFAULT_ACCOUNT_TYPE}'",
    "last_digits": "TEXT NOT NULL DEFAULT ''",
    "is_joint": "INTEGER NOT NULL DEFAULT 0",
    "is_archived": "INTEGER NOT NULL DEFAULT 0",
}
_TABLES = """
CREATE TABLE IF NOT EXISTS account_aliases (
    alias      TEXT PRIMARY KEY,
    account_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS account_import_formats (
    signature    TEXT NOT NULL,
    account_id   TEXT NOT NULL,
    last_used_at TEXT NOT NULL,
    PRIMARY KEY (signature, account_id)
);
"""


class AccountStore:
    """Account operations mixed into the ledger database wrapper."""

    _conn: sqlite3.Connection

    def _migrate_accounts(self) -> None:
        self._conn.executescript(_TABLES)
        existing = {str(row[1]) for row in self._conn.execute("PRAGMA table_info(accounts)")}
        for column, definition in _ACCOUNT_COLUMN_DEFS.items():
            if column not in existing:
                self._conn.execute(f"ALTER TABLE accounts ADD COLUMN {column} {definition}")

    # ── Accounts ─────────────────────────────────────────────────

    def list_accounts(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """SELECT a.account_id, a.display_name, a.currency, a.balance, a.balance_decimal,
                      a.balance_as_of, a.balance_source, a.account_type, a.last_digits,
                      a.is_joint, a.is_archived,
                      COUNT(t.tx_id), MIN(t.date), MAX(t.date)
               FROM accounts a LEFT JOIN tx_history t ON t.account_id = a.account_id
               GROUP BY a.account_id
               ORDER BY a.is_archived, a.display_name COLLATE NOCASE, a.account_id"""
        ).fetchall()
        return [
            {
                "account_id": row[0], "name": row[1], "currency": row[2],
                "balance": float(row[3]) if row[3] is not None else None,
                "balance_decimal": row[4], "balance_as_of": row[5], "balance_source": row[6],
                "account_type": row[7], "account_type_label": ACCOUNT_TYPES.get(row[7], row[7]),
                "last_digits": row[8], "is_joint": bool(row[9]), "is_archived": bool(row[10]),
                "transaction_count": int(row[11]), "first_date": row[12], "last_date": row[13],
            }
            for row in rows
        ]

    def get_account(self, account_id: str) -> dict[str, Any] | None:
        return next((item for item in self.list_accounts() if item["account_id"] == account_id), None)

    def _account_values(self, fields: dict[str, Any], *, account_id: str = "") -> dict[str, Any]:
        """Validate editable fields; messages are shown to the user."""
        values: dict[str, Any] = {}
        if "name" in fields:
            name = re.sub(r"\s+", " ", str(fields["name"] or "")).strip()
            if not name or len(name) > 60:
                raise ValueError("Enter an account name of up to 60 characters.")
            if any(
                item["name"].casefold() == name.casefold() and item["account_id"] != account_id
                for item in self.list_accounts()
            ):
                raise ValueError("Another account already has this name.")
            values["display_name"] = name
        if "account_type" in fields:
            if fields["account_type"] not in ACCOUNT_TYPES:
                raise ValueError("Choose a valid account type.")
            values["account_type"] = fields["account_type"]
        if "currency" in fields:
            currency = str(fields["currency"] or "").strip().upper()
            if not re.fullmatch(r"[A-Z]{3}", currency):
                raise ValueError("Enter a 3-letter currency code.")
            values["currency"] = currency
        if "last_digits" in fields:
            digits = str(fields["last_digits"] or "").strip()
            if not re.fullmatch(r"\d{0,4}", digits):
                raise ValueError("Enter at most the last 4 digits.")
            values["last_digits"] = digits
        for flag in ("is_joint", "is_archived"):
            if flag in fields:
                values[flag] = 1 if fields[flag] else 0
        return values

    def create_account(self, fields: dict[str, Any]) -> dict[str, Any]:
        try:
            values = self._account_values({"account_type": DEFAULT_ACCOUNT_TYPE, "name": "", "currency": "", **fields})
        except ValueError as exc:
            return {"error": str(exc)}
        values["account_id"] = f"account-{uuid.uuid4().hex[:16]}"
        with self._conn:
            self._conn.execute(
                f"INSERT INTO accounts ({', '.join(values)}) VALUES ({', '.join('?' for _ in values)})",
                list(values.values()),
            )
        return {"account": self.get_account(values["account_id"])}

    def update_account(self, account_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        account = self.get_account(account_id)
        if account is None:
            return {"error": "Account not found.", "not_found": True}
        try:
            values = self._account_values(fields, account_id=account_id)
        except ValueError as exc:
            return {"error": str(exc)}
        if values.get("currency", account["currency"]) != account["currency"] and account["transaction_count"]:
            return {"error": "The currency cannot change once the account has transactions."}
        if values:
            with self._conn:
                self._conn.execute(
                    f"UPDATE accounts SET {', '.join(f'{key} = ?' for key in values)} WHERE account_id = ?",
                    [*values.values(), account_id],
                )
                if "display_name" in values:
                    self._conn.execute(
                        "UPDATE tx_history SET account_name = ? WHERE account_id = ?",
                        (values["display_name"], account_id),
                    )
        return {"account": self.get_account(account_id)}

    def delete_account(self, account_id: str) -> dict[str, Any]:
        account = self.get_account(account_id)
        if account is None:
            return {"error": "Account not found.", "not_found": True}
        if account["transaction_count"]:
            return {"error": "This account has transactions. Archive it, or move them to another account first."}
        with self._conn:
            self._conn.execute("DELETE FROM accounts WHERE account_id = ?", (account_id,))
            self._conn.execute(
                "UPDATE tx_history SET transfer_account_id = '' WHERE transfer_account_id = ?", (account_id,),
            )
            self._conn.execute("DELETE FROM account_aliases WHERE account_id = ?", (account_id,))
            self._conn.execute("DELETE FROM account_import_formats WHERE account_id = ?", (account_id,))
        return {"ok": True}

    def count_unassigned_transactions(self) -> int:
        return int(self._conn.execute(
            "SELECT COUNT(*) FROM tx_history WHERE account_id = ''"
        ).fetchone()[0])

    def move_account_transactions(self, source_id: str, target_id: str) -> dict[str, Any]:
        """Move every row of one account ('' means unassigned) into another."""
        target = self.get_account(target_id)
        source = self.get_account(source_id) if source_id else None
        if target is None or (source_id and source is None):
            return {"error": "Account not found.", "not_found": True}
        if source_id == target_id:
            return {"error": "Choose two different accounts."}
        if source and source["currency"] != target["currency"]:
            return {"error": "The two accounts use different currencies."}
        with self._conn:
            moved = self._conn.execute(
                "UPDATE tx_history SET account_id = ?, account_name = ? WHERE account_id = ?",
                (target_id, target["name"], source_id),
            ).rowcount
            if source_id:
                self._conn.execute(
                    "UPDATE tx_history SET transfer_account_id = ? WHERE transfer_account_id = ?",
                    (target_id, source_id),
                )
                # Later statements must still recognize rows saved under the old account.
                self._conn.execute(
                    "UPDATE account_aliases SET account_id = ? WHERE account_id = ?", (target_id, source_id),
                )
                self._conn.execute(
                    "INSERT OR REPLACE INTO account_aliases (alias, account_id) VALUES (?, ?)",
                    (source_id, target_id),
                )
        return {"ok": True, "moved": moved}

    # ── File identities ──────────────────────────────────────────

    def get_account_aliases(self) -> dict[str, str]:
        return {
            str(alias): str(account_id)
            for alias, account_id in self._conn.execute("SELECT alias, account_id FROM account_aliases")
        }

    def last_account_for_format(self, signature: str) -> str:
        row = self._conn.execute(
            """SELECT f.account_id FROM account_import_formats f
               JOIN accounts a ON a.account_id = f.account_id AND a.is_archived = 0
               WHERE f.signature = ? ORDER BY f.last_used_at DESC LIMIT 1""",
            (signature,),
        ).fetchone()
        return str(row[0]) if row else ""

    def _remember_import(self, account_links: dict[str, str], import_format: dict[str, str]) -> None:
        self._conn.executemany(
            "INSERT OR REPLACE INTO account_aliases (alias, account_id) VALUES (?, ?)",
            list(account_links.items()),
        )
        signature = import_format.get("signature", "")
        account_id = import_format.get("account_id", "")
        if signature and account_id:
            self._conn.execute(
                """INSERT OR REPLACE INTO account_import_formats (signature, account_id, last_used_at)
                   VALUES (?, ?, ?)""",
                (signature, account_id, datetime.now(timezone.utc).isoformat()),
            )

    def known_import_ids(self, items: list[dict[str, Any]]) -> list[str]:
        """Return the ids of account-scoped rows that are already in the ledger."""
        known: list[str] = []
        for item in items:
            tx_id = str(item["id"])
            if self._is_seen(tx_id):
                known.append(tx_id)
                continue
            # A row saved without an account cannot tell which one it came
            # from; skipping it is safer than counting the movement twice.
            accepted = {"", str(item["account_id"]), str(item.get("file_account_key") or "")}
            for prior in item.get("prior_ids") or []:
                row = self._conn.execute(
                    "SELECT account_id FROM tx_history WHERE tx_id = ?", (str(prior),),
                ).fetchone()
                if (row and str(row[0] or "") in accepted) or (row is None and self._is_seen(str(prior))):
                    known.append(tx_id)
                    break
        return known

    def _is_seen(self, tx_id: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM seen_transactions WHERE tx_id = ?", (tx_id,)
        ).fetchone() is not None

    # ── Import batches ───────────────────────────────────────────

    def list_imports(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """SELECT t.import_batch_id, c.committed_at, COUNT(*), MIN(t.date), MAX(t.date),
                      GROUP_CONCAT(DISTINCT NULLIF(t.account_name, ''))
               FROM tx_history t JOIN import_commits c ON c.idempotency_key = t.import_batch_id
               WHERE t.import_batch_id != ''
               GROUP BY t.import_batch_id ORDER BY c.committed_at DESC, c.rowid DESC LIMIT ?""",
            (int(limit),),
        ).fetchall()
        return [
            {
                "import_id": row[0], "imported_at": row[1], "transaction_count": int(row[2]),
                "first_date": row[3], "last_date": row[4], "accounts": str(row[5] or ""),
            }
            for row in rows
        ]

    def undo_import(self, import_id: str) -> dict[str, Any]:
        """Remove one import so the same statement can be imported again."""
        batch = str(import_id or "")
        rows = self._conn.execute(
            "SELECT tx_id, transfer_group_id FROM tx_history WHERE import_batch_id = ? AND ? != ''",
            (batch, batch),
        ).fetchall()
        if not rows:
            return {"error": "Import not found.", "not_found": True}
        groups = {str(row[1]) for row in rows if row[1]}
        with self._conn:
            self._conn.executemany(
                "DELETE FROM seen_transactions WHERE tx_id = ?", [(row[0],) for row in rows],
            )
            self._conn.execute("DELETE FROM tx_history WHERE import_batch_id = ?", (batch,))
            self._conn.execute("DELETE FROM import_commits WHERE idempotency_key = ?", (batch,))
            # The other half of a transfer is an ordinary movement again.
            self._conn.executemany(
                """UPDATE tx_history SET transfer_group_id = '', transfer_account_id = '', transfer_status = 'none',
                       excluded_from_spend = 0, needs_review = 1,
                       review_reason = 'low_confidence_category'
                   WHERE transfer_group_id = ?""",
                [(group,) for group in groups],
            )
        return {"ok": True, "deleted": len(rows)}
