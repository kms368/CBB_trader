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


# Words that start a different school's name when they follow a shorter one:
# "Delaware" is not "Delaware St", "Texas" is not "Texas Tech".
_QUALIFIERS = {"state", "tech", "am", "a", "and", "central", "southern", "northern", "eastern",
               "western", "christian", "baptist", "international", "valley", "poly", "pacific",
               "atlantic", "gulf", "upstate", "wesleyan", "lutheran", "methodist", "college",
               "city", "coast", "at", "of", "saint", "mount", "north", "south", "east", "west"}


def _prefix_fit(k: list[str], o: list[str]) -> float | None:
    """Score when the Kalshi name is the start of the Odds API name, else None."""
    if not k or o[:len(k)] != k or len(o) <= len(k):
        return None
    if o[len(k)] in _QUALIFIERS:
        return 0.3                                  # a longer school name, not a nickname
    return 1.0 - 0.01 * (len(o) - len(k))           # fewer nickname words is a closer fit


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
    fit = _prefix_fit(k, o)
    if fit is not None:
        return fit
    fit = _prefix_fit(tokens(re.sub(r"\(.*?\)", "", kalshi)), tokens(re.sub(r"\(.*?\)", "", odds)))
    if fit is not None:
        return fit - 0.1 if fit > 0.5 else fit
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
               strong: float = 0.85, allow_one: bool = False):
    """Returns (odds_event, home_is_first, quality) or None.

    home_is_first says whether the Odds API home team is game.teams[0].
    quality is "both" when both names line up. With allow_one, a game where
    only one name lines up, with no other game in the window, comes back as
    "one". That is a guess, not a match: the live feed never prices off it
    (it once paired Georgian Court vs Delaware with Delaware St. vs Rutgers).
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
    if allow_one and not both and len(one) == 1 and one[0][0] >= 0.3:
        return one[0][2], one[0][3], "one"
    return None


def nearest_games(game, odds_events, aliases=None, hours: float = 3.0, limit: int = 3) -> list[str]:
    """Sportsbook games near the Kalshi game's time, closest names first, as
    "Away @ Home". For the run log, so a missing pairing can be added to the
    alias file from the names the sportsbook feed really uses."""
    scored = []
    for ev in odds_events:
        if game.when is not None and abs(ev.commence - game.when) > timedelta(hours=hours + 3):
            continue                                # Kalshi's time can be the game's end, so look wide
        best = max(team_score(t, o, aliases) for t in game.teams for o in (ev.home, ev.away))
        if best >= 0.5:
            scored.append((best, f"{ev.away} @ {ev.home}"))
    return [label for _, label in sorted(scored, reverse=True)[:limit]]
