"""Command line: imports, maintenance, and the web app."""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path

from spectra.accounts import find_account
from spectra.backup import restore_backup
from spectra.config import Settings, load_settings
from spectra.import_service import STATEMENT_SUFFIXES
from spectra.reporter import generate_html_report
from spectra.services.importer.service import import_file
from spectra.services.ledger.service import Ledger

logger = logging.getLogger("spectra")


__all__ = [
    "main",
    "run",
    "run_inbox",
]


def _assert_stopped() -> None:
    """Refuse to restore the database while Spectra answers on a known port."""
    ports = {8080}
    configured = os.environ.get("SPECTRA_PORT", "")
    if configured.isdigit():
        ports.add(int(configured))
    for port in ports:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                raise RuntimeError("Stop Spectra before restoring the ledger backup.")
        except OSError:
            continue


def _resolve_account(settings: Settings, reference: str) -> str:
    with Ledger(settings) as ledger:
        accounts = ledger.list_accounts()
    account = find_account(accounts, reference)
    if account is None:
        names = ", ".join(item["name"] for item in accounts if not item["is_archived"]) or "none yet"
        raise ValueError(f"No single active account matches {reference!r}. Accounts: {names}")
    return str(account["account_id"])


def run(settings: Settings, file: str, currency: str, dry_run: bool, account_id: str = "") -> None:
    """Import a bank export with the same steps as the web page, without the review."""
    path = Path(file)
    logger.info("Reading %s export", path.suffix.upper())
    if not path.is_file():
        raise FileNotFoundError(f"Statement file does not exist: {path}")
    if path.stat().st_size > settings.max_upload_bytes:
        raise ValueError("Statement exceeds the configured upload size limit")

    result = import_file(
        settings, path.name, path.read_bytes(), currency or settings.base_currency,
        dry_run=dry_run, account_id=account_id,
    )
    if dry_run:
        transactions = result["transactions"]
        if transactions:
            logger.info("Dry run: generating a local preview report")
            generate_html_report(transactions, output_dir=settings.db_path.parent)
        logger.info("Dry run complete: %d transaction(s), no ledger changes", len(transactions))
    else:
        logger.info(
            "Local import complete: %s transaction(s) saved",
            result.get("transaction_count", 0),
        )


def run_inbox(
    settings: Settings, inbox_dir: str, currency: str, dry_run: bool, account_id: str = "",
) -> None:
    """Import the inbox, treating each subfolder as the account it is named after."""
    inbox = Path(inbox_dir)
    if not inbox.exists():
        logger.info("Inbox folder does not exist: %s", inbox)
        return
    processed = inbox.parent / "processed"
    _run_folder(settings, inbox, processed, currency, dry_run, account_id)
    for folder in sorted(item for item in inbox.iterdir() if item.is_dir() and not item.name.startswith(".")):
        if not _supported_files(folder):
            continue
        try:
            folder_account = _resolve_account(settings, folder.name)
        except ValueError as exc:
            logger.error("Skipping inbox folder %s: %s", folder.name, exc)
            continue
        _run_folder(settings, folder, processed / folder.name, currency, dry_run, folder_account)
    logger.info("Inbox processing complete")


def _supported_files(folder: Path) -> list[Path]:
    return sorted(
        item for item in folder.iterdir()
        if item.is_file() and item.suffix.lower() in STATEMENT_SUFFIXES
    )


def _run_folder(
    settings: Settings, folder: Path, processed: Path, currency: str, dry_run: bool, account_id: str,
) -> None:
    """Process supported files in one folder, moving successful imports once."""
    files = _supported_files(folder)
    if not files:
        logger.info("No supported files in %s", folder.name)
        return

    processed.mkdir(parents=True, exist_ok=True)
    logger.info("Found %d file(s) to process", len(files))
    for bank_file in files:
        try:
            run(
                settings, file=str(bank_file), currency=currency, dry_run=dry_run,
                **({"account_id": account_id} if account_id else {}),
            )
            if not dry_run:
                dest = processed / bank_file.name
                if dest.exists():
                    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                    dest = processed / f"{bank_file.stem}_{ts}{bank_file.suffix}"
                shutil.move(str(bank_file), str(dest))
        except Exception:
            logger.exception("Failed to process inbox file %s", bank_file.name)


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="spectra",
        description="Spectra — local-first personal finance imports",
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--file", "-f", help="Path to a bank CSV, XLSX, PDF, or OFX export")
    group.add_argument("--inbox", help="Path to a folder with supported exports")
    group.add_argument("--serve", action="store_true", help="Launch the web dashboard")
    group.add_argument("--backup-db", metavar="PATH", help="Create a consistent SQLite backup")
    group.add_argument("--reset-login", action="store_true", help="Turn off the web login after a lost password")
    group.add_argument("--restore-db", metavar="PATH", help="Restore a backup if DB_PATH does not exist")
    parser.add_argument("--currency", default=None, help="Currency code (default: BASE_CURRENCY)")
    parser.add_argument("--account", default="", help="Account name that owns the imported statement")
    parser.add_argument("--dry-run", action="store_true", help="Generate a preview without saving")
    parser.add_argument("--port", type=int, default=8080, help="Dashboard port")
    parser.add_argument("--host", default="127.0.0.1", help="Dashboard bind address")
    args = parser.parse_args()
    if args.dry_run and (args.backup_db or args.restore_db or args.reset_login):
        parser.error("--dry-run cannot be combined with a maintenance operation")
    settings = load_settings()

    if args.backup_db:
        with Ledger(settings) as ledger:
            ledger.backup_to(args.backup_db)
        logger.info("Canonical ledger backup created")
        return

    if args.reset_login:
        from spectra.web.login import LOGIN_SETTING_KEY

        with Ledger(settings) as ledger:
            ledger.set_app_setting(LOGIN_SETTING_KEY, "")
        logger.info("Web login turned off. Set a new password in Settings")
        return

    if args.restore_db:
        source = Path(args.restore_db)
        if not source.is_file():
            parser.error(f"Backup file does not exist: {source}")
        if source.stat().st_size > settings.max_backup_bytes:
            parser.error("Backup exceeds the configured size limit")
        try:
            _assert_stopped()
            restore_backup(source, settings.db_path)
        except (RuntimeError, ValueError, OSError) as exc:
            parser.error(str(exc))
        logger.info("Canonical ledger backup restored; start Spectra again")
        return

    if args.serve:
        import uvicorn

        print(f"\n  Spectra is starting at http://{args.host}:{args.port}\n", flush=True)
        uvicorn.run("spectra.web.server:app", host=args.host, port=args.port, log_level="warning")
        return

    if args.currency:
        target_currency = args.currency.strip().upper()
    else:
        # The UI stores the user's selected denomination in the local DB.
        # The CLI follows the same preference unless explicitly overridden.
        with Ledger(settings) as ledger:
            target_currency = str(
                ledger.get_app_setting("base_currency") or settings.base_currency
            ).upper()
    try:
        chosen = {"account_id": _resolve_account(settings, args.account)} if args.account else {}
        if args.inbox:
            run_inbox(settings, inbox_dir=args.inbox, currency=target_currency, dry_run=args.dry_run, **chosen)
        else:
            run(settings, file=args.file, currency=target_currency, dry_run=args.dry_run, **chosen)
    except Exception:
        logger.exception("Import pipeline failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
