"""Download past sportsbook spreads and totals from The Odds API's history.

This is what lets the replay price each game off the sportsbook lines that
were live at the decision time, which is what the daily feed trades on.

COST. Each snapshot of the whole slate costs 20 credits (10 per market, two
markets, one region). The run stops at `--max-credits` and never takes the
key's balance below `--keep`. Snapshots already in the cache are skipped, so
a second run only pays for what is new.

    ODDS_API_KEY=... python3 -m cbbtrader.backtest.oddsapi_history \\
        --out backtest-data --start 2026-11-14 --end 2026-12-25 \\
        --hours 11,13,15,17,19,21 --max-credits 6600

The key is read from ODDS_API_KEY and is never written to a file or printed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from ..oddsapi import parse
from .kalshi_history import _write_gz, read_gz

URL = "https://api.the-odds-api.com/v4/historical/sports/basketball_ncaab/odds"
ET = ZoneInfo("America/New_York")
COST = 20
FIELDS = ["asked_ts", "snapshot_ts", "event_id", "home", "away", "commence", "market",
          "book", "point", "price_a", "price_b", "updated"]


def snapshot_times(start: date, end: date, hours: list[int]) -> list[datetime]:
    """The chosen Eastern clock hours on every day from start to end."""
    out, day = [], start
    while day <= end:
        out += [datetime.combine(day, time(h), ET).astimezone(timezone.utc) for h in hours]
        day += timedelta(days=1)
    return out


def plan(times: list[datetime], have: set[int], max_credits: int) -> list[datetime]:
    todo = [t for t in times if int(t.timestamp()) not in have]
    return todo[:max(max_credits // COST, 0)]


def fetch_snapshot(when: datetime, api_key: str) -> tuple[dict, int | None]:
    query = urllib.parse.urlencode({
        "apiKey": api_key, "regions": "us", "markets": "spreads,totals",
        "oddsFormat": "american", "dateFormat": "iso",
        "date": when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    try:
        with urllib.request.urlopen(f"{URL}?{query}", timeout=60) as r:
            left = r.headers.get("x-requests-remaining")
            return json.load(r), (int(float(left)) if left not in (None, "") else None)
    except Exception as e:
        # Never let the URL (which holds the key) reach a log.
        raise RuntimeError(f"Odds API history request failed: {type(e).__name__} "
                           f"{getattr(e, 'code', '')}".strip()) from None


def rows_from(asked: datetime, payload: dict) -> list[dict]:
    snap = payload.get("timestamp") or ""
    out = []
    for ev in parse(payload.get("data") or []):
        for market, lines in (("spread", ev.spreads), ("total", ev.totals)):
            for l in lines:
                out.append({
                    "asked_ts": int(asked.timestamp()), "snapshot_ts": snap, "event_id": ev.id,
                    "home": ev.home, "away": ev.away, "commence": ev.commence.isoformat(),
                    "market": market, "book": l.book, "point": l.point,
                    "price_a": l.price_a, "price_b": l.price_b,
                    "updated": l.updated.isoformat() if l.updated else ""})
    if not out:
        # Remember an empty slate so it is not paid for twice.
        out.append({k: "" for k in FIELDS} | {"asked_ts": int(asked.timestamp()), "snapshot_ts": snap})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default="backtest-data")
    ap.add_argument("--start", default="", help="first day, YYYY-MM-DD (Eastern); default: the first "
                                                "day with Kalshi history in the data folder")
    ap.add_argument("--end", default="", help="last day, YYYY-MM-DD (Eastern); default: yesterday")
    ap.add_argument("--hours", default="11,13,15,17,19,21", help="Eastern clock hours to sample each day")
    ap.add_argument("--max-credits", type=int, required=True, help="most credits this run may spend")
    ap.add_argument("--keep", type=int, default=3000, help="stop if the key's balance would fall below this")
    ap.add_argument("--dry-run", action="store_true", help="print the plan and cost, spend nothing")
    args = ap.parse_args(argv)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / "book_history.csv.gz"
    rows = read_gz(path)
    have = {int(r["asked_ts"]) for r in rows}
    hours = [int(h) for h in args.hours.split(",") if h.strip()]
    if not args.start:
        closes = [m["close_time"] for m in read_gz(out / "kalshi_markets.csv.gz") if m["close_time"]]
        if not closes:
            print("No Kalshi history in the data folder yet, so give --start.", file=sys.stderr)
            return 1
        args.start = min(closes)[:10]
    end = date.fromisoformat(args.end) if args.end else datetime.now(ET).date() - timedelta(days=1)
    times = snapshot_times(date.fromisoformat(args.start), end, hours)
    todo = plan(times, have, args.max_credits)
    print(f"{len(times)} snapshots in range, {len(times) - len([t for t in times if int(t.timestamp()) not in have])} "
          f"already cached, {len(todo)} to fetch, at most {len(todo) * COST} credits")
    if args.dry_run or not todo:
        return 0
    key = os.environ.get("ODDS_API_KEY")
    if not key:
        print("ODDS_API_KEY is not set", file=sys.stderr)
        return 1
    spent = 0
    for n, when in enumerate(todo, 1):
        payload, left = fetch_snapshot(when, key)
        rows.extend(rows_from(when, payload))
        spent += COST
        if n % 20 == 0 or n == len(todo):
            _write_gz(path, FIELDS, rows)
            print(f"  {n}/{len(todo)} snapshots, about {spent} credits spent, {left} left on the key")
        if left is not None and left - COST < args.keep:
            _write_gz(path, FIELDS, rows)
            print(f"Stopped early to keep {args.keep} credits on the key ({left} left).")
            break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
