"""Custom regex rules must not be able to block the service."""

from __future__ import annotations

import time

import pytest

from spectra import rules

SLOW_PATTERN = r"(a|aa)+$"
SLOW_TEXT = "a" * 60 + "!"


@pytest.fixture(autouse=True)
def reset_slow_patterns() -> None:
    rules._SLOW_PATTERNS.clear()


def _match(pattern: str, text: str, rule_type: str = "regex") -> bool:
    return rules.match_rule(
        {"rule_type": rule_type, "pattern": pattern}, clean_name=text, raw_description="",
    )


def test_slow_pattern_is_stopped_and_not_retried_for_each_row() -> None:
    started = time.monotonic()
    assert not any(_match(SLOW_PATTERN, SLOW_TEXT) for _ in range(200))
    assert time.monotonic() - started < 2
    assert SLOW_PATTERN in rules._SLOW_PATTERNS


@pytest.mark.parametrize(
    ("pattern", "text", "expected"),
    [
        (r"^esselunga\b", "ESSELUNGA Milano", True),
        (r"netflix|spotify", "Spotify AB", True),
        (r"\d{4}", "no digits", False),
        (r"(unclosed", "(unclosed", False),
    ],
)
def test_ordinary_patterns_still_work(pattern: str, text: str, expected: bool) -> None:
    assert _match(pattern, text) is expected


def test_contains_rules_are_literal() -> None:
    assert _match("a+b", "xa+bx", "contains")


def test_pattern_validation() -> None:
    rules.validate_pattern("regex", r"^ok$")
    rules.validate_pattern("contains", "(literal")
    with pytest.raises(ValueError, match="Invalid regex"):
        rules.validate_pattern("regex", "(")
    with pytest.raises(ValueError, match="at most"):
        rules.validate_pattern("contains", "a" * (rules.MAX_PATTERN_LENGTH + 1))
