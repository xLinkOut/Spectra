"""Spectra Web Dashboard — FastAPI backend."""

from __future__ import annotations

import logging
import csv
import io
import json
import re
import sqlite3
import threading
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response, StreamingResponse
from fastapi.responses import JSONResponse as PlainJSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.background import BackgroundTask

from spectra.column_labels import DATE_FIELDS, DATE_SETTING, default_label_lists
from spectra.auto_backup import (
    EVERY_DAYS_SETTING, FIRST_BACKUP_ERROR, KEEP_SETTING, MISSING_ERROR, VALID_EVERY_DAYS, VALID_KEEP, AutoBackup,
    read_choices, run_periodically,
)
from spectra.accounts import ACCOUNT_TYPES
from spectra.ai import CategorisedTransaction
from spectra.clock import TIMEZONE_SETTING, set_timezone, timezones
from spectra.config import Settings, load_settings
from spectra.cycles import (
    CYCLE_MODE_FIXED,
    DEFAULT_CYCLE_RULE,
    DEFAULT_CYCLE_START_DAY,
    MAX_CYCLE_START_DAY,
    VALID_CYCLE_MODES,
    cycle_start_for,
    cycle_window_for,
    format_cycle_label,
    next_cycle_start,
    parse_cycle_rule,
    normalize_cycle_start_day,
    parse_iso_date,
    serialize_cycle_rule,
)
from spectra.services.errors import ImportRejected, ServiceUnavailable
from spectra.services.enrichment.storage import FXRateCache
from spectra.services.importer import service as importer
from spectra.services.importer.store import ImportJobStore
from spectra.services.ledger.service import Ledger
from spectra.logos import (
    ENABLED_SETTING, IMAGE_TYPES, KEY_SETTING, LogoServiceError, active_key, fetch_logo, find_logo, first_logo,
    list_logos, png_bytes, save_logo, search_logos, valid_key,
)
from spectra.merchant_logos import (
    COPIES_SETTING, COPY_CHOICES, CREDITS_PER_COPY, MERCHANTS_SETTING, MerchantLogoFinder, merchant_terms, merchants_key,
    monthly_copies, valid_preview,
)
from spectra.ml_classifier import build_seed_data
from spectra.money import as_decimal, decimal_text, quantize_money
from spectra.recurring import detect_recurring_kind
from spectra.request_guard import install_request_guard
from spectra.review import (
    TRANSFER_STATUS_CONFIRMED,
    TRANSFER_STATUS_DISMISSED,
    TRANSFER_STATUS_NONE,
    TRANSFER_STATUS_SUGGESTED,
    apply_review_state,
    build_transfer_group_id,
)
from spectra.rules import VALID_RULE_TYPES, normalize_rule_type, validate_pattern
from spectra.spreadsheet import spreadsheet_safe
from spectra.forecast import Forecast, forecast_spending
from spectra.web.i18n import (
    AUTO_LANGUAGE, LANGUAGES, BrowserLanguageMiddleware, format_money, install_template_helpers,
    set_language, translate_dates, translate_message,
)
from spectra.web.login import (
    LOGIN_SETTING_KEY, MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH, SESSION_COOKIE, Login, LoginMiddleware, TooManyAttempts,
    safe_next_path, set_session_cookie,
)

logger = logging.getLogger("spectra.web")

_HERE = Path(__file__).parent
_TEMPLATES = _HERE / "templates"
_STATIC = _HERE / "static"


class JSONResponse(PlainJSONResponse):
    """JSON whose readable ``error`` and ``message`` are in the user's language."""

    def render(self, content: Any) -> bytes:
        return super().render(_translate_fields(content, "error", "message"))


def _translate_fields(content: Any, *fields: str) -> Any:
    if not isinstance(content, dict):
        return content
    return {
        key: translate_message(value) if key in fields and isinstance(value, str) else value
        for key, value in content.items()
    }


def _cycle_label(start: date, end_exclusive: date) -> str:
    return translate_dates(format_cycle_label(start, end_exclusive)).replace(" -> ", " – ")


auto_backup = AutoBackup()
merchant_logo_finder = MerchantLogoFinder(lambda: _get_db())


def _prepare_start() -> None:
    settings = load_settings()
    if not settings.provider_ready:
        logger.warning("The %s provider has no API key: imports will fail", settings.ai_provider)
    try:
        with Ledger(settings) as db:
            set_timezone(db.get_app_setting(TIMEZONE_SETTING))
    except ServiceUnavailable:
        # Readiness and every page report it; the cause may go away.
        pass


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    await run_in_threadpool(_prepare_start)
    stop = threading.Event()
    threading.Thread(
        target=run_periodically, args=(auto_backup, lambda: load_settings(), stop), name="auto-backup", daemon=True,
    ).start()
    yield
    stop.set()


app = FastAPI(title="Spectra", docs_url=None, redoc_url=None, lifespan=_lifespan)
login = Login(lambda: _get_db())
# Added last, the request guard runs first.
app.add_middleware(LoginMiddleware, login=login)
app.add_middleware(BrowserLanguageMiddleware)
install_request_guard(app)
app.mount("/static", StaticFiles(directory=str(_STATIC)), name="static")
templates = Jinja2Templates(directory=str(_TEMPLATES))
install_template_helpers(templates.env)

_THEME_SETTING_KEY = "theme_preference"
_CYCLE_RULE_SETTING_KEY = "cycle_start_day"
_BASE_CURRENCY_SETTING_KEY = "base_currency"
_REMINDER_SETTING_KEY = "account_reminder_days"
_DEFAULT_REMINDER_DAYS = 30
_VALID_REMINDER_DAYS = {0, 14, 30, 45, 60, 90}
_LANGUAGE_SETTING_KEY = "language"
_HISTORY_CYCLES = 12
_VALID_LANGUAGES = {AUTO_LANGUAGE, *LANGUAGES}
_VALID_THEME_PREFERENCES = {"auto", "light", "dark"}
_VALID_SUMMARY_SCOPES = {"cycle", "90d", "ytd"}
_CURRENCY_CODE_RE = re.compile(r"^[A-Z]{3}$")
_SETUP_URL = "/welcome"
# The common ones first, then the others with daily rates.
_CURRENCIES = (
    "EUR", "USD", "GBP", "CHF", "JPY", "CAD", "AUD", "SEK", "NOK", "DKK",
    "BRL", "CNY", "CZK", "HKD", "HUF", "IDR", "ILS", "INR", "ISK", "KRW", "MXN", "MYR", "NZD", "PHP", "PLN", "RON",
    "SGD", "THB", "TRY", "ZAR",
)
_BASE_CURRENCY_SETUP_MESSAGE = (
    "Base currency not set. Open Settings and save your base currency before importing."
)
_TRANSACTION_EXPORT_HEADERS = [
    "tx_id",
    "date",
    "merchant",
    "category",
    "amount",
    "currency",
    "amount_decimal",
    "amount_minor",
    "original_amount",
    "original_currency",
    "original_amount_decimal",
    "original_amount_minor",
    "conversion_rate",
    "conversion_date",
    "conversion_source",
    "conversion_error",
    "currency_source",
    "original_description",
    "counterpart",
    "recurring",
    "classification_source",
    "category_confidence",
    "needs_review",
    "review_reason",
    "account_name",
    "account_id",
    "import_batch_id",
    "transfer_group_id",
    "transfer_status",
    "excluded_from_spend",
]


@app.get("/health/live")
async def health_live() -> dict[str, str]:
    return {"service": "spectra", "status": "live"}


@app.get("/health/ready")
def health_ready():
    """Ready means that every database can be used."""
    settings = load_settings()

    def check_ledger() -> None:
        with Ledger(settings) as db:
            db.check()

    states: dict[str, str] = {}
    for name, check in (
        ("ledger", check_ledger),
        ("import_drafts", lambda: ImportJobStore(settings.import_db_path)),
        ("exchange_rates", lambda: FXRateCache(settings.fx_db_path).close()),
    ):
        try:
            check()
            states[name] = "ready"
        except (ServiceUnavailable, sqlite3.Error, OSError) as exc:
            logger.error("Readiness check failed: %s (%s)", name, type(exc).__name__)
            states[name] = "unavailable"
    ready = all(state == "ready" for state in states.values())
    return JSONResponse(
        {"service": "spectra", "status": "ready" if ready else "not_ready", "databases": states},
        status_code=200 if ready else 503,
    )


# ── Global error handler ─────────────────────────────────────────


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request, exc):
    return JSONResponse({"error": str(exc.detail)}, status_code=exc.status_code)


@app.exception_handler(Exception)
async def generic_exception_handler(request, exc):
    logger.exception("Unhandled error: %s", exc)
    return JSONResponse({"error": "Internal server error"}, status_code=500)


@app.exception_handler(ServiceUnavailable)
async def service_unavailable_handler(request, exc: ServiceUnavailable):
    return JSONResponse(
        {"error": str(exc), "service_unavailable": True},
        status_code=503,
    )


@app.exception_handler(sqlite3.OperationalError)
async def database_error_handler(request, exc: sqlite3.OperationalError):
    logger.error("The database failed: %s", exc)
    return JSONResponse(
        {"error": "The database is unavailable", "service_unavailable": True}, status_code=503,
    )


@app.exception_handler(ImportRejected)
async def import_rejected_handler(request, exc: ImportRejected):
    return JSONResponse({"error": str(exc)}, status_code=exc.status_code)



@app.exception_handler(TooManyAttempts)
async def too_many_attempts_handler(request, exc: TooManyAttempts):
    return JSONResponse(
        {"error": "Too many wrong passwords. Wait a minute and try again."},
        status_code=429, headers={"Retry-After": "60"},
    )


def _get_db() -> Ledger:
    settings = load_settings()
    return Ledger(settings)


def _load_app_preferences(db: Ledger | None = None) -> dict[str, Any]:
    owns_db = db is None
    db = db or _get_db()
    try:
        raw_theme = (db.get_app_setting(_THEME_SETTING_KEY, "auto") or "auto").strip().lower()
        theme_preference = raw_theme if raw_theme in _VALID_THEME_PREFERENCES else "auto"

        raw_language = str(db.get_app_setting(_LANGUAGE_SETTING_KEY, "") or "")
        language = raw_language if raw_language in _VALID_LANGUAGES else AUTO_LANGUAGE
        set_language(language)

        raw_reminder = str(db.get_app_setting(_REMINDER_SETTING_KEY, "") or "")
        reminder_days = int(raw_reminder) if raw_reminder.isdigit() else _DEFAULT_REMINDER_DAYS

        timezone = str(db.get_app_setting(TIMEZONE_SETTING, "") or "")
        set_timezone(timezone)

        statement_date = db.get_app_setting(DATE_SETTING, "")
        backup_choices = read_choices(db)

        raw_cycle_rule = db.get_app_setting(_CYCLE_RULE_SETTING_KEY, DEFAULT_CYCLE_RULE)
        try:
            cycle_mode, fixed_cycle_start_day = parse_cycle_rule(
                raw_cycle_rule,
                clamp_legacy_day=True,
            )
            cycle_rule = serialize_cycle_rule(cycle_mode, fixed_cycle_start_day)
        except ValueError:
            cycle_mode = CYCLE_MODE_FIXED
            fixed_cycle_start_day = DEFAULT_CYCLE_START_DAY
            cycle_rule = DEFAULT_CYCLE_RULE
    finally:
        if owns_db:
            db.close()

    return {
        "theme_preference": theme_preference,
        "account_reminder_days": reminder_days,
        "language": language,
        TIMEZONE_SETTING: timezone,
        DATE_SETTING: statement_date if statement_date in DATE_FIELDS else DATE_FIELDS[0],
        **backup_choices,
        "cycle_mode": cycle_mode,
        "cycle_rule": cycle_rule,
        "fixed_cycle_start_day": fixed_cycle_start_day,
        "pay_day": fixed_cycle_start_day,
        # Backward compatibility for older clients.
        "cycle_start_day": fixed_cycle_start_day,
    }


def _build_cycle_payload(cycle_rule: str):
    from datetime import date

    cycle_start, cycle_end = cycle_window_for(date.today(), cycle_rule)
    cycle_mode, fixed_cycle_start_day = parse_cycle_rule(cycle_rule, clamp_legacy_day=True)
    return {
        "start": cycle_start.isoformat(),
        "end": cycle_end.isoformat(),
        "label": _cycle_label(cycle_start, cycle_end),
        "cycle_mode": cycle_mode,
        "cycle_rule": cycle_rule,
        "fixed_cycle_start_day": fixed_cycle_start_day,
        "pay_day": cycle_start.day,
        # Backward compatibility.
        "start_day": cycle_start.day,
    }


def _build_cycle_burn_rate(
    rows: list[tuple[str, str, Decimal, str]],
    *, today, period_start, period_end, cycle_rule: str, currency: str,
) -> dict[str, Any]:
    """Estimate the spending at the end of the cycle."""
    forecast = _forecast_rows(rows, today, period_start, period_end, cycle_rule)
    amounts = {
        "spent_so_far": forecast.spent,
        "daily_spend": forecast.daily,
        "expected_regular": forecast.expected_regular,
        "projected_total": forecast.projected,
    }
    payload: dict[str, Any] = {
        "elapsed_days": forecast.elapsed_days,
        "total_days": forecast.total_days,
        "remaining_days": forecast.remaining_days,
    }
    for name, amount in amounts.items():
        exact = quantize_money(amount, currency)
        payload[name] = float(exact)
        payload[f"{name}_decimal"] = decimal_text(exact, currency)
    return payload


def _forecast_rows(rows, today, period_start, period_end, cycle_rule: str) -> Forecast:
    return forecast_spending(
        [(parse_iso_date(day), str(merchant), -amount) for day, merchant, amount, _category in rows if amount < 0],
        today=today, period_start=period_start, period_end=period_end, cycle_rule=cycle_rule,
    )


def _budget_insight(
    rows, budget_limits: dict[str, Decimal], fmt, *, today, period_start, period_end, cycle_rule: str,
) -> dict[str, str] | None:
    """Describe the category closest to, or furthest beyond, its own limit."""
    risks = []
    for category, limit in budget_limits.items():
        if not limit or limit <= 0:
            continue
        forecast = _forecast_rows(
            [row for row in rows if row[3] == category], today, period_start, period_end, cycle_rule,
        )
        if forecast.projected > limit * Decimal("0.9"):
            risks.append((forecast.spent > limit, forecast.projected / limit, str(category), limit, forecast))
    if not risks:
        return None
    is_over, ratio, category, limit, forecast = max(risks, key=lambda item: item[:3])
    if is_over:
        title, detail = f"{category} is over its budget", f"Spent {fmt(forecast.spent)} of {fmt(limit)}."
    else:
        title = (
            f"{category} is likely to exceed its budget" if ratio > 1 else f"{category} is close to its budget"
        )
        detail = f"{fmt(forecast.projected)} expected by the end of the cycle, with a limit of {fmt(limit)}."
    return {
        "type": "budget_risk" if ratio > 1 else "budget_watch",
        "severity": "warning" if ratio > 1 else "info",
        "title": title, "detail": detail, "href": "/budget",
    }


def _normalize_currency_code(value: str | None) -> str | None:
    code = str(value or "").strip().upper()
    if not code:
        return None
    if not _CURRENCY_CODE_RE.fullmatch(code):
        return None
    return code


def _resolve_base_currency(settings: Settings, db: Ledger) -> str:
    stored = _normalize_currency_code(db.get_app_setting(_BASE_CURRENCY_SETTING_KEY))
    if stored:
        return stored
    from_env = _normalize_currency_code(settings.base_currency)
    return from_env or "EUR"


def _build_setup_status(settings: Settings, db: Ledger) -> dict[str, Any]:
    stored_base_currency = _normalize_currency_code(db.get_app_setting(_BASE_CURRENCY_SETTING_KEY))
    ledger_summary = db.read_model("setup_summary")
    tx_count = int(ledger_summary["transaction_count"])
    has_existing_transactions = tx_count > 0
    requires_base_currency_setup = stored_base_currency is None and not has_existing_transactions
    google_sheets_configured = bool(settings.spreadsheet_id)
    provider_ready = settings.provider_ready
    can_start_import = not requires_base_currency_setup and provider_ready

    return {
        "is_first_run": not has_existing_transactions,
        "requires_base_currency_setup": requires_base_currency_setup,
        "base_currency_configured": stored_base_currency is not None,
        "base_currency_source": "saved" if stored_base_currency else "default",
        "provider": settings.ai_provider,
        "provider_ready": provider_ready,
        "google_sheets_configured": google_sheets_configured,
        "has_existing_transactions": has_existing_transactions,
        "can_start_import": can_start_import,
        "settings_url": _SETUP_URL,
    }


def _requires_base_currency_setup(db: Ledger) -> bool:
    settings = load_settings()
    return bool(_build_setup_status(settings, db)["requires_base_currency_setup"])


def _base_currency_setup_response(*, include_ok: bool) -> JSONResponse:
    payload: dict[str, Any] = {
        "error": _BASE_CURRENCY_SETUP_MESSAGE,
        "message": _BASE_CURRENCY_SETUP_MESSAGE,
        "requires_base_currency_setup": True,
        "settings_url": _SETUP_URL,
    }
    if include_ok:
        payload["ok"] = False
    return JSONResponse(payload, status_code=400)


def _setup_redirect_if_needed(request: Request) -> RedirectResponse | None:
    settings = load_settings()
    with Ledger(settings) as db:
        if _build_setup_status(settings, db)["requires_base_currency_setup"]:
            return RedirectResponse(url=_SETUP_URL, status_code=303)
    return None


def _template_context(request: Request) -> dict[str, Any]:
    with _get_db() as db:
        has_transactions = int(db.read_model("setup_summary")["transaction_count"]) > 0
        preferences = _load_app_preferences(db)
        logo_search, show_merchant_logos = bool(active_key(db)), bool(merchants_key(db))
    return {
        "request": request, "login_enabled": login.enabled(), "has_transactions": has_transactions,
        "logo_search": logo_search, "show_merchant_logos": show_merchant_logos, **preferences,
    }


def _setup_choices() -> dict[str, Any]:
    """The values offered by both the first-run setup and Settings."""
    settings = load_settings()
    with Ledger(settings) as db:
        base_currency = _resolve_base_currency(settings, db)
        first_run = bool(_build_setup_status(settings, db)["requires_base_currency_setup"])
    return {
        "base_currency": base_currency,
        "currencies": list(dict.fromkeys((*_CURRENCIES, base_currency))),
        "timezones": timezones(),
        "first_run": first_run,
    }


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    return default


def _csv_safe_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    return spreadsheet_safe(value)


def _transactions_to_csv(rows: list[dict[str, Any]]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(_TRANSACTION_EXPORT_HEADERS)
    for row in rows:
        writer.writerow([
            _csv_safe_value(row.get("id")),
            _csv_safe_value(row.get("date")),
            _csv_safe_value(row.get("merchant")),
            _csv_safe_value(row.get("category")),
            _csv_safe_value(row.get("amount")),
            _csv_safe_value(row.get("currency")),
            _csv_safe_value(row.get("amount_decimal")),
            _csv_safe_value(row.get("amount_minor")),
            _csv_safe_value(row.get("original_amount")),
            _csv_safe_value(row.get("original_currency")),
            _csv_safe_value(row.get("original_amount_decimal")),
            _csv_safe_value(row.get("original_amount_minor")),
            _csv_safe_value(row.get("conversion_rate")),
            _csv_safe_value(row.get("conversion_date")),
            _csv_safe_value(row.get("conversion_source")),
            _csv_safe_value(row.get("conversion_error")),
            _csv_safe_value(row.get("currency_source")),
            _csv_safe_value(row.get("original_description")),
            _csv_safe_value(row.get("counterpart")),
            _csv_safe_value(row.get("recurring")),
            _csv_safe_value(row.get("classification_source")),
            _csv_safe_value(row.get("category_confidence")),
            _csv_safe_value(int(bool(row.get("needs_review")))),
            _csv_safe_value(row.get("review_reason")),
            _csv_safe_value(row.get("account_name")),
            _csv_safe_value(row.get("account_id")),
            _csv_safe_value(row.get("import_batch_id")),
            _csv_safe_value(row.get("transfer_group_id")),
            _csv_safe_value(row.get("transfer_status")),
            _csv_safe_value(int(bool(row.get("excluded_from_spend")))),
        ])
    return buffer.getvalue()


def _persist_learning(
    db: Ledger,
    *,
    tx_id: str | None,
    original_description: str,
    clean_name: str,
    category: str,
    source: str,
    apply_to_future: bool,
) -> None:
    normalized_name = str(clean_name or "").strip()
    normalized_category = str(category or "").strip()
    normalized_original = str(original_description or "")
    if not normalized_name or not normalized_category or normalized_category == "Uncategorized":
        return

    if apply_to_future:
        db.save_merchant_category(normalized_name, normalized_category)
        if normalized_original:
            db.save_overrides(
                {
                    normalized_original: {
                        "clean_name": normalized_name,
                        "category": normalized_category,
                    }
                }
            )

    db.record_learning_feedback(
        tx_id=tx_id,
        original_description=normalized_original,
        clean_name=normalized_name,
        category=normalized_category,
        source=source,
        apply_to_future=apply_to_future,
    )


def _normalize_transfer_category(amount: float) -> str:
    return "Transfer In" if float(amount) > 0 else "Transfer"


def _refresh_review_state(db: Ledger, tx_id: str) -> dict[str, Any] | None:
    tx = db.get_transaction(tx_id)
    if not tx:
        return None
    needs_review, review_reason = apply_review_state(tx)
    db.update_transaction(
        tx_id,
        needs_review=1 if needs_review else 0,
        review_reason=review_reason,
    )
    return db.get_transaction(tx_id)


def _serialize_transaction_model(tx: CategorisedTransaction, *, include_preview_only: bool = False) -> dict[str, Any]:
    row = {
        "id": tx.id,
        "date": tx.date,
        "merchant": tx.clean_name,
        "category": tx.category,
        "amount": tx.amount,
        "currency": tx.currency,
        "amount_decimal": tx.amount_decimal,
        "recurring": tx.recurring,
        "original_description": tx.original_description,
        "counterpart": tx.counterpart,
        "classification_source": tx.classification_source,
        "category_confidence": tx.category_confidence,
        "needs_review": tx.needs_review,
        "review_reason": tx.review_reason,
        "account_name": tx.account_name,
        "account_id": tx.account_id,
        "account_balance": tx.account_balance,
        "account_balance_date": tx.account_balance_date,
        "currency_source": tx.currency_source,
        "import_batch_id": tx.import_batch_id,
        "transfer_group_id": tx.transfer_group_id,
        "transfer_status": tx.transfer_status,
        "excluded_from_spend": tx.excluded_from_spend,
        "original_amount": tx.original_amount,
        "original_currency": tx.original_currency,
        "original_amount_decimal": tx.original_amount_decimal,
        "conversion_rate": tx.conversion_rate,
        "conversion_date": tx.conversion_date,
        "conversion_source": tx.conversion_source,
        "conversion_error": tx.conversion_error,
    }
    if getattr(tx, "category_suggestions", None):
        row["category_suggestions"] = [
            suggestion.model_dump()
            if hasattr(suggestion, "model_dump")
            else dict(suggestion)
            for suggestion in tx.category_suggestions
        ]
    if include_preview_only and not row["classification_source"]:
        row.pop("classification_source", None)
    return row


def _payload_to_transaction(payload: dict[str, Any], *, base_currency: str) -> CategorisedTransaction:
    return CategorisedTransaction(
        id=str(payload["id"]),
        original_description=str(payload.get("original_description", "") or ""),
        clean_name=str(payload.get("merchant", "") or ""),
        category=str(payload.get("category", "Uncategorized") or "Uncategorized"),
        amount=float(payload.get("amount", 0) or 0),
        currency=str(payload.get("currency", base_currency) or base_currency),
        original_amount=payload.get("original_amount"),
        original_currency=payload.get("original_currency"),
        original_amount_decimal=payload.get("original_amount_decimal"),
        conversion_rate=payload.get("conversion_rate"),
        conversion_date=payload.get("conversion_date"),
        conversion_source=str(payload.get("conversion_source", "") or ""),
        conversion_error=str(payload.get("conversion_error", "") or ""),
        amount_decimal=payload.get("amount_decimal"),
        date=str(payload.get("date", "") or ""),
        statement_category=str(payload.get("statement_category", "") or ""),
        recurring=str(payload.get("recurring", "") or ""),
        counterpart=str(payload.get("counterpart", "") or ""),
        classification_source=str(payload.get("classification_source", "") or ""),
        category_confidence=payload.get("category_confidence"),
        needs_review=bool(payload.get("needs_review", False)),
        review_reason=str(payload.get("review_reason", "") or ""),
        account_name=str(payload.get("account_name", "") or ""),
        account_id=str(payload.get("account_id", "") or ""),
        account_balance=payload.get("account_balance"),
        account_balance_date=str(payload.get("account_balance_date", "") or ""),
        currency_source=str(payload.get("currency_source", "parser") or "parser"),
        import_batch_id=str(payload.get("import_batch_id", "") or ""),
        transfer_group_id=str(payload.get("transfer_group_id", "") or ""),
        transfer_status=str(payload.get("transfer_status", TRANSFER_STATUS_NONE) or TRANSFER_STATUS_NONE),
        excluded_from_spend=bool(payload.get("excluded_from_spend", False)),
    )


def _simulate_rule_impact(
    db: Ledger,
    *,
    rule_type: str,
    pattern: str,
    sample_text: str = "",
) -> dict[str, Any]:
    from spectra.rules import match_rule

    candidate_rule = {
        "rule_type": rule_type,
        "pattern": pattern,
        "is_active": True,
    }
    rows = db.read_model("rule_impact_rows")

    examples: list[dict[str, Any]] = []
    impact_count = 0
    for tx_id, date_str, clean_name, original_description, category in rows:
        if not match_rule(
            candidate_rule,
            clean_name=str(clean_name),
            raw_description=str(original_description or clean_name),
        ):
            continue

        impact_count += 1
        if len(examples) < 5:
            examples.append(
                {
                    "tx_id": str(tx_id),
                    "date": str(date_str),
                    "merchant": str(clean_name),
                    "original_description": str(original_description or ""),
                    "current_category": str(category),
                }
            )

    matches_sample = False
    if sample_text:
        matches_sample = match_rule(
            candidate_rule,
            clean_name=sample_text,
            raw_description=sample_text,
        )

    return {
        "matches_sample": matches_sample,
        "impact_count": impact_count,
        "examples": examples,
    }


def _build_summary_insights(
    *,
    scope: str,
    rows: list[tuple[str, str, Decimal, str]],
    today,
    period_start,
    period_end,
    cycle_rule: str,
    uncategorized: int,
    budget_limits: dict[str, Decimal],
    currency: str = "EUR",
) -> list[dict[str, str]]:
    from collections import defaultdict
    from datetime import timedelta
    from statistics import median

    def fmt(amount: Decimal) -> str:
        return format_money(quantize_money(amount, currency), currency)

    insights: list[dict[str, str]] = []

    if scope == "cycle":
        budget_risk = _budget_insight(
            rows, budget_limits, fmt, today=today,
            period_start=period_start, period_end=period_end, cycle_rule=cycle_rule,
        )
        if budget_risk:
            insights.append(budget_risk)

    if uncategorized > 0:
        insights.append(
            {
                "type": "uncategorized",
                "severity": "warning",
                "title": "Some transactions still need a category",
                "detail": f"{uncategorized} transaction(s) are still uncategorized in the selected period.",
                "href": "/transactions",
            }
        )

    if scope != "cycle":
        return [_translate_fields(item, "title", "detail") for item in insights[:4]]

    current_by_category: dict[str, Decimal] = defaultdict(Decimal)
    previous_by_category: dict[str, Decimal] = defaultdict(Decimal)
    history_by_merchant: dict[str, list[Decimal]] = defaultdict(list)
    current_expenses: list[tuple[str, Decimal, str]] = []
    subscription_by_merchant: dict[str, list[tuple[object, Decimal]]] = defaultdict(list)

    previous_cycle_start = cycle_start_for(period_start - timedelta(days=1), cycle_rule)
    previous_cycle_end = period_start

    for tx_date_str, clean_name, amount, category in rows:
        tx_date = parse_iso_date(tx_date_str)
        if amount >= 0:
            continue

        spend = abs(as_decimal(amount))
        merchant = str(clean_name)
        category_name = str(category)

        if tx_date < period_start:
            history_by_merchant[merchant].append(spend)
        if previous_cycle_start <= tx_date < previous_cycle_end:
            previous_by_category[category_name] += spend
        if period_start <= tx_date < period_end:
            current_expenses.append((merchant, spend, category_name))
            current_by_category[category_name] += spend

        if category_name == "Digital Subscriptions":
            subscription_by_merchant[merchant].append((tx_date, spend))

    biggest_delta = None
    for category_name, current_total in current_by_category.items():
        previous_total = previous_by_category.get(category_name, Decimal(0))
        delta = current_total - previous_total
        if delta <= max(Decimal(25), previous_total * Decimal("0.25")):
            continue
        if biggest_delta is None or delta > biggest_delta[1]:
            biggest_delta = (category_name, delta, previous_total, current_total)

    if biggest_delta:
        category_name, delta, previous_total, current_total = biggest_delta
        previous_text = fmt(previous_total) if previous_total else fmt(0)
        insights.append(
            {
                "type": "category_delta",
                "severity": "info",
                "title": f"{category_name} is the main driver this cycle",
                "detail": f"Up by {fmt(delta)} versus the previous cycle ({fmt(current_total)} vs {previous_text}).",
                "href": "/trends",
            }
        )

    anomalies: list[tuple[str, Decimal, Decimal]] = []
    first_time_large: list[tuple[str, Decimal]] = []
    for merchant, spend, _category_name in current_expenses:
        past_amounts = history_by_merchant.get(merchant, [])
        if len(past_amounts) >= 2:
            baseline = median(past_amounts)
            if baseline > 0 and spend > baseline * Decimal("1.8") and (spend - baseline) >= 20:
                anomalies.append((merchant, spend, baseline))
        elif not past_amounts and spend >= 150:
            first_time_large.append((merchant, spend))

    if anomalies:
        anomalies.sort(key=lambda item: item[1] - item[2], reverse=True)
        merchant, spend, baseline = anomalies[0]
        insights.append(
            {
                "type": "anomaly",
                "severity": "warning",
                "title": f"{len(anomalies)} unusual charge(s) detected",
                "detail": f"{merchant} posted {fmt(spend)} vs a usual baseline near {fmt(baseline)}.",
                "href": "/transactions",
            }
        )
    elif first_time_large:
        first_time_large.sort(key=lambda item: item[1], reverse=True)
        merchant, spend = first_time_large[0]
        insights.append(
            {
                "type": "first_time_large",
                "severity": "info",
                "title": "Large first-time expense found in this cycle",
                "detail": f"{merchant} appears as a new merchant with a {fmt(spend)} charge.",
                "href": "/transactions",
            }
        )

    subscription_changes: list[tuple[str, Decimal, Decimal]] = []
    for merchant, history in subscription_by_merchant.items():
        history.sort(key=lambda item: item[0])
        if len(history) < 2:
            continue
        latest_date, latest_amount = history[-1]
        if not (period_start <= latest_date < period_end):
            continue

        previous_amounts = [amount for _dt, amount in history[:-1]]
        baseline = median(previous_amounts) if previous_amounts else Decimal(0)
        diff = latest_amount - baseline
        if baseline > 0 and abs(diff) >= max(Decimal(1), baseline * Decimal("0.08")):
            subscription_changes.append((merchant, latest_amount, baseline))

    if subscription_changes:
        subscription_changes.sort(key=lambda item: abs(item[1] - item[2]), reverse=True)
        merchant, latest_amount, baseline = subscription_changes[0]
        direction = "up" if latest_amount > baseline else "down"
        insights.append(
            {
                "type": "subscription_change",
                "severity": "info",
                "title": "A recurring subscription changed price",
                "detail": f"{merchant} moved {direction} to {fmt(latest_amount)} from a prior baseline near {fmt(baseline)}.",
                "href": "/subscriptions",
            }
        )

    return [_translate_fields(item, "title", "detail") for item in insights[:4]]


# ── Pages ────────────────────────────────────────────────────────


@app.get("/", response_class=HTMLResponse)
def page_dashboard(request: Request):
    if (redirect := _setup_redirect_if_needed(request)):
        return redirect
    return templates.TemplateResponse(request, "dashboard.html", _template_context(request))


@app.get("/transactions", response_class=HTMLResponse)
def page_transactions(request: Request):
    if (redirect := _setup_redirect_if_needed(request)):
        return redirect
    return templates.TemplateResponse(request, "transactions.html", _template_context(request))


@app.get("/upload", response_class=HTMLResponse)
def page_upload(request: Request):
    if (redirect := _setup_redirect_if_needed(request)):
        return redirect
    return templates.TemplateResponse(request, "upload.html", _template_context(request))


@app.get("/settings", response_class=HTMLResponse)
def page_settings(request: Request):
    if (redirect := _setup_redirect_if_needed(request)):
        return redirect
    with _get_db() as db:
        logo_dev = {
            "enabled": bool(active_key(db)), "has_key": bool(db.get_app_setting(KEY_SETTING, "")),
            "merchants": bool(merchants_key(db)), "copies": monthly_copies(db),
            "copied": db.copies_in_month(date.today()),
        }
    return templates.TemplateResponse(request, "settings.html", {
        **_template_context(request), **_setup_choices(), "default_labels": default_label_lists(), "logo_dev": logo_dev,
        "copy_choices": [(count, count * CREDITS_PER_COPY) for count in COPY_CHOICES],
    })


@app.get("/welcome", response_class=HTMLResponse)
def page_welcome(request: Request):
    """The first-run setup, shown until a base currency is saved and then only on request."""
    return templates.TemplateResponse(request, "welcome.html", {**_template_context(request), **_setup_choices()})


@app.get("/review", response_class=HTMLResponse)
def page_review(request: Request):
    if (redirect := _setup_redirect_if_needed(request)):
        return redirect
    return templates.TemplateResponse(request, "review.html", _template_context(request))


@app.get("/subscriptions", response_class=HTMLResponse)
def page_subscriptions(request: Request):
    if (redirect := _setup_redirect_if_needed(request)):
        return redirect
    return templates.TemplateResponse(request, "subscriptions.html", _template_context(request))


@app.get("/accounts", response_class=HTMLResponse)
def page_accounts(request: Request):
    if (redirect := _setup_redirect_if_needed(request)):
        return redirect
    context = _template_context(request)
    with _get_db() as db:
        used = [_resolve_base_currency(load_settings(), db), *(item["currency"] for item in db.list_accounts())]
    context["currencies"] = list(dict.fromkeys((*_CURRENCIES, *used)))
    return templates.TemplateResponse(request, "accounts.html", context)


# ── Login ────────────────────────────────────────────────────────


def _client_address(request: Request) -> str:
    return request.client.host if request.client else ""


@app.get("/login", response_class=HTMLResponse)
def page_login(request: Request, next: str = Query("/")):
    target = safe_next_path(next)
    if login.allows(request.cookies.get(SESSION_COOKIE)):
        return RedirectResponse(target, status_code=303)
    return templates.TemplateResponse(
        request, "login.html", {"next_path": target, **_load_app_preferences()},
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/login")
def api_login(request: Request, body: dict[str, Any]):
    """Exchange the password for a session cookie."""
    token = login.sign_in(str(body.get("password") or ""), _client_address(request))
    if token is None:
        return JSONResponse({"error": "Wrong password"}, status_code=401)
    response = JSONResponse({"ok": True})
    set_session_cookie(response, request, token)
    return response


@app.post("/api/logout")
def api_logout(request: Request):
    """End the session of this browser only."""
    login.sign_out(request.cookies.get(SESSION_COOKIE))
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE)
    return response


@app.put("/api/settings/login")
def api_set_login_password(request: Request, body: dict[str, Any]):
    """Turn login on or change its password; every other browser is signed out."""
    password = str(body.get("new_password") or "")
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        return JSONResponse(
            {"error": f"Use a password of at least {MIN_PASSWORD_LENGTH} characters."}, status_code=400,
        )
    token = login.set_password(password, str(body.get("current_password") or ""), _client_address(request))
    if token is None:
        return JSONResponse({"error": "The current password is wrong"}, status_code=403)
    response = JSONResponse({"ok": True})
    set_session_cookie(response, request, token)
    return response


@app.post("/api/settings/login/disable")
def api_disable_login(request: Request, body: dict[str, Any]):
    """Turn login off after checking the password."""
    if not login.disable(str(body.get("current_password") or ""), _client_address(request)):
        return JSONResponse({"error": "The current password is wrong"}, status_code=403)
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE)
    return response


# ── API: Dashboard Summary ───────────────────────────────────────


@app.get("/api/summary")
def api_summary(scope: str = Query("cycle"), account_id: str = Query("")):
    """Return dashboard-level stats."""
    scope = (scope or "cycle").strip().lower()
    if scope not in _VALID_SUMMARY_SCOPES:
        return JSONResponse(
            {"error": "scope must be one of cycle, 90d, ytd"},
            status_code=400,
        )

    preferences = _load_app_preferences()
    cycle_rule = preferences["cycle_rule"]

    from datetime import date, timedelta

    today = date.today()
    if scope == "cycle":
        period_start, period_end = cycle_window_for(today, cycle_rule)
        scope_label = _cycle_label(period_start, period_end)
    elif scope == "90d":
        period_end = today + timedelta(days=1)
        period_start = period_end - timedelta(days=90)
        scope_label = translate_message(f"Last 90 days ({_cycle_label(period_start, period_end)})")
    else:  # ytd
        period_start = date(today.year, 1, 1)
        period_end = today + timedelta(days=1)
        scope_label = translate_message(f"Year to date ({_cycle_label(period_start, period_end)})")

    burn_rate = None
    history_starts = [cycle_start_for(today, cycle_rule)]
    while len(history_starts) < _HISTORY_CYCLES:
        history_starts.insert(0, cycle_start_for(history_starts[0] - timedelta(days=1), cycle_rule))

    with _get_db() as db:
        base_currency = _resolve_base_currency(load_settings(), db)
        rows = db.read_model("summary_rows", currency=base_currency, account_id=account_id)
        non_base_currency_count = int(db.read_model(
            "summary_non_base_count", start=period_start.isoformat(),
            end=period_end.isoformat(), currency=base_currency, account_id=account_id,
        ))
        pending_transfers = int(db.read_model(
            "pending_transfer_count", start=period_start.isoformat(),
            end=period_end.isoformat(), account_id=account_id,
        ))
        # Limits cover all accounts, so one account cannot be judged against them.
        budget_limits = {} if account_id else db.get_budget_limits_exact(base_currency)
        needs_review_count = db.count_review_queue(account_id)
        confirmed_internal_transfers_count = db.count_confirmed_transfer_groups(account_id)

    rows = [
        (tx_date, merchant, as_decimal(amount), category)
        for tx_date, merchant, amount, category in rows
    ]

    if not rows:
        if scope == "cycle":
            burn_rate = _build_cycle_burn_rate(
                [],
                today=today,
                period_start=period_start,
                period_end=period_end,
                cycle_rule=cycle_rule,
                currency=base_currency,
            )
        return {
            "total_spent": 0, "total_income": 0, "subscriptions": 0,
            "uncategorized": 0, "uncategorized_total": 0, "by_category": {}, "monthly": {},
            "monthly_ranges": {}, "cycle_history": [], "top_merchants": [], "current_cycle": _build_cycle_payload(cycle_rule),
            "scope": scope, "scope_label": scope_label,
            "base_currency": base_currency,
            "non_base_currency_count": non_base_currency_count,
            "selected_period": {"start": period_start.isoformat(), "end": period_end.isoformat(), "label": scope_label},
            **preferences,
            "has_data": non_base_currency_count + pending_transfers > 0,
            "burn_rate": burn_rate,
            "insights": [],
            "needs_review_count": needs_review_count,
            "pending_transfers": pending_transfers,
            "confirmed_internal_transfers_count": confirmed_internal_transfers_count,
        }

    from collections import Counter, defaultdict

    total_spent = Decimal(0)
    total_income = Decimal(0)
    subscriptions = Decimal(0)
    uncategorized = 0
    uncategorized_total = sum(1 for _d, _m, _a, cat in rows if str(cat) == "Uncategorized")
    by_category: dict[str, Decimal] = defaultdict(Decimal)
    monthly: dict[str, Decimal] = defaultdict(Decimal)
    monthly_ranges: dict[str, dict[str, str]] = {}
    merchant_totals: Counter = Counter()
    in_scope_count = 0

    spent_by_cycle = dict.fromkeys(history_starts, Decimal(0))

    def _monthly_bucket(tx_date):
        if scope == "cycle":
            bucket_start = cycle_start_for(tx_date, cycle_rule)
            bucket_end = next_cycle_start(bucket_start, cycle_rule)
        else:
            bucket_start = tx_date.replace(day=1)
            if bucket_start.month == 12:
                bucket_end = bucket_start.replace(year=bucket_start.year + 1, month=1)
            else:
                bucket_end = bucket_start.replace(month=bucket_start.month + 1)
        return bucket_start, bucket_end

    for tx_date_str, clean_name, amount_text, cat in rows:
        tx_date = parse_iso_date(tx_date_str)
        if amount_text < 0 and tx_date >= history_starts[0]:
            start = cycle_start_for(tx_date, cycle_rule)
            if start in spent_by_cycle:
                spent_by_cycle[start] -= amount_text
        if not (period_start <= tx_date < period_end):
            continue

        amount = as_decimal(amount_text)

        in_scope_count += 1

        bucket_start, bucket_end = _monthly_bucket(tx_date)
        month = bucket_start.isoformat()
        monthly_ranges[month] = {"start": bucket_start.isoformat(), "end": bucket_end.isoformat()}

        if amount < 0:
            monthly[month] += abs(amount)
            total_spent += abs(amount)
            by_category[cat] += abs(amount)
            merchant_totals[clean_name] += abs(amount)
        else:
            total_income += amount

        if cat == "Uncategorized":
            uncategorized += 1
        if cat == "Digital Subscriptions":
            subscriptions += abs(amount)

    # Last 6 months
    sorted_months = sorted(monthly.keys())[-6:]
    monthly_data = {m: float(quantize_money(monthly[m], base_currency)) for m in sorted_months}
    monthly_ranges_data = {m: monthly_ranges[m] for m in sorted_months}

    # Cycles before the first expense say nothing.
    first_spent = next((index for index, start in enumerate(history_starts) if spent_by_cycle[start]), None)
    cycle_history = [] if first_spent is None else [
        {
            "start": start.isoformat(),
            "end": next_cycle_start(start, cycle_rule).isoformat(),
            "spent": float(quantize_money(spent_by_cycle[start], base_currency)),
        }
        for start in history_starts[first_spent:]
    ]

    # Top 5
    top5 = [
        {"name": n, "total": float(quantize_money(t, base_currency))}
        for n, t in merchant_totals.most_common(5)
    ]

    if scope == "cycle":
        burn_rate = _build_cycle_burn_rate(
            rows,
            today=today,
            period_start=period_start,
            period_end=period_end,
            cycle_rule=cycle_rule,
            currency=base_currency,
        )

    insights = _build_summary_insights(
        scope=scope,
        rows=rows,
        today=today,
        period_start=period_start,
        period_end=period_end,
        cycle_rule=cycle_rule,
        uncategorized=uncategorized,
        budget_limits=budget_limits,
        currency=base_currency,
    )

    return {
        "total_spent": float(quantize_money(total_spent, base_currency)),
        "total_income": float(quantize_money(total_income, base_currency)),
        "subscriptions": float(quantize_money(subscriptions, base_currency)),
        "uncategorized": uncategorized,
        "uncategorized_total": uncategorized_total,
        "by_category": {
            k: float(quantize_money(v, base_currency))
            for k, v in sorted(by_category.items(), key=lambda x: -x[1])
        },
        "monthly": monthly_data,
        "monthly_ranges": monthly_ranges_data,
        "cycle_history": cycle_history,
        "top_merchants": top5,
        "current_cycle": _build_cycle_payload(cycle_rule),
        "scope": scope,
        "scope_label": scope_label,
        "base_currency": base_currency,
        "non_base_currency_count": non_base_currency_count,
        "selected_period": {
            "start": period_start.isoformat(),
            "end": period_end.isoformat(),
            "label": scope_label,
        },
        **preferences,
        "has_data": in_scope_count + non_base_currency_count + pending_transfers > 0,
        "burn_rate": burn_rate,
        "insights": insights,
        "needs_review_count": needs_review_count,
        "pending_transfers": pending_transfers,
        "confirmed_internal_transfers_count": confirmed_internal_transfers_count,
    }


# ── API: Transactions ────────────────────────────────────────────


@app.get("/api/transactions")
def api_transactions(
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=10, le=200),
    category: str = Query("", alias="category"),
    uncategorized_only: bool = Query(False),
    search: str = Query(""),
    date_from: str = Query(""),
    date_to: str = Query(""),
    needs_review: bool | None = Query(None),
    recurring: str = Query(""),
    account_name: str = Query(""),
    account_id: str = Query(""),
    classification_source: str = Query(""),
    transfer_status: str = Query(""),
):
    """Return paginated transactions from history."""
    with _get_db() as db:
        return db.list_transactions(
            page=page,
            per_page=per_page,
            category=category,
            uncategorized_only=uncategorized_only,
            search=search,
            date_from=date_from,
            date_to=date_to,
            needs_review=needs_review,
            recurring=recurring,
            account_name=account_name,
            account_id=account_id,
            classification_source=classification_source,
            transfer_status=transfer_status,
        )


@app.get("/api/exports/transactions")
def api_export_transactions(
    category: str = Query("", alias="category"),
    uncategorized_only: bool = Query(False),
    search: str = Query(""),
    date_from: str = Query(""),
    date_to: str = Query(""),
    needs_review: bool | None = Query(None),
    recurring: str = Query(""),
    account_name: str = Query(""),
    account_id: str = Query(""),
    classification_source: str = Query(""),
    transfer_status: str = Query(""),
):
    """Download the current transaction view as CSV."""
    with _get_db() as db:
        rows = db.list_all_transactions(
            category=category,
            uncategorized_only=uncategorized_only,
            search=search,
            date_from=date_from,
            date_to=date_to,
            needs_review=needs_review,
            recurring=recurring,
            account_name=account_name,
            account_id=account_id,
            classification_source=classification_source,
            transfer_status=transfer_status,
        )

    csv_text = _transactions_to_csv(rows)
    filename = f"spectra_transactions_{date.today().isoformat()}.csv"
    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.patch("/api/transactions/{tx_id}")
def api_update_transaction(tx_id: str, body: dict[str, Any]):
    """Update merchant name and/or category for a transaction."""
    new_category = body.get("category")
    new_merchant = body.get("merchant")
    apply_to_future = _coerce_bool(body.get("apply_to_future"), True)

    with _get_db() as db:
        tx = db.get_transaction(tx_id)
        if not tx:
            return JSONResponse({"error": "Transaction not found"}, status_code=404)

        original_description = str(tx["original_description"] or "")
        merchant_name = str(new_merchant or tx["merchant"])
        category_name = str(new_category or tx["category"])

        if new_merchant:
            db.update_transaction(tx_id, clean_name=merchant_name)

        if new_category:
            db.update_transaction(tx_id, category=new_category)

        _persist_learning(
            db,
            tx_id=tx_id,
            original_description=original_description,
            clean_name=str(merchant_name),
            category=str(category_name),
            source="manual_edit",
            apply_to_future=apply_to_future,
        )
        refreshed = _refresh_review_state(db, tx_id)

    return {"ok": True, "id": tx_id, "transaction": refreshed}


@app.post("/api/transactions/bulk-category")
def api_bulk_update_category(body: dict[str, Any]):
    """Apply one category to multiple transactions quickly."""
    ids = body.get("ids") or []
    category = str(body.get("category") or "").strip()
    apply_to_future = _coerce_bool(body.get("apply_to_future"), True)

    if not isinstance(ids, list) or not ids:
        return JSONResponse({"error": "ids must be a non-empty list"}, status_code=400)
    if not category:
        return JSONResponse({"error": "category is required"}, status_code=400)

    cleaned_ids = [str(v).strip() for v in ids if str(v).strip()]
    if not cleaned_ids:
        return JSONResponse({"error": "ids must contain valid transaction IDs"}, status_code=400)

    with _get_db() as db:
        merchant_rows = db.read_model("transaction_merchants", ids=cleaned_ids)
        db.update_transactions(cleaned_ids, category=category)

        for tx_row_id, merchant_name, original_description in merchant_rows:
            _persist_learning(
                db,
                tx_id=str(tx_row_id),
                original_description=str(original_description or ""),
                clean_name=str(merchant_name or ""),
                category=category,
                source="bulk_edit",
                apply_to_future=apply_to_future,
            )
            _refresh_review_state(db, str(tx_row_id))

    return {"ok": True, "updated": len(cleaned_ids), "category": category}


@app.get("/api/review")
def api_review(
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=10, le=200),
    reason: str = Query(""),
    transfer_status: str = Query(""),
    import_batch_id: str = Query(""),
    account_id: str = Query(""),
    exclude_transfers: bool = Query(False),
):
    """Return review-queue items ordered by newest first."""
    with _get_db() as db:
        return db.get_review_queue(
            exclude_transfers=exclude_transfers,
            page=page,
            per_page=per_page,
            reason=reason,
            transfer_status=transfer_status,
            import_batch_id=import_batch_id,
            account_id=account_id,
        )


@app.get("/api/exports/review")
def api_export_review(
    reason: str = Query(""),
    transfer_status: str = Query(""),
    import_batch_id: str = Query(""),
    account_id: str = Query(""),
):
    """Download the current review queue as CSV."""
    with _get_db() as db:
        rows = db.list_all_review_queue(
            reason=reason,
            transfer_status=transfer_status,
            import_batch_id=import_batch_id,
            account_id=account_id,
        )

    csv_text = _transactions_to_csv(rows)
    filename = f"spectra_review_queue_{date.today().isoformat()}.csv"
    return Response(
        content=csv_text,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.patch("/api/review/{tx_id}")
def api_review_transaction(tx_id: str, body: dict[str, Any]):
    """Resolve or update a review-queue item."""
    new_category = body.get("category")
    new_merchant = body.get("merchant")
    apply_to_future = _coerce_bool(body.get("apply_to_future"), False)
    mark_reviewed = _coerce_bool(body.get("mark_reviewed"), False)

    with _get_db() as db:
        tx = db.get_transaction(tx_id)
        if not tx:
            return JSONResponse({"error": "Transaction not found"}, status_code=404)

        merchant_name = str(new_merchant or tx["merchant"])
        category_name = str(new_category or tx["category"])
        updates: dict[str, Any] = {}
        if new_merchant:
            updates["clean_name"] = merchant_name
        if new_category:
            updates["category"] = category_name
        if updates:
            db.update_transaction(tx_id, **updates)

        if new_merchant or new_category:
            _persist_learning(
                db,
                tx_id=tx_id,
                original_description=str(tx["original_description"] or ""),
                clean_name=merchant_name,
                category=category_name,
                source="review_edit",
                apply_to_future=apply_to_future,
            )

        refreshed = _refresh_review_state(db, tx_id)
        if mark_reviewed and refreshed and refreshed["transfer_status"] != TRANSFER_STATUS_SUGGESTED:
            db.update_transaction(tx_id, needs_review=0, review_reason="")
            refreshed = db.get_transaction(tx_id)

    return {"ok": True, "transaction": refreshed}


def _set_transfer_state(db: Ledger, rows: list[dict[str, Any]], *, confirmed: bool) -> None:
    """Confirm or dissolve one transfer, whether one or both sides are imported."""
    for row in rows:
        tx_id = str(row["id"])
        if confirmed:
            db.update_transaction(
                tx_id,
                category=_normalize_transfer_category(float(row["amount"])),
                transfer_status=TRANSFER_STATUS_CONFIRMED,
                excluded_from_spend=1,
                needs_review=0,
                review_reason="",
            )
            continue
        updates: dict[str, Any] = {
            "transfer_status": TRANSFER_STATUS_DISMISSED,
            "transfer_group_id": "",
            "transfer_account_id": "",
            "excluded_from_spend": 0,
        }
        if row["transfer_status"] == TRANSFER_STATUS_CONFIRMED:
            # Confirming replaced the original category.
            updates["category"] = "Uncategorized"
        db.update_transaction(tx_id, **updates)
        _refresh_review_state(db, tx_id)


@app.post("/api/transactions/{tx_id}/transfer")
def api_mark_transfer(tx_id: str, body: dict[str, Any]):
    """Mark one transaction as a transfer, or undo that, when no pair was found."""
    is_transfer = _coerce_bool(body.get("is_transfer"), True)
    counterpart = str(body.get("account_id") or "").strip()

    with _get_db() as db:
        tx = db.get_transaction(tx_id)
        if not tx:
            return JSONResponse({"error": "Transaction not found"}, status_code=404)
        if counterpart and is_transfer:
            if counterpart == tx["account_id"]:
                return JSONResponse({"error": "Choose a different account"}, status_code=400)
            if not db.get_account(counterpart):
                return JSONResponse({"error": "Account not found"}, status_code=404)

        group_id = tx["transfer_group_id"]
        rows = db.get_transactions_by_transfer_group(group_id) if group_id else [tx]
        if is_transfer and len(rows) == 1:
            partner = None
            if counterpart:
                partner = next(
                    (
                        row for row in db.find_transfer_candidates(
                            tx_date=tx["date"], amount=tx["amount"], currency=tx["currency"],
                            exclude_ids=[tx_id], account_id=tx["account_id"],
                        )
                        if row["account_id"] == counterpart and row["amount"] * tx["amount"] < 0
                    ),
                    None,
                )
            rows = [tx, partner] if partner else [tx]
            group_id = build_transfer_group_id(*(str(row["id"]) for row in rows))
            for row in rows:
                db.update_transaction(
                    str(row["id"]), transfer_group_id=group_id,
                    transfer_account_id="" if partner else counterpart,
                )
        _set_transfer_state(db, rows, confirmed=is_transfer)
        refreshed = db.get_transaction(tx_id)

    return {"ok": True, "transaction": refreshed, "paired": len(rows) > 1}


@app.get("/api/transfers/suggested")
def api_suggested_transfers(account_id: str = Query("")):
    """List suggested transfers, one entry for both sides."""
    with _get_db() as db:
        rows = db.list_all_review_queue(transfer_status=TRANSFER_STATUS_SUGGESTED)
        names = {item["account_id"]: item["name"] for item in db.list_accounts()}

    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row["transfer_group_id"]:
            groups.setdefault(row["transfer_group_id"], []).append(row)

    def side(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"], "date": row["date"], "merchant": row["merchant"],
            "original_description": row["original_description"],
            "account_name": names.get(row["account_id"]) or row["account_name"] or "",
        }

    items = []
    for group_id, sides in groups.items():
        if account_id and all(row["account_id"] != account_id for row in sides):
            continue
        sides.sort(key=lambda row: row["amount"])
        items.append({
            "transfer_group_id": group_id,
            "amount": abs(sides[0]["amount"]),
            "currency": sides[0]["currency"],
            "from": side(sides[0]) if sides[0]["amount"] < 0 else None,
            "to": side(sides[-1]) if sides[-1]["amount"] > 0 else None,
        })
    return {"items": items}


@app.post("/api/transfers/confirm-many")
def api_confirm_transfer_groups(body: dict[str, Any]):
    """Confirm several suggested transfers; ones already decided are skipped."""
    group_ids = body.get("transfer_group_ids")
    if not isinstance(group_ids, list) or not group_ids or not all(isinstance(item, str) for item in group_ids):
        return JSONResponse({"error": "transfer_group_ids must be a list of ids"}, status_code=400)

    confirmed = 0
    with _get_db() as db:
        for group_id in dict.fromkeys(group_ids):
            rows = db.get_transactions_by_transfer_group(group_id) if group_id else []
            if rows and all(row["transfer_status"] == TRANSFER_STATUS_SUGGESTED for row in rows):
                _set_transfer_state(db, rows, confirmed=True)
                confirmed += 1
    return {"ok": True, "confirmed": confirmed}


@app.post("/api/transfers/confirm")
def api_confirm_transfer_group(body: dict[str, Any]):
    """Confirm or dismiss a suggested transfer pair."""
    transfer_group_id = str(body.get("transfer_group_id") or "").strip()
    action = str(body.get("action") or "").strip().lower()

    if not transfer_group_id:
        return JSONResponse({"error": "transfer_group_id is required"}, status_code=400)
    if action not in {"confirm", "dismiss"}:
        return JSONResponse({"error": "action must be confirm or dismiss"}, status_code=400)

    with _get_db() as db:
        rows = db.get_transactions_by_transfer_group(transfer_group_id)
        if not rows:
            return JSONResponse({"error": "Transfer group not found"}, status_code=404)

        tx_ids = [str(row["id"]) for row in rows]
        _set_transfer_state(db, rows, confirmed=action == "confirm")
        updated_rows = [db.get_transaction(tx_id) for tx_id in tx_ids]

    return {"ok": True, "transfer_group_id": transfer_group_id, "action": action, "transactions": updated_rows}


# ── API: Categories ──────────────────────────────────────────────


@app.get("/api/categories")
def api_categories():
    """Return all known categories."""
    with _get_db() as db:
        categories = db.list_known_categories()
    return {"categories": categories}


def _days_since_update(account: dict[str, Any]) -> int | None:
    """Days since the last statement or movement; None before the first one."""
    today = date.today()
    known = [str(value)[:10] for value in (account["last_updated_on"], account["last_date"]) if value]
    if not known:
        return None
    return max((today - date.fromisoformat(max(known))).days, 0)


@app.get("/api/status")
def api_status():
    """The few facts shown in the sidebar of every page."""
    with _get_db() as db:
        limit = _load_app_preferences(db)["account_reminder_days"]
        ages = [_days_since_update(item) for item in db.list_accounts() if not item["is_archived"]]
        review_count = db.count_review_queue()
    known = [days for days in ages if days is not None]
    return {
        "review_count": review_count,
        "updated_days_ago": min(known, default=None),
        "stale_accounts": sum(days >= limit for days in known) if limit else 0,
    }


@app.get("/api/reminders")
def api_reminders():
    """List the accounts whose statement has not been imported for a while."""
    with _get_db() as db:
        limit = _load_app_preferences(db)["account_reminder_days"]
        accounts = db.list_accounts() if limit else []
    backup_error = auto_backup.status(load_settings())["error"]
    stale = [
        {"account_id": item["account_id"], "name": item["name"], "days": days}
        for item in accounts
        if not item["is_archived"] and (days := _days_since_update(item)) is not None and days >= limit
    ]
    return {
        "after_days": limit,
        "accounts": sorted(stale, key=lambda item: -item["days"]),
        "backup_error": translate_message(backup_error),
    }


@app.get("/api/backups")
def api_backup_status():
    """Describe the automatic copies of the ledger."""
    return _translate_fields(auto_backup.status(load_settings()), "error")


@app.post("/api/backups")
def api_back_up_now():
    """Back up the ledger without waiting for the next automatic copy."""
    status = auto_backup.run(load_settings())
    return JSONResponse(status, status_code=500 if status["error"] else 200)


@app.get("/api/backups/copies")
def api_list_backups():
    """List the copies that can be restored, newest first."""
    return {"copies": auto_backup.copies(load_settings())}


@app.post("/api/backups/restore")
def api_restore_backup(body: dict[str, Any]):
    """Replace the ledger with one of its copies; the login stays as it is now."""
    error = auto_backup.restore(load_settings(), str(body.get("name") or ""), keep_settings=(LOGIN_SETTING_KEY,))
    if error:
        return JSONResponse({"error": error}, status_code=404 if error == MISSING_ERROR else 500)
    return {"ok": True}


@app.post("/api/accounts/{account_id}/up-to-date")
def api_mark_account_up_to_date(account_id: str):
    """Record that the bank shows nothing new for this account."""
    with _get_db() as db:
        if not db.get_account(account_id):
            return JSONResponse({"error": "Account not found"}, status_code=404)
        db.mark_accounts_updated({account_id: date.max.isoformat()})
    return {"ok": True}


@app.get("/api/accounts")
def api_accounts():
    """Return accounts with their balances and the total per currency."""
    with _get_db() as db:
        balances = db.account_balances()
        accounts = [{**item, **balances[item["account_id"]]} for item in db.list_accounts()]
        totals: dict[str, Decimal] = {}
        for item in accounts:
            if not item["is_archived"]:
                totals[item["currency"]] = (
                    totals.get(item["currency"], Decimal(0)) + as_decimal(item["computed_balance"])
                )
        return {
            "accounts": [_translate_fields(item, "account_type_label") for item in accounts],
            "totals": {code: decimal_text(value, code) for code, value in sorted(totals.items())},
            "account_types": {key: translate_message(label) for key, label in ACCOUNT_TYPES.items()},
            "unassigned_count": db.count_unassigned_transactions(),
            "base_currency": _resolve_base_currency(load_settings(), db),
        }


_ACCOUNT_FIELDS = (
    "name", "account_type", "currency", "last_digits", "is_joint", "is_archived",
    "opening_balance", "bank_balance", "bank_balance_date", "logo",
)


def _ledger_result(result: dict[str, Any]) -> dict[str, Any] | JSONResponse:
    """Turn a rejected ledger operation into a readable client error."""
    if result.get("error"):
        return JSONResponse(
            {"error": result["error"]}, status_code=404 if result.get("not_found") else 400,
        )
    return {"ok": True, **result}


@app.post("/api/accounts")
def api_create_account(body: dict[str, Any]):
    """Create an account the user will import statements into."""
    fields = {key: body[key] for key in _ACCOUNT_FIELDS if key in body}
    with _get_db() as db:
        fields["currency"] = fields.get("currency") or _resolve_base_currency(load_settings(), db)
        result = db.create_account(fields)
        key = active_key(db)
    # Accounts created while importing, or before the page found a logo.
    if key and "logo" not in fields and not result.get("error"):
        account = result["account"]
        if logo := first_logo(key, account["name"]):
            with _get_db() as db:
                result = db.update_account(account["account_id"], {"logo": logo})
    return _ledger_result(result)


# ── API: Account logos ───────────────────────────────────────────


@app.get("/api/logos")
def api_logos():
    """List the pictures kept by this Spectra."""
    return {"logos": list_logos(load_settings().logos_dir)}


@app.post("/api/logos")
def api_save_logo(body: dict[str, Any]):
    """Keep an uploaded picture, to offer it for other accounts too."""
    try:
        return {"ok": True, "file": save_logo(load_settings().logos_dir, str(body.get("name") or ""), body.get("image"))}
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.get("/api/logos/{name}")
def api_logo_file(name: str):
    path = find_logo(load_settings().logos_dir, name)
    if path is None:
        return JSONResponse({"error": "Logo not found"}, status_code=404)
    return FileResponse(
        path, media_type=IMAGE_TYPES[path.suffix.lower()],
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-cache"},
    )


@app.delete("/api/logos/{name}")
def api_delete_logo(name: str):
    """Forget a picture; accounts using it keep their own copy."""
    path = find_logo(load_settings().logos_dir, name)
    if path is None:
        return JSONResponse({"error": "Logo not found"}, status_code=404)
    path.unlink(missing_ok=True)
    return {"ok": True}


def _ask_logo_dev(ask: Any) -> dict[str, Any] | JSONResponse:
    """Run a Logo.dev request, if the service is on."""
    with _get_db() as db:
        key = active_key(db)
    if not key:
        return JSONResponse({"error": "Turn on Logo.dev in Settings first."}, status_code=409)
    try:
        return ask(key)
    except LogoServiceError as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)


@app.post("/api/logo-search")
def api_search_logos(body: dict[str, Any]):
    """Look for companies by name on Logo.dev."""
    name = str(body.get("name") or "")[:60]
    if body.get("merchant") is True:
        name = merchant_terms(name) or name
    return _ask_logo_dev(lambda key: {"results": search_logos(key, name)})


@app.post("/api/logo-search/logo")
def api_fetch_logo(body: dict[str, Any]):
    """Download the logo of one of the companies found."""
    domain = str(body.get("domain") or "").lower()
    logo = _ask_logo_dev(lambda key: {"logo": fetch_logo(key, domain)})
    if isinstance(logo, dict) and not logo["logo"]:
        return JSONResponse({"error": "This logo is not available. Try another one."}, status_code=404)
    return logo


@app.put("/api/settings/logo-dev")
def api_set_logo_dev(body: dict[str, Any]):
    """Turn Logo.dev on or off; a new key is tried first, an empty one is deleted."""
    enabled = body.get("enabled") is True
    with _get_db() as db:
        saved = str(db.get_app_setting(KEY_SETTING, "") or "")
    key = str(body["key"] or "").strip() if "key" in body else saved
    if enabled:
        if not valid_key(key):
            return JSONResponse({"error": "Enter the secret key of Logo.dev, which starts with sk_."}, status_code=400)
        if key != saved:
            try:
                search_logos(key, "Visa")
            except LogoServiceError as exc:
                return JSONResponse({"error": str(exc)}, status_code=400)
    with _get_db() as db:
        db.set_app_setting(KEY_SETTING, key)
        db.set_app_setting(ENABLED_SETTING, "1" if enabled else "")
    merchant_logo_finder.forget_failure()
    return {"ok": True, "enabled": enabled, "has_key": bool(key)}


# ── API: Merchant logos ──────────────────────────────────────────


@app.put("/api/settings/merchant-logos")
def api_set_merchant_logos(body: dict[str, Any]):
    """Turn merchant logos on or off, and limit the pictures downloaded each month."""
    copies = body.get("copies")
    if "copies" in body and (isinstance(copies, bool) or copies not in COPY_CHOICES):
        return JSONResponse({"error": "Choose one of the listed values."}, status_code=400)
    with _get_db() as db:
        if body.get("enabled") is True and not active_key(db):
            return JSONResponse({"error": "Turn on Logo.dev in Settings first."}, status_code=409)
        if "enabled" in body:
            db.set_app_setting(MERCHANTS_SETTING, "1" if body["enabled"] is True else "")
        if "copies" in body:
            db.set_app_setting(COPIES_SETTING, str(copies))
        return {"ok": True, "enabled": bool(merchants_key(db)), "copies": monthly_copies(db)}


@app.get("/api/merchant-logos")
def api_merchant_logos():
    """The picture of each known merchant; missing ones are searched in the background."""
    with _get_db() as db:
        if not merchants_key(db):
            return {"logos": {}, "pending": False}
        pending = merchant_logo_finder.start_if_needed(db)
        return {"logos": db.merchant_logos(), "pending": pending}


@app.get("/api/merchant-logos/picture")
def api_merchant_picture(name: str = Query("")):
    with _get_db() as db:
        picture = db.merchant_picture(name)
    if not picture:
        return JSONResponse({"error": "Logo not found"}, status_code=404)
    # The address changes with the picture.
    return Response(png_bytes(picture), media_type="image/png", headers={
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=604800",
    })


@app.put("/api/merchant-logos")
def api_choose_merchant_logo(body: dict[str, Any]):
    """Keep the logo chosen for a merchant: a company, an own picture, or neither for the initials."""
    name, domain = str(body.get("name") or ""), str(body.get("domain") or "").lower()
    preview = str(body.get("preview") or "")
    if not name or len(name) > 300 or (domain and not valid_preview(domain, preview)):
        return JSONResponse({"error": "This logo is not available. Try another one."}, status_code=400)
    try:
        with _get_db() as db:
            db.save_merchant_logo(
                name, domain=domain, preview=preview if domain else "",
                logo="" if domain else body.get("logo") or "", chosen=True,
            )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return {"ok": True}


@app.patch("/api/accounts/{account_id}")
def api_update_account(account_id: str, body: dict[str, Any]):
    """Rename, reclassify, or archive an account."""
    fields = {key: body[key] for key in _ACCOUNT_FIELDS if key in body}
    with _get_db() as db:
        return _ledger_result(db.update_account(account_id, fields))


@app.delete("/api/accounts/{account_id}")
def api_delete_account(account_id: str):
    """Delete an account that has no transactions."""
    with _get_db() as db:
        return _ledger_result(db.delete_account(account_id))


@app.post("/api/accounts/{account_id}/align-balance")
def api_align_account_balance(account_id: str):
    """Adjust the opening balance to match the balance reported by the bank."""
    with _get_db() as db:
        return _ledger_result(db.align_opening_balance(account_id))


@app.post("/api/accounts/{account_id}/receive")
def api_move_account_transactions(account_id: str, body: dict[str, Any]):
    """Move all transactions of another account, or the unassigned ones, here."""
    with _get_db() as db:
        return _ledger_result(
            db.move_account_transactions(str(body.get("from_account_id") or ""), account_id)
        )


@app.get("/api/accounts/{account_id}/contributions")
def api_account_contributions(account_id: str):
    """Return what each person paid into an account, per financial cycle."""
    with _get_db() as db:
        data = db.account_movements(account_id)
        cycle_rule = _load_app_preferences(db)["cycle_rule"]
    if data.get("error"):
        return _ledger_result(data)

    currency = data["account"]["currency"]
    member_ids = [member["id"] for member in data["members"]]
    current = cycle_start_for(date.today(), cycle_rule)

    def empty() -> dict[Any, Decimal]:
        return {key: Decimal(0) for key in (*member_ids, "other", "spent")}

    periods = {current: empty()}
    totals = empty()
    for row in data["movements"]:
        amount = as_decimal(row["amount"])
        if amount > 0:
            # A refund or interest belongs to nobody.
            key = row["contributor_id"] or "other"
        elif row["excluded_from_spend"]:
            continue
        else:
            key, amount = "spent", -amount
        bucket = periods.setdefault(cycle_start_for(parse_iso_date(row["date"]), cycle_rule), empty())
        bucket[key] += amount
        totals[key] += amount

    def wire(values: dict[Any, Decimal]) -> dict[str, Any]:
        return {
            "members": {str(key): decimal_text(values[key], currency) for key in member_ids},
            "other": decimal_text(values["other"], currency),
            "spent": decimal_text(values["spent"], currency),
        }

    return {
        "currency": currency,
        "members": data["members"],
        "periods": [
            {
                "label": _cycle_label(start, next_cycle_start(start, cycle_rule)),
                "is_current": start == current, **wire(periods[start]),
            }
            for start in sorted(periods, reverse=True)[:12]
        ],
        "totals": wire(totals),
        "payments": [row for row in data["movements"] if as_decimal(row["amount"]) > 0][:50],
    }


@app.post("/api/accounts/{account_id}/members")
def api_add_account_member(account_id: str, body: dict[str, Any]):
    """Add a person who pays into a joint account."""
    fields = {key: body[key] for key in ("name", "match_text", "expected") if key in body}
    with _get_db() as db:
        return _ledger_result(db.save_member(account_id, fields))


@app.patch("/api/accounts/{account_id}/members/{member_id}")
def api_update_account_member(account_id: str, member_id: int, body: dict[str, Any]):
    """Change a person's name, matching text, or expected amount."""
    fields = {key: body[key] for key in ("name", "match_text", "expected") if key in body}
    with _get_db() as db:
        return _ledger_result(db.save_member(account_id, fields, member_id))


@app.delete("/api/accounts/{account_id}/members/{member_id}")
def api_delete_account_member(account_id: str, member_id: int):
    """Remove a person; their payments become unassigned."""
    with _get_db() as db:
        return _ledger_result(db.delete_member(account_id, member_id))


@app.post("/api/transactions/{tx_id}/contributor")
def api_set_contributor(tx_id: str, body: dict[str, Any]):
    """Say who made a payment: a member id, 0 for nobody, or null for automatic."""
    member_id = body.get("member_id")
    if member_id is not None and (isinstance(member_id, bool) or not isinstance(member_id, int)):
        return JSONResponse({"error": "member_id must be a number or null"}, status_code=400)
    with _get_db() as db:
        return _ledger_result(db.set_contributor(tx_id, member_id))


@app.get("/api/imports")
def api_imports():
    """Return recent imports that can still be undone."""
    with _get_db() as db:
        return {"imports": db.list_imports()}


@app.delete("/api/imports/{import_id}")
def api_undo_import(import_id: str):
    """Remove every transaction saved by one import."""
    with _get_db() as db:
        return _ledger_result(db.undo_import(import_id))


@app.get("/api/categories/options")
def api_categories_options():
    """Return all categories."""
    with _get_db() as db:
        known_cats = db.list_known_categories()
    other_cats = [row[1] for row in build_seed_data()]
    return {"categories": sorted(set(known_cats + other_cats))}

# ── API: Settings ────────────────────────────────────────────────


@app.get("/api/settings")
def api_settings():
    """Return current config for the settings page."""
    settings = load_settings()
    with _get_db() as db:
        preferences = _load_app_preferences(db)
        effective_currency = _resolve_base_currency(settings, db)
        setup_status = _build_setup_status(settings, db)
        ledger_summary = db.read_model("setup_summary")
        tx_count = ledger_summary["transaction_count"]
        legacy_currency_count = ledger_summary["legacy_currency_count"]
        merchant_count = ledger_summary["merchant_count"]
        feedback_count = ledger_summary["feedback_count"]
        active_rule_count = ledger_summary["active_rule_count"]
        cats = ledger_summary["categories"]
    return {
        "currency": effective_currency,
        "tx_count": tx_count,
        "legacy_currency_count": legacy_currency_count,
        "merchant_count": merchant_count,
        "feedback_count": feedback_count,
        "active_rule_count": active_rule_count,
        "category_count": len(cats),
        "sheets_connected": setup_status["google_sheets_configured"],
        **preferences,
        **setup_status,
        "setup_status": setup_status,
        "current_cycle": _build_cycle_payload(preferences["cycle_rule"]),
    }


@app.get("/api/settings/legacy-currency")
def api_legacy_currency_review(
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
):
    """List old transactions whose denomination needs explicit confirmation."""
    with _get_db() as db:
        return db.list_legacy_unknown_currency(page=page, per_page=per_page)


@app.patch("/api/settings/legacy-currency")
def api_confirm_legacy_currency(body: dict[str, Any]):
    """Record user-confirmed currencies for legacy rows without changing amounts."""
    items = body.get("items")
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        return JSONResponse({"error": "items must be a list of {id, currency} values"}, status_code=400)

    def persist() -> int:
        settings = load_settings()
        with Ledger(settings) as db:
            return db.confirm_legacy_currencies(items)

    try:
        confirmed = persist()
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return {"ok": True, "confirmed": confirmed}


@app.patch("/api/settings/preferences")
def api_update_preferences(body: dict[str, Any]):
    """Save dashboard-local preferences such as theme and cycle start day."""
    updates: dict[str, str] = {}

    if "theme_preference" in body:
        theme_preference = str(body.get("theme_preference", "")).strip().lower()
        if theme_preference not in _VALID_THEME_PREFERENCES:
            return JSONResponse(
                {"error": "theme_preference must be one of auto, light, dark"},
                status_code=400,
            )
        updates[_THEME_SETTING_KEY] = theme_preference

    if "language" in body:
        if body["language"] not in _VALID_LANGUAGES:
            return JSONResponse(
                {"error": f"language must be one of {', '.join(sorted(_VALID_LANGUAGES))}"}, status_code=400,
            )
        updates[_LANGUAGE_SETTING_KEY] = body["language"]

    if TIMEZONE_SETTING in body:
        if body[TIMEZONE_SETTING] != "" and body[TIMEZONE_SETTING] not in timezones():
            return JSONResponse({"error": "Unknown time zone"}, status_code=400)
        updates[TIMEZONE_SETTING] = body[TIMEZONE_SETTING]

    if "account_reminder_days" in body:
        reminder_days = body["account_reminder_days"]
        if isinstance(reminder_days, bool) or reminder_days not in _VALID_REMINDER_DAYS:
            return JSONResponse(
                {"error": f"account_reminder_days must be one of {sorted(_VALID_REMINDER_DAYS)}"},
                status_code=400,
            )
        updates[_REMINDER_SETTING_KEY] = str(reminder_days)

    if DATE_SETTING in body:
        if body[DATE_SETTING] not in DATE_FIELDS:
            return JSONResponse(
                {"error": f"{DATE_SETTING} must be one of {', '.join(DATE_FIELDS)}"}, status_code=400,
            )
        updates[DATE_SETTING] = body[DATE_SETTING]

    for key, valid in ((EVERY_DAYS_SETTING, VALID_EVERY_DAYS), (KEEP_SETTING, VALID_KEEP)):
        if key in body:
            if isinstance(body[key], bool) or body[key] not in valid:
                return JSONResponse({"error": f"{key} must be one of {list(valid)}"}, status_code=400)
            updates[key] = str(int(body[key]))

    if "base_currency" in body:
        base_currency = _normalize_currency_code(body.get("base_currency"))
        if not base_currency:
            return JSONResponse(
                {"error": "base_currency must be a valid 3-letter ISO code (e.g. EUR, USD, GBP)"},
                status_code=400,
            )
        updates[_BASE_CURRENCY_SETTING_KEY] = base_currency

    with _get_db() as db:
        raw_pay_day = body.get("pay_day", body.get("cycle_start_day"))
        raw_cycle_mode = body.get("cycle_mode")
        if raw_cycle_mode is not None or raw_pay_day is not None:
            current_preferences = _load_app_preferences(db)

            if raw_cycle_mode is None:
                cycle_mode = CYCLE_MODE_FIXED
            else:
                cycle_mode = str(raw_cycle_mode or "").strip().lower()
                if cycle_mode not in VALID_CYCLE_MODES:
                    return JSONResponse(
                        {"error": f"cycle_mode must be one of {', '.join(sorted(VALID_CYCLE_MODES))}"},
                        status_code=400,
                    )

            fixed_cycle_start_day = current_preferences["fixed_cycle_start_day"] or DEFAULT_CYCLE_START_DAY
            if raw_pay_day is not None:
                try:
                    fixed_cycle_start_day = normalize_cycle_start_day(int(raw_pay_day))
                except (TypeError, ValueError):
                    return JSONResponse(
                        {"error": f"pay_day must be an integer between 1 and {MAX_CYCLE_START_DAY}"},
                        status_code=400,
                    )
            elif cycle_mode == CYCLE_MODE_FIXED and current_preferences["cycle_mode"] != CYCLE_MODE_FIXED:
                fixed_cycle_start_day = DEFAULT_CYCLE_START_DAY

            updates[_CYCLE_RULE_SETTING_KEY] = serialize_cycle_rule(cycle_mode, fixed_cycle_start_day)

        if not updates:
            return JSONResponse({"error": "No supported preference fields provided"}, status_code=400)

        for key, value in updates.items():
            db.set_app_setting(key, value)
        preferences = _load_app_preferences(db)
        settings = load_settings()
        effective_currency = _resolve_base_currency(settings, db)
        setup_status = _build_setup_status(settings, db)
    return {
        "ok": True,
        **preferences,
        "currency": effective_currency,
        **setup_status,
        "setup_status": setup_status,
        "current_cycle": _build_cycle_payload(preferences["cycle_rule"]),
    }


@app.get("/api/settings/column-labels")
def api_get_column_labels():
    """Return the column names recognized in statements, by field."""
    with _get_db() as db:
        return {"labels": db.list_column_labels()}


def _change_column_labels(change: str, body: dict[str, Any]):
    with _get_db() as db:
        return _ledger_result(
            db.change_column_labels(change, str(body.get("field") or ""), str(body.get("label") or ""))
        )


@app.post("/api/settings/column-labels")
def api_add_column_label(body: dict[str, Any]):
    return _change_column_labels("add", body)


@app.delete("/api/settings/column-labels")
def api_delete_column_label(body: dict[str, Any]):
    return _change_column_labels("delete", body)


@app.post("/api/settings/column-labels/learn")
def api_learn_column_labels(body: dict[str, Any]):
    """Remember the columns chosen while importing a statement."""
    choices = body.get("columns")
    if not isinstance(choices, dict) or not all(isinstance(field, str) for field in choices.values()):
        return JSONResponse({"error": "Invalid column selection"}, status_code=400)
    with _get_db() as db:
        return _ledger_result(db.change_column_labels("learn", choices))


@app.post("/api/settings/column-labels/reset")
def api_reset_column_labels():
    """Replace every column name with the ones shipped with Spectra."""
    with _get_db() as db:
        return {"ok": True, "labels": db.reset_column_labels()}


@app.get("/api/settings/rules")
def api_get_category_rules():
    """Return user-defined categorization rules."""
    with _get_db() as db:
        rules = db.get_category_rules()
    return {
        "rules": rules,
        "valid_rule_types": sorted(VALID_RULE_TYPES),
        "summary": {
            "total": len(rules),
            "active": sum(1 for rule in rules if rule.get("is_active", True)),
            "inactive": sum(1 for rule in rules if not rule.get("is_active", True)),
        },
    }


@app.post("/api/settings/rules")
def api_create_category_rule(body: dict[str, Any]):
    """Create a categorization rule (contains/regex => category)."""
    pattern = str(body.get("pattern") or "").strip()
    category = str(body.get("category") or "").strip()
    raw_rule_type = str(body.get("rule_type") or "contains")

    if not pattern:
        return JSONResponse({"error": "pattern is required"}, status_code=400)
    if not category:
        return JSONResponse({"error": "category is required"}, status_code=400)

    try:
        rule_type = normalize_rule_type(raw_rule_type)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    try:
        validate_pattern(rule_type, pattern)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    with _get_db() as db:
        rule = db.add_category_rule(rule_type=rule_type, pattern=pattern, category=category)

    return {"ok": True, "rule": rule}


@app.patch("/api/settings/rules/{rule_id}")
def api_update_category_rule(rule_id: int, body: dict[str, Any]):
    """Toggle or reorder a categorization rule."""
    move = str(body.get("move") or "").strip().lower()
    is_active = body.get("is_active") if "is_active" in body else None

    with _get_db() as db:
        try:
            if move:
                rules = db.move_category_rule(rule_id, move)
                rule = next((item for item in rules if int(item["id"]) == int(rule_id)), None)
            else:
                rule = db.update_category_rule(
                    rule_id,
                    is_active=_coerce_bool(is_active) if is_active is not None else None,
                )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except KeyError:
            return JSONResponse({"error": "Rule not found"}, status_code=404)

    if not rule:
        return JSONResponse({"error": "Rule not found"}, status_code=404)
    return {"ok": True, "rule": rule}


@app.post("/api/settings/rules/test")
def api_test_category_rule(body: dict[str, Any]):
    """Preview whether a rule would match sample text and historical rows."""
    pattern = str(body.get("pattern") or "").strip()
    sample_text = str(body.get("sample_text") or "").strip()

    if not pattern:
        return JSONResponse({"error": "pattern is required"}, status_code=400)

    try:
        rule_type = normalize_rule_type(str(body.get("rule_type") or "contains"))
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    try:
        validate_pattern(rule_type, pattern)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    with _get_db() as db:
        preview = _simulate_rule_impact(
            db,
            rule_type=rule_type,
            pattern=pattern,
            sample_text=sample_text,
        )

    return {"ok": True, **preview}


@app.delete("/api/settings/rules/{rule_id}")
def api_delete_category_rule(rule_id: int):
    """Delete a categorization rule by ID."""
    with _get_db() as db:
        deleted = db.delete_category_rule(rule_id)
    if not deleted:
        return JSONResponse({"error": "Rule not found"}, status_code=404)
    return {"ok": True, "id": rule_id}


@app.get("/api/settings/learning")
def api_learning_summary():
    """Return recent learning events and summary counters."""
    with _get_db() as db:
        events = db.get_recent_learning_feedback(limit=40)
        summary = db.read_model("learning_summary")

    return {
        "events": events,
        "summary": {
            "feedback_count": summary["feedback_count"],
            "override_count": summary["override_count"],
            "uncategorized_count": summary["uncategorized_count"],
            "learned_future_count": summary["learned_future_count"],
        },
    }


@app.post("/api/settings/learning/reapply")
def api_reapply_learning():
    """Re-run deterministic learning on historical transactions."""
    with _get_db() as db:
        result = db.reapply_learning_to_history()
    return {"ok": True, **result}


@app.post("/api/settings/reset-db")
def api_reset_db(body: dict[str, Any]):
    """Reset local SQLite data after explicit confirmation."""
    if body.get("confirm") != "RESET":
        return JSONResponse(
            {"ok": False, "error": "Confirmation token missing"},
            status_code=400,
        )

    if auto_backup.run(load_settings())["error"]:
        return JSONResponse({"ok": False, "error": FIRST_BACKUP_ERROR}, status_code=500)
    with _get_db() as db:
        deleted = db.reset_all_data()

    logger.warning("Local DB reset requested from settings page: %s", deleted)
    return {
        "ok": True,
        "message": translate_message("Local database reset completed"),
        "deleted": deleted,
    }


# ── API: Upload & Process ────────────────────────────────────────


@app.post("/api/upload/inspect")
async def api_inspect_upload(file: UploadFile = File(...), columns: str = Form("")):
    """Report the columns and accounts of a statement before importing it."""
    settings = load_settings()
    content = await file.read(settings.max_upload_bytes + 1)

    def resolve_currency() -> str:
        with Ledger(settings) as ledger:
            return _resolve_base_currency(settings, ledger)

    currency = await run_in_threadpool(resolve_currency)
    return await importer.inspect_statement(settings, file.filename or "upload.csv", content, currency, columns)


@app.post("/api/upload")
async def api_upload(
    file: UploadFile = File(...),
    account_id: str = Form(""),
    account_map: str = Form(""),
):
    """Validate the upload, then stream the progress of its preparation."""
    settings = load_settings()
    filename = file.filename or "upload.csv"
    content = await file.read(settings.max_upload_bytes + 1)
    importer.validate_file(filename, content, settings.max_upload_bytes)

    def resolve_currency() -> tuple[str, bool]:
        with Ledger(settings) as ledger:
            status = _build_setup_status(settings, ledger)
            return _resolve_base_currency(settings, ledger), bool(status["requires_base_currency_setup"])

    base_currency, needs_setup = await run_in_threadpool(resolve_currency)
    if needs_setup:
        return _base_currency_setup_response(include_ok=False)
    review = importer.start_review(
        settings, filename, content, base_currency, account_id=account_id, account_map=account_map,
    )

    async def events():
        async for event in review.events:
            yield _format_event(event)

    return StreamingResponse(events(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "X-Accel-Buffering": "no",
    }, background=BackgroundTask(review.release))


def _format_event(event: dict[str, Any]) -> str:
    """One server-sent event, with its progress text in the user's language."""
    return f"data: {json.dumps(_translate_fields(event, 'step', 'message'))}\n\n"


def _confirm_import_payload(
    settings: Settings,
    payloads: list[dict[str, Any]],
    job_id: str | None = None,
) -> dict[str, Any] | JSONResponse:
    """Save a reviewed import and explain what stopped it."""
    try:
        with Ledger(settings) as ledger:
            setup = _build_setup_status(settings, ledger)
        if setup["requires_base_currency_setup"]:
            return _base_currency_setup_response(include_ok=True)
        if job_id:
            result = importer.confirm_import(settings, job_id, payloads)
        else:
            result = importer.confirm_without_draft(settings, payloads)
        return _translate_fields(result, "message")
    except (ServiceUnavailable, sqlite3.OperationalError):
        return JSONResponse(
            {"ok": False, "message": "The database is unavailable. Retry without changing this review.", "retryable": True},
            status_code=503,
        )
    except ImportRejected as exc:
        return JSONResponse({"ok": False, "message": str(exc), "retryable": False}, status_code=exc.status_code)


@app.post("/api/confirm")
async def api_confirm(request: Request):
    """Confirm and atomically save reviewed transactions off the event loop."""
    import asyncio

    # Browsers may send other content types cross-site without a preflight.
    content_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if content_type != "application/json":
        return JSONResponse({"error": "Content-Type must be application/json"}, status_code=415)
    body = await request.json()
    transactions = body.get("transactions", [])
    if not isinstance(transactions, list) or not transactions:
        return JSONResponse({"ok": False, "message": "No transactions to save"})
    if any(not isinstance(item, dict) for item in transactions):
        return JSONResponse({"error": "transactions must be a list of transaction objects"}, status_code=400)

    settings = load_settings()
    job_id = str(body.get("job_id", "") or "").strip() or None
    if job_id:
        return await asyncio.to_thread(_confirm_import_payload, settings, transactions, job_id)
    return await asyncio.to_thread(_confirm_import_payload, settings, transactions)


@app.get("/budget", response_class=HTMLResponse)
def page_budget(request: Request):
    if (redirect := _setup_redirect_if_needed(request)):
        return redirect
    return templates.TemplateResponse(request, "budget.html", _template_context(request))


@app.get("/trends", response_class=HTMLResponse)
def page_trends(request: Request):
    if (redirect := _setup_redirect_if_needed(request)):
        return redirect
    return templates.TemplateResponse(request, "trends.html", _template_context(request))


# ── API: Budget ──────────────────────────────────────────────────


@app.get("/api/budget")
def api_budget(account_id: str = Query("")):
    """Return per-category budget status for the current month."""
    preferences = _load_app_preferences()
    current_cycle = _build_cycle_payload(preferences["cycle_rule"])

    with _get_db() as db:
        base_currency = _resolve_base_currency(load_settings(), db)
        # All expense rows for the current financial cycle
        rows = db.read_model(
            "budget_expense_rows", start=current_cycle["start"],
            end=current_cycle["end"], currency=base_currency, account_id=account_id,
        )
        spent_totals: dict[str, Decimal] = {}
        for category, amount_text, legacy_amount in rows:
            spent_totals[category] = spent_totals.get(category, Decimal(0)) + abs(
                as_decimal(amount_text if amount_text is not None else legacy_amount)
            )
        non_base_currency_count = int(db.read_model(
            "currency_count", start=current_cycle["start"], end=current_cycle["end"],
            currency=base_currency, account_id=account_id,
        ))

        limits = db.get_budget_limits(base_currency)
        exact_limits = db.get_budget_limits_exact(base_currency)
        non_base_budget_count = db.count_non_base_budget_limits(base_currency)

        # All-time categories so we can show unspent ones too
        all_cats = db.read_model("budget_categories", currency=base_currency, account_id=account_id)

    spent_by_cat: dict[str, Decimal] = spent_totals
    categories = sorted(set(all_cats) | set(limits.keys()))

    items = []
    for cat in categories:
        spent_decimal = quantize_money(spent_by_cat.get(cat, Decimal(0)), base_currency)
        spent = float(spent_decimal)
        limit_decimal = exact_limits.get(cat)
        limit = float(limit_decimal) if limit_decimal is not None else None
        if limit_decimal is not None and limit_decimal > 0:
            pct = round(float(spent_decimal / limit_decimal * 100), 1)
            if pct >= 100:
                status = "red"
            elif pct >= 80:
                status = "yellow"
            else:
                status = "green"
        else:
            pct = None
            status = "none"

        items.append({
            "category": cat,
            "spent": spent,
            "limit": limit,
            "pct": pct,
            "status": status,
        })

    # Sort: over-budget first, then by spent desc
    items.sort(key=lambda x: (x["status"] != "red", x["status"] != "yellow", -x["spent"]))

    on_track = sum(1 for i in items if i["status"] == "green")
    over = sum(1 for i in items if i["status"] == "red")
    no_limit = sum(1 for i in items if i["status"] == "none")

    return {
        "current_cycle": current_cycle,
        "base_currency": base_currency,
        "non_base_currency_count": non_base_currency_count,
        "non_base_budget_count": non_base_budget_count,
        "items": items,
        "summary": {"on_track": on_track, "over": over, "no_limit": no_limit},
    }


@app.patch("/api/budget/{category}")
def api_update_budget(category: str, body: dict[str, Any]):
    """Save or update a monthly budget limit for a category."""
    limit = body.get("limit")
    try:
        exact_limit = as_decimal(limit)
    except ValueError:
        return JSONResponse({"error": "limit must be a valid monetary amount"}, status_code=400)
    if exact_limit < 0:
        return JSONResponse({"error": "limit must be a non-negative number"}, status_code=400)

    with _get_db() as db:
        currency = _resolve_base_currency(load_settings(), db)
        db.save_budget_limit(category, exact_limit, currency=currency)

    return {
        "ok": True,
        "category": category,
        "currency": currency,
        "limit": float(quantize_money(exact_limit, currency)),
    }


# ── API: Trends ──────────────────────────────────────────────────


@app.get("/api/trends")
def api_trends(account_id: str = Query("")):
    """Return year-over-year financial data for the Trends page."""
    from collections import defaultdict

    preferences = _load_app_preferences()
    cycle_rule = preferences["cycle_rule"]

    with _get_db() as db:
        base_currency = _resolve_base_currency(load_settings(), db)
        rows = db.read_model("trend_rows", currency=base_currency, account_id=account_id)
        non_base_currency_count = int(db.read_model(
            "all_time_currency_count", currency=base_currency, account_id=account_id,
        ))

    if not rows:
        return {
            "years": [], "by_year": {}, "period_series": [],
            "base_currency": base_currency,
            "non_base_currency_count": non_base_currency_count,
            **preferences,
        }

    # Aggregate by year and month
    by_year: dict[str, dict] = {}
    monthly_income: dict[str, Decimal] = defaultdict(Decimal)
    monthly_expense: dict[str, Decimal] = defaultdict(Decimal)
    cat_by_year: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))

    for date_str, amount_text, category in rows:
        amount = as_decimal(amount_text)
        tx_date = parse_iso_date(date_str)
        cycle_start = cycle_start_for(tx_date, cycle_rule)
        year = str(cycle_start.year)
        month = cycle_start.isoformat()

        if year not in by_year:
            by_year[year] = {"income": Decimal(0), "expenses": Decimal(0)}

        if amount > 0:
            by_year[year]["income"] += amount
            monthly_income[month] += amount
        else:
            by_year[year]["expenses"] += abs(amount)
            monthly_expense[month] += abs(amount)
            if category != "Uncategorized":
                cat_by_year[year][category] += abs(amount)

    # Compute net flow and savings rate per year
    years = sorted(by_year.keys())
    year_stats = {}
    for y in years:
        inc_decimal = quantize_money(by_year[y]["income"], base_currency)
        exp_decimal = quantize_money(by_year[y]["expenses"], base_currency)
        net_decimal = quantize_money(inc_decimal - exp_decimal, base_currency)
        inc = float(inc_decimal)
        exp = float(exp_decimal)
        net = float(net_decimal)
        savings_rate = round(float(net_decimal / inc_decimal * 100), 1) if inc_decimal > 0 else 0.0
        year_stats[y] = {
            "income": inc,
            "expenses": exp,
            "net": net,
            "savings_rate": savings_rate,
            "by_category": {k: float(quantize_money(v, base_currency)) for k, v in sorted(
                cat_by_year[y].items(), key=lambda x: -x[1]
            )[:8]},  # top 8 categories
        }

    # Build monthly series for charts (all years combined, keyed by YYYY-MM)
    all_months = sorted(set(monthly_income) | set(monthly_expense))
    monthly_series = [
        {
            "period_start": m,
            "period_end": next_cycle_start(parse_iso_date(m), cycle_rule).isoformat(),
            "income": float(quantize_money(monthly_income.get(m, Decimal(0)), base_currency)),
            "expenses": float(quantize_money(monthly_expense.get(m, Decimal(0)), base_currency)),
        }
        for m in all_months
    ]

    return {
        "years": years,
        "by_year": year_stats,
        "period_series": monthly_series,
        "base_currency": base_currency,
        "non_base_currency_count": non_base_currency_count,
        **preferences,
    }


@app.get("/api/subscriptions")
def api_subscriptions(account_id: str = Query("")):
    """Return recurring subscriptions with monthly and annual projections."""
    from collections import defaultdict
    from datetime import date, timedelta
    from statistics import median

    preferences = _load_app_preferences()
    cycle_start, cycle_end = cycle_window_for(date.today(), preferences["cycle_rule"])

    with _get_db() as db:
        base_currency = _resolve_base_currency(load_settings(), db)
        rows = db.read_model("subscription_rows", currency=base_currency, account_id=account_id)
        non_base_currency_count = int(db.read_model(
            "all_time_currency_count", currency=base_currency, account_id=account_id,
        ))

    buckets: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "name": "",
            "dates": [],
            "amounts": [],
            "in_cycle": Decimal(0),
            "last_date": "",
            "category": "Digital Subscriptions",
        }
    )

    for date_str, clean_name, amount_text, category, original_description in rows:
        amount = as_decimal(amount_text)
        if amount >= 0:
            continue

        recurring_kind = detect_recurring_kind(clean_name, original_description, float(amount))
        if recurring_kind != "Subscription" and category != "Digital Subscriptions":
            continue

        tx_date = parse_iso_date(date_str)
        bucket = buckets[clean_name]
        bucket["name"] = clean_name
        bucket["category"] = category or "Digital Subscriptions"
        bucket["dates"].append(tx_date)
        bucket["amounts"].append(abs(amount))
        if cycle_start <= tx_date < cycle_end:
            bucket["in_cycle"] += abs(amount)
        if date_str > bucket["last_date"]:
            bucket["last_date"] = date_str

    items: list[dict[str, Any]] = []
    monthly_total = Decimal(0)
    price_change_count = 0

    for merchant, bucket in buckets.items():
        dates = sorted(set(bucket["dates"]))
        amounts = bucket["amounts"]
        if not amounts:
            continue

        avg_amount = sum(amounts, Decimal(0)) / Decimal(len(amounts))
        intervals = [
            (dates[i] - dates[i - 1]).days
            for i in range(1, len(dates))
            if (dates[i] - dates[i - 1]).days > 0
        ]
        cadence_days = int(round(median(intervals))) if intervals else 30
        cadence_days = max(cadence_days, 1)

        monthly_estimate = avg_amount * (Decimal("30.4375") / Decimal(cadence_days))
        annual_projection = monthly_estimate * 12
        monthly_total += monthly_estimate

        last_date = parse_iso_date(bucket["last_date"]) if bucket["last_date"] else dates[-1]
        next_charge = last_date + timedelta(days=cadence_days)
        previous_amounts = amounts[:-1]
        baseline_amount = median(previous_amounts) if previous_amounts else amounts[-1]
        change_amount = quantize_money(amounts[-1] - baseline_amount, base_currency)
        change_pct = round(float(change_amount / baseline_amount * 100), 1) if baseline_amount else 0.0
        price_change_direction = ""
        if previous_amounts and abs(change_amount) >= max(Decimal(1), baseline_amount * Decimal("0.08")):
            price_change_direction = "up" if change_amount > 0 else "down"
            price_change_count += 1

        items.append(
            {
                "merchant": merchant,
                "category": bucket["category"],
                "last_amount": float(quantize_money(amounts[-1], base_currency)),
                "average_amount": float(quantize_money(avg_amount, base_currency)),
                "cadence_days": cadence_days,
                "last_charge_date": last_date.isoformat(),
                "next_estimated_date": next_charge.isoformat(),
                "monthly_estimate": float(quantize_money(monthly_estimate, base_currency)),
                "annual_projection": float(quantize_money(annual_projection, base_currency)),
                "in_current_cycle": float(quantize_money(bucket["in_cycle"], base_currency)),
                "payments_count": len(amounts),
                "price_change_direction": price_change_direction,
                "change_amount": float(change_amount),
                "change_pct": change_pct,
            }
        )

    items.sort(key=lambda row: row["monthly_estimate"], reverse=True)
    current_cycle_total = sum(
        (bucket["in_cycle"] for bucket in buckets.values()), Decimal(0),
    )

    return {
        "items": items,
        "base_currency": base_currency,
        "non_base_currency_count": non_base_currency_count,
        "summary": {
            "active_count": len(items),
            "monthly_estimate": float(quantize_money(monthly_total, base_currency)),
            "annual_projection": float(quantize_money(monthly_total * 12, base_currency)),
            "in_current_cycle": float(quantize_money(current_cycle_total, base_currency)),
            "price_change_count": price_change_count,
        },
        "current_cycle": {
            "start": cycle_start.isoformat(),
            "end": cycle_end.isoformat(),
            "label": _cycle_label(cycle_start, cycle_end),
        },
    }


# ── Launch ───────────────────────────────────────────────────────


def serve(host: str = "127.0.0.1", port: int = 8080) -> None:
    """Launch the Spectra dashboard server."""
    import uvicorn
    print(f"\n  🌟 Spectra Dashboard running at http://{host}:{port}\n")
    uvicorn.run(app, host=host, port=port, log_level="warning")
