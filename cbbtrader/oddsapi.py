"""Sportsbook spreads and totals from The Odds API (v4).

The key is read from the ODDS_API_KEY environment variable and is never
written to a file or printed.
"""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime

URL = "https://api.the-odds-api.com/v4/sports/basketball_ncaab/odds"


@dataclass
class BookLine:
    book: str
    point: float            # spread: the home team's handicap (-6.5 = home favored). total: the line
    price_a: int            # American odds. spread: home side. total: over
    price_b: int            # spread: away side. total: under
    updated: datetime | None


@dataclass
class OddsEvent:
    id: str
    home: str
    away: str
    commence: datetime
    spreads: list[BookLine] = field(default_factory=list)
    totals: list[BookLine] = field(default_factory=list)


def _when(text) -> datetime | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


def parse(payload: list[dict]) -> list[OddsEvent]:
    out = []
    for ev in payload:
        commence = _when(ev.get("commence_time"))
        if commence is None:
            continue
        oe = OddsEvent(ev["id"], ev["home_team"], ev["away_team"], commence)
        for bk in ev.get("bookmakers", []):
            for mk in bk.get("markets", []):
                oc = {o.get("name"): o for o in mk.get("outcomes", [])}
                updated = _when(mk.get("last_update") or bk.get("last_update"))
                try:
                    if mk.get("key") == "spreads":
                        h, a = oc[oe.home], oc[oe.away]
                        if abs(float(h["point"]) + float(a["point"])) > 1e-6:
                            continue          # the two sides must be the same line
                        oe.spreads.append(BookLine(bk["key"], float(h["point"]),
                                                   int(h["price"]), int(a["price"]), updated))
                    elif mk.get("key") == "totals":
                        o, u = oc["Over"], oc["Under"]
                        if abs(float(o["point"]) - float(u["point"])) > 1e-6:
                            continue
                        oe.totals.append(BookLine(bk["key"], float(o["point"]),
                                                  int(o["price"]), int(u["price"]), updated))
                except (KeyError, TypeError, ValueError):
                    continue
        out.append(oe)
    return out


def fetch(api_key: str | None = None, regions: str = "us") -> tuple[list[OddsEvent], dict]:
    """Upcoming and live games. Returns (events, quota), quota being the
    requests-used and requests-remaining counts the API reports."""
    api_key = api_key or os.environ.get("ODDS_API_KEY")
    if not api_key:
        raise RuntimeError("ODDS_API_KEY is not set")
    query = urllib.parse.urlencode({
        "apiKey": api_key, "regions": regions, "markets": "spreads,totals",
        "oddsFormat": "american", "dateFormat": "iso"})
    try:
        with urllib.request.urlopen(f"{URL}?{query}", timeout=30) as r:
            quota = {"used": r.headers.get("x-requests-used"),
                     "remaining": r.headers.get("x-requests-remaining")}
            return parse(json.load(r)), quota
    except Exception as e:
        # Never let the URL (which holds the key) reach a log.
        raise RuntimeError(f"Odds API request failed: {type(e).__name__} "
                           f"{getattr(e, 'code', '')}".strip()) from None
