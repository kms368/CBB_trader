"""Match a Kalshi game to its Odds API event.

Kalshi writes "San Diego St." and "Miami (FL)"; The Odds API writes
"San Diego St Aztecs" and "Miami Hurricanes". A game matches when both team
names line up and the scheduled times are close. Fixed pairings that the
rules miss go in data/team_aliases.csv.
"""
from __future__ import annotations

import csv
import re
from datetime import timedelta
from difflib import SequenceMatcher
from pathlib import Path

_WORDS = {"st": "state", "u": "university", "univ": "university", "mt": "mount",
          "ft": "fort", "n": "north", "s": "south", "e": "east", "w": "west",
          "so": "southern", "intl": "international"}


def tokens(name: str) -> list[str]:
    name = name.lower().replace("&", " and ").replace("'", "")
    raw = re.findall(r"[a-z0-9]+", name)
    out = []
    for i, t in enumerate(raw):
        if t == "st":
            out.append("saint" if i == 0 else "state")
        else:
            out.append(_WORDS.get(t, t))
    return out


def team_score(kalshi: str, odds: str, aliases: dict[str, str] | None = None) -> float:
    """0 to 1. The Odds API name is the school followed by its nickname."""
    if aliases and aliases.get(kalshi.lower()) is not None:
        return 1.0 if aliases[kalshi.lower()] == odds.lower() else 0.0
    k, o = tokens(kalshi), tokens(odds)
    if not k or not o:
        return 0.0
    if o[:len(k)] == k and len(o) > len(k):
        return 1.0 - 0.01 * (len(o) - len(k))       # fewer nickname words is a closer fit
    k2 = tokens(re.sub(r"\(.*?\)", "", kalshi))
    o2 = tokens(re.sub(r"\(.*?\)", "", odds))
    if k2 and o2[:len(k2)] == k2 and len(o2) > len(k2):
        return 0.9 - 0.01 * (len(o2) - len(k2))
    if len(k) == 1 and len(o) > 2:                  # initials, e.g. FDU
        for cut in (1, 2):
            initials = "".join(w[0] for w in o[:-cut])
            if len(initials) > 1 and k[0] in (initials, initials + "u"):
                return 0.85
    school = " ".join(o[:-1])
    return 0.8 * SequenceMatcher(None, " ".join(k), school).ratio()


def load_aliases(path: str | Path) -> dict[str, str]:
    path = Path(path)
    if not path.exists():
        return {}
    with path.open(newline="") as f:
        return {r["kalshi_name"].strip().lower(): r["odds_api_name"].strip().lower()
                for r in csv.DictReader(f) if r.get("kalshi_name") and r.get("odds_api_name")}


def match_game(game, odds_events, aliases=None, window_hours: float = 12.0,
               strong: float = 0.85):
    """Returns (odds_event, home_is_first, quality) or None.

    home_is_first says whether the Odds API home team is game.teams[0].
    quality is "both" when both names line up, "one" when one lines up, it
    lines up with no other game in the window, and the times agree.
    """
    a, b = game.teams
    cands = []
    for ev in odds_events:
        if game.when is not None and abs(ev.commence - game.when) > timedelta(hours=window_hours):
            continue
        straight = (team_score(a, ev.home, aliases), team_score(b, ev.away, aliases))
        flipped = (team_score(b, ev.home, aliases), team_score(a, ev.away, aliases))
        scores, first = max((straight, True), (flipped, False), key=lambda s: (min(s[0]), sum(s[0])))
        cands.append((min(scores), max(scores), ev, first))
    if not cands:
        return None
    both = sorted((c for c in cands if c[0] >= strong), key=lambda c: -c[0])
    if both and (len(both) == 1 or both[0][0] > both[1][0]):
        return both[0][2], both[0][3], "both"
    one = [c for c in cands if c[1] >= strong]
    if not both and len(one) == 1 and one[0][0] >= 0.3:
        return one[0][2], one[0][3], "one"
    return None
