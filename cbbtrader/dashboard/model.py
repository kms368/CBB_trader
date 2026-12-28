"""Ratings-model numbers, read from the public trashduty/cbb output file.

Read-only: one GET of a public CSV. Nothing is ever written to that
repository. Combo_Output.csv is the blend of the ratings models with no
shrink toward the market, which is what the board's weight slider needs.
"""
from __future__ import annotations

import csv
import io
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:                                    # no tz database on this machine
    _ET = timezone(timedelta(hours=-5))

URL = "https://raw.githubusercontent.com/trashduty/cbb/main/Combo_Output.csv"


@dataclass
class ModelGame:
    teams: tuple[str, str]                  # written as The Odds API writes them
    tip: datetime | None
    model_margin: dict[str, float] = field(default_factory=dict)    # team -> expected margin
    market_margin: dict[str, float] = field(default_factory=dict)   # team -> sportsbook line as a margin
    model_total: float | None = None
    market_total: float | None = None
    # The three ratings systems on their own, for the consensus mark:
    ratings_margin: dict[str, list[float]] = field(default_factory=dict)    # team -> each system's margin
    ratings_total: list[float] = field(default_factory=list)                # each system's total


SYSTEMS = ("kenpom", "evanmiya", "barttorvik")


def _f(text) -> float | None:
    try:
        v = float(text)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def _tip(text: str, now: datetime) -> datetime | None:
    """'Dec 29 06:00PM ET' has no year: take the year that lands nearest now."""
    text = (text or "").replace(" ET", "").strip()
    best = None
    for year in (now.year - 1, now.year, now.year + 1):
        try:
            t = datetime.strptime(f"{year} {text}", "%Y %b %d %I:%M%p").replace(tzinfo=_ET)
        except ValueError:
            return None
        if best is None or abs(t - now) < abs(best - now):
            best = t
    return best.astimezone(timezone.utc)


def parse(text: str, now: datetime | None = None) -> list[ModelGame]:
    now = now or datetime.now(timezone.utc)
    games: dict[str, ModelGame] = {}
    for row in csv.DictReader(io.StringIO(text)):
        label, team = (row.get("Game") or "").strip(), (row.get("Team") or "").strip()
        parts = [t.strip() for t in label.split(" vs. ")]
        if len(parts) != 2 or team not in parts:
            continue
        g = games.setdefault(label, ModelGame((parts[0], parts[1]), _tip(row.get("Game Time", ""), now)))
        # The file writes spreads as handicaps (-6.5 = favored by 6.5).
        ms, ks = _f(row.get("model_spread")), _f(row.get("market_spread"))
        if ms is not None:
            g.model_margin[team] = -ms
        if ks is not None:
            g.market_margin[team] = -ks
        each = [_f(row.get("spread_" + k)) for k in SYSTEMS]
        if None not in each:
            g.ratings_margin[team] = [-v for v in each]
        each = [_f(row.get("projected_total_" + k)) for k in SYSTEMS]
        if None not in each and not g.ratings_total:
            g.ratings_total = each
        g.model_total = g.model_total if g.model_total is not None else _f(row.get("model_total"))
        g.market_total = g.market_total if g.market_total is not None else _f(row.get("market_total"))
    return list(games.values())


def fetch(now: datetime | None = None) -> list[ModelGame]:
    req = urllib.request.Request(URL, headers={"User-Agent": "cbb-board"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return parse(r.read().decode("utf-8", "replace"), now)


def consensus(mg: ModelGame | None, names: dict, a: str, b: str,
              margin: float | None, total: float | None) -> dict:
    """The model file's consensus mark, worked out against a given line.

    A side is marked True when all three ratings systems (KenPom, EvanMiya,
    Barttorvik) are on that side of the line: for a team, all three have it
    doing better than the line; for the under, all three project fewer points
    than the total. None means the ratings were not available. `margin` is
    team a's margin on the line, `names` maps our team names to the file's."""
    out = {"spread": {a: None, b: None}, "under": None}
    if mg is None:
        return out
    ra = mg.ratings_margin.get(names.get(a))
    if margin is not None and ra:
        out["spread"][a] = all(v > margin for v in ra)
        out["spread"][b] = all(v < margin for v in ra)
    if total is not None and mg.ratings_total:
        out["under"] = all(v < total for v in mg.ratings_total)
    return out
