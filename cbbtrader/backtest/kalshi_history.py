"""Download Kalshi's price history for settled college basketball spread and
total markets. Public endpoints, no key, read-only.

Two files are written to the cache folder:

  kalshi_markets.csv.gz   one row per strike: game, team, strike, open and
                          close times, result, volume
  kalshi_bars.csv.gz      hourly bars per strike: bid and ask at the end of
                          the hour, their range inside it, traded range, volume

Kalshi keeps recent markets on its live endpoints and moves older ones to an
archive (`/historical/...`). The archive serves bars one market at a time, so
it is much slower; `--archive` turns it on.

Run again at any time: games already in the cache are skipped.

    python3 -m cbbtrader.backtest.kalshi_history --out backtest-data
"""
from __future__ import annotations

import argparse
import csv
import gzip
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from ..kalshi import SPREAD_SERIES, TOTAL_SERIES, _get

MARKET_FIELDS = ["ticker", "event_ticker", "game_key", "kind", "title_a", "title_b", "team",
                 "strike", "open_time", "close_time", "result", "expiration_value", "volume", "tier"]
BAR_FIELDS = ["ticker", "end_ts", "bid", "ask", "bid_high", "bid_low", "ask_high", "ask_low",
              "trade_high", "trade_low", "trade_close", "volume", "open_interest"]
_SPREAD_RE = re.compile(r"^(.*) wins by over ([\d.]+) points$")
_TITLE_SUFFIX_RE = re.compile(r":\s*(Spread|Point Total|Total Points)\s*$")
PAUSE = 1.1


def _ts(text: str) -> int:
    return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())


def _get_patient(path: str, params: dict) -> dict:
    """The public limit is about one call a second and is shared, so wait out
    a refusal instead of failing the whole download."""
    for attempt in range(8):
        try:
            return _get(path, params, retries=4)
        except Exception as e:      # noqa: BLE001  (urllib raises several kinds)
            if attempt == 7:
                raise
            print(f"  waiting after {type(e).__name__} on {path}", file=sys.stderr)
            time.sleep(20 + 10 * attempt)
    raise RuntimeError("unreachable")


def _market_row(m: dict, kind: str, title: str, tier: str) -> dict | None:
    if m.get("strike_type") != "greater" or m.get("floor_strike") is None:
        return None
    title = _TITLE_SUFFIX_RE.sub("", title or "")
    parts = [t.strip() for t in title.split(" vs ")]
    a, b = (parts + ["", ""])[:2]
    team = ""
    if kind == "spread":
        hit = _SPREAD_RE.match(m.get("yes_sub_title") or m.get("title") or "")
        if not hit:
            return None
        team = hit.group(1)
    return {
        "ticker": m["ticker"], "event_ticker": m["event_ticker"],
        "game_key": m["event_ticker"].split("-", 1)[-1], "kind": kind,
        "title_a": a, "title_b": b, "team": team, "strike": m["floor_strike"],
        "open_time": m.get("open_time", ""), "close_time": m.get("close_time", ""),
        "result": m.get("result", ""), "expiration_value": m.get("expiration_value", ""),
        "volume": m.get("volume_fp", m.get("volume", "")), "tier": tier,
    }


def fetch_settled_live(series: str, kind: str) -> list[dict]:
    """Newest first. Events whose markets have moved to the archive come back
    with no markets, so two empty pages in a row mean the live ones are done."""
    rows, cursor, empty = [], "", 0
    while True:
        params = {"series_ticker": series, "status": "settled",
                  "with_nested_markets": "true", "limit": 200}
        if cursor:
            params["cursor"] = cursor
        page = _get_patient("events", params)
        before = len(rows)
        for ev in page.get("events", []):
            for m in ev.get("markets", []):
                row = _market_row(m, kind, ev.get("title", ""), "live")
                if row:
                    rows.append(row)
        cursor = page.get("cursor") or ""
        empty = empty + 1 if len(rows) == before else 0
        print(f"  {series}: {len(rows)} strikes so far", file=sys.stderr)
        if not cursor or empty >= 2:
            return rows
        time.sleep(PAUSE)


def fetch_settled_archive(series: str, kind: str) -> list[dict]:
    """Archived markets carry no event title, so team names for totals are
    filled in from the same game's spread markets where there are any."""
    rows, cursor = [], ""
    while True:
        params = {"series_ticker": series, "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        page = _get_patient("historical/markets", params)
        for m in page.get("markets", []):
            row = _market_row(m, kind, "", "archive")
            if row:
                rows.append(row)
        cursor = page.get("cursor") or ""
        print(f"  {series} archive: {len(rows)} strikes so far", file=sys.stderr)
        if not cursor:
            return rows
        time.sleep(PAUSE)


def _f(d: dict | None, key: str) -> str:
    if not d:
        return ""
    v = d.get(key + "_dollars", d.get(key))
    return "" if v is None else str(v)


def _bar_row(ticker: str, c: dict) -> dict:
    bid, ask, px = c.get("yes_bid") or {}, c.get("yes_ask") or {}, c.get("price") or {}
    return {
        "ticker": ticker, "end_ts": c["end_period_ts"],
        "bid": _f(bid, "close"), "ask": _f(ask, "close"),
        "bid_high": _f(bid, "high"), "bid_low": _f(bid, "low"),
        "ask_high": _f(ask, "high"), "ask_low": _f(ask, "low"),
        "trade_high": _f(px, "high"), "trade_low": _f(px, "low"), "trade_close": _f(px, "close"),
        "volume": c.get("volume_fp", c.get("volume", "")),
        "open_interest": c.get("open_interest_fp", c.get("open_interest", "")),
    }


def bars_for_game(markets: list[dict]) -> list[dict]:
    """Hourly bars for every strike of one game, open to close."""
    start = min(_ts(m["open_time"]) for m in markets) - 3600
    end = max(_ts(m["close_time"]) for m in markets) + 3600
    out = []
    live = [m["ticker"] for m in markets if m["tier"] == "live"]
    for i in range(0, len(live), 90):
        page = _get_patient("markets/candlesticks", {
            "market_tickers": ",".join(live[i:i + 90]),
            "start_ts": start, "end_ts": end, "period_interval": 60})
        for mk in page.get("markets", []):
            out.extend(_bar_row(mk["market_ticker"], c) for c in mk.get("candlesticks", []))
        time.sleep(PAUSE)
    for m in markets:
        if m["tier"] != "archive":
            continue
        page = _get_patient(f"historical/markets/{m['ticker']}/candlesticks", {
            "start_ts": start, "end_ts": end, "period_interval": 60})
        out.extend(_bar_row(m["ticker"], c) for c in page.get("candlesticks", []))
        time.sleep(PAUSE)
    return out


def read_gz(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with gzip.open(path, "rt", newline="") as f:
        return list(csv.DictReader(f))


def _write_gz(path: Path, fields: list[str], rows: list[dict]) -> None:
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    tmp.replace(path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", default="backtest-data")
    ap.add_argument("--archive", action="store_true",
                    help="also fetch games Kalshi has moved to its archive (slow)")
    ap.add_argument("--max-games", type=int, default=0, help="stop after this many new games")
    ap.add_argument("--pause", type=float, default=1.1, help="seconds between calls")
    ap.add_argument("--skip-list", action="store_true",
                    help="reuse the strike list already in the data folder and only fetch missing bars")
    args = ap.parse_args(argv)
    globals()["PAUSE"] = args.pause
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    mpath, bpath = out / "kalshi_markets.csv.gz", out / "kalshi_bars.csv.gz"

    markets = []
    for series, kind in (() if args.skip_list else ((SPREAD_SERIES, "spread"), (TOTAL_SERIES, "total"))):
        markets += fetch_settled_live(series, kind)
        time.sleep(PAUSE)
        if args.archive:
            markets += fetch_settled_archive(series, kind)
            time.sleep(PAUSE)
    known = {m["ticker"]: m for m in read_gz(mpath)}
    known.update({m["ticker"]: m for m in markets})
    markets = sorted(known.values(), key=lambda m: (m["game_key"], m["kind"], m["team"], float(m["strike"])))
    _write_gz(mpath, MARKET_FIELDS, markets)

    bars = read_gz(bpath)
    done = {b["ticker"] for b in bars}
    games: dict[str, list[dict]] = {}
    for m in markets:
        if m["tier"] == "live" or args.archive:
            games.setdefault(m["game_key"], []).append(m)
    todo = [k for k, ms in games.items() if not any(m["ticker"] in done for m in ms)]
    print(f"{len(markets)} strikes, {len(games)} games, {len(todo)} games to fetch", file=sys.stderr)
    for n, key in enumerate(todo, 1):
        bars.extend(bars_for_game(games[key]))
        if n % 25 == 0 or n == len(todo):
            _write_gz(bpath, BAR_FIELDS, bars)
            print(f"  {n}/{len(todo)} games, {len(bars)} bars", file=sys.stderr)
        if args.max_games and n >= args.max_games:
            _write_gz(bpath, BAR_FIELDS, bars)
            break
    print(f"wrote {mpath} and {bpath} at {datetime.now(timezone.utc):%Y-%m-%d %H:%MZ}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
