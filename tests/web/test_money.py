"""Tests for the dollars <-> cents helpers."""

from __future__ import annotations

import pytest

from krater.services.budget import format_cents
from krater.web.money import InvalidDollarAmount, parse_dollars


@pytest.mark.parametrize(
    ("raw", "expected_cents"),
    [
        ("1,234.50", 123_450),
        ("1234.50", 123_450),
        ("$1,234.50", 123_450),
        ("100", 10_000),
        ("0.01", 1),
        ("0.1", 10),
        ("1,000,000", 100_000_000),
        (" $12,345 ", 1_234_500),
        (".50", 50),
        ("$.5", 50),
        ("$ 5", 500),
    ],
)
def test_parse_dollars_accepts_common_formats(raw: str, expected_cents: int) -> None:
    assert parse_dollars(raw) == expected_cents


@pytest.mark.parametrize("raw", ["", "   ", "abc", "1.234", "$", "--5", "5.", ".", "$ ", "5 0", "12.345"])
def test_parse_dollars_rejects_invalid_input(raw: str) -> None:
    with pytest.raises(InvalidDollarAmount):
        parse_dollars(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "12,50",
        "1,5",
        "0,500",
        "1,2345",
        "1234,567",
        "12,34,567",
        "1,,000",
        ",500",
        "500,",
        "1.50,000",
        "5$",
        "$$5",
        "1$0",
    ],
)
def test_parse_dollars_refuses_a_misplaced_comma_or_dollar_sign(raw: str) -> None:
    # "12,50" is $12.50 in much of the world: never read it as $1,250.
    with pytest.raises(InvalidDollarAmount):
        parse_dollars(raw)


def test_parse_dollars_rejects_negative_by_default() -> None:
    with pytest.raises(InvalidDollarAmount):
        parse_dollars("-5.00")


def test_parse_dollars_allows_negative_when_requested() -> None:
    assert parse_dollars("-5.00", allow_negative=True) == -500
    assert parse_dollars("-1,234.56", allow_negative=True) == -123_456


@pytest.mark.parametrize("raw", ["-$40.50", "$-40.50"])
def test_parse_dollars_takes_the_sign_before_or_after_the_dollar_sign(raw: str) -> None:
    assert parse_dollars(raw, allow_negative=True) == -4050


def test_parse_dollars_allows_zero() -> None:
    assert parse_dollars("0") == 0
    assert parse_dollars("0.00") == 0


@pytest.mark.parametrize(
    ("cents", "expected"),
    [
        (0, "$0.00"),
        (1, "$0.01"),
        (123_450, "$1,234.50"),
        (-4050, "-$40.50"),
        (100_000_000, "$1,000,000.00"),
    ],
)
def test_format_cents(cents: int, expected: str) -> None:
    assert format_cents(cents) == expected


@pytest.mark.parametrize("raw", ["1,000,000.01", "21,474,836.48", "-1,000,000.01"])
def test_parse_dollars_refuses_amounts_past_the_maximum(raw: str) -> None:
    # The cents columns are 32-bit: an unchecked typo would otherwise overflow them and 500.
    with pytest.raises(InvalidDollarAmount, match=r"up to \$1,000,000\.00"):
        parse_dollars(raw, allow_negative=True)


def test_parse_dollars_accepts_the_maximum_itself() -> None:
    assert parse_dollars("-1,000,000.00", allow_negative=True) == -100_000_000
