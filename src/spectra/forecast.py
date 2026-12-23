"""Estimate the spending of a financial cycle that is still running.

Payments that come once per cycle, such as rent or subscriptions, must not be
multiplied by the days left. They are counted once: as paid, or as expected
when an earlier cycle had them and this one does not yet. Only the remaining,
everyday spending is projected from its daily average.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from statistics import median
from typing import Iterable

from spectra.cycles import cycle_start_for

_CYCLES_COMPARED = 3
# Without a history, one single payment this large is not taken as a habit.
LARGE_PAYMENT = Decimal(150)


@dataclass(frozen=True)
class Forecast:
    spent: Decimal
    daily: Decimal
    expected_regular: Decimal
    projected: Decimal
    elapsed_days: int
    total_days: int
    remaining_days: int


def forecast_spending(
    expenses: Iterable[tuple[date, str, Decimal]],
    *,
    today: date,
    period_start: date,
    period_end: date,
    cycle_rule: str,
) -> Forecast:
    """Project ``(date, merchant, positive amount)`` expenses to the cycle end."""
    total_days = max((period_end - period_start).days, 1)
    elapsed_days = min(max((today - period_start).days + 1, 1), total_days)
    remaining_days = total_days - elapsed_days

    earlier = []
    start = period_start
    for _ in range(_CYCLES_COMPARED):
        start = cycle_start_for(start - timedelta(days=1), cycle_rule)
        earlier.append(start)

    current: dict[str, list[Decimal]] = defaultdict(list)
    history: dict[str, dict[date, list[Decimal]]] = defaultdict(lambda: defaultdict(list))
    for day, merchant, amount in expenses:
        if period_start <= day < period_end:
            current[merchant].append(amount)
        elif earlier[-1] <= day < period_start:
            history[merchant][cycle_start_for(day, cycle_rule)].append(amount)

    regular = {
        merchant: median(amounts[0] for amounts in cycles.values())
        for merchant, cycles in history.items()
        if len(cycles) >= 2 and earlier[0] in cycles and all(len(amounts) == 1 for amounts in cycles.values())
    }
    spent = sum((sum(amounts) for amounts in current.values()), Decimal(0))
    everyday = sum(
        (
            sum(amounts) for merchant, amounts in current.items()
            if merchant not in regular and not (len(amounts) == 1 and amounts[0] >= LARGE_PAYMENT)
        ),
        Decimal(0),
    )
    expected = Decimal(0) if not remaining_days else sum(
        (amount for merchant, amount in regular.items() if merchant not in current), Decimal(0),
    )
    daily = everyday / elapsed_days
    return Forecast(
        spent=spent, daily=daily, expected_regular=expected,
        projected=spent + daily * remaining_days + expected,
        elapsed_days=elapsed_days, total_days=total_days, remaining_days=remaining_days,
    )
