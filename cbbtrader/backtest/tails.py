"""Tail test: do Kalshi's prices away from the main line match results?

Every settled spread and total strike is placed by how far it sits from
Kalshi's own center at a fixed time before tip (at open, 12, 3 and 1 hours
out), on which side, and whether the position is the long shot or the
heavy favourite of that strike. Each bucket is then scored three ways:

  1. win rate against the mid price (is the price right, no trading costs);
  2. buying at the ask with the taker fee;
  3. resting one cent above the bid with the maker fee, as a best case
     (every order fills) and a worst case (only orders that a later trade
     before tip went through).

Every +/- treats one day of games as one observation, because strikes on
the same game, and games on the same night, win and lose together.

Usage:
    python -m cbbtrader.backtest.tails --data backtest-data --out tails-report.md
"""
from __future__ import annotations

import argparse
import math
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .. import pricing as p
from ..matching import load_aliases
from . import data as d
from .replay import SPLIT_DAY, _filled, drop_mismatched, ratio

TIMES = ("open", 12, 3, 1)          # hours before tip; "open" is Kalshi's first two-sided ladder
MAX_WIDTH = 0.10                    # skip quotes wider than 10 cents: no usable price
STEP_LABELS = {0: "main", 1: "1", 2: "2", 3: "3", 4: "4+"}
POINT_BANDS = {"spread": (2.5, 5.5, 8.5, 12.5), "total": (3.5, 7.5, 12.5, 18.5)}
PRICE_BANDS = (0.05, 0.10, 0.20, 0.35, 0.50)

# (market, wing, long shot?) -> what the position is in plain words
NAMES = {
    ("spread", "fav", True): "Favorite to win by more than the line",
    ("spread", "fav", False): "Underdog with extra points",
    ("spread", "dog", True): "Underdog to beat the line by more (or win big)",
    ("spread", "dog", False): "Favorite giving fewer points",
    ("total", "high", True): "Over a higher number",
    ("total", "high", False): "Under a higher number",
    ("total", "low", True): "Under a lower number",
    ("total", "low", False): "Over a lower number",
}


@dataclass
class Position:
    day: str
    game: str
    market: str
    when: object        # "open" or hours before tip
    wing: str           # fav / dog for spreads, high / low for totals, "main" at the center strike
    longshot: bool
    steps: int          # strikes away from the main strike, counted among strikes quoted at that time
    points: float       # points away from Kalshi's center
    hours: float        # hours before tip
    dog_side: bool | None   # spreads: True when the position wins if the underdog does better
    mid: float
    ask: float
    rest_price: float
    rest_filled: bool
    won: bool

    @property
    def taker_cost(self) -> float:
        return self.ask + p.fee_per_contract(self.ask)

    @property
    def rest_cost(self) -> float:
        return self.rest_price + p.fee_per_contract(self.rest_price, maker=True)


def _open_ts(strikes: list[d.Strike], kind: str, tip_ts: int) -> int | None:
    """End of the first hourly bar in which Kalshi's ladder has a center and
    at least three strikes quoted no wider than MAX_WIDTH."""
    stamps = sorted({b[0] for s in strikes for b in s.bars if b[0] <= tip_ts - 3600})
    for ts in stamps:
        if d.center_at(strikes, kind, ts) is None:
            continue
        tight = [1 for _s, bid, ask in d.quotes_at(strikes, ts)
                 if bid is not None and ask is not None and 0 < ask - bid <= MAX_WIDTH]
        if len(tight) >= 3:
            return ts
    return None


def positions_for_game(g: d.ReplayGame) -> list[Position]:
    out = []
    tip_ts = d.utc_ts(g.opener.tip)
    for market, strikes in (("spread", g.spreads), ("total", g.totals)):
        for when in TIMES:
            ts = _open_ts(strikes, market, tip_ts) if when == "open" else tip_ts - when * 3600
            if ts is None:
                continue
            center = d.center_at(strikes, market, ts)
            if center is None:
                continue
            quoted = [(s, bid, ask) for s, bid, ask in d.quotes_at(strikes, ts)
                      if bid is not None and ask is not None and 0 < ask - bid <= MAX_WIDTH
                      and s.result_yes is not None]
            if len(quoted) < 3:
                continue
            quoted.sort(key=lambda q: q[0].strike)
            main = min(range(len(quoted)), key=lambda i: abs(quoted[i][0].strike - center))
            for i, (s, bid, ask) in enumerate(quoted):
                step = i - main
                above = step > 0
                if market == "spread":
                    home_fav = center >= 0
                    wing = "fav" if above == home_fav else "dog"
                else:
                    wing = "high" if above else "low"
                if step == 0:
                    wing = "main"
                for yes_side in (True, False):
                    s_bid, s_ask = (bid, ask) if yes_side else (1 - ask, 1 - bid)
                    mid = (s_bid + s_ask) / 2
                    # Above the center our Yes (margin or total over the strike) is the long shot.
                    longshot = (yes_side == above) if step else mid < 0.5
                    rest = s_bid + 0.01 if s_bid + 0.01 < s_ask - 1e-9 else s_bid
                    out.append(Position(
                        g.opener.day, g.key, market, when, wing, longshot, min(abs(step), 4),
                        abs(s.strike - center), (tip_ts - ts) / 3600,
                        (yes_side != (center >= 0)) if market == "spread" else None,
                        mid, s_ask, rest,
                        _filled(s, yes_side, rest, ts, tip_ts),
                        s.result_yes if yes_side else not s.result_yes))
    return out


# --- scoring -------------------------------------------------------------------

def score(ps: list[Position]) -> dict:
    cal, take, rest, best = defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
    for x in ps:
        cal[x.day].append((x.won - x.mid, 1.0))
        best[x.day].append((x.won - x.rest_cost, 1.0))
        take[x.day].append((x.won - x.taker_cost, 1.0))
        if x.rest_filled:
            rest[x.day].append((x.won - x.rest_cost, 1.0))
    n = len(ps)
    filled = [x for x in ps if x.rest_filled]
    return {
        "n": n, "games": len({x.game for x in ps}),
        "price": sum(x.mid for x in ps) / n if n else float("nan"),
        "win": sum(x.won for x in ps) / n if n else float("nan"),
        "cal": ratio(cal), "take": ratio(take), "rest": ratio(rest), "best": ratio(best),
        "fill": len(filled) / n if n else float("nan"),
        "rest_cost": sum(x.rest_cost for x in filled) / len(filled) if filled else float("nan"),
    }


def _c(mean_se, digits=1) -> str:
    """Cents per contract with a 95% range."""
    m, se, n = mean_se
    if n == 0 or m != m:
        return "n/a"
    if se != se:
        return f"{m * 100:+.{digits}f}"
    return f"{m * 100:+.{digits}f} ({(m - 1.96 * se) * 100:+.{digits}f} to {(m + 1.96 * se) * 100:+.{digits}f})"


def _t(mean_se) -> float:
    m, se, n = mean_se
    return m / se if n and se == se and se > 0 else float("nan")


def bucket_rows(ps: list[Position], split: str) -> list[dict]:
    """One row per market x wing x long shot/favourite x steps."""
    groups = defaultdict(list)
    for x in ps:
        if x.steps:
            groups[(x.market, x.wing, x.longshot, x.steps)].append(x)
    rows = []
    for key in sorted(groups, key=lambda k: (k[0], k[1], not k[2], k[3])):
        v = groups[key]
        rows.append({"key": key, "all": score(v),
                     "early": score([x for x in v if x.day <= split]),
                     "late": score([x for x in v if x.day > split])})
    return rows


def _table(rows: list[dict], label) -> list[str]:
    out = ["| Position | Strikes out | Contracts | Avg price | Win rate minus price, pts | "
           "Rest, best case: cents after fee | Rest, worst case: cents after fee | Worst-case fills | "
           "Take the ask: cents after fee | First half / second half, pts |",
           "|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        a = r["all"]
        out.append(
            f"| {label(r['key'])} | {STEP_LABELS[r['key'][3]]} | {a['n']} | {a['price'] * 100:.0f}c | "
            f"{_c(a['cal'])} | {_c(a['best'])} | {_c(a['rest'])} | {a['fill'] * 100:.0f}% | "
            f"{_c(a['take'])} | {r['early']['cal'][0] * 100:+.1f} / {r['late']['cal'][0] * 100:+.1f} |")
    return out


def report(ps: list[Position], games: int, days: int, split: str) -> str:
    L = ["# Tail test: Kalshi prices away from the main line, against results", "",
         f"{games} games, {days} game days. Every strike is placed by how many strikes it sits from "
         "Kalshi's own main line at that moment. Ranges in brackets are 95% ranges with one day of games "
         "as one observation. A range that includes zero means the data cannot tell that bucket from a "
         "fair price; it does not mean the bucket is fair.", "",
         "Reading the columns: \"Win rate minus price\" is the pure pricing test at the midpoint, no costs. "
         "A resting order posts one cent above the best bid at that time and pays the maker fee. Hourly "
         "history cannot say exactly which resting orders would fill, so there are two columns. \"Best case\" "
         "assumes every order fills. \"Worst case\" counts only orders that a later trade before tip went "
         "straight through, which are the ones the market moved against. The truth sits between the two. "
         "\"Take the ask\" buys at the ask with the taker fee.", ""]
    all_rows = {}
    for when in TIMES:
        sub = [x for x in ps if x.when == when]
        rows = bucket_rows(sub, split)
        all_rows[when] = rows
        title = "At Kalshi's open" if when == "open" else f"{when} hours before tip"
        L += [f"## {title}", ""]
        if when == "open" and sub:
            hrs = sorted(x.hours for x in sub)
            L += [f"\"Open\" is the first hour in which at least three strikes are quoted no wider than "
                  f"{MAX_WIDTH * 100:.0f} cents: median {hrs[len(hrs) // 2]:.0f} hours before tip "
                  f"(middle half {hrs[len(hrs) // 4]:.0f} to {hrs[3 * len(hrs) // 4]:.0f}).", ""]
        for market in ("spread", "total"):
            L += [f"### {market.capitalize()}s", ""]
            L += _table([r for r in rows if r["key"][0] == market], lambda k: NAMES[k[:3]])
            main = score([x for x in sub if x.market == market and x.steps == 0 and x.longshot])
            L += ["", f"Main strike for comparison (cheaper side): {main['n']} contracts, win rate minus price "
                  f"{_c(main['cal'])} pts, rest best case {_c(main['best'])}, worst case {_c(main['rest'])} cents "
                  f"({main['fill'] * 100:.0f}% filled).", ""]

    # How many buckets stand out, against how many chance alone would produce.
    L += ["## How much of this could be chance", ""]
    L += ["| Time | Buckets | Beyond 2 standard errors on the pricing test | Expected by chance | Beyond 3 | "
          "Same sign in both halves and beyond 2 |", "|---|---|---|---|---|---|"]
    for when, rows in all_rows.items():
        ts = [(_t(r["all"]["cal"]), r) for r in rows if r["all"]["n"] >= 100]
        big2 = [r for t, r in ts if abs(t) > 2]
        big3 = [r for t, r in ts if abs(t) > 3]
        both = [r for r in big2 if r["early"]["cal"][0] * r["late"]["cal"][0] > 0]
        L.append(f"| {when if when == 'open' else str(when) + 'h'} | {len(ts)} | {len(big2)} | "
                 f"{len(ts) * 0.05:.1f} | {len(big3)} | {len(both)} |")
    L += ["", "Buckets are not independent of each other: the long shot and the favourite of the same strike "
          "are mirror images, and the four time points reuse the same games.", ""]

    L += ["## Spreads: underdog side against favorite side, whatever the strike", "",
          "This cut was added after seeing the tables above, so treat it as a lead to test on new games, "
          "not as a finding. The underdog side of a strike is the position that wins when the underdog "
          "does better than that number.", "",
          "| Time | Strikes | Contracts | Avg price | Underdog side: win rate minus price, pts | "
          "Rest, best case | Rest, worst case | Take the ask | First half / second half, pts |",
          "|---|---|---|---|---|---|---|---|---|"]
    for when in TIMES:
        for name, pick in (("main strike", lambda x: x.steps == 0), ("1 or 2 out", lambda x: 1 <= x.steps <= 2),
                           ("3 or more out", lambda x: x.steps >= 3), ("all", lambda x: True)):
            v = [x for x in ps if x.when == when and x.market == "spread" and x.dog_side and pick(x)]
            if not v:
                continue
            a = score(v)
            e, l = score([x for x in v if x.day <= split]), score([x for x in v if x.day > split])
            L.append(f"| {when if when == 'open' else str(when) + 'h'} | {name} | {a['n']} | {a['price'] * 100:.0f}c | "
                     f"{_c(a['cal'])} | {_c(a['best'])} | {_c(a['rest'])} | {_c(a['take'])} | "
                     f"{e['cal'][0] * 100:+.1f} / {l['cal'][0] * 100:+.1f} |")
    L += [""]

    L += ["## By distance in points instead of strikes (at open)", "",
          "Strike spacing is uneven (2 to 5 points), so the same test by points from Kalshi's center.", ""]
    sub = [x for x in ps if x.when == "open" and x.steps]
    L += ["| Position | Points from center | Contracts | Avg price | Win rate minus price, pts | "
          "Rest, best case | Rest, worst case | Worst-case fills |", "|---|---|---|---|---|---|---|---|"]
    for market in ("spread", "total"):
        edges = POINT_BANDS[market]
        groups = defaultdict(list)
        for x in sub:
            if x.market != market:
                continue
            band = sum(x.points > e for e in edges)
            groups[(x.wing, not x.longshot, band)].append(x)
        for (wing, notlong, band), v in sorted(groups.items()):
            lo = 0 if band == 0 else edges[band - 1]
            name = f"{lo:g} to {edges[band]:g}" if band < len(edges) else f"over {edges[-1]:g}"
            a = score(v)
            L.append(f"| {NAMES[(market, wing, not notlong)]} | {name} | {a['n']} | {a['price'] * 100:.0f}c | "
                     f"{_c(a['cal'])} | {_c(a['best'])} | {_c(a['rest'])} | {a['fill'] * 100:.0f}% |")

    L += ["", "## By price of the long shot (all strikes off the main line)", "",
          "The classic check for long shots being overpriced or underpriced.", "",
          "| Market | Time | Long shot price | Contracts | Avg price | Won | Win rate minus price, pts | "
          "Rest the long shot: best / worst case | Rest the other side: best / worst case |",
          "|---|---|---|---|---|---|---|---|---|"]
    for market in ("spread", "total"):
        for when in ("open", 3):
            sub = [x for x in ps if x.when == when and x.market == market and x.steps]
            lo = 0.0
            for hi in PRICE_BANDS:
                long_ = [x for x in sub if x.longshot and lo < x.mid <= hi]
                fav = [x for x in sub if not x.longshot and lo < 1 - x.mid <= hi]
                if long_:
                    a, f = score(long_), score(fav)
                    L.append(f"| {market} | {when if when == 'open' else str(when) + 'h'} | "
                             f"{lo * 100:.0f} to {hi * 100:.0f}c | {a['n']} | {a['price'] * 100:.1f}c | "
                             f"{a['win'] * 100:.1f}% | {_c(a['cal'])} | {a['best'][0] * 100:+.1f} / {a['rest'][0] * 100:+.1f} | "
                             f"{f['best'][0] * 100:+.1f} / {f['rest'][0] * 100:+.1f} |")
                lo = hi
    return "\n".join(L) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--data", default="backtest-data", help="folder written by kalshi_history")
    ap.add_argument("--snapshots", default="", help="opening snapshot CSV; downloaded when omitted")
    ap.add_argument("--split", default=SPLIT_DAY)
    ap.add_argument("--out", default="", help="report file; default is tails-report.md in the data folder")
    ap.add_argument("--aliases", default=str(Path(__file__).resolve().parents[2] / "data" / "team_aliases.csv"))
    args = ap.parse_args(argv)
    cache = Path(args.data)
    snap = Path(args.snapshots) if args.snapshots else d.fetch_snapshots(cache / "cbb_opening_snapshots.csv")
    kalshi, bars = d.load_kalshi(cache)
    games, _ = d.build_games(d.load_openers(snap), kalshi, bars, load_aliases(args.aliases))
    games, _ = drop_mismatched(games)
    ps = [x for g in games for x in positions_for_game(g)]
    print(f"{len(games)} games, {len(ps)} positions", file=sys.stderr)
    text = report(ps, len({x.game for x in ps}), len({x.day for x in ps}), args.split)
    Path(args.out or cache / "tails-report.md").write_text(text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
