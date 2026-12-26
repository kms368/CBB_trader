"""Replay the trading rules over past games.

For each past game, at a fixed number of hours before tip, rebuild what was
known (the model's number and the opening sportsbook line, both frozen about
a day out, and Kalshi's bid and ask on every strike), apply the rules
mechanically, and grade each bet at a price that was really quoted, with
Kalshi's fee and Kalshi's own settlement.

    python3 -m cbbtrader.backtest.kalshi_history --out backtest-data   # once, then to top up
    python3 -m cbbtrader.backtest.replay --data backtest-data

Three scorecards per variation: profit, closing line value (the Kalshi price
of the same contract just before tip, against the price paid), and whether
the stated chances came true. Every error bar treats one day of games as one
observation, because bets on the same slate win and lose together.

The fair number for a game is `base + weight x (model - base)`, where base is
either Kalshi's own center at the decision time ("kalshi") or the sportsbook
opener ("opener", which is stale by then and is there to measure exactly
that). Fresh sportsbook lines at the decision time need The Odds API's paid
history and plug in as a third base.
"""
from __future__ import annotations

import argparse
import csv
import math
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path

from .. import pricing as p
from ..matching import load_aliases
from . import data as d

SPREAD_MIN, UNDER_MIN = 0.01, 0.03          # Kevin's rules, fixed 2026-12-26
HOURS = (18, 12, 6, 3, 1)
AT_OPEN = 99                                # stands for "as soon as Kalshi quotes and the model number both exist"
WEIGHTS = (0.15, 0.3, 0.5, 1.0)
SPLIT_DAY = "2026-12-07"                    # fit on games through this day, test on later ones


@dataclass(frozen=True)
class Variation:
    base: str        # "kalshi" or "opener"
    weight: float    # share of the way from the base to the model
    hours: int       # decision time, hours before tip
    fill: str        # "take" (pay the ask) or "rest" (bid one cent better, fill only if traded through)

    @property
    def name(self) -> str:
        when = "open" if self.hours == AT_OPEN else f"{self.hours}h"
        return f"{self.base} w={self.weight:g} {when} {self.fill}"


@dataclass
class Bet:
    variation: str
    day: str
    game: str
    market: str      # "spread" or "under"
    side: str        # "home", "away" or "under"
    strike: float
    ticker: str
    price: float     # paid per contract, before fee
    fee: float
    fair: float      # stated chance of winning at entry
    edge: float      # fair - price - fee
    close: float | None   # Kalshi mid for this side at the last bar before tip
    won: bool

    @property
    def cost(self) -> float:
        return self.price + self.fee

    @property
    def pnl(self) -> float:
        """Profit per unit risked."""
        return (1.0 - self.cost) / self.cost if self.won else -1.0


def variations(with_books: bool = False) -> list[Variation]:
    out = []
    for hours in (AT_OPEN,) + HOURS:
        for fill in ("take", "rest"):
            out += [Variation("kalshi", w, hours, fill) for w in WEIGHTS]
            # weight 1 is the model alone whatever the base, so it is run once, above
            out += [Variation("opener", w, hours, fill) for w in (0.0,) + WEIGHTS[:-1]]
            if with_books:
                out += [Variation("books", w, hours, fill) for w in (0.0,) + WEIGHTS]
    return out


def _filled(strike: d.Strike, yes_side: bool, price: float, after: int, until: int) -> bool:
    """A resting bid fills only if a later trade before tip went through it."""
    for ts, _bid, _ask, lo, hi in strike.bars:
        if ts <= after or ts > until:
            continue
        if yes_side and lo is not None and lo <= price - 0.01 + 1e-9:
            return True
        if not yes_side and hi is not None and (1.0 - hi) <= price - 0.01 + 1e-9:
            return True
    return False


def _close_mid(strike: d.Strike, tip_ts: int, yes_side: bool) -> float | None:
    q = d.quotes_at([strike], tip_ts)
    if not q or q[0][1] is None or q[0][2] is None:
        return None
    mid = (q[0][1] + q[0][2]) / 2
    return mid if yes_side else 1.0 - mid


def decision_times(g: d.ReplayGame, v: Variation) -> list[tuple]:
    """(time, sportsbook margin, sportsbook total) for each moment the rules
    are checked. "kalshi" and "opener" look once, exactly `hours` before tip.
    "books" looks at every sportsbook snapshot from `hours` before tip until
    5 minutes before it, as the daily feed would, and takes the first signal."""
    tip_ts = d.utc_ts(g.opener.tip)
    if v.hours == AT_OPEN:
        # the first hourly bar after the opening capture with a readable spread ladder
        known = d.utc_ts(g.opener.captured)
        ends = sorted({b[0] for s in g.spreads for b in s.bars if known <= b[0] <= tip_ts - 3600})
        first = next((t for t in ends if d.center_at(g.spreads, "spread", t) is not None), None)
        if first is None:
            return []
    else:
        first = tip_ts - v.hours * 3600
    if v.base != "books":
        return [(first, None, None)]
    return [b for b in g.books if first <= b[0] <= tip_ts - 300]


def bets_for_game(g: d.ReplayGame, v: Variation) -> list[Bet]:
    o = g.opener
    tip_ts = d.utc_ts(o.tip)
    out, taken = [], set()
    for ts, book_margin, book_total in decision_times(g, v):
        if ts < d.utc_ts(o.captured) and v.weight:
            continue                    # the model's number was not known yet
        if ts < d.utc_ts(o.captured) and v.base == "opener":
            continue
        for market, strikes, model, opener, book, floor in (
                ("spread", g.spreads, o.model_margin, o.book_margin, book_margin, SPREAD_MIN),
                ("under", g.totals, o.model_total, o.book_total, book_total, UNDER_MIN)):
            kind = "spread" if market == "spread" else "total"
            quotes = d.quotes_at(strikes, ts)
            if not quotes:
                continue
            base = {"kalshi": lambda: d.center_at(strikes, kind, ts),
                    "opener": lambda: opener, "books": lambda: book}[v.base]()
            if base is None or (v.weight and model is None):
                continue
            center = p.blend(base, model, v.weight) if v.weight else base
            f = p.prob_margin_over if kind == "spread" else p.prob_total_over
            best: dict[str, tuple] = {}
            for s, bid, ask in quotes:
                if s.result_yes is None:
                    continue
                e = p.evaluate(f(center, s.strike), p.StrikeQuote(s.strike, bid, ask))
                for yes_side in (True, False):
                    if market == "under" and yes_side:
                        continue        # overs are excluded
                    side = "under" if market == "under" else ("home" if yes_side else "away")
                    if side in taken:
                        continue
                    fair = e.fair_yes if yes_side else 1.0 - e.fair_yes
                    if v.fill == "take":
                        edge = e.take_yes if yes_side else e.take_no
                        if edge is None:
                            continue
                        price = ask if yes_side else 1.0 - bid
                        fee = p.fee_per_contract(price)
                    else:
                        edge = e.rest_yes if yes_side else e.rest_no
                        if edge is None:
                            continue
                        price = (bid if yes_side else 1.0 - ask) + 0.01
                        fee = p.fee_per_contract(price, maker=True)
                    if edge >= floor and (side not in best or edge > best[side][0]):
                        best[side] = (edge, s, yes_side, price, fee, fair)
            for side, (edge, s, yes_side, price, fee, fair) in best.items():
                taken.add(side)         # one order per side per game, filled or not
                if v.fill == "rest" and not _filled(s, yes_side, price, ts, tip_ts):
                    continue
                out.append(Bet(v.name, o.day, g.key, market, side, s.strike, s.ticker, price, fee, fair,
                               edge, _close_mid(s, tip_ts, yes_side), s.result_yes == yes_side))
    return out


# --- Statistics, one day of games as one observation -------------------------

def ratio(pairs_by_day: dict[str, list[tuple[float, float]]]) -> tuple[float, float, int]:
    """Mean of sum(x)/sum(w) with a standard error that treats days as the
    independent units. Returns (mean, se, count)."""
    days = [(sum(x for x, _ in v), sum(w for _, w in v)) for v in pairs_by_day.values()]
    n = sum(w for _, w in days)
    if n == 0:
        return float("nan"), float("nan"), 0
    mean = sum(x for x, _ in days) / n
    g = len(days)
    if g < 2:
        return mean, float("nan"), int(n)
    var = g / (g - 1) * sum((x - mean * w) ** 2 for x, w in days) / n ** 2
    return mean, math.sqrt(var), int(n)


def slope(points: list[tuple[str, float, float]]) -> tuple[float, float, int]:
    """Slope of y on x with an intercept; standard error clustered by day.
    points are (day, x, y)."""
    n = len(points)
    if n < 3:
        return float("nan"), float("nan"), n
    mx = sum(x for _, x, _ in points) / n
    my = sum(y for _, _, y in points) / n
    sxx = sum((x - mx) ** 2 for _, x, _ in points)
    if sxx == 0:
        return float("nan"), float("nan"), n
    b = sum((x - mx) * (y - my) for _, x, y in points) / sxx
    score = defaultdict(float)
    for day, x, y in points:
        score[day] += (x - mx) * ((y - my) - b * (x - mx))
    g = len(score)
    se = math.sqrt(g / max(g - 1, 1) * sum(s * s for s in score.values())) / sxx
    return b, se, n


def scorecard(bets: list[Bet]) -> dict:
    by = lambda fn: _group(bets, fn)   # noqa: E731
    roi, roi_se, n = ratio(by(lambda b: (b.pnl, 1.0)))
    with_close = [b for b in bets if b.close is not None]
    clv, clv_se, _ = ratio(_group(with_close, lambda b: (b.close - b.price, 1.0)))
    gap, gap_se, _ = ratio(by(lambda b: ((1.0 if b.won else 0.0) - b.fair, 1.0)))
    wins = sum(b.won for b in bets)
    return {"bets": n, "wins": wins, "days": len({b.day for b in bets}),
            "avg_price": sum(b.price for b in bets) / n if n else float("nan"),
            "avg_fair": sum(b.fair for b in bets) / n if n else float("nan"),
            "roi": roi, "roi_se": roi_se, "clv": clv, "clv_se": clv_se,
            "win_minus_stated": gap, "win_minus_stated_se": gap_se}


def _group(bets, fn):
    out = defaultdict(list)
    for b in bets:
        out[b.day].append(fn(b))
    return out


# --- Line-level tests (no bets, so far more statistical power) ---------------

def line_tests(games: list[d.ReplayGame]) -> list[dict]:
    """Does a number known in advance predict where Kalshi's line goes, and
    where the game lands? A slope of 1 means the number is right and Kalshi
    is wrong; 0 means it adds nothing to Kalshi's price."""
    rows = []
    for kind in ("spread", "total"):
        for hours in HOURS:
            for who in ("model", "opener", "books"):
                move, land = [], []
                for g in games:
                    o = g.opener
                    tip = d.utc_ts(o.tip)
                    ts = tip - hours * 3600
                    if ts < d.utc_ts(o.captured) and who != "books":
                        continue
                    strikes = g.spreads if kind == "spread" else g.totals
                    k0, k1 = d.center_at(strikes, kind, ts), d.center_at(strikes, kind, tip)
                    if who == "books":
                        # the first sportsbook snapshot inside this window
                        snaps = [b for b in g.books if ts <= b[0] <= tip - 300
                                 and b[1 + (kind == "total")] is not None]
                        if not snaps:
                            continue
                        ts, x = snaps[0][0], snaps[0][1 + (kind == "total")]
                        k0 = d.center_at(strikes, kind, ts)
                    else:
                        x = {"model": (o.model_margin, o.model_total),
                             "opener": (o.book_margin, o.book_total)}[who][kind == "total"]
                    if k0 is None or x is None:
                        continue
                    if k1 is not None:
                        move.append((o.day, x - k0, k1 - k0))
                    if o.home_score is not None and o.away_score is not None:
                        y = o.home_score - o.away_score if kind == "spread" else o.home_score + o.away_score
                        land.append((o.day, x - k0, y - k0))
                for label, pts in (("Kalshi's later move", move), ("the final result", land)):
                    if who == "books" and not pts:
                        continue
                    b, se, n = slope(pts)
                    rows.append({"market": kind, "hours": hours, "number": who, "predicts": label,
                                 "games": n, "slope": b, "se": se})
    return rows


def kalshi_calibration(games: list[d.ReplayGame]) -> list[dict]:
    """Is Kalshi's own mid price right on average? Every strike priced 20 to
    80 cents, Yes win rate less the mid. Also how tightly results cluster
    around Kalshi's center, against the opening sportsbook line."""
    rows = []
    for kind in ("spread", "total"):
        for hours in HOURS + (0,):
            pairs = defaultdict(list)
            for g in games:
                ts = d.utc_ts(g.opener.tip) - hours * 3600
                for s, bid, ask in d.quotes_at(g.spreads if kind == "spread" else g.totals, ts):
                    if bid is None or ask is None or s.result_yes is None:
                        continue
                    mid = (bid + ask) / 2
                    if 0.2 <= mid <= 0.8:
                        pairs[g.opener.day].append(((1.0 if s.result_yes else 0.0) - mid, 1.0))
            gap, se, n = ratio(pairs)
            miss_k, miss_o = [], []
            for g in games:
                o = g.opener
                if o.home_score is None or o.away_score is None:
                    continue
                k = d.center_at(g.spreads if kind == "spread" else g.totals, kind,
                                d.utc_ts(o.tip) - hours * 3600)
                base = o.book_margin if kind == "spread" else o.book_total
                y = o.home_score - o.away_score if kind == "spread" else o.home_score + o.away_score
                if k is not None and base is not None:
                    miss_k.append(abs(y - k))
                    miss_o.append(abs(y - base))
            rows.append({"market": kind, "hours": hours, "strikes": n, "gap": gap, "se": se,
                         "games": len(miss_k),
                         "miss_kalshi": sum(miss_k) / len(miss_k) if miss_k else float("nan"),
                         "miss_opener": sum(miss_o) / len(miss_o) if miss_o else float("nan")})
    return rows


def opening_rules(games: list[d.ReplayGame]) -> list[dict]:
    """Kevin's two rules exactly as the public tracker flags them at the
    opening sportsbook price, scored by result and by how far Kalshi's
    closing center ended up from the line taken (points of line value)."""
    out = []
    for label, bet_type, floor, pick, ceiling in (
            ("spreads 1%+", "Spread", 0.01, None, 9.0),
            ("spreads the model passes on (edge below 0), for comparison", "Spread", -9.0, None, 0.0),
            ("unders 3%+", "Total", 0.03, "Under", 9.0),
            ("unders the model passes on (edge below 0), for comparison", "Total", -9.0, "Under", 0.0)):
        clv, res = defaultdict(list), defaultdict(list)
        for g in games:
            o = g.opener
            tip = d.utc_ts(o.tip)
            kc = d.center_at(g.spreads if bet_type == "Spread" else g.totals,
                             "spread" if bet_type == "Spread" else "total", tip)
            for bt, sel, line, odds, edge, result in o.tracker_rows:
                if bt != bet_type or edge < floor or edge >= ceiling or (pick and sel != pick):
                    continue
                if result in ("Win", "Loss") and odds:
                    pay = odds / 100 if odds > 0 else 100 / -odds
                    res[o.day].append((pay if result == "Win" else -1.0, 1.0))
                if kc is not None:
                    value = (kc if sel == o.home else -kc) + line if bet_type == "Spread" else line - kc
                    clv[o.day].append((value, 1.0))
        roi, roi_se, n = ratio(res)
        v, v_se, nv = ratio(clv)
        beat = sum(1 for day in clv.values() for x, _ in day if x > 0)
        out.append({"rule": label, "graded": n, "roi": roi, "roi_se": roi_se,
                    "with_kalshi_close": nv, "line_value_pts": v, "line_value_se": v_se,
                    "beat_close_share": beat / nv if nv else float("nan")})
    return out


def drop_mismatched(games: list[d.ReplayGame], limit: float = 8.0) -> tuple[list[d.ReplayGame], list[str]]:
    """A game whose opening spread sits more than `limit` points from Kalshi's
    center an hour before tip is a wrong pairing or a bad line, not a signal."""
    keep, odd = [], []
    for g in games:
        k = d.center_at(g.spreads, "spread", d.utc_ts(g.opener.tip) - 3600)
        if k is not None and g.opener.book_margin is not None and abs(k - g.opener.book_margin) > limit:
            odd.append(g.key)
        else:
            keep.append(g)
    return keep, odd


# --- Report ------------------------------------------------------------------

def _pm(x, se, scale=100.0, digits=1):
    if x != x:
        return "n/a"
    return f"{x * scale:+.{digits}f} ± {se * scale:.{digits}f}" if se == se else f"{x * scale:+.{digits}f}"


def report(games, missed, all_bets: dict[str, list[Bet]], split: str) -> str:
    L = []
    days = sorted({g.opener.day for g in games})
    L.append("# Backtest replay")
    L.append("")
    L.append(f"{len(games)} games matched to a model number and Kalshi price history, "
             f"{days[0]} to {days[-1]} ({len(days)} game days). "
             f"{len(missed)} Kalshi games were left out: no opening snapshot to pair with, or an opening "
             "line more than 8 points from Kalshi's.")
    L.append("Every ± is one standard error with a day of games as one observation. "
             "Roughly, a result needs to be 2 standard errors from zero to mean anything.")
    L.append("")
    L.append("## 0. Is Kalshi's own price right?")
    L.append("")
    L.append("Strikes priced 20 to 80 cents. Average miss is how far the final margin or total "
             "landed from each number, in points; smaller is sharper.")
    L.append("")
    L.append("| Market | Hours before tip | Strikes | Yes win rate minus price, pts | Games | Avg miss, Kalshi center | Avg miss, opening line |")
    L.append("|---|---|---|---|---|---|---|")
    for r in kalshi_calibration(games):
        L.append(f"| {r['market']} | {r['hours']} | {r['strikes']} | {_pm(r['gap'], r['se'])} | {r['games']} | "
                 f"{r['miss_kalshi']:.2f} | {r['miss_opener']:.2f} |")
    L.append("")
    L.append("## 1. The current rules at the opening sportsbook price")
    L.append("")
    L.append("| Rule | Graded | ROI % | With Kalshi close | Line value, points | Beat the close |")
    L.append("|---|---|---|---|---|---|")
    for r in opening_rules(games):
        L.append(f"| {r['rule']} | {r['graded']} | {_pm(r['roi'], r['roi_se'])} | {r['with_kalshi_close']} | "
                 f"{_pm(r['line_value_pts'], r['line_value_se'], 1.0, 2)} | {r['beat_close_share']:.0%} |")
    L.append("")
    L.append("## 2. Does a number known in advance beat Kalshi's price?")
    L.append("")
    L.append("Slope 1: the number is right where it disagrees with Kalshi. Slope 0: it adds nothing.")
    L.append("")
    L.append("| Market | Hours before tip | Number | Predicts | Games | Slope |")
    L.append("|---|---|---|---|---|---|")
    for r in line_tests(games):
        L.append(f"| {r['market']} | {r['hours']} | {r['number']} | {r['predicts']} | {r['games']} | "
                 f"{_pm(r['slope'], r['se'], 1.0, 2)} |")
    L.append("")
    L.append("## 3. Trading replay on Kalshi")
    L.append("")
    L.append(f"{len(all_bets)} variations were run for each market. With that many, the best few will "
             f"look good by luck, so the fit period (through {split}) is for choosing and the test "
             "period (after) is the only fair read.")
    for market in ("spread", "under"):
        L.append("")
        L.append(f"### {'Spreads, edge 1%+' if market == 'spread' else 'Unders, edge 3%+'}")
        L.append("")
        L.append("| Variation | Period | Bets | Days | Avg price | Won | Stated | ROI % | CLV cents | Won minus stated, pts |")
        L.append("|---|---|---|---|---|---|---|---|---|---|")
        for name, bets in all_bets.items():
            mb = [b for b in bets if b.market == market]
            for period, sub in (("fit", [b for b in mb if b.day <= split]),
                                ("test", [b for b in mb if b.day > split])):
                if not sub:
                    continue
                s = scorecard(sub)
                L.append(f"| {name} | {period} | {s['bets']} | {s['days']} | {s['avg_price']:.2f} | "
                         f"{s['wins'] / s['bets']:.1%} | {s['avg_fair']:.1%} | {_pm(s['roi'], s['roi_se'])} | "
                         f"{_pm(s['clv'], s['clv_se'])} | {_pm(s['win_minus_stated'], s['win_minus_stated_se'])} |")
    return "\n".join(L) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--data", default="backtest-data", help="folder written by kalshi_history")
    ap.add_argument("--snapshots", default="", help="opening snapshot CSV; downloaded when omitted")
    ap.add_argument("--split", default=SPLIT_DAY)
    ap.add_argument("--aliases", default=str(Path(__file__).resolve().parents[2] / "data" / "team_aliases.csv"))
    args = ap.parse_args(argv)
    cache = Path(args.data)
    snap = Path(args.snapshots) if args.snapshots else d.fetch_snapshots(cache / "cbb_opening_snapshots.csv")
    openers = d.load_openers(snap)
    kalshi, bars = d.load_kalshi(cache)
    books = d.load_book_history(cache)
    games, missed = d.build_games(openers, kalshi, bars, load_aliases(args.aliases), books)
    games, odd = drop_mismatched(games)
    missed += odd
    print(f"{len(openers)} opening snapshots, {len(kalshi)} Kalshi games, {len(games)} matched, "
          f"{len(odd)} dropped for lines that disagree wildly", file=sys.stderr)
    all_bets = {}
    if not books:
        print("No sportsbook history in the data folder: the \"books\" variations are skipped.", file=sys.stderr)
    for v in variations(with_books=bool(books)):
        all_bets[v.name] = [b for g in games for b in bets_for_game(g, v)]
    text = report(games, missed, all_bets, args.split)
    (cache / "report.md").write_text(text)
    with open(cache / "bets.csv", "w", newline="") as f:
        fields = list(asdict(Bet("", "", "", "", "", 0, "", 0, 0, 0, 0, None, False)).keys()) + ["pnl"]
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for bets in all_bets.values():
            for b in bets:
                w.writerow({**asdict(b), "pnl": round(b.pnl, 4)})
    (cache / "unmatched_kalshi_games.txt").write_text("\n".join(missed) + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
