"""Fair prices for Kalshi men's college basketball spread and total strikes.

Pure standard library. Probabilities are in the range 0 to 1 and Kalshi prices
are in dollars per contract (0.01 to 0.99).

Parameter provenance (refit before relying on them in a new season):
  Fitted 2026-12-26 on 2,120 graded games (2026-11-02 to 2026-12-24) from
  data/cbb_opening_snapshots.csv in github.com/trashduty/cbb, using the final
  score against the frozen opening sportsbook line.

Conventions
  margin  = team score minus opponent score, from the named team's side.
  A sportsbook spread of -6.5 on a team means a fair margin of +6.5 for it.
  fair_total is the median total, which is what a sportsbook line represents.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import NormalDist

_N = NormalDist()

# --- Fitted parameters -------------------------------------------------------

# Margin: bell curve whose width grows with the size of the spread.
# sd = MARGIN_SD_BASE + MARGIN_SD_SLOPE * min(|fair margin|, MARGIN_SD_CAP)
# (likelihood-ratio 8.8 against a constant 11.87)
MARGIN_SD_BASE = 11.18
MARGIN_SD_SLOPE = 0.0575
MARGIN_SD_CAP = 30.0

# A game cannot end tied. Regulation ties go to overtime, and the mass a bell
# curve puts on a margin of zero is moved to overtime margins.
# ASSUMPTION, not fitted (the data has no overtime flag): overtime margins
# follow a bell curve with this width, and the side that wins overtime is a
# coin flip nudged toward the favorite by OT_FAVORITE_TILT of its edge.
OT_MARGIN_SD = 4.5
OT_FAVORITE_TILT = 0.5

# Total: a main bell curve plus a small high-scoring component (overtime and
# foul-heavy finishes). Offsets are relative to the main component's center.
# (likelihood-ratio 43.9 against a single bell curve with sd 16.90)
TOTAL_CORE_SD = 15.88
TOTAL_HIGH_WEIGHT = 0.0156
TOTAL_HIGH_SHIFT = 47.36
TOTAL_HIGH_SD = 13.88

# Weight on the ratings model when blending with the market line. Measured
# slope of (result minus line) on (model minus line): 0.15 (se 0.12) for
# spreads and 0.09 (se 0.15) for totals. Wide error bars: treat as a prior.
MODEL_WEIGHT_SPREAD = 0.15
MODEL_WEIGHT_TOTAL = 0.10

# The ratings blend understates big favorites. Measured 2026-12-30 on 4,013
# games (2025-26 and 2026-27): beyond a model spread of 13 the favorite beats
# the model's number by 0.18 points per extra point (95% range 0.11 to 0.24;
# 0.12 last season, 0.19 this season). The data thins out past 30, so the
# correction stops growing there. Refit when conference play has more games.
MODEL_CENTER_KNOT = 13.0
MODEL_CENTER_SLOPE = 0.18
MODEL_CENTER_CAP = 30.0

# Kalshi fee schedule effective 2026-07-07, as read on 2026-12-26.
# fee = rate * contracts * price * (1 - price), rounded up to the next cent
# on the whole order.
TAKER_FEE_RATE = 0.07
MAKER_FEE_RATE = 0.0175


# --- Fair center -------------------------------------------------------------

def blend(market_line: float, model_line: float, model_weight: float) -> float:
    """Fair center: the market line moved part of the way to the model."""
    return market_line + model_weight * (model_line - market_line)


def model_center(model_margin: float) -> float:
    """Median margin implied by the ratings model's number.

    The model's number is used as it stands up to a 13 point spread. Beyond
    that the center moves toward the favorite, because the model compresses
    lopsided games. Only for a center that is the model's number; a
    sportsbook line needs no correction.
    """
    size = abs(model_margin)
    extra = MODEL_CENTER_SLOPE * max(min(size, MODEL_CENTER_CAP) - MODEL_CENTER_KNOT, 0.0)
    return math.copysign(size + extra, model_margin)


# --- Margin distribution -----------------------------------------------------

def margin_sd(fair_margin: float) -> float:
    return MARGIN_SD_BASE + MARGIN_SD_SLOPE * min(abs(fair_margin), MARGIN_SD_CAP)


def _tie_mass(fair_margin: float, sd: float) -> float:
    d = NormalDist(fair_margin, sd)
    return d.cdf(0.5) - d.cdf(-0.5)


def _ot_side_prob(fair_margin: float, sd: float) -> float:
    """Chance the named team wins a game that reaches overtime."""
    reg = 1.0 - NormalDist(fair_margin, sd).cdf(0.0)
    return 0.5 + OT_FAVORITE_TILT * (reg - 0.5)


def _ot_tail(k: float) -> float:
    """P(overtime winner's margin > k) for k >= 0, margins 1, 2, 3, ..."""
    # Winner's margin is a half bell curve on the integers 1 and up.
    lo = max(math.floor(k) + 1, 1)
    half = NormalDist(0.0, OT_MARGIN_SD)
    total = 1.0 - half.cdf(0.5)
    return (1.0 - half.cdf(lo - 0.5)) / total


def prob_margin_over(fair_margin: float, strike: float, sd: float | None = None) -> float:
    """P(team's final margin > strike). Kalshi: 'team wins by over X.5'.

    strike may be negative (team loses by fewer than |strike|).
    """
    sd = margin_sd(fair_margin) if sd is None else sd
    d = NormalDist(fair_margin, sd)
    # Integer margins: margin > strike means margin >= floor(strike) + 1.
    first = math.floor(strike) + 1
    regulation = 1.0 - d.cdf(first - 0.5)          # includes the zero bucket if first <= 0
    tie = _tie_mass(fair_margin, sd)
    p_side = _ot_side_prob(fair_margin, sd)
    if first <= 0:
        # The zero bucket is inside 'regulation'. Take it out and add back the
        # overtime results that clear the strike: every overtime win, plus
        # overtime losses by fewer than |strike| points.
        lose_by_less = 0.0
        if strike < 0:
            lose_by_less = 1.0 - _ot_tail(math.ceil(-strike) - 1)
        return regulation - tie + tie * (p_side + (1.0 - p_side) * lose_by_less)
    return regulation + tie * p_side * _ot_tail(strike)


def prob_win(fair_margin: float) -> float:
    """P(team wins the game). Not a focus market; provided for checks."""
    return prob_margin_over(fair_margin, 0.0)


# --- Total distribution ------------------------------------------------------

def _total_cdf_offset(x: float) -> float:
    """CDF of (total minus main-component center)."""
    w = TOTAL_HIGH_WEIGHT
    return ((1 - w) * NormalDist(0.0, TOTAL_CORE_SD).cdf(x)
            + w * NormalDist(TOTAL_HIGH_SHIFT, TOTAL_HIGH_SD).cdf(x))


def _solve_median_offset() -> float:
    lo, hi = -5.0, 5.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if _total_cdf_offset(mid) < 0.5:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


_TOTAL_MEDIAN_OFFSET = _solve_median_offset()   # about +0.31 points


def prob_total_over(fair_total: float, strike: float) -> float:
    """P(final combined score > strike), fair_total being the median."""
    first = math.floor(strike) + 1                # totals are whole numbers
    x = (first - 0.5) - fair_total + _TOTAL_MEDIAN_OFFSET
    return 1.0 - _total_cdf_offset(x)


def prob_total_under(fair_total: float, strike: float) -> float:
    return 1.0 - prob_total_over(fair_total, strike)


def total_mean(fair_total: float) -> float:
    """Expected total implied by a median of fair_total."""
    return fair_total - _TOTAL_MEDIAN_OFFSET + TOTAL_HIGH_WEIGHT * TOTAL_HIGH_SHIFT


# --- Fees and edges ----------------------------------------------------------

def fee_per_contract(price: float, maker: bool = False) -> float:
    """Unrounded fee per contract in dollars."""
    rate = MAKER_FEE_RATE if maker else TAKER_FEE_RATE
    return rate * price * (1.0 - price)


def order_fee(price: float, contracts: float, maker: bool = False) -> float:
    """Fee on a whole order, rounded up to the next cent as Kalshi charges it."""
    raw = fee_per_contract(price, maker) * contracts
    return math.ceil(raw * 100 - 1e-9) / 100


@dataclass
class StrikeQuote:
    strike: float
    yes_bid: float | None = None
    yes_ask: float | None = None
    label: str = ""


@dataclass
class StrikeEdge:
    strike: float
    label: str
    fair_yes: float
    yes_bid: float | None
    yes_ask: float | None
    # Net edge per contract in dollars, after fee. None when no quote.
    take_yes: float | None      # buy Yes at the ask, taker fee
    take_no: float | None       # buy No at (1 - yes_bid), taker fee
    rest_yes: float | None      # rest a Yes bid one cent above the bid, maker fee
    rest_no: float | None       # rest a No bid one cent above the No bid, maker fee


def _take(fair: float, price: float | None) -> float | None:
    if price is None or not 0.0 < price < 1.0:
        return None
    return fair - price - fee_per_contract(price)


def _rest(fair: float, price: float | None) -> float | None:
    if price is None or not 0.0 < price < 1.0:
        return None
    return fair - price - fee_per_contract(price, maker=True)


def evaluate(fair_yes: float, q: StrikeQuote) -> StrikeEdge:
    """Net edge on each side of one strike, for taking and for resting.

    Resting prices assume improving the current best bid by one cent, without
    crossing. A resting order only earns its edge if it fills, and fills are
    more likely when the market is about to move against it.
    """
    no_ask = None if q.yes_bid is None else 1.0 - q.yes_bid
    no_bid = None if q.yes_ask is None else 1.0 - q.yes_ask
    rest_yes_px = None
    if q.yes_bid is not None and q.yes_ask is not None and q.yes_ask - q.yes_bid > 0.011:
        rest_yes_px = q.yes_bid + 0.01
    rest_no_px = None
    if no_bid is not None and no_ask is not None and no_ask - no_bid > 0.011:
        rest_no_px = no_bid + 0.01
    return StrikeEdge(
        strike=q.strike, label=q.label, fair_yes=fair_yes,
        yes_bid=q.yes_bid, yes_ask=q.yes_ask,
        take_yes=_take(fair_yes, q.yes_ask),
        take_no=_take(1.0 - fair_yes, no_ask),
        rest_yes=_rest(fair_yes, rest_yes_px),
        rest_no=_rest(1.0 - fair_yes, rest_no_px),
    )


def price_spread_ladder(fair_margin: float, quotes: list[StrikeQuote]) -> list[StrikeEdge]:
    """Ladder of 'team wins by over X' strikes for one team.

    fair_margin is from that team's side (positive if it is favored).
    """
    return [evaluate(prob_margin_over(fair_margin, q.strike), q) for q in quotes]


def price_total_ladder(fair_total: float, quotes: list[StrikeQuote]) -> list[StrikeEdge]:
    """Ladder of 'over X points' strikes. An under is the No side."""
    return [evaluate(prob_total_over(fair_total, q.strike), q) for q in quotes]


# --- Reading a center out of a Kalshi ladder ---------------------------------

def implied_center(quotes: list[StrikeQuote], kind: str) -> float | None:
    """Center (fair margin or median total) that best matches Kalshi's own
    mid prices between 20 and 80 cents. Useful as a market line when no
    sportsbook line is at hand, and for comparing the two."""
    pts = [(q.strike, (q.yes_bid + q.yes_ask) / 2) for q in quotes
           if q.yes_bid is not None and q.yes_ask is not None
           and 0.20 <= (q.yes_bid + q.yes_ask) / 2 <= 0.80]
    if not pts:
        return None
    f = prob_margin_over if kind == "spread" else prob_total_over
    lo, hi = (-60.0, 60.0) if kind == "spread" else (80.0, 220.0)

    def err(c: float) -> float:
        return sum(f(c, k) - m for k, m in pts)   # increasing in c

    for _ in range(60):
        mid = (lo + hi) / 2
        if err(mid) < 0:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2
