"""Universal CSV parser — reads bank export files from any institution."""

from __future__ import annotations

import csv
import io
import logging
import re
from dataclasses import dataclass, field as dataclass_field
from datetime import date as calendar_date
from pathlib import Path
from typing import Any

from spectra.column_labels import (
    COLUMN_FIELDS, IGNORED_FIELD, MAPPED_FIELDS, ColumnLabels, default_labels, is_learnable, normalize_label,
)
from spectra.money import decimal_text

logger = logging.getLogger("spectra.csv_parser")


_TIME_SUFFIX_RE = re.compile(r"[T ]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?\s*(?:Z|[+-]\d{2}:?\d{2})?$")
_NUMERIC_DATE_RE = re.compile(
    r"^\s*(?P<a>\d{1,4})[\/\-.](?P<b>\d{1,2})[\/\-.](?P<c>\d{1,4})\s*$"
)


@dataclass
class ParsedTransaction:
    """A single transaction parsed from a CSV row."""
    id: str         # hash of date+description+amount (for dedup)
    date: str       # YYYY-MM-DD
    amount: float   # negative = expense, positive = income
    currency: str
    raw_description: str
    amount_decimal: str = ""
    statement_category: str = ""
    original_amount: float | None = None
    original_currency: str | None = None
    counterpart: str = ""
    account_name: str = ""
    account_id: str = ""
    legacy_id: str = ""
    legacy_account_name: str = ""
    account_balance: float | None = None
    account_balance_date: str = ""
    source_id: str = ""             # stable id assigned by the bank, when present
    file_account_key: str = ""      # account identity found in the file
    prior_ids: list[str] = dataclass_field(default_factory=list)


def _normalize(s: str) -> str:
    """Lowercase, strip, remove extra spaces."""
    return re.sub(r"\s+", " ", s.strip().lower())


def _detect_delimiter(sample: str) -> str:
    """Detect CSV delimiter from a sample of the file."""
    counts = {
        ";": sample.count(";"),
        ",": sample.count(","),
        "\t": sample.count("\t"),
        "|": sample.count("|"),
    }
    return max(counts, key=lambda k: counts[k])


def _parse_amount(raw: str) -> float:
    """Parse an amount string handling Italian and English formats."""
    # Some banks write '-12,30 so that spreadsheets read the amount as text.
    cleaned = str(raw or "").strip().lstrip("'\u2019").strip()
    if not cleaned:
        raise ValueError(f"Cannot parse amount: {raw!r}")

    negative = False
    if cleaned.startswith("(") and cleaned.endswith(")"):
        negative = True
        cleaned = cleaned[1:-1]
    if cleaned.endswith("-"):
        negative = True
        cleaned = cleaned[:-1]
    if cleaned.startswith("-"):
        negative = True
    positive = cleaned.startswith("+")

    s = re.sub(r"(?i)\b(?:eur|usd|gbp|chf|cad|aud|jpy|sek|nok|dkk)\b", "", cleaned)
    s = re.sub(r"[€$£¥\s']", "", s)
    s = s.lstrip("+-")

    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        if re.search(r",\d{1,2}$", s):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "." in s:
        if not re.search(r"\.\d{1,2}$", s):
            s = s.replace(".", "")

    try:
        result = float(s)
        if negative:
            return -abs(result)
        if positive:
            return abs(result)
        return result
    except ValueError:
        raise ValueError(f"Cannot parse amount: {raw!r}")


def _infer_day_first_preference(raw_dates: list[str]) -> bool:
    """Prefer day-first dates unless the sample clearly points to month-first."""
    day_first_votes = 0
    month_first_votes = 0

    for raw in raw_dates:
        match = _NUMERIC_DATE_RE.match(_TIME_SUFFIX_RE.sub("", str(raw or "").strip()))
        if not match:
            continue
        a = int(match.group("a"))
        b = int(match.group("b"))
        c = int(match.group("c"))
        if a > 999:
            continue
        if a > 12 and b <= 12:
            day_first_votes += 1
        elif b > 12 and a <= 12:
            month_first_votes += 1
        elif c > 31:
            # Ambiguous date with trailing year: keep collecting, but default later.
            continue

    return month_first_votes < day_first_votes or month_first_votes == 0


def _parse_date(raw: str, prefer_day_first: bool = True) -> str:
    """Normalize date to YYYY-MM-DD from common formats."""
    from datetime import datetime

    s = _TIME_SUFFIX_RE.sub("", raw.strip())
    if re.fullmatch(r"\d{8}", s):
        dt = datetime.strptime(s, "%Y%m%d")
        if dt.year < 2000 or dt.year > 2100:
            raise ValueError(f"Cannot parse date: {raw!r}")
        return dt.strftime("%Y-%m-%d")

    match = _NUMERIC_DATE_RE.match(s)
    if match:
        a = int(match.group("a"))
        b = int(match.group("b"))
        c = int(match.group("c"))

        if a > 999:
            year, month, day = a, b, c
        else:
            year = c + 2000 if c < 100 else c
            if a > 12 and b <= 12:
                day, month = a, b
            elif b > 12 and a <= 12:
                month, day = a, b
            elif prefer_day_first:
                day, month = a, b
            else:
                month, day = a, b

        dt = calendar_date(year, month, day)
        if dt.year < 2000 or dt.year > 2100:
            raise ValueError(f"Cannot parse date: {raw!r}")
        return dt.isoformat()

    # Try strptime formats (ordered most-specific first)
    fmt_list = [
        ("%Y-%m-%d", True),   # ISO: 2026-02-22
        ("%d %m %Y", False),
    ]
    for fmt, _ in fmt_list:
        try:
            dt = datetime.strptime(s, fmt)
            # Sanity: reject obviously wrong years
            if dt.year < 2000 or dt.year > 2100:
                continue
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue

    raise ValueError(f"Cannot parse date: {raw!r}")


def _make_id(
    date: str,
    description: str,
    amount: float,
    *,
    account_name: str = "",
    currency: str = "EUR",
    occurrence: int = 0,
) -> str:
    """Build a stable account/currency scoped identity for a statement row.

    The first unscoped row keeps the historical ID format for compatibility.
    A per-fingerprint occurrence number distinguishes repeated identical
    postings within one statement and remains stable when that statement is
    re-imported in the same order.
    """
    import hashlib

    legacy_key = f"{date}|{description.strip().lower()}|{amount:.2f}"
    account_scope = re.sub(r"\s+", " ", str(account_name or "").strip().casefold())
    currency_code = str(currency or "EUR").strip().upper()
    key = legacy_key
    if account_scope:
        key += f"|account={account_scope}"
    if currency_code and currency_code != "EUR":
        from spectra.money import decimal_text
        key = f"{date}|{description.strip().lower()}|{decimal_text(amount, currency_code)}|currency={currency_code}"
        if account_scope:
            key += f"|account={account_scope}"
    if occurrence:
        key += f"|occurrence={occurrence}"
    return "CSV-" + hashlib.sha1(key.encode()).hexdigest()[:16]


class MissingColumnError(ValueError):
    """A statement lacks a required column."""

    def __init__(self, field: str, headers: list[str]) -> None:
        super().__init__(f"Cannot find {field} column in headers: {headers}")
        self.field = field
        self.headers = [header for header in headers if header.strip()]


# Beside a real description, these only name the kind of movement ("Pagamento POS").
_KIND_OF_MOVEMENT = frozenset({"causale", "operazione"})


def _by_priority(names: list[str], labels: ColumnLabels) -> list[int]:
    """Column positions, from the left, after those chosen by the user."""
    return sorted(
        range(len(names)), key=lambda index: (-labels.priority(names[index]), names[index] in _KIND_OF_MOVEMENT),
    )


def _exact_column(headers: list[str], field: str, labels: ColumnLabels) -> int | None:
    names = [normalize_label(header) for header in headers]
    return next((index for index in _by_priority(names, labels) if labels.exact_field(names[index]) == field), None)


def _map_columns(headers: list[str], labels: ColumnLabels | None = None) -> dict[str, int]:
    """Find the column of each field from the known labels.

    A header equal to a label is certain, so those are assigned first. The
    others only contain a label, such as "Importo (EUR)". With several dates,
    "date" is the preferred one.
    """
    labels = labels or default_labels()
    names = [normalize_label(header) for header in headers]
    mapping: dict[str, int] = {}
    exact = [labels.exact_field(name) for name in names]
    dates = labels.date_columns(names)
    if dates:
        mapping["date"] = dates[0]
    for index in _by_priority(names, labels):
        if exact[index] in MAPPED_FIELDS:
            mapping.setdefault(exact[index], index)

    for index, name in enumerate(names):
        # Another date column ("Value date") must not fall through to the
        # currency or amount labels.
        if exact[index] or labels.is_date(name):
            continue
        is_balance = labels.is_balance(name)
        for field in MAPPED_FIELDS:
            if is_balance and field in {"amount", "credit", "debit"}:
                continue
            if not labels.matches(field, name):
                continue
            if field not in mapping:
                mapping[field] = index
                break

    if "description" not in mapping and "detail" in mapping:
        mapping["description"] = mapping.pop("detail")
    return mapping


def _date_columns(headers: list[str], labels: ColumnLabels | None = None) -> list[int]:
    """Columns with the date of a row, the preferred one first."""
    return (labels or default_labels()).date_columns([normalize_label(header) for header in headers])


def _parse_row_date(row: list[str], columns: list[int], prefer_day_first: bool = True) -> str:
    """Read the first usable date of a row; empty when it has none."""
    error: ValueError | None = None
    for index in columns:
        raw = row[index].strip() if index < len(row) else ""
        if not raw:
            continue
        try:
            return _parse_date(raw, prefer_day_first=prefer_day_first)
        except ValueError as exc:
            error = error or exc
    if error:
        raise error
    return ""


def _row_width(col: dict[str, int], dates: list[int]) -> int:
    """How many cells a row needs; any of the dates is enough."""
    return max(min(dates), *(index for field, index in col.items() if field != "date")) + 1


def _currency_columns(headers: list[str], labels: ColumnLabels | None = None) -> list[int]:
    """Columns that may hold the currency; "Valuta" can also be the value date."""
    labels = labels or default_labels()
    names = [normalize_label(header) for header in headers]
    return [
        index for index in _by_priority(names, labels)
        if labels.exact_field(names[index]) == "currency"
        or (
            not labels.exact_field(names[index])
            and labels.matches("currency", names[index]) and not labels.is_date(names[index])
        )
    ]


def _has_statement_columns(col: dict[str, int]) -> bool:
    return "date" in col and "description" in col and not {"amount", "credit", "debit"}.isdisjoint(col)


def _locate_header_row(
    rows: list[list[str]], labels: ColumnLabels | None = None,
) -> tuple[int, list[str], list[list[str]], dict[str, int]]:
    """Find the most likely header row and return headers, data rows, and mapped columns."""
    # A complete header wins over earlier lines such as "Data export | Conto corrente".
    for i, row in enumerate(rows):
        col_candidate = _map_columns(row, labels)
        if _has_statement_columns(col_candidate):
            return i, row, rows[i + 1 :], col_candidate

    for i, row in enumerate(rows):
        col_candidate = _map_columns(row, labels)
        if "date" in col_candidate and (
            "description" in col_candidate
            or "amount" in col_candidate
            or "credit" in col_candidate
            or "debit" in col_candidate
        ):
            return i, row, rows[i + 1 :], col_candidate

    for i, row in enumerate(rows):
        if len([c for c in row if c.strip()]) >= 3:
            headers = row
            return i, headers, rows[i + 1 :], _map_columns(headers, labels)

    raise ValueError("The file is empty or does not contain a usable header row.")


def _column_uses(headers: list[str], labels: ColumnLabels) -> list[tuple[str, int | None]]:
    """The field of each column, and the column read before it when there is one."""
    names = [normalize_label(header) for header in headers]
    mapping = _map_columns(headers, labels)
    uses: list[tuple[str, int | None]] = [
        ("balance" if labels.is_balance(name) and labels.exact_field(name) in ("", "balance") else "", None)
        for name in names
    ]
    for field in ("state", "fee"):
        index = _exact_column(headers, field, labels)
        if index is not None:
            uses[index] = (field, None)
    currencies = _currency_columns(headers, labels)
    for index in currencies:
        uses[index] = ("currency", None if index == currencies[0] else currencies[0])
    for field, index in mapping.items():
        if field not in ("date", "currency"):
            replaced = mapping.get("amount") if field in ("credit", "debit") else None
            uses[index] = (field, replaced)
    dates = _date_columns(headers, labels)
    for index in dates:
        uses[index] = (labels.date_field(names[index]), None if index == dates[0] else dates[0])
    return uses


def _choices_to_learn(headers: list[str], labels: ColumnLabels, choices: dict[str, str]) -> dict[str, str]:
    """Keep only the choices that change how these headers are read."""
    names = [normalize_label(header) for header in headers]
    choices = {
        header: field for header, field in choices.items()
        if (field in COLUMN_FIELDS or not field) and header in headers
        and is_learnable(header) and names.count(normalize_label(header)) == 1
    }
    learn = {header: field for header, field in choices.items() if field}
    for header in list(learn):
        without = {other: field for other, field in learn.items() if other != header}
        if _column_uses(headers, labels.learning(without)) == _column_uses(headers, labels.learning(learn)):
            learn = without
    # A column replaced by another one is already unused: its name stays known.
    for header, field in choices.items():
        if not field and _column_uses(headers, labels.learning(learn))[headers.index(header)][0]:
            learn[header] = IGNORED_FIELD
    return learn


def choices_to_learn(rows: list[list[str]], labels: ColumnLabels, choices: dict[str, str]) -> dict[str, str]:
    """The names to remember for the columns the user changed in a statement."""
    if not rows or not choices:
        return {}
    return _choices_to_learn(_locate_header_row(rows, labels)[1], labels, choices)


def describe_columns(rows: list[list[str]], labels: ColumnLabels) -> list[dict[str, Any]]:
    """Show how each column of a statement is read, with a few of its values."""
    if not rows:
        return []
    _index, headers, data_rows, _columns = _locate_header_row(rows, labels)
    names = [normalize_label(header) for header in headers]
    columns = []
    for index, (field, replaced_by) in enumerate(_column_uses(headers, labels)):
        values: list[str] = []
        for row in data_rows:
            value = _clean_cell_text(row[index]) if index < len(row) else ""
            if value and value[:60] not in values:
                values.append(value[:60])
                if len(values) == 3:
                    break
        if headers[index].strip() or values:
            columns.append({
                "name": headers[index], "position": index + 1, "field": field, "samples": values,
                "replaced_by": headers[replaced_by] if replaced_by is not None else "",
                "editable": is_learnable(headers[index]) and names.count(names[index]) == 1,
            })
    return columns


def _clean_cell_text(value: str) -> str:
    return re.sub(r"\s*\n\s*", " | ", str(value or "").strip())


def _build_raw_description(primary_description: str, detail: str) -> str:
    primary = _clean_cell_text(primary_description)
    secondary = _clean_cell_text(detail)
    if secondary and secondary.lower() != primary.lower():
        return f"{primary} | {secondary}" if primary else secondary
    return primary


def _parse_row_amount(row: list[str], col: dict[str, int]) -> float:
    if "amount" in col:
        raw_amount = row[col["amount"]].strip()
        if not raw_amount:
            raise ValueError("Missing amount value")
        return _parse_amount(raw_amount)

    raw_credit = row[col["credit"]].strip() if "credit" in col else ""
    raw_debit = row[col["debit"]].strip() if "debit" in col else ""
    credit = _parse_amount(raw_credit) if raw_credit else 0.0
    debit = _parse_amount(raw_debit) if raw_debit else 0.0
    if not raw_credit and not raw_debit:
        raise ValueError("Missing split debit/credit values")
    return abs(credit) - abs(debit)


def _resolve_row_currency(row: list[str], columns: list[int], default_currency: str) -> str:
    for index in columns:
        value = row[index].strip().upper() if index < len(row) else ""
        # Italian exports also use a bare "Valuta" header for the value date.
        if value and not _NUMERIC_DATE_RE.match(value):
            return value
    return default_currency


def _safe_account_label(value: str) -> str:
    """Avoid persisting raw account numbers while keeping a useful label."""
    cleaned = re.sub(r"\s+", " ", str(value or "").strip())
    compact = re.sub(r"\s+", "", cleaned)
    if re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", compact, re.IGNORECASE) or re.fullmatch(r"\d{8,}", compact):
        return f"Account ••••{compact[-4:]}"
    return cleaned


def _clean_description(text: str) -> str:
    """Remove verbose banking boilerplate and deduplicate substrings."""
    parts = [p.strip() for p in text.split("|")]
    cleaned_parts: list[str] = []

    for part in parts:
        # Strip generic POS boilerplate
        part = re.sub(r"(?i)\s*\beffettuato(?:\s+il\s+\d{2}[/\.]\d{2}[/\.]\d{4})?\s+(?:alle\s+ore\s+\d{4})?.*?\bpresso\s+", " ", part)
        part = re.sub(r"(?i)pagamento\s+effettuato\s+su\s+pos\s+estero", "", part)
        part = re.sub(r"(?i)pagamento\s+su\s+pos", "", part)
        part = re.sub(r"(?i)^pagamento\s+", "", part)
        
        # Strip verbose wiring (and just leave the recipient name)
        part = re.sub(r"(?i)^.*?bonifico\s+(?:istantaneo\s+)?da\s+(?:voi\s+)?disposto\s+a\s+favore\s+di\s*", "", part)
        part = re.sub(r"(?i)^.*?bonifico\s+(?:istantaneo\s+)?a\s+vostro\s+favore\s+disposto\s+da\s*", "", part)
        
        # Strip credit card masks / PAN (e.g., Carta n.5341 XXXX XXXX XX40, CARTA ... 4321, Carta n. 5341 XXXX XXXX 1234)
        part = re.sub(r"(?i)\bcarta(?:\s+n\.?)?\s*\d*\*+\d+(?:\s*[A-Z0-9X\*]+)*\b", "", part)
        part = re.sub(r"(?i)\bcarta(?:\s+n\.?)?\s*(?:\d{4}\s*)+(?:[x\*]{4}\s*)+(?:\d{4}|\w{4})\b", "", part)
        part = re.sub(r"(?i)\bcarta\s+\d+\*+\d+\b", "", part)
        part = re.sub(r"(?i)CARTA [A-Z0-9X\*]{10,}", "", part)
        
        # Strip banking / ATM codes (sometimes joined like XX40ABI 02008)
        part = re.sub(r"(?i)\s*ABI\s+\d+\b", " ", part)
        part = re.sub(r"(?i)CAB\s+\d+\b", " ", part)
        part = re.sub(r"(?i)ATM\s+\d+\b", " ", part)
        part = re.sub(r"(?i)\beffettuato\s+presso\b", "", part)
        part = re.sub(r"(?i)COD\.\s*\d+/?\d*\b", "", part)

        # Strip currency exchange boilerplate e.g. (ctv. Di 1081 Usd Al Cambio Di 0863334)
        part = re.sub(r"(?i)\(ctv\.\s+di\s+.*?\)", "", part)

        # Strip long alphanumeric trace IDs (like 02INTER...)
        part = re.sub(r"\b[A-Za-z0-9]{15,}\b", " ", part)
        
        part = re.sub(r"\s+", " ", part).strip()
        if part:
            cleaned_parts.append(part)

    # Deduplicate: if one part completely contains another, keep the longer one
    new_parts: list[str] = []
    for part in cleaned_parts:
        add_it = True
        for i, existing in enumerate(new_parts):
            if len(existing) > 5 and existing.lower() in part.lower():
                new_parts[i] = part
                add_it = False
                break
            if len(part) > 5 and part.lower() in existing.lower():
                add_it = False
                break
        if add_it:
            new_parts.append(part)

    return " | ".join(new_parts).strip(" |")


_COUNTERPART_NOISE_RE = re.compile(
    r"(?i)(?:"
    r"\beffettuato(?:\s+il\s+\d{2}[/\.]\d{2}[/\.]\d{2,4})?(?:\s+alle\s+ore\s+\d{3,4})?\b|"
    r"\bmediante\s+la\s+carta\b|"
    r"\bora\s+autorizzazione\b|"
    r"\bcarta(?:\s+n\.?)?\s*\d*[\*X]+[\d\*X\s]+\b|"
    r"\bABI\s+\d+\b|"
    r"\bCAB\s+\d+\b|"
    r"\bATM\s+\d+\b|"
    r"\bCOD\.?\s*\d+/?\d*\b|"
    r"\b[A-Z0-9]{15,}\b|"
    r"\(ctv\..*?\)|"
    r"\b\d{2}[/.]\d{2}[/.]\d{2,4}\b|"
    r"\b\d{4,}\b"
    r")"
)

_COUNTERPART_CAPTURE_PATTERNS = [
    re.compile(r"(?i)\bbonifico\s+(?:istantaneo\s+)?da\s+(?:voi\s+)?disposto\s+a\s+favore\s+di\s+(?P<value>.+)$"),
    re.compile(r"(?i)\bbonifico\s+(?:istantaneo\s+)?a\s+vostro\s+favo(?:re)?\s+disposto\s+da\s+(?P<value>.+)$"),
    re.compile(r"(?i)\b(?:beneficiary|beneficiario|recipient|payee|counterparty|counterpart|destinatario|ordinante|mittente)\s*[:\-]?\s+(?P<value>.+)$"),
    re.compile(r"(?i)\bpresso\s+(?P<value>.+)$"),
    # Card payments, direct debits, and transfers received, as some Italian banks write them.
    re.compile(r"(?i)^POS\b.*?\bC/O\s+(?P<value>.+?)(?:(?:\s+[A-Z]{2})?\s+ITA)?\s*$"),
    re.compile(r"(?i)^SDD\s+A\s*:\s*(?P<value>.+?)(?:\s+ADDEBITO\s+SDD\b.*)?$"),
    re.compile(r"(?i)^ORD\s*:\s*(?P<value>[^:]+)"),
]


def _clean_counterpart(text: str) -> str:
    """Normalize a counterpart extracted from an explicit field or free text."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""

    cleaned = _COUNTERPART_NOISE_RE.sub(" ", cleaned)
    cleaned = re.sub(r"(?i)\b(?:da\s+voi\s+disposto|a\s+vostro\s+favore\s+disposto\s+da)\b", " ", cleaned)
    cleaned = re.sub(r"\s*\|\s*", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .|,;:-*()")
    if not cleaned:
        return ""

    try:
        from spectra.local_categorizer import _extract_merchant_name

        return _extract_merchant_name(cleaned)
    except Exception:
        return cleaned.title()


def _extract_counterpart(
    raw_description: str,
    detail: str = "",
    explicit_counterpart: str = "",
) -> str:
    """Resolve the best available counterpart signal with clear precedence."""
    explicit = _clean_counterpart(explicit_counterpart)
    if explicit:
        return explicit

    for text in (str(raw_description or "").strip(), str(detail or "").strip()):
        if not text:
            continue
        normalized_text = re.sub(r"\s+", " ", text)
        for pattern in _COUNTERPART_CAPTURE_PATTERNS:
            match = pattern.search(normalized_text)
            if not match:
                continue
            candidate = _clean_counterpart(match.group("value"))
            if candidate:
                return candidate

    return ""


def parse_csv(
    file_path: str | Path,
    currency: str = "EUR",
    encoding: str = "utf-8-sig",  # utf-8-sig handles BOM from Excel exports
    labels: ColumnLabels | None = None,
) -> list[ParsedTransaction]:
    """Parse a bank CSV export into a list of ParsedTransaction objects.

    Supports any bank format — auto-detects:
    - Delimiter (comma, semicolon, tab, pipe)
    - Column names (from the given labels, or the default ones)
    - Amount format (Italian/English number format, debit/credit split)
    - Date format (ISO, European, compact)
    """
    return parse_rows(read_csv_rows(file_path, encoding), currency, labels)


def read_csv_rows(file_path: str | Path, encoding: str = "utf-8-sig") -> list[list[str]]:
    """Read the cells of a CSV file, whatever its delimiter."""
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"CSV file not found: {path}")

    # Read raw bytes to detect delimiter and encoding
    try:
        raw = path.read_text(encoding=encoding)
    except UnicodeDecodeError:
        raw = path.read_text(encoding="latin-1")

    delimiter = _detect_delimiter(raw[:2000])
    logger.info("Detected CSV delimiter: %r", delimiter)

    return list(csv.reader(io.StringIO(raw), delimiter=delimiter))


def parse_rows(
    rows: list[list[str]], currency: str = "EUR", labels: ColumnLabels | None = None,
) -> list[ParsedTransaction]:
    """Turn the rows of a statement, header included, into transactions."""
    if not rows:
        return []

    labels = labels or default_labels()
    header_idx, headers, data_rows, col = _locate_header_row(rows, labels)

    logger.info(
        "Headers: %s → mapped: %s", headers, col
    )

    for field in ("date", "description"):
        if field not in col:
            raise MissingColumnError(field, headers)
    if {"amount", "credit", "debit"}.isdisjoint(col):
        raise MissingColumnError("amount", headers)

    state_index = _exact_column(headers, "state", labels)
    # A fee listed apart from the amount also leaves the balance.
    fee_index = _exact_column(headers, "fee", labels)
    currency_columns = _currency_columns(headers, labels)
    dates = _date_columns(headers, labels)
    width = _row_width(col, dates)

    transactions: list[ParsedTransaction] = []
    skipped = 0
    day_first = _infer_day_first_preference(
        [
            candidate_row[index].strip()
            for candidate_row in data_rows[:25] for index in dates
            if len(candidate_row) > index and candidate_row[index].strip()
        ]
    )

    occurrences: dict[tuple[str, str, float, str, str], int] = {}
    import hashlib
    for row_num, row in enumerate(data_rows, start=header_idx + 2):
        # Skip empty rows
        if not any(c.strip() for c in row):
            continue
        # Skip rows that are too short
        if len(row) < width:
            continue

        if (
            state_index is not None and state_index < len(row)
            and labels.is_skipped_state(row[state_index])
        ):
            continue

        try:
            date = _parse_row_date(row, dates, day_first)
            if not date:
                continue

            # Primary description + optional detail column (merged for AI context)
            primary_description = row[col["description"]].strip() if "description" in col else ""
            detail = ""
            if "detail" in col and col["detail"] < len(row):
                detail = row[col["detail"]].strip()
            explicit_counterpart = ""
            if "counterpart" in col and col["counterpart"] < len(row):
                explicit_counterpart = row[col["counterpart"]].strip()

            counterpart = _extract_counterpart(
                primary_description,
                detail=detail,
                explicit_counterpart=explicit_counterpart,
            )

            raw_desc = _build_raw_description(primary_description, detail)
            description = _clean_description(raw_desc)
            if not description:
                raise ValueError("Missing description")

            amount = _parse_row_amount(row, col)
            if fee_index is not None and fee_index < len(row) and row[fee_index].strip():
                amount = round(amount - abs(_parse_amount(row[fee_index])), 4)

            row_currency = _resolve_row_currency(row, currency_columns, currency)
            account_identity = (
                row[col["account"]].strip()
                if "account" in col and col["account"] < len(row)
                else ""
            )
            account_id = (
                "acct-" + hashlib.sha256(
                    f"{account_identity.casefold()}|{row_currency.upper()}".encode("utf-8")
                ).hexdigest()[:20]
                if account_identity
                else ""
            )
            account_name = _safe_account_label(account_identity)
            fingerprint = (
                date,
                description.strip().casefold(),
                round(float(amount), 2),
                account_identity.casefold(),
                row_currency.upper(),
            )
            occurrence = occurrences.get(fingerprint, 0)
            occurrences[fingerprint] = occurrence + 1
            tx_id = _make_id(
                date,
                description,
                amount,
                account_name=account_identity,
                currency=row_currency,
                occurrence=occurrence,
            )
            legacy_id = _make_id(date, description, amount)

            statement_category = ""
            if "category" in col and col["category"] < len(row):
                statement_category = row[col["category"]].strip()

            transactions.append(
                ParsedTransaction(
                    id=tx_id,
                    date=date,
                    amount=amount,
                    currency=row_currency,
                    raw_description=description,
                    amount_decimal=decimal_text(amount, row_currency),
                    statement_category=statement_category,
                    counterpart=counterpart,
                    account_name=account_name,
                    account_id=account_id,
                    legacy_id=legacy_id if account_name or row_currency.upper() != "EUR" else "",
                    legacy_account_name="",
                )
            )
        except (ValueError, IndexError):
            logger.warning("Skipping malformed row %d", row_num)
            skipped += 1

    logger.info(
        "Parsed %d transactions (%d skipped)",
        len(transactions), skipped,
    )
    return transactions
