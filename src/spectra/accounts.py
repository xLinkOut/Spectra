"""Account domain rules shared by the ledger, importer, web app, and command line."""

from __future__ import annotations

import csv
import hashlib
import io
import re
import unicodedata
from typing import Any

from spectra.column_labels import ColumnLabels, normalize_label
from spectra.csv_parser import (
    ParsedTransaction,
    _detect_delimiter,
    _locate_header_row,
    _make_id,
)

ACCOUNT_TYPES = {
    "checking": "Current account",
    "savings": "Savings account",
    "credit_card": "Credit card",
    "prepaid": "Prepaid card",
    "digital": "Digital account or card",
}
DEFAULT_ACCOUNT_TYPE = "checking"


class AccountSelectionError(ValueError):
    """The statement cannot be tied to one account; the message is user-facing."""


def account_slug(name: str) -> str:
    """Folder-friendly form of an account name, used by the inbox import."""
    ascii_name = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")


def find_account(accounts: list[dict[str, Any]], reference: str) -> dict[str, Any] | None:
    """Resolve an id, a name, or a name slug to exactly one active account."""
    wanted = str(reference or "").strip()
    if not wanted:
        return None
    active = [account for account in accounts if not account.get("is_archived")]
    for account in active:
        if account["account_id"] == wanted:
            return account
    slug = account_slug(wanted)
    matches = [
        account for account in active
        if account["name"].casefold() == wanted.casefold() or (slug and account_slug(account["name"]) == slug)
    ]
    return matches[0] if len(matches) == 1 else None


def statement_signature(content: bytes, suffix: str, labels: ColumnLabels | None = None) -> str:
    """Identify a statement layout without keeping any of its data."""
    if suffix == ".xlsx":
        from spectra.xlsx_parser import xlsx_layout

        try:
            layout = xlsx_layout(content, labels)
        except ValueError:
            return ""
        return "xlsx-" + hashlib.sha256(layout.encode("utf-8")).hexdigest()[:20]
    if suffix != ".csv":
        return suffix.lstrip(".")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("latin-1")
    delimiter = _detect_delimiter(text[:2000])
    try:
        _index, headers, _rows, _columns = _locate_header_row(
            list(csv.reader(io.StringIO(text), delimiter=delimiter)), labels
        )
    except (ValueError, csv.Error):
        return ""
    layout = delimiter + "|".join(normalize_label(header) for header in headers)
    return "csv-" + hashlib.sha256(layout.encode("utf-8")).hexdigest()[:20]


def statement_identities(parsed: list[ParsedTransaction]) -> list[dict[str, Any]]:
    """List the accounts named inside a statement, with masked labels."""
    identities: dict[str, dict[str, Any]] = {}
    for row in parsed:
        if not row.account_id:
            continue
        identity = identities.setdefault(
            row.account_id, {"key": row.account_id, "label": row.account_name, "transactions": 0},
        )
        identity["transactions"] += 1
    return list(identities.values())


def _scoped_id(row: ParsedTransaction, account_id: str, occurrence: int) -> str:
    if row.source_id:
        return "OFX-" + hashlib.sha256(f"account:{account_id}|{row.source_id}".encode("utf-8")).hexdigest()[:20]
    return _make_id(
        row.date, row.raw_description, row.amount,
        account_name=f"account:{account_id}", currency=row.currency, occurrence=occurrence,
    )


def assign_accounts(
    parsed: list[ParsedTransaction],
    *,
    accounts: list[dict[str, Any]],
    aliases: dict[str, str],
    account_id: str = "",
    account_map: dict[str, str] | None = None,
) -> dict[str, str]:
    """Tie every row to a user account and scope its identity to that account.

    ``account_map`` holds explicit choices for accounts named in the file.
    ``account_id`` covers rows without one, and a file naming a single account
    that is still unknown. Returns the file identities to remember.
    """
    account_map = {str(key): str(value) for key, value in (account_map or {}).items() if value}
    by_id = {account["account_id"]: account for account in accounts}
    for chosen in {account_id, *account_map.values()} - {""}:
        if chosen not in by_id:
            raise AccountSelectionError("The selected account no longer exists.")
        if by_id[chosen].get("is_archived"):
            raise AccountSelectionError("The selected account is archived.")

    identities = statement_identities(parsed)
    targets: dict[str, str] = {}
    links: dict[str, str] = {}
    for identity in identities:
        key = identity["key"]
        known = aliases.get(key) or (key if key in by_id else "")
        target = account_map.get(key) or known
        if account_id and key not in account_map:
            if known and known != account_id:
                raise AccountSelectionError(
                    f"This file belongs to {by_id[known]['name'] if known in by_id else identity['label']}, "
                    "not to the selected account."
                )
            if not known and len(identities) > 1:
                raise AccountSelectionError(
                    "This file contains several accounts. Import it from the web page to assign each one."
                )
            target = account_id
        targets[key] = target
        if target and target != key:
            links[key] = target

    if any(not row.account_id for row in parsed) and not account_id:
        if any(not account.get("is_archived") for account in accounts):
            raise AccountSelectionError("Choose the account this file belongs to.")

    former_ids: dict[str, list[str]] = {}
    for alias, target in aliases.items():
        former_ids.setdefault(target, []).append(alias)

    occurrences: dict[tuple[Any, ...], int] = {}
    for row in parsed:
        target = targets.get(row.account_id, "") if row.account_id else account_id
        if not target:
            continue
        fingerprint = (
            target, row.date, row.raw_description.strip().casefold(), round(float(row.amount), 2),
            row.currency.upper(),
        )
        occurrence = occurrences.get(fingerprint, 0)
        occurrences[fingerprint] = occurrence + 1
        # Identities the same row had before accounts existed, or before its
        # account was merged into this one.
        prior = [row.id]
        if row.legacy_id and not occurrence:
            prior.append(row.legacy_id)
        prior.extend(_scoped_id(row, former, occurrence) for former in former_ids.get(target, []))
        row.prior_ids = prior
        row.file_account_key = row.account_id
        row.id = _scoped_id(row, target, occurrence)
        row.legacy_id = ""
        row.legacy_account_name = ""
        row.account_id = target
        row.account_name = by_id[target]["name"]
    return links
