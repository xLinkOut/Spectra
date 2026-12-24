"""Logos of merchants from Logo.dev: found once by name, then remembered here.

A search costs almost nothing and gives the address of a picture that the browser
loads from Logo.dev. Only the pictures of frequent merchants are downloaded, because
each download uses API credits; a monthly limit keeps them under control.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import date
from typing import Any

import httpx

from spectra.logos import LogoServiceError, active_key, clean_logo, download_logo, match_distance, search_logos

logger = logging.getLogger("spectra.merchant_logos")

MERCHANTS_SETTING = "logo_dev_merchants"
COPIES_SETTING = "logo_dev_monthly_copies"
COPY_CHOICES = (0, 25, 50, 100)
DEFAULT_COPIES = 50
CREDITS_PER_COPY = 2
_COPY_AFTER = 3  # Transactions that make a merchant frequent.

_TABLES = """
CREATE TABLE IF NOT EXISTS merchant_logos (
    name    TEXT PRIMARY KEY,          -- as shown on transactions
    domain  TEXT NOT NULL DEFAULT '',  -- nothing found, or initials, when empty
    preview TEXT NOT NULL DEFAULT '',  -- picture the browser loads from Logo.dev
    logo    TEXT NOT NULL DEFAULT '',  -- own picture chosen by the user
    chosen  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS logo_copies (
    domain    TEXT PRIMARY KEY,
    logo      TEXT NOT NULL,           -- empty when Logo.dev had none to download
    copied_on TEXT NOT NULL
);
"""

# Payments to people, own accounts, and the bank itself: their names are never sent.
_PRIVATE_RE = re.compile(
    r"\b(?:bonific\w*|giroconto|postagiro|vaglia|p2p|trasferiment\w+|transfer\w*|virement|transferencia|wire|sct|"
    r"disposizione di pagamento|(?:sent|payment|pagamento|inviat\w|invio) (?:to|from|a|da)|ricarica (?:carta|postepay|conto)|"
    r"preliev\w+|prelevament\w+|withdrawal|atm|versament\w+|assegn\w+|che(?:que|ck)|stipendi\w*|salary|payroll|"
    r"affitt\w+|mutuo|prestito|f24|impost\w+|bollo|commission\w*|canone|interessi)\b",
    re.IGNORECASE,
)
_PRIVATE_CATEGORIES = frozenset({"Cash Withdrawal", "Cash Deposit", "Transfer In", "Salary", "Pension"})
# Words around a company name in a statement.
_FILLER_WORDS = frozenset(
    "supermercato supermercati ipermercato distributore carburante benzina bolletta palestra abbonamento mensile annuale "
    "spesa pagamento acquisto pos online store shop negozio punto vendita luce gas fibra internet telefono "
    "com it eu net srl spa snc sas inc ltd llc gmbh www the".split()
)
# A small local shop often shares its name with unrelated companies elsewhere.
_LOCAL_SHOPS = frozenset(
    "bar caffe caffetteria cafe trattoria ristorante restaurant osteria pizzeria gelateria pasticceria panificio "
    "forno macelleria farmacia parafarmacia pharmacy tabaccheria tabacchi edicola parrucchiere barbiere lavanderia "
    "ferramenta autofficina officina studio dott dottor dr avv hotel albergo agriturismo mercato".split()
)


def merchant_terms(name: str) -> str:
    """The company in a merchant name; empty when it is not worth a search."""
    words = [word for word in re.split(r"[^\w&'’+-]+", name) if word and not any(c.isdigit() for c in word[2:])]
    words = [word for word in words if word.casefold() not in _FILLER_WORDS]
    plain = [word.casefold().replace("è", "e").replace("é", "e").rstrip("'’") for word in words]
    if not words or len("".join(words)) < 2 or not _LOCAL_SHOPS.isdisjoint(plain):
        return ""
    return " ".join(words[:4])


def find_merchant(key: str, name: str) -> dict[str, str]:
    """The company behind a merchant name, or nothing when no one is close enough."""
    terms = merchant_terms(name)
    if not terms:
        return {}
    for item in search_logos(key, terms):
        distance = match_distance(terms, item["name"], item["domain"]) if item["match"] else None
        if distance is None:
            continue
        # A longer company name, such as "Rossi Consulting" for "Rossi", must at least own the short address.
        lead = re.sub(r"[^a-z0-9]", "", terms.split()[0].lower())
        if distance == 0 or item["domain"].split(".")[0].replace("-", "").startswith(lead):
            return {"domain": item["domain"], "preview": item["preview"]}
    return {}


def valid_preview(domain: str, preview: str) -> bool:
    """Only pictures of Logo.dev may be loaded by the pages."""
    try:
        url = httpx.URL(preview)
    except httpx.InvalidURL:
        return False
    return (
        len(preview) <= 500 and url.scheme == "https" and url.netloc == b"img.logo.dev"
        and not url.userinfo and url.path == f"/{domain}"
    )


class MerchantLogoStore:
    """Merchant logos mixed into the ledger database wrapper."""

    _conn: sqlite3.Connection

    def _migrate_merchant_logos(self) -> None:
        self._conn.executescript(_TABLES)

    def merchant_logos(self) -> dict[str, str]:
        """The address of the picture of each merchant that has one."""
        found = {}
        for name, preview, logo, copy in self._conn.execute(
            """SELECT m.name, m.preview, m.logo, COALESCE(c.logo, '')
               FROM merchant_logos m LEFT JOIN logo_copies c ON c.domain = m.domain AND m.domain != ''
               WHERE m.logo != '' OR m.preview != ''"""
        ):
            picture = logo or copy
            if picture:
                version = hashlib.sha256(picture.encode()).hexdigest()[:12]
                preview = f"/api/merchant-logos/picture?{httpx.QueryParams({'name': name, 'v': version})}"
            found[name] = preview
        return found

    def merchant_picture(self, name: str) -> str:
        """The picture kept here for a merchant, as a data URL."""
        row = self._conn.execute(
            """SELECT m.logo, COALESCE(c.logo, '') FROM merchant_logos m
               LEFT JOIN logo_copies c ON c.domain = m.domain AND m.domain != '' WHERE m.name = ?""", (name,),
        ).fetchone()
        return str(row[0] or row[1]) if row else ""

    def merchants_to_find(self) -> list[str]:
        """Merchants never searched, the most frequent first; people and own accounts are left out."""
        spent: dict[str, int] = {}
        private: set[str] = set()
        for name, amount, description, counterpart, transfer, excluded, category in self._conn.execute(
            """SELECT clean_name, amount, original_description, counterpart, transfer_status, excluded_from_spend, category
               FROM tx_history WHERE clean_name NOT IN (SELECT name FROM merchant_logos)"""
        ):
            if (
                transfer in ("suggested", "confirmed") or excluded or category in _PRIVATE_CATEGORIES
                or _PRIVATE_RE.search(f"{name} | {description} | {counterpart}")
            ):
                private.add(name)
            elif amount < 0:
                spent[name] = spent.get(name, 0) + 1
        names = [name for name in spent if name not in private and merchant_terms(name)]
        return sorted(names, key=lambda name: -spent[name])

    def save_merchant_logo(
        self, name: str, *, domain: str = "", preview: str = "", logo: str = "", chosen: bool = False,
    ) -> None:
        """Remember a result, also an empty one; a choice made by hand is never replaced by a search."""
        self._conn.execute(
            """INSERT INTO merchant_logos (name, domain, preview, logo, chosen) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(name) DO UPDATE SET domain = excluded.domain, preview = excluded.preview,
                   logo = excluded.logo, chosen = excluded.chosen
               WHERE excluded.chosen = 1 OR merchant_logos.chosen = 0""",
            (name, domain, preview, clean_logo(logo), int(chosen)),
        )
        self._conn.commit()

    def copies_in_month(self, day: date) -> int:
        return int(self._conn.execute(
            "SELECT COUNT(*) FROM logo_copies WHERE copied_on LIKE ?", (f"{day:%Y-%m}-%",),
        ).fetchone()[0])

    def logos_to_copy(self, limit: int) -> list[str]:
        """Companies of frequent merchants whose picture is not kept here yet."""
        return [str(row[0]) for row in self._conn.execute(
            """SELECT m.domain FROM merchant_logos m JOIN tx_history t ON t.clean_name = m.name
               WHERE m.domain != '' AND m.logo = '' AND m.domain NOT IN (SELECT domain FROM logo_copies)
               GROUP BY m.domain HAVING COUNT(*) >= ? ORDER BY COUNT(*) DESC, m.domain LIMIT ?""",
            (_COPY_AFTER, max(limit, 0)),
        )]

    def save_logo_copy(self, domain: str, logo: str, day: date) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO logo_copies (domain, logo, copied_on) VALUES (?, ?, ?)",
            (domain, clean_logo(logo), day.isoformat()),
        )
        self._conn.commit()


def merchants_key(db: Any) -> str:
    """The key to use for merchants, or nothing while their logos are off."""
    return active_key(db) if db.get_app_setting(MERCHANTS_SETTING, "") == "1" else ""


def monthly_copies(db: Any) -> int:
    value = str(db.get_app_setting(COPIES_SETTING, "") or "")
    return int(value) if value.isdigit() and int(value) in COPY_CHOICES else DEFAULT_COPIES


class MerchantLogoFinder:
    """Finds missing logos in the background, one run at a time, when a page asks for them."""

    pause = 0.15  # Seconds between searches: Logo.dev allows 500 a minute.
    retry_after = 600  # Seconds to wait after a failure.

    def __init__(self, open_db: Callable[[], Any]) -> None:
        self._open_db = open_db
        self._lock = threading.Lock()
        self._failed_at = float("-inf")

    def start_if_needed(self, db: Any) -> bool:
        """Start a run when something is missing; tell whether one is going on."""
        if self._lock.locked():
            return True
        if time.monotonic() - self._failed_at < self.retry_after:
            return False
        if not (db.merchants_to_find() or db.logos_to_copy(self._copies_left(db))):
            return False
        threading.Thread(target=self.run, name="merchant-logos", daemon=True).start()
        return True

    def forget_failure(self) -> None:
        self._failed_at = float("-inf")

    @staticmethod
    def _copies_left(db: Any) -> int:
        return monthly_copies(db) - db.copies_in_month(date.today())

    def run(self) -> None:
        if not self._lock.acquire(blocking=False):
            return
        try:
            with self._open_db() as db:
                for name in db.merchants_to_find():
                    # Read again each time: turning the service off stops the run.
                    if not (key := merchants_key(db)):
                        return
                    db.save_merchant_logo(name, **find_merchant(key, name))
                    time.sleep(self.pause)
                while domains := db.logos_to_copy(min(self._copies_left(db), 1)):
                    if not (key := merchants_key(db)):
                        return
                    db.save_logo_copy(domains[0], download_logo(key, domains[0])[0], date.today())
        except LogoServiceError as exc:
            self._failed_at = time.monotonic()
            logger.warning("Merchant logos stopped: %s", exc)
        except Exception as exc:
            self._failed_at = time.monotonic()
            logger.error("Merchant logos failed (%s)", type(exc).__name__)
        finally:
            self._lock.release()
