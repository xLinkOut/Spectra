"""User-defined categorization rules (contains/regex)."""

from __future__ import annotations

import logging
from typing import Any

import regex

logger = logging.getLogger("spectra.rules")

VALID_RULE_TYPES = {"contains", "regex"}
MAX_PATTERN_LENGTH = 500
_MATCH_TIMEOUT_SECONDS = 0.1
# Patterns that ran out of time once. Rules run against every transaction, so
# retrying a slow pattern on each row would still block the service.
_SLOW_PATTERNS: set[str] = set()


def normalize_rule_type(value: str) -> str:
    """Normalize and validate the rule type."""
    rule_type = (value or "").strip().lower()
    if rule_type not in VALID_RULE_TYPES:
        raise ValueError("rule_type must be one of: contains, regex")
    return rule_type


def validate_pattern(rule_type: str, pattern: str) -> None:
    """Raise ValueError when a pattern is too long or is not a valid regex."""
    if len(pattern) > MAX_PATTERN_LENGTH:
        raise ValueError(f"pattern must be at most {MAX_PATTERN_LENGTH} characters")
    if rule_type != "regex":
        return
    try:
        regex.compile(pattern, flags=regex.IGNORECASE)
    except regex.error as exc:
        raise ValueError(f"Invalid regex: {exc}") from exc


def _regex_matches(pattern: str, text: str) -> bool:
    if pattern in _SLOW_PATTERNS:
        return False
    try:
        return regex.search(
            pattern, text, flags=regex.IGNORECASE, timeout=_MATCH_TIMEOUT_SECONDS,
        ) is not None
    except TimeoutError:
        _SLOW_PATTERNS.add(pattern)
        logger.warning("A custom regex rule took too long and is ignored until restart")
        return False
    except regex.error:
        return False


def match_rule(rule: dict[str, Any], *, clean_name: str, raw_description: str) -> bool:
    """Return True when the rule matches merchant or raw description text."""
    if not rule.get("is_active", True):
        return False

    rule_type = normalize_rule_type(str(rule.get("rule_type", "")))
    pattern = str(rule.get("pattern", "")).strip()
    if not pattern:
        return False

    text = f"{clean_name} {raw_description}".lower()

    if rule_type == "contains":
        return pattern.lower() in text

    return _regex_matches(pattern, text)


def first_matching_rule(
    rules: list[dict[str, Any]], *, clean_name: str, raw_description: str
) -> dict[str, Any] | None:
    """Return the first matching rule in priority order."""
    for rule in rules:
        if match_rule(rule, clean_name=clean_name, raw_description=raw_description):
            return rule
    return None
