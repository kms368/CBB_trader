"""One run of the feed: sportsbook lines and Kalshi quotes into the pricing
formulas, every strike logged, and the strikes that pass the rules listed.

    ODDS_API_KEY=... python3 -m cbbtrader.feed

Read-only. It places no orders. Without ODDS_API_KEY it still logs Kalshi's
quotes, centered on Kalshi's own prices, and lists no signals.

Rules (edge is dollars per contract after Kalshi's taker fee, so 0.01 = 1%):
  spreads: either side at 0.01 or better
  totals:  unders only (the No side of "over X") at 0.03 or better
"""
from __future__ import annotations

import argparse
import csv
import gzip
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import consensus as cons
from . import kalshi, matching, oddsapi
from . import pricing as p

FIELDS = ["captured_at", "game", "teams", "tip_time", "minutes_to_tip", "market", "team",
          "strike", "ticker", "yes_bid", "yes_ask", "yes_bid_size", "yes_ask_size", "volume",
          "center_source", "fair_center", "books_listed", "books", "book_low", "book_high", "kalshi_center",
          "fair_yes", "take_yes", "take_no", "rest_yes", "rest_no", "match", "signal", "bet"]


def _r(x, n=4):
    return "" if x is None else round(x, n)


def _other(game, team):
    return game.teams[1] if team == game.teams[0] else game.teams[0]


def build_rows(games, odds_events, now, aliases=None, spread_min=0.01, under_min=0.03,
               min_books=3, max_age_hours=3.0):
    """Returns (rows, unmatched game labels)."""
    rows, unmatched = [], []
    for g in games:
        hit = matching.match_game(g, odds_events, aliases) if odds_events else None
        tip = hit[0].commence if hit else g.when
        if hit is None and odds_events:
            near = matching.nearest_games(g, odds_events, aliases)
            unmatched.append(f"{g.teams[0]} vs {g.teams[1]} ({g.key})"
                             + (f"; sportsbook games with a similar name: {'; '.join(near)}" if near else ""))
        started = tip is not None and tip <= now
        mins = "" if tip is None else round((tip - now).total_seconds() / 60)
        base = {"captured_at": now.isoformat(timespec="seconds"), "game": g.key,
                "teams": f"{g.teams[0]} vs {g.teams[1]}",
                "tip_time": "" if tip is None else tip.isoformat(timespec="minutes"),
                "minutes_to_tip": mins, "match": hit[2] if hit else ""}

        for kind, markets in (("spread", g.spreads), ("total", g.totals)):
            if not markets:
                continue
            groups = {}
            for m in markets:
                groups.setdefault(m.team, []).append(m)
            book, listed = None, ""
            if hit:
                lines = hit[0].spreads if kind == "spread" else hit[0].totals
                listed = len(lines)         # books quoting this market at all, fresh or not
                book = cons.consensus(lines, kind, now, min_books, max_age_hours)
            quotes_by = {t: [p.StrikeQuote(m.strike, m.yes_bid, m.yes_ask, m.ticker) for m in ms]
                         for t, ms in groups.items()}
            k_centers = {t: p.implied_center(q, kind) for t, q in quotes_by.items()}
            for team, ms in groups.items():
                quotes = quotes_by[team]
                k_center = k_centers[team]
                if k_center is None and kind == "spread" and k_centers.get(_other(g, team)) is not None:
                    k_center = -k_centers[_other(g, team)]   # underdog ladder has no strike near 50 cents
                sign = 1.0
                if kind == "spread" and hit:
                    home_team = g.teams[0] if hit[1] else g.teams[1]
                    sign = 1.0 if team == home_team else -1.0
                if book is not None:
                    center, source = sign * book.center, "books"
                    lo, hi = sorted((sign * book.low, sign * book.high))
                elif k_center is not None:
                    center, source, lo, hi = k_center, "kalshi", None, None
                else:
                    continue
                ladder = (p.price_spread_ladder if kind == "spread" else p.price_total_ladder)(center, quotes)
                for m, e in zip(ms, ladder):
                    signal = bet = ""
                    if source == "books" and not started:
                        if kind == "spread":
                            best = max((x for x in ((e.take_yes, "take_yes"), (e.take_no, "take_no"))
                                        if x[0] is not None), default=None)
                            if best and best[0] >= spread_min:
                                signal = best[1]
                                bet = (f"{team} -{m.strike:g}: buy Yes at {e.yes_ask:.2f}" if signal == "take_yes"
                                       else f"{_other(g, team)} +{m.strike:g}: buy No at {1 - e.yes_bid:.2f}")
                        elif e.take_no is not None and e.take_no >= under_min:
                            signal = "take_no"
                            bet = f"Under {m.strike:g}: buy No at {1 - e.yes_bid:.2f}"
                    rows.append({**base, "market": kind, "team": team, "strike": m.strike,
                                 "ticker": m.ticker, "yes_bid": _r(m.yes_bid, 2), "yes_ask": _r(m.yes_ask, 2),
                                 "yes_bid_size": m.yes_bid_size, "yes_ask_size": m.yes_ask_size,
                                 "volume": m.volume, "center_source": source, "fair_center": _r(center, 2),
                                 "books_listed": listed, "books": book.books if book else "", "book_low": _r(lo, 2),
                                 "book_high": _r(hi, 2), "kalshi_center": _r(k_center, 2),
                                 "fair_yes": _r(e.fair_yes), "take_yes": _r(e.take_yes),
                                 "take_no": _r(e.take_no), "rest_yes": _r(e.rest_yes),
                                 "rest_no": _r(e.rest_no), "signal": signal, "bet": bet})
    return rows, unmatched


def write_outputs(rows, out_dir: Path, now) -> tuple[Path, Path]:
    day = now.strftime("%Y-%m-%d")
    snap = out_dir / "snapshots" / day / f"strikes_{now.strftime('%H%M%SZ')}.csv.gz"
    snap.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(snap, "wt", newline="") as f:
        w = csv.DictWriter(f, FIELDS)
        w.writeheader()
        w.writerows(rows)
    sig = out_dir / "signals" / f"{day}.csv"
    sig.parent.mkdir(parents=True, exist_ok=True)
    new = not sig.exists()
    with sig.open("a", newline="") as f:
        w = csv.DictWriter(f, FIELDS)
        if new:
            w.writeheader()
        w.writerows(r for r in rows if r["signal"])
    return snap, sig


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="data", help="output folder (default: data)")
    ap.add_argument("--aliases", default="data/team_aliases.csv")
    ap.add_argument("--spread-min", type=float, default=0.01)
    ap.add_argument("--under-min", type=float, default=0.03)
    ap.add_argument("--min-books", type=int, default=3)
    ap.add_argument("--max-age-hours", type=float, default=3.0,
                    help="ignore a sportsbook line older than this")
    args = ap.parse_args(argv)

    now = datetime.now(timezone.utc)
    games = kalshi.fetch_games()
    print(f"Kalshi: {len(games)} games with open spread or total markets")

    odds_events = []
    if os.environ.get("ODDS_API_KEY"):
        odds_events, quota = oddsapi.fetch()
        print(f"Odds API: {len(odds_events)} games, {quota['remaining']} requests left this month")
    else:
        print("ODDS_API_KEY is not set: logging Kalshi quotes only, no signals")

    rows, unmatched = build_rows(games, odds_events, now, matching.load_aliases(args.aliases),
                                 args.spread_min, args.under_min, args.min_books, args.max_age_hours)
    snap, sig = write_outputs(rows, Path(args.out), now)
    signals = [r for r in rows if r["signal"]]
    print(f"Logged {len(rows)} strikes to {snap}")
    if odds_events:
        waiting = sorted({r["teams"] for r in rows if r["match"] and r["center_source"] != "books"})
        priced = {r["teams"] for r in rows if r["center_source"] == "books"}
        print(f"{len(priced)} games priced off sportsbooks; {len(waiting)} matched but short of "
              f"{args.min_books} fresh sportsbook lines on a market")
    for label in unmatched:
        print(f"  no sportsbook match: {label}")
    print(f"{len(signals)} strikes pass the rules (appended to {sig})")
    for r in signals:
        edge = r[r["signal"]]
        print(f"  {r['teams']:<40} {r['bet']:<45} fair {1 - r['fair_yes'] if r['signal'] == 'take_no' else r['fair_yes']:.3f}  edge {edge:+.3f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
