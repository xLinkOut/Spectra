"""Centralised configuration — every setting comes from env vars / .env file."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger("spectra")


_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_ENV_FILE = _PROJECT_ROOT / ".env"
_LEGACY_DB_NOTICE_KEYS: set[str] = set()


def _log_legacy_db_notice_once(key: str, message: str, *args: object) -> None:
    if key in _LEGACY_DB_NOTICE_KEYS:
        return
    logger.warning(message, *args)
    _LEGACY_DB_NOTICE_KEYS.add(key)


def migrate_legacy_database(resolved: Path) -> None:
    """Give a database with the old default name, ``prism.db``, its current name."""
    if resolved.name != "spectra.db":
        return

    legacy_path = resolved.with_name("prism.db")
    if resolved.exists():
        if legacy_path.exists():
            _log_legacy_db_notice_once(
                f"both:{resolved}:{legacy_path}",
                "Both Spectra DB paths exist. Using %s and leaving legacy %s untouched.",
                resolved,
                legacy_path,
            )
        return

    if not legacy_path.exists():
        return

    try:
        legacy_path.replace(resolved)
        action = "renamed"
    except OSError:
        shutil.copy2(legacy_path, resolved)
        action = "copied"

    _log_legacy_db_notice_once(
        f"migrated:{resolved}:{legacy_path}",
        "Migrated legacy Spectra database: %s %s -> %s",
        action,
        legacy_path,
        resolved,
    )


class Settings(BaseSettings):
    """All Spectra settings, loaded from environment or .env file."""

    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # ── Google Sheets ────────────────────────────────────────────
    google_sheets_credentials_b64: str = ""
    google_sheets_credentials_file: str = "credentials.json"
    spreadsheet_id: str = ""

    # ── Base Currency ────────────────────────────────────────────
    base_currency: str = Field(default="EUR")

    @field_validator("base_currency")
    @classmethod
    def _uppercase_currency(cls, v: str) -> str:
        return v.strip().upper()

    # ── AI Provider ──────────────────────────────────────────────
    ai_provider: Literal["gemini", "openai", "local"] = Field(
        default="local",
        validation_alias=AliasChoices("AI_PROVIDER", "AI_PrOVIDER"),
    )

    @field_validator("ai_provider", mode="before")
    @classmethod
    def _normalize_provider(cls, v: str) -> str:
        return v.strip().lower() if isinstance(v, str) else v

    gemini_api_key: str = ""
    gemini_model: str = "gemma-3-27b-it"

    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"

    # ── Database ─────────────────────────────────────────────────
    db_path: Path = Field(default=_PROJECT_ROOT / "data" / "spectra.db")

    # Folder of the automatic ledger copies; by default next to the database.
    backup_dir: Path | None = None

    # Review drafts and cached exchange rates; both can be lost without harm.
    import_db_path: Path = Field(default=_PROJECT_ROOT / "data" / "imports.sqlite")
    fx_db_path: Path = Field(default=_PROJECT_ROOT / "data" / "fx-rates.sqlite")
    # Comma-separated host names, besides localhost and IP addresses, that
    # browsers may use to reach Spectra (for example behind a reverse proxy).
    allowed_hosts: str = Field(default="", validation_alias="SPECTRA_ALLOWED_HOSTS")

    # Uploads are intentionally bounded because statements can contain sensitive
    # data and parsing is performed in a worker thread.
    max_upload_bytes: int = Field(default=25 * 1024 * 1024, gt=0, le=100 * 1024 * 1024)
    max_backup_bytes: int = Field(default=512 * 1024 * 1024, gt=0, le=2 * 1024 * 1024 * 1024)

    # ── Behaviour ────────────────────────────────────────────────
    log_level: str = "INFO"

    # ── Validation ───────────────────────────────────────────────
    @model_validator(mode="after")
    def _resolve_paths(self) -> "Settings":
        if not self.db_path.is_absolute():
            self.db_path = (_PROJECT_ROOT / self.db_path).resolve()

        if self.backup_dir is None or not str(self.backup_dir).strip():
            self.backup_dir = self.db_path.parent / "backups"

        for field_name in ("import_db_path", "fx_db_path", "backup_dir"):
            path = getattr(self, field_name)
            if not path.is_absolute():
                setattr(self, field_name, (_PROJECT_ROOT / path).resolve())

        credentials_file = Path(self.google_sheets_credentials_file)
        if not credentials_file.is_absolute():
            self.google_sheets_credentials_file = str((_PROJECT_ROOT / credentials_file).resolve())
        return self

    @property
    def logos_dir(self) -> Path:
        """Pictures offered as account logos, kept next to the database."""
        return self.db_path.parent / "logos"

    @property
    def provider_ready(self) -> bool:
        """Whether the chosen categorization provider has what it needs."""
        if self.ai_provider == "local":
            return True
        return bool(self.openai_api_key if self.ai_provider == "openai" else self.gemini_api_key)


def load_settings(*, env_file: Path | str | None = None) -> Settings:
    """Load settings and configure logging."""
    settings = Settings() if env_file is None else Settings(_env_file=env_file)  # type: ignore[call-arg]

    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s | %(name)-12s | %(levelname)-7s | %(message)s",
        datefmt="%H:%M:%S",
    )

    logger.info(
        "Spectra config loaded (provider=%s, db=%s, env=%s)",
        settings.ai_provider,
        settings.db_path,
        env_file or _ENV_FILE,
    )
    return settings
