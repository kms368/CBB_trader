"""Turn sportsbook lines into one vig-free fair center per game.

Each book's line and two prices are converted to the center (fair margin or
median total) at which our own distribution reproduces that book's vig-free
cover chance. That puts books hanging different lines on the same scale. The
consensus is the median across books.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median

from . import pricing as p
from .oddsapi import BookLine


def implied_prob(american: int) -> float:
    return 100.0 / (american + 100.0) if american > 0 else -american / (-american + 100.0)


def devig(price_a: int, price_b: int) -> float:
    """Vig-free chance of side A, vig removed in proportion."""
    a, b = implied_prob(price_a), implied_prob(price_b)
    return a / (a + b)


def _solve(f, target: float, lo: float, hi: float) -> float:
    """f increasing in its argument."""
    for _ in range(60):
        mid = (lo + hi) / 2
        if f(mid) < target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def book_home_margin(line: BookLine) -> float:
    """Fair home margin implied by one book's spread and prices."""
    need = -line.point                      # home covers when its margin > need
    target = devig(line.price_a, line.price_b)

    def home_share(m: float) -> float:
        win = p.prob_margin_over(m, need)
        lose = 1.0 - p.prob_margin_over(m, need - 0.5) if need == int(need) else 1.0 - win
        return win / (win + lose)           # pushes refunded on whole-number lines

    return _solve(home_share, target, -70.0, 70.0)


def book_total(line: BookLine) -> float:
    """Fair median total implied by one book's total and prices."""
    k = line.point
    target = devig(line.price_a, line.price_b)

    def over_share(c: float) -> float:
        over = p.prob_total_over(c, k)
        under = 1.0 - p.prob_total_over(c, k - 0.5) if k == int(k) else 1.0 - over
        return over / (over + under)

    return _solve(over_share, target, 60.0, 260.0)


@dataclass
class Consensus:
    center: float
    books: int
    low: float
    high: float


def consensus(lines: list[BookLine], kind: str, now: datetime,
              min_books: int = 3, max_age_hours: float = 3.0) -> Consensus | None:
    """Median center across books quoted within max_age_hours. None if fewer
    than min_books remain."""
    fresh = [l for l in lines
             if l.updated is None or now - l.updated <= timedelta(hours=max_age_hours)]
    f = book_home_margin if kind == "spread" else book_total
    centers = [f(l) for l in fresh]
    if len(centers) < min_books:
        return None
    return Consensus(median(centers), len(centers), min(centers), max(centers))
