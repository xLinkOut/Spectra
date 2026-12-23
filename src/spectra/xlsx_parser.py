"""Excel (.xlsx) statements, read as the same rows a CSV export would have."""

from __future__ import annotations

import datetime as dt
import io
import logging
import warnings
import zipfile
from pathlib import Path
from typing import Any

from spectra.column_labels import ColumnLabels, normalize_label
from spectra.csv_parser import (
    ParsedTransaction,
    _has_statement_columns,
    _locate_header_row,
    _map_columns,
    parse_rows,
)

logger = logging.getLogger("spectra.xlsx_parser")

# A small archive can expand to a huge document.
_MAX_UNPACKED_BYTES = 200 * 1024 * 1024
_MAX_COLUMNS = 100


def _cell_text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, dt.datetime):
        return value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, float):
        # 12.1 may be stored as 12.100000000000001.
        return str(int(value)) if value.is_integer() else f"{value:.2f}"
    return str(value)


def _sheet_rows(sheet: Any) -> list[list[str]]:
    # Some banks declare a wrong sheet size, which would hide rows.
    sheet.reset_dimensions()
    rows = [
        [_cell_text(value) for value in row]
        for row in sheet.iter_rows(max_col=_MAX_COLUMNS, values_only=True)
    ]
    # Empty cells at the end of a row are not stored.
    width = max((len(row) for row in rows), default=0)
    return [row + [""] * (width - len(row)) for row in rows]


def _layout(headers: list[str]) -> list[str]:
    names = [normalize_label(header) for header in headers]
    while names and not names[-1]:
        names.pop()
    return names


def read_xlsx_rows(content: bytes, labels: ColumnLabels | None = None) -> list[list[str]]:
    """Return the statement rows of a workbook.

    The statement is the first visible sheet with date, description, and amount
    columns. Sheets with the same columns, such as one per month, follow it.
    """
    from openpyxl import load_workbook

    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if sum(item.file_size for item in archive.infolist()) > _MAX_UNPACKED_BYTES:
                raise ValueError("The Excel file is too large.")
    except zipfile.BadZipFile as exc:
        raise ValueError("This is not a valid .xlsx file.") from exc

    with warnings.catch_warnings():
        # Bank exports often lack a default style, which does not matter here.
        warnings.simplefilter("ignore", UserWarning)
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        try:
            sheets = [_sheet_rows(sheet) for sheet in workbook.worksheets if sheet.sheet_state == "visible"]
        finally:
            workbook.close()

    statement: list[list[str]] = []
    layout: list[str] = []
    for rows in sheets:
        header = next(
            (index for index, row in enumerate(rows) if _has_statement_columns(_map_columns(row, labels))), None,
        )
        if header is None:
            continue
        if not statement:
            statement, layout = rows, _layout(rows[header])
        elif _layout(rows[header]) == layout:
            statement = statement + rows[header + 1:]
        else:
            logger.warning("Ignoring a sheet whose columns differ from the statement")
    # Without a statement, the first sheet explains which column is missing.
    return statement or next((rows for rows in sheets if rows), [])


def xlsx_layout(content: bytes, labels: ColumnLabels | None = None) -> str:
    """Describe the columns of a workbook, without any of its data."""
    _index, headers, _rows, _columns = _locate_header_row(read_xlsx_rows(content, labels), labels)
    return "|".join(_layout(headers))


def parse_xlsx(
    file_path: str | Path, currency: str = "EUR", labels: ColumnLabels | None = None,
) -> list[ParsedTransaction]:
    """Parse a bank Excel export into a list of ParsedTransaction objects."""
    return parse_rows(read_xlsx_rows(Path(file_path).read_bytes(), labels), currency, labels)
