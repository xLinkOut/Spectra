"""Who paid into a joint account, matched by name or set by the user."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from decimal import Decimal
from typing import Any

from spectra.money import as_decimal, decimal_text

_TABLE = """
CREATE TABLE IF NOT EXISTS account_members (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id       TEXT NOT NULL,
    name             TEXT NOT NULL,
    match_text       TEXT NOT NULL DEFAULT '',
    expected_decimal TEXT NOT NULL DEFAULT '0'
);
"""


def _words(text: str) -> set[str]:
    plain = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode().lower()
    return set(re.findall(r"[a-z0-9]+", plain))


def match_member(members: list[dict[str, Any]], text: str) -> int | None:
    """Return the only member whose name appears in the text, in any word order.

    ``match_text`` lists alternatives separated by commas. When two members
    match equally well the payment stays unassigned instead of being guessed.
    """
    words = _words(text)
    scores: dict[int, int] = {}
    for member in members:
        for alternative in str(member["match_text"] or member["name"]).split(","):
            wanted = _words(alternative)
            if wanted and wanted <= words:
                scores[member["id"]] = max(scores.get(member["id"], 0), len(wanted))
    best = [member_id for member_id, score in scores.items() if score == max(scores.values())]
    return best[0] if len(best) == 1 else None


class ContributionStore:
    """Joint-account members and payments, mixed into the ledger database."""

    _conn: sqlite3.Connection

    def _migrate_contributions(self) -> None:
        self._conn.executescript(_TABLE)
        columns = {str(row[1]) for row in self._conn.execute("PRAGMA table_info(tx_history)")}
        if "contributor_id" not in columns:
            # NULL: match by name. 0: not a contribution. Otherwise a member id.
            self._conn.execute("ALTER TABLE tx_history ADD COLUMN contributor_id INTEGER")

    def list_members(self, account_id: str) -> list[dict[str, Any]]:
        return [
            {"id": int(row[0]), "name": row[1], "match_text": row[2], "expected": row[3]}
            for row in self._conn.execute(
                """SELECT id, name, match_text, expected_decimal FROM account_members
                   WHERE account_id = ? ORDER BY id""",
                (account_id,),
            )
        ]

    def save_member(self, account_id: str, fields: dict[str, Any], member_id: int | None = None) -> dict[str, Any]:
        """Add or edit one person; ``expected`` is their amount per cycle."""
        account = self.get_account(account_id)
        members = self.list_members(account_id)
        current = next((item for item in members if item["id"] == member_id), None)
        if account is None or (member_id is not None and current is None):
            return {"error": "Person or account not found.", "not_found": True}
        merged = {**(current or {"match_text": "", "expected": "0"}), **fields}
        name = re.sub(r"\s+", " ", str(merged.get("name") or "")).strip()
        match_text = str(merged["match_text"] or "").strip()
        if not name or len(name) > 60 or len(match_text) > 200:
            return {"error": "Enter a name of up to 60 characters."}
        if any(item["name"].casefold() == name.casefold() and item["id"] != member_id for item in members):
            return {"error": "This person is already listed."}
        try:
            expected = as_decimal(merged["expected"] or "0")
        except ValueError:
            return {"error": "Enter a valid amount."}
        if not 0 <= expected < Decimal("1e12"):
            return {"error": "Enter a valid amount."}
        values = (name, match_text, decimal_text(expected, account["currency"]))
        with self._conn:
            if member_id is None:
                member_id = self._conn.execute(
                    """INSERT INTO account_members (name, match_text, expected_decimal, account_id)
                       VALUES (?, ?, ?, ?)""",
                    (*values, account_id),
                ).lastrowid
            else:
                self._conn.execute(
                    "UPDATE account_members SET name = ?, match_text = ?, expected_decimal = ? WHERE id = ?",
                    (*values, member_id),
                )
        return {"member": next(item for item in self.list_members(account_id) if item["id"] == member_id)}

    def delete_member(self, account_id: str, member_id: int) -> dict[str, Any]:
        with self._conn:
            deleted = self._conn.execute(
                "DELETE FROM account_members WHERE id = ? AND account_id = ?", (member_id, account_id),
            ).rowcount
            if deleted:
                self._conn.execute(
                    "UPDATE tx_history SET contributor_id = NULL WHERE contributor_id = ?", (member_id,),
                )
        return {"ok": True} if deleted else {"error": "Person not found.", "not_found": True}

    def set_contributor(self, tx_id: str, member_id: int | None) -> dict[str, Any]:
        """Assign a payment by hand; None goes back to matching by name."""
        row = self._conn.execute(
            "SELECT account_id, amount FROM tx_history WHERE tx_id = ?", (tx_id,),
        ).fetchone()
        if row is None:
            return {"error": "Transaction not found.", "not_found": True}
        if row[1] <= 0:
            return {"error": "Only money received can be a contribution."}
        if member_id and member_id not in {item["id"] for item in self.list_members(str(row[0]))}:
            return {"error": "This person does not belong to the account."}
        with self._conn:
            self._conn.execute("UPDATE tx_history SET contributor_id = ? WHERE tx_id = ?", (member_id, tx_id))
        return {"ok": True}

    def account_movements(self, account_id: str) -> dict[str, Any]:
        """Return the members and every movement, with its contributor resolved."""
        account = self.get_account(account_id)
        if account is None:
            return {"error": "Account not found.", "not_found": True}
        members = self.list_members(account_id)
        movements = []
        for row in self._conn.execute(
            """SELECT tx_id, date, clean_name, original_description, counterpart, contributor_id,
                      excluded_from_spend, amount_currency, COALESCE(amount_decimal, CAST(amount AS TEXT)),
                      original_currency, COALESCE(original_amount_decimal, CAST(original_amount AS TEXT)),
                      transfer_status
               FROM tx_history WHERE account_id = ? ORDER BY date DESC, tx_id DESC""",
            (account_id,),
        ):
            if row[10] is not None and row[9] == account["currency"]:
                amount = row[10]
            elif row[7] == account["currency"]:
                amount = row[8]
            else:
                continue
            contributor = None
            if as_decimal(amount) > 0:
                contributor = (
                    int(row[5]) if row[5] is not None
                    else match_member(members, f"{row[2]} {row[3]} {row[4]}")
                )
            movements.append({
                "id": row[0], "date": row[1], "merchant": row[2], "original_description": row[3],
                "amount": amount, "contributor_id": contributor or None,
                "assigned": row[5] is not None,
                # Like every total, a suggested transfer waits for a review.
                "excluded_from_spend": bool(row[6]) or row[11] == "suggested",
            })
        return {"account": account, "members": members, "movements": movements}
