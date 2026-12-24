"""Interface languages: English in the code, other languages in ``locales/``.

A catalog has three parts. ``ui`` holds the texts marked with ``_`` or ``_js``
in the templates. ``messages`` holds texts sent by the services, matched as
whole sentences. ``categories`` and ``states`` hold stored values, which stay
in English in the database and are only shown translated.
"""

from __future__ import annotations

import json
import re
from contextvars import ContextVar
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

from jinja2 import Environment
from markupsafe import Markup, escape
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

SOURCE_LANGUAGE = "en"
LANGUAGES = {"en": "🇬🇧 English", "it": "🇮🇹 Italiano"}
AUTO_LANGUAGE = "auto"
_LOCALES = Path(__file__).parent / "locales"
_PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")
_ENGLISH_DAY_RE = re.compile(
    r"\b0?(\d{1,2}) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) (\d{4})\b"
)

_browser_language: ContextVar[str] = ContextVar("browser_language", default=SOURCE_LANGUAGE)
# Spectra is one process with one user, so the saved choice is shared.
_chosen_language = AUTO_LANGUAGE


def set_language(choice: str) -> None:
    """Use a saved preference; ``auto`` follows each browser."""
    global _chosen_language
    _chosen_language = choice if choice in LANGUAGES else AUTO_LANGUAGE


def current_language() -> str:
    return _browser_language.get() if _chosen_language == AUTO_LANGUAGE else _chosen_language


def preferred_language(accept_language: str) -> str:
    """Pick the supported language the browser ranks highest."""
    ranked: list[tuple[float, str]] = []
    for part in accept_language.split(","):
        name, _, quality = part.partition(";")
        try:
            weight = float(quality.strip().removeprefix("q=") or 1)
        except ValueError:
            continue
        code = name.strip().lower().partition("-")[0]
        if code in LANGUAGES and weight > 0:
            ranked.append((weight, code))
    return max(ranked, key=lambda item: item[0])[1] if ranked else SOURCE_LANGUAGE


@lru_cache
def load_catalog(language: str) -> dict[str, Any]:
    if language == SOURCE_LANGUAGE:
        return {"ui": {}, "messages": {}, "categories": {}, "states": {}, "months": {}}
    return json.loads((_LOCALES / f"{language}.json").read_text(encoding="utf-8"))


@lru_cache
def _message_patterns(language: str) -> list[tuple[re.Pattern[str], str]]:
    patterns = []
    for source, target in load_catalog(language)["messages"].items():
        if _PLACEHOLDER_RE.search(source):
            parts = _PLACEHOLDER_RE.split(source)
            expression = "".join(
                f"(?P<{part}>.+?)" if index % 2 else re.escape(part) for index, part in enumerate(parts)
            )
            patterns.append((re.compile(expression, re.DOTALL), target))
    return patterns


def translate_message(text: str) -> str:
    """Translate a sentence written by a service; unknown ones stay as they are."""
    language = current_language()
    catalog = load_catalog(language)
    if text in catalog["messages"]:
        return catalog["messages"][text]
    for pattern, target in _message_patterns(language):
        if match := pattern.fullmatch(text):
            values = match.groupdict()
            if "category" in values:
                values["category"] = catalog["categories"].get(values["category"], values["category"])
            return _PLACEHOLDER_RE.sub(lambda found: values[found[1]], target)
    return text


def translate_dates(text: str) -> str:
    """Translate the month names in a cycle label."""
    months = load_catalog(current_language())["months"]
    return _ENGLISH_DAY_RE.sub(lambda found: f"{found[1]} {months.get(found[2], found[2])} {found[3]}", text)


_CURRENCY_SYMBOLS = {"EUR": "€", "USD": "$", "GBP": "£", "JPY": "¥"}
# Shown next to the code in lists, where a symbol shared by two currencies is clear.
_LIST_SYMBOLS = {
    **_CURRENCY_SYMBOLS, "AUD": "A$", "BRL": "R$", "CAD": "C$", "CNY": "¥", "CZK": "Kč", "DKK": "kr", "HKD": "HK$",
    "HUF": "Ft", "IDR": "Rp", "ILS": "₪", "INR": "₹", "ISK": "kr", "KRW": "₩", "MXN": "MX$", "MYR": "RM", "NOK": "kr",
    "NZD": "NZ$", "PHP": "₱", "PLN": "zł", "RON": "lei", "SEK": "kr", "SGD": "S$", "THB": "฿", "TRY": "₺", "ZAR": "R",
}


def currency_label(code: str) -> str:
    """Name a currency in a list: its code, and its symbol when it has one."""
    symbol = _LIST_SYMBOLS.get(code)
    return f"{code} ({symbol})" if symbol else code


def format_money(amount: Decimal, currency: str) -> str:
    """Write an already rounded amount the way the pages do."""
    text = f"{abs(amount):,f}"
    sign = "-" if amount < 0 else ""
    symbol = _CURRENCY_SYMBOLS.get(currency, currency)
    if current_language() == "it":
        return f"{sign}{text.translate(str.maketrans(',.', '.,'))}\u00a0{symbol}"
    return f"{sign}{symbol}{text}" if symbol != currency else f"{sign}{currency}\u00a0{text}"


def _ui_text(text: str) -> str:
    return load_catalog(current_language())["ui"].get(text, text)


def html_text(text: str, /, **values: Any) -> Markup:
    """Template ``_``: a translated text for HTML.

    Values are inserted unescaped: they are fragments written in the template,
    such as ``${escapeHtml(name)}``, never data.
    """
    translated = str(escape(_ui_text(text)))
    return Markup(_PLACEHOLDER_RE.sub(lambda found: str(values[found[1]]), translated))


def js_text(text: str, /, **expressions: str) -> Markup:
    """Template ``_js``: a translated text as a JavaScript expression.

    Each value is a JavaScript expression evaluated in the browser.
    """
    translated = _ui_text(text)
    if not expressions:
        return Markup(_script_safe(json.dumps(translated)))
    pieces = _PLACEHOLDER_RE.split(translated)
    body = "".join(
        f"${{{expressions[piece]}}}" if index % 2
        else _script_safe(json.dumps(piece)[1:-1]).replace("`", "\\u0060").replace("$", "\\u0024")
        for index, piece in enumerate(pieces)
    )
    return Markup(f"`{body}`")


def _script_safe(literal: str) -> str:
    return (
        literal.replace("<", "\\u003c").replace(">", "\\u003e")
        .replace("&", "\\u0026").replace("'", "\\u0027")
    )


def category_labels() -> dict[str, str]:
    return load_catalog(current_language())["categories"]


def stored_value_labels() -> dict[str, str]:
    catalog = load_catalog(current_language())
    return {**catalog["states"], **catalog["categories"]}


def install_template_helpers(environment: Environment) -> None:
    environment.globals.update(
        currency_label=currency_label,
        _=html_text, _js=js_text, ui_language=current_language,
        ui_labels=stored_value_labels, category_labels=category_labels, ui_languages=LANGUAGES,
    )


class BrowserLanguageMiddleware:
    """Remember the language each browser asks for while serving its request."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            accepted = Headers(scope=scope).get("accept-language", "")
            _browser_language.set(preferred_language(accepted))
        await self.app(scope, receive, send)
