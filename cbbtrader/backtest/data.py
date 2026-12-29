"""Load the three records the replay needs and line them up by game.

  1. Opening snapshots from the public trashduty/cbb repository (read only):
     the model's number and the best sportsbook line, frozen about a day
     before tip, plus final scores.
  2. Kalshi's settled strikes and their hourly bars (kalshi_history.py).
  3. Results: Kalshi's own settlement of each strike.
"""
from __future__ import annotations

import csv
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from .. import consensus as cons
from .. import pricing as p
from ..matching import match_game
from ..oddsapi import BookLine
from .kalshi_history import read_gz

SNAPSHOT_URL = "https://raw.githubusercontent.com/trashduty/cbb/main/data/cbb_opening_snapshots.csv"
ET = ZoneInfo("America/New_York")


def fetch_snapshots(path: Path) -> Path:
    """Read-only download of the public opening snapshot file."""
    req = urllib.request.Request(SNAPSHOT_URL, headers={"User-Agent": "cbb-feed"})
    with urllib.request.urlopen(req, timeout=60) as r:
        path.write_bytes(r.read())
    return path


@dataclass
class Opener:
    """What was known at the opening capture, home team's point of view."""
    event_id: str
    home: str
    away: str
    tip: datetime
    captured: datetime
    book_margin: float | None = None    # vig-free fair home margin from the opening line
    book_total: float | None = None     # vig-free fair median total from the opening line
    model_margin: float | None = None   # the ratings model's home margin
    model_total: float | None = None
    home_score: float | None = None
    away_score: float | None = None
    # Kevin's rules as the public tracker computes them, for the opening-line scorecard:
    # (bet_type, selection, line, odds, edge, result)
    tracker_rows: list[tuple] = field(default_factory=list)

    @property
    def day(self) -> str:
        return self.tip.astimezone(ET).date().isoformat()


def _num(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _side_center(kind: str, rows: list[dict]) -> float | None:
    """One fair center from the two best-book rows of a market. When both
    sides hang the same number the vig comes out in proportion; otherwise
    each side is read alone against an even-money price and averaged."""
    sides = []
    for r in rows:
        line, odds = _num(r["line"]), _num(r["odds"])
        if line is None or odds is None or odds == 0:
            continue
        sides.append((r, line, int(odds)))
    if not sides:
        return None
    first = lambda s: s[0]["selection"] in (s[0]["home_team"], "Over")   # noqa: E731
    a = [s for s in sides if first(s)]
    b = [s for s in sides if not first(s)]
    f = cons.book_home_margin if kind == "spread" else cons.book_total
    if a and b:
        (_, la, oa), (_, lb, ob) = a[0], b[0]
        same = (la == -lb) if kind == "spread" else (la == lb)
        if same:
            return f(BookLine("open", la, oa, ob, None))
        la2 = la
        lb2 = -lb if kind == "spread" else lb
        return (f(BookLine("open", la2, -110, -110, None)) + f(BookLine("open", lb2, -110, -110, None))) / 2
    _, line, _ = (a or b)[0]
    if b and kind == "spread":
        line = -line
    return f(BookLine("open", line, -110, -110, None))


def load_openers(path: Path) -> list[Opener]:
    by_event: dict[str, list[dict]] = defaultdict(list)
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            by_event[r["event_id"]].append(r)
    out = []
    for eid, rows in by_event.items():
        r0 = rows[0]
        # A few games were captured twice; the earliest capture is the opener.
        t0 = min(r["captured_at"] for r in rows)
        rows = [r for r in rows if r["captured_at"] == t0]
        o = Opener(eid, r0["home_team"], r0["away_team"],
                   datetime.fromisoformat(r0["commence_time"]), datetime.fromisoformat(t0),
                   home_score=_num(r0["home_score"]), away_score=_num(r0["away_score"]))
        spread = [r for r in rows if r["bet_type"] == "Spread"]
        total = [r for r in rows if r["bet_type"] == "Total"]
        o.book_margin = _side_center("spread", spread)
        o.book_total = _side_center("total", total)
        for r in spread:
            m = _num(r["model_prediction"])
            if m is not None:
                o.model_margin = -m if r["selection"] == o.home else m
                break
        for r in total:
            m = _num(r["model_prediction"])
            if m is not None:
                o.model_total = m
                break
        for r in spread + total:
            if _num(r["line"]) is not None and _num(r["edge"]) is not None:
                o.tracker_rows.append((r["bet_type"], r["selection"], _num(r["line"]),
                                       _num(r["odds"]), _num(r["edge"]), r["result"]))
        out.append(o)
    return sorted(out, key=lambda o: o.tip)


@dataclass
class Strike:
    ticker: str
    kind: str               # "spread" or "total"
    strike: float           # home-margin strike for spreads (negative on the away ladder)
    flipped: bool           # True when Kalshi's Yes is the away team: our Yes is Kalshi's No
    result_yes: bool | None # settled outcome of OUR Yes (home margin or total over the strike)
    volume: float
    bars: list[tuple] = field(default_factory=list)   # (end_ts, bid, ask, traded_low, traded_high), our Yes


@dataclass
class KalshiGame:
    key: str
    teams: tuple[str, str]
    close: datetime
    opened: datetime
    raw: list[dict] = field(default_factory=list)


@dataclass
class ReplayGame:
    opener: Opener
    key: str
    spreads: list[Strike]
    totals: list[Strike]
    # Sportsbook consensus at each past snapshot before tip, oldest first:
    # (unix time, fair home margin or None, fair median total or None)
    books: list[tuple] = field(default_factory=list)


def _px(text) -> float | None:
    v = _num(text)
    return v if v is not None and 0.0 < v < 1.0 else None


def load_kalshi(cache: Path) -> tuple[dict[str, KalshiGame], dict[str, list[dict]]]:
    games: dict[str, KalshiGame] = {}
    for m in read_gz(cache / "kalshi_markets.csv.gz"):
        if not m["close_time"] or not m["open_time"]:
            continue
        close = datetime.fromisoformat(m["close_time"].replace("Z", "+00:00"))
        opened = datetime.fromisoformat(m["open_time"].replace("Z", "+00:00"))
        g = games.get(m["game_key"])
        if g is None:
            g = games[m["game_key"]] = KalshiGame(m["game_key"], (m["title_a"], m["title_b"]), close, opened)
        if m["title_a"] and not g.teams[0]:
            g.teams = (m["title_a"], m["title_b"])
        g.close, g.opened = max(g.close, close), min(g.opened, opened)
        g.raw.append(m)
    bars: dict[str, list[dict]] = defaultdict(list)
    for b in read_gz(cache / "kalshi_bars.csv.gz"):
        bars[b["ticker"]].append(b)
    return games, bars


def load_book_history(cache: Path, min_books: int = 3, max_age_hours: float = 3.0) -> dict[str, list[tuple]]:
    """Per Odds API event id, the sportsbook consensus at every snapshot
    taken before tip (oddsapi_history.py). Same rule as the daily feed: the
    median across at least min_books books quoted in the last max_age_hours."""
    lines: dict[tuple, dict[str, list[BookLine]]] = defaultdict(lambda: {"spread": [], "total": []})
    for r in read_gz(cache / "book_history.csv.gz"):
        if not r["event_id"]:
            continue
        asked = int(r["asked_ts"])
        if datetime.fromisoformat(r["commence"]).timestamp() <= asked:
            continue                    # already tipped: an in-game line
        upd = datetime.fromisoformat(r["updated"]) if r["updated"] else None
        lines[(r["event_id"], asked)][r["market"]].append(
            BookLine(r["book"], float(r["point"]), int(r["price_a"]), int(r["price_b"]), upd))
    out: dict[str, list[tuple]] = defaultdict(list)
    for (eid, asked), by in sorted(lines.items(), key=lambda kv: kv[0][1]):
        now = datetime.fromtimestamp(asked, timezone.utc)
        m = cons.consensus(by["spread"], "spread", now, min_books, max_age_hours)
        t = cons.consensus(by["total"], "total", now, min_books, max_age_hours)
        if m or t:
            out[eid].append((asked, m.center if m else None, t.center if t else None))
    return out


def _strike(m: dict, bars: list[dict], home_is_first: bool, teams: tuple[str, str]) -> Strike | None:
    k = float(m["strike"])
    flipped = False
    if m["kind"] == "spread":
        home = teams[0] if home_is_first else teams[1]
        if m["team"] not in teams:
            return None
        if m["team"] != home:
            # "Away wins by over k" is the complement of "home margin over -k".
            flipped, k = True, -k
    res = {"yes": True, "no": False}.get(m["result"])
    if res is not None and flipped:
        res = not res
    s = Strike(m["ticker"], m["kind"], k, flipped, res, _num(m["volume"]) or 0.0)
    for b in sorted(bars, key=lambda b: int(b["end_ts"])):
        bid, ask = _px(b["bid"]), _px(b["ask"])
        lo, hi = _px(b["trade_low"]), _px(b["trade_high"])
        if flipped:
            bid, ask = (None if ask is None else 1 - ask), (None if bid is None else 1 - bid)
            lo, hi = (None if hi is None else 1 - hi), (None if lo is None else 1 - lo)
        s.bars.append((int(b["end_ts"]), bid, ask, lo, hi))
    return s


def build_games(openers: list[Opener], kalshi: dict[str, KalshiGame], bars: dict[str, list[dict]],
                aliases=None, books: dict[str, list[tuple]] | None = None) -> tuple[list[ReplayGame], list[str]]:
    """Pair every Kalshi game with its opening snapshot. Returns the pairs
    and the Kalshi games left without one."""
    events = [SimpleNamespace(commence=o.tip, home=o.home, away=o.away, opener=o) for o in openers]
    events.sort(key=lambda e: e.commence)
    out, missed, used = [], [], set()
    for g in sorted(kalshi.values(), key=lambda g: g.close):
        if not g.teams[0]:
            missed.append(g.key)
            continue
        # Kalshi closes a game's markets when it ends, about 2h15m after tip.
        when = g.close - timedelta(hours=2, minutes=15)
        near = [e for e in events if abs(e.commence - when) <= timedelta(hours=8)]
        hit = match_game(SimpleNamespace(teams=g.teams, when=when), near, aliases, window_hours=8.0,
                         allow_one=True)
        # A one-name match is accepted only when the tip times also agree closely.
        loose = hit and hit[2] == "one" and abs(hit[0].commence - when) <= timedelta(minutes=45)
        if not hit or not (hit[2] == "both" or loose) or hit[0].opener.event_id in used:
            missed.append(g.key)
            continue
        ev, home_is_first, _ = hit
        used.add(ev.opener.event_id)
        strikes = [s for s in (_strike(m, bars.get(m["ticker"], []), home_is_first, g.teams)
                               for m in g.raw) if s is not None and s.bars]
        out.append(ReplayGame(ev.opener, g.key,
                              sorted((s for s in strikes if s.kind == "spread"), key=lambda s: s.strike),
                              sorted((s for s in strikes if s.kind == "total"), key=lambda s: s.strike),
                              (books or {}).get(ev.opener.event_id, [])))
    return out, missed


def quotes_at(strikes: list[Strike], ts: int, max_age: int = 3600) -> list[tuple[Strike, float | None, float | None]]:
    """Bid and ask of each strike at the end of the last bar that closed at
    or before ts, ignoring bars older than max_age seconds."""
    out = []
    for s in strikes:
        last = None
        for b in s.bars:
            if b[0] > ts:
                break
            last = b
        if last is not None and ts - last[0] <= max_age:
            out.append((s, last[1], last[2]))
    return out


def center_at(strikes: list[Strike], kind: str, ts: int) -> float | None:
    """Kalshi's own implied fair margin or median total at ts."""
    qs = [p.StrikeQuote(s.strike, bid, ask) for s, bid, ask in quotes_at(strikes, ts)]
    return p.implied_center(qs, kind) if len([q for q in qs if q.yes_bid and q.yes_ask]) >= 2 else None


def utc_ts(d: datetime) -> int:
    return int(d.astimezone(timezone.utc).timestamp())
