"""Imported text must be escaped before templates write it into the page."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

TEMPLATES = sorted((Path(__file__).parents[1] / "src/spectra/web/templates").glob("*.html"))

# Fields that carry statement text, user input, or identifiers from an import.
UNTRUSTED = (
    "id|date|merchant|category|clean_name|name|title|detail|href|severity|source|pattern|rule_type|"
    "original_description|counterpart|account_name|review_reason|transfer_status|"
    "transfer_group_id|import_batch_id|classification_source"
)
RAW_FIELD = re.compile(r"\$\{\s*(?!rule\.id\b)(?:t|m|item|rule|event|example|suggestion)\.(?:%s)\b[^}(]*\}" % UNTRUSTED)
RAW_CATEGORY = re.compile(r"\$\{\s*(?:cat|category)\s*\}[^`]*</option>")
JSON_IN_HANDLER = re.compile(r"""\bon[a-z]+=["'][^\n]*\$\{\s*JSON\.stringify""")
QUOTED_HANDLER_ARG = re.compile(r"""\bon[a-z]+="[^"\n]*'\$\{""")


def _markup(template: Path) -> str:
    # The browser-side CSV export builds a file, not markup.
    return "\n".join(
        line for line in template.read_text(encoding="utf-8").splitlines()
        if not line.strip().startswith("csv +=")
    )


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda path: path.name)
@pytest.mark.parametrize(
    "pattern", [RAW_FIELD, RAW_CATEGORY, JSON_IN_HANDLER, QUOTED_HANDLER_ARG],
    ids=["raw-field", "raw-option", "json-in-handler", "quoted-handler-argument"],
)
def test_untrusted_values_are_escaped(template: Path, pattern: re.Pattern[str]) -> None:
    assert pattern.findall(_markup(template)) == []


def test_escape_helpers_are_shared_by_every_page() -> None:
    base = next(path for path in TEMPLATES if path.name == "base.html").read_text(encoding="utf-8")
    assert "function escapeHtml(value)" in base
    assert "function jsArg(value)" in base
