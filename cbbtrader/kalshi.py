"""Read-only Kalshi market data for men's college basketball spreads and totals.

Public endpoints, no API key. Nothing here can place or cancel an order.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime

BASE = "https://api.elections.kalshi.com/trade-api/v2"
SPREAD_SERIES = "KXNCAAMBSPREAD"
TOTAL_SERIES = "KXNCAAMBTOTAL"
_SPREAD_RE = re.compile(r"^(.*) wins by over ([\d.]+) points$")
_TITLE_SUFFIX_RE = re.compile(r":\s*(Spread|Point Total)\s*$")


@dataclass
class Market:
    ticker: str
    strike: float
    yes_bid: float | None
    yes_ask: float | None
    yes_bid_size: float
    yes_ask_size: float
    volume: float
    team: str = ""          # spread markets only: the team that must win by over `strike`


@dataclass
class Game:
    key: str                # e.g. 26DEC29SDSUUCLA, shared by the spread and total events
    teams: tuple[str, str]  # as written in the Kalshi event title
    when: datetime | None   # Kalshi's scheduled time for the game (UTC)
    spreads: list[Market] = field(default_factory=list)
    totals: list[Market] = field(default_factory=list)


def _get(path: str, params: dict, retries: int = 4) -> dict:
    url = f"{BASE}/{path}?{urllib.parse.urlencode(params)}"
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(
                    url, headers={"Accept": "application/json", "User-Agent": "cbb-feed"}), timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == retries - 1:
                raise
        except urllib.error.URLError:
            if attempt == retries - 1:
                raise
        time.sleep(2 ** attempt)
    raise RuntimeError("unreachable")


def fetch_open_events(series: str, pause: float = 1.1) -> list[dict]:
    """All open events of a series with their markets nested."""
    events, cursor = [], ""
    while True:
        params = {"series_ticker": series, "status": "open",
                  "with_nested_markets": "true", "limit": 200}
        if cursor:
            params["cursor"] = cursor
        page = _get("events", params)
        events.extend(page.get("events", []))
        cursor = page.get("cursor") or ""
        if not cursor:
            return events
        time.sleep(pause)   # public rate limit is about one call a second


def _price(text) -> float | None:
    """A quote in dollars, or None when that side of the book is empty."""
    try:
        v = float(text)
    except (TypeError, ValueError):
        return None
    return v if 0.0 < v < 1.0 else None


def _num(text) -> float:
    try:
        return float(text)
    except (TypeError, ValueError):
        return 0.0


def _when(text) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_events(spread_events: list[dict], total_events: list[dict]) -> list[Game]:
    """Group the spread and total events of each game into one Game."""
    games: dict[str, Game] = {}
    for kind, events in (("spread", spread_events), ("total", total_events)):
        for ev in events:
            key = ev["event_ticker"].split("-", 1)[-1]
            title = _TITLE_SUFFIX_RE.sub("", ev.get("title", ""))
            parts = [t.strip() for t in title.split(" vs ")]
            if len(parts) == 2 and ": " in parts[0]:
                parts[0] = parts[0].split(": ", 1)[1].strip()   # "First Four: Texas vs ..." names an event
            if len(parts) != 2:
                continue
            g = games.setdefault(key, Game(key=key, teams=(parts[0], parts[1]), when=None))
            for m in ev.get("markets", []):
                if m.get("status") != "active" or m.get("strike_type") != "greater":
                    continue
                if m.get("floor_strike") is None:
                    continue
                g.when = g.when or _when(m.get("occurrence_datetime"))
                mk = Market(
                    ticker=m["ticker"], strike=float(m["floor_strike"]),
                    yes_bid=_price(m.get("yes_bid_dollars")), yes_ask=_price(m.get("yes_ask_dollars")),
                    yes_bid_size=_num(m.get("yes_bid_size_fp")), yes_ask_size=_num(m.get("yes_ask_size_fp")),
                    volume=_num(m.get("volume_fp")))
                if kind == "spread":
                    hit = _SPREAD_RE.match(m.get("yes_sub_title") or m.get("title") or "")
                    if not hit or hit.group(1) not in g.teams:
                        continue
                    mk.team = hit.group(1)
                    g.spreads.append(mk)
                else:
                    g.totals.append(mk)
    for g in games.values():
        g.spreads.sort(key=lambda m: (m.team, m.strike))
        g.totals.sort(key=lambda m: m.strike)
    return sorted(games.values(), key=lambda g: (g.when is None, g.when, g.key))


def fetch_games() -> list[Game]:
    spreads = fetch_open_events(SPREAD_SERIES)
    time.sleep(1.1)
    totals = fetch_open_events(TOTAL_SERIES)
    return parse_events(spreads, totals)
