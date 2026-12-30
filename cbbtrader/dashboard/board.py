"""Builds what the board shows: one summary per game and every Kalshi strike
with its fair price and edge after fees.

Pure functions over data already fetched, so the same code serves live data,
the bundled sample and logged feed runs.

Fair center for a game = market line moved part of the way to the ratings
model (the weight sliders). The market line is, in order of preference:
  books   the vig-free sportsbook consensus (needs the Odds API key)
  line    the sportsbook line printed in the public model file
  kalshi  the center implied by Kalshi's own ladder
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import NormalDist

from .. import consensus as cons
from .. import kalshi, matching
from .. import pricing as p
from . import model

# Series beyond full-game spreads and totals. Shown when Kalshi lists them.
EXTRA_SERIES = {
    "KXNCAAMBGAME": "Winner",
    "KXNCAAMBTEAMTOTAL": "Team total",
    "KXNCAAMB1HTOTAL": "1st half total",
    "KXNCAAMB1HSPREAD": "1st half spread",
    "KXNCAAMB1H": "1st half winner",
}
ALL_SERIES = [kalshi.SPREAD_SERIES, kalshi.TOTAL_SERIES, *EXTRA_SERIES]


@dataclass
class Params:
    w_spread: float = 0.0       # weight on the ratings model, 0 to 1
    w_total: float = 0.0
    spread_min: float = 0.03    # edge per contract after taker fee
    under_min: float = 0.03
    min_books: int = 3
    max_age_hours: float = 3.0


def _r(x, n=4):
    return None if x is None else round(x, n)


# --- Team totals, derived ----------------------------------------------------

def prob_team_total_over(fair_margin: float, fair_total: float, strike: float) -> float:
    """P(team's own score > strike). Team score = (total + margin) / 2, with
    total and margin treated as independent (measured correlation 0.05).
    Derived from the spread and total fits; not yet checked against results."""
    first = math.floor(strike) + 1
    sd_m = p.margin_sd(fair_margin)
    c0 = fair_total - p._TOTAL_MEDIAN_OFFSET
    out = 0.0
    for w, c, sd_t in ((1 - p.TOTAL_HIGH_WEIGHT, c0, p.TOTAL_CORE_SD),
                       (p.TOTAL_HIGH_WEIGHT, c0 + p.TOTAL_HIGH_SHIFT, p.TOTAL_HIGH_SD)):
        d = NormalDist((c + fair_margin) / 2, math.sqrt(sd_t ** 2 + sd_m ** 2) / 2)
        out += w * (1.0 - d.cdf(first - 0.5))
    return out


# --- Matching the model file -------------------------------------------------

def match_model(game, model_games, aliases=None, strong: float = 0.85):
    """Returns (model_game, {kalshi team: model-file team}) or None."""
    a, b = game.teams
    best = None
    for mg in model_games or []:
        if game.when is not None and mg.tip is not None and abs(mg.tip - game.when) > timedelta(hours=36):
            continue
        x, y = mg.teams
        straight = min(matching.team_score(a, x, aliases), matching.team_score(b, y, aliases))
        flipped = min(matching.team_score(a, y, aliases), matching.team_score(b, x, aliases))
        score, names = max((straight, {a: x, b: y}), (flipped, {a: y, b: x}), key=lambda s: s[0])
        if score >= strong and (best is None or score > best[0]):
            best = (score, mg, names)
    return (best[1], best[2]) if best else None


# --- One ladder --------------------------------------------------------------

def _strike_rows(kind, team, other, markets, center, lo, hi, allow_signal, prm, team_total_margin=None):
    """kind: spread | total | team_total | win | quotes."""
    rows = []
    for m in markets:
        def fair_at(c):
            if c is None:
                return None
            if kind == "spread":
                return p.prob_margin_over(c, m.strike)
            if kind == "total":
                return p.prob_total_over(c, m.strike)
            if kind == "win":
                return p.prob_win(c)
            if kind == "team_total":
                return prob_team_total_over(team_total_margin, c, m.strike)
            return None

        fair = fair_at(center)
        e = p.evaluate(fair, p.StrikeQuote(m.strike, m.yes_bid, m.yes_ask, m.ticker)) if fair is not None else None
        f_lo, f_hi = fair_at(lo), fair_at(hi)
        if f_lo is not None and f_hi is not None and f_lo > f_hi:
            f_lo, f_hi = f_hi, f_lo
        signal = bet = ""
        if e is not None and allow_signal:
            if kind == "spread":
                best = max((x for x in ((e.take_yes, "take_yes"), (e.take_no, "take_no"))
                            if x[0] is not None), default=None)
                if best and best[0] >= prm.spread_min:
                    signal = best[1]
                    bet = (f"{team} -{m.strike:g}: buy Yes at {m.yes_ask:.2f}" if signal == "take_yes"
                           else f"{other} +{m.strike:g}: buy No at {1 - m.yes_bid:.2f}")
            elif kind == "total" and e.take_no is not None and e.take_no >= prm.under_min:
                signal = "take_no"
                bet = f"Under {m.strike:g}: buy No at {1 - m.yes_bid:.2f}"
        rows.append({
            "strike": m.strike, "ticker": m.ticker, "label": getattr(m, "label", ""),
            "yes_bid": m.yes_bid, "yes_ask": m.yes_ask,
            "yes_bid_size": m.yes_bid_size, "yes_ask_size": m.yes_ask_size, "volume": m.volume,
            "fair_yes": _r(fair), "fair_lo": _r(f_lo), "fair_hi": _r(f_hi),
            "take_yes": _r(e.take_yes) if e else None, "take_no": _r(e.take_no) if e else None,
            "rest_yes": _r(e.rest_yes) if e else None, "rest_no": _r(e.rest_no) if e else None,
            "signal": signal, "bet": bet,
            "edge": _r(getattr(e, signal)) if signal else None,
        })
    return rows


# --- Extra series ------------------------------------------------------------

_NUM_RE = re.compile(r"\d+(\.\d+)?")


def parse_extras(raw: dict[str, list[dict]]) -> dict[str, list[dict]]:
    """game key -> list of {series, label, markets[]} for the series in
    EXTRA_SERIES. Written to tolerate layouts not yet seen: anything with a
    quote is shown, and only recognisable markets get a fair price."""
    out: dict[str, list[dict]] = {}
    for series, label in EXTRA_SERIES.items():
        for ev in raw.get(series, []):
            key = ev.get("event_ticker", "").split("-", 1)[-1]
            groups: dict[str, list] = {}
            for m in ev.get("markets", []):
                if m.get("status") != "active":
                    continue
                text = m.get("yes_sub_title") or m.get("title") or m.get("ticker", "")
                strike = m.get("floor_strike")
                mk = kalshi.Market(
                    ticker=m.get("ticker", ""), strike=float(strike) if strike is not None else 0.0,
                    yes_bid=kalshi._price(m.get("yes_bid_dollars")), yes_ask=kalshi._price(m.get("yes_ask_dollars")),
                    yes_bid_size=kalshi._num(m.get("yes_bid_size_fp")),
                    yes_ask_size=kalshi._num(m.get("yes_ask_size_fp")), volume=kalshi._num(m.get("volume_fp")))
                mk.label = text
                mk.has_strike = strike is not None and m.get("strike_type") == "greater"
                group = _NUM_RE.sub("X", text).strip() if mk.has_strike else ""
                groups.setdefault(group, []).append(mk)
            for group, ms in groups.items():
                ms.sort(key=lambda x: (x.strike, x.label))
                out.setdefault(key, []).append({"series": series, "label": label, "group": group, "markets": ms})
    return out


def _extra_sections(g, extras, margin_a, total, sig_ok, prm):
    sections = []
    for ex in extras:
        ms, series = ex["markets"], ex["series"]
        title, note, rows = ex["label"], "", []
        if series == "KXNCAAMBGAME" and margin_a is not None:
            note = "Fair price from the spread center. Moneylines are outside the rules, so nothing is flagged."
            for m in ms:
                side = [t for t in g.teams if t == m.label]
                c = None if not side else (margin_a if side[0] == g.teams[0] else -margin_a)
                rows += _strike_rows("win" if c is not None else "quotes", m.label, "", [m], c, None, None, False, prm)
        elif series == "KXNCAAMBTEAMTOTAL" and margin_a is not None and total is not None:
            side = [t for t in g.teams if t in ex["group"] or any(t in m.label for m in ms)]
            if len(side) == 1 and all(m.has_strike for m in ms):
                tm = margin_a if side[0] == g.teams[0] else -margin_a
                title = f"{side[0]} team total"
                note = ("Fair price derived from the spread and total centers. "
                        "Not yet checked against results, so nothing is flagged.")
                rows = _strike_rows("team_total", side[0], "", ms, total, None, None, False, prm, tm)
        if not rows:
            rows = _strike_rows("quotes", "", "", ms, None, None, None, False, prm)
            if series.startswith("KXNCAAMB1H"):
                note = "Quotes only. First-half fair prices need half-time scores, which are not collected yet."
        sections.append({"kind": "extra", "title": title, "note": note, "rows": rows,
                         "wkey": "ws" if series == "KXNCAAMBGAME" else None})
    return sections


# --- The board ---------------------------------------------------------------

def _favorite(teams, margin_a):
    """('Team', points) with points >= 0, from the first team's margin."""
    if margin_a is None:
        return None
    return {"team": teams[0] if margin_a >= 0 else teams[1], "by": _r(abs(margin_a), 2)}


def build_board(games, odds_events, model_games, now: datetime, prm: Params | None = None,
                aliases=None, extras: dict | None = None) -> list[dict]:
    """One dict per Kalshi game, in tip order."""
    prm = prm or Params()
    out = []
    for g in games:
        a, b = g.teams
        hit = matching.match_game(g, odds_events, aliases) if odds_events else None
        mm = match_model(g, model_games, aliases)
        mg, names = mm if mm else (None, {})
        tip = hit[0].commence if hit else (mg.tip if mg and mg.tip else g.when)
        tip_source = "books" if hit else ("model file" if mg and mg.tip else "kalshi")
        started = tip is not None and tip <= now

        k_quotes = {}
        for t in (a, b):
            k_quotes[t] = [p.StrikeQuote(m.strike, m.yes_bid, m.yes_ask) for m in g.spreads if m.team == t]
        k_a, k_b = p.implied_center(k_quotes[a], "spread"), p.implied_center(k_quotes[b], "spread")
        k_margin = k_a if k_a is not None else (-k_b if k_b is not None else None)
        k_total = p.implied_center([p.StrikeQuote(m.strike, m.yes_bid, m.yes_ask) for m in g.totals], "total")

        # Market line, as the first team's margin and as a median total.
        s_src = t_src = None
        s_mkt = s_lo = s_hi = t_mkt = t_lo = t_hi = None
        s_books = t_books = 0
        if hit:
            sign = 1.0 if hit[1] else -1.0          # is the sportsbook home team our first team?
            cs = cons.consensus(hit[0].spreads, "spread", now, prm.min_books, prm.max_age_hours)
            ct = cons.consensus(hit[0].totals, "total", now, prm.min_books, prm.max_age_hours)
            if cs:
                s_mkt, s_src, s_books = sign * cs.center, "books", cs.books
                s_lo, s_hi = sorted((sign * cs.low, sign * cs.high))
            if ct:
                t_mkt, t_src, t_books, t_lo, t_hi = ct.center, "books", ct.books, ct.low, ct.high
        if s_mkt is None and mg and names.get(a) in mg.market_margin:
            s_mkt, s_src = mg.market_margin[names[a]], "line"
        if t_mkt is None and mg and mg.market_total is not None:
            t_mkt, t_src = mg.market_total, "line"
        if s_mkt is None and k_margin is not None:
            s_mkt, s_src = k_margin, "kalshi"
        if t_mkt is None and k_total is not None:
            t_mkt, t_src = k_total, "kalshi"

        s_raw = mg.model_margin.get(names.get(a)) if mg else None
        # Big-spread correction: the model's number is too small beyond 13.
        s_model = None if s_raw is None else p.model_center(s_raw)
        t_model = mg.model_total if mg else None

        def fair(mkt, model, w):
            if mkt is None:
                return None, 0.0
            if model is None or w <= 0:
                return mkt, 0.0
            return p.blend(mkt, model, w), w * (model - mkt)

        s_fair, s_shift = fair(s_mkt, s_model, prm.w_spread)
        t_fair, t_shift = fair(t_mkt, t_model, prm.w_total)
        # A fair center read off Kalshi's own prices cannot show an edge on
        # its own. Flags need a sportsbook line or some weight on the model.
        s_sig = not started and s_fair is not None and (s_src != "kalshi" or s_shift != 0.0)
        t_sig = not started and t_fair is not None and (t_src != "kalshi" or t_shift != 0.0)

        sections = []
        for team, other, sgn in ((a, b, 1.0), (b, a, -1.0)):
            ms = [m for m in g.spreads if m.team == team]
            if not ms:
                continue
            c = None if s_fair is None else sgn * s_fair
            lo = None if s_lo is None else sgn * (s_lo + s_shift)
            hi = None if s_hi is None else sgn * (s_hi + s_shift)
            sections.append({"kind": "spread", "title": f"{team} spread", "wkey": "ws",
                             "team": team, "other": other, "source": s_src, "has_model": s_model is not None,
                             "yes_means": f"{team} wins by more than the strike",
                             "no_means": f"{other} gets the points",
                             "rows": _strike_rows("spread" if c is not None else "quotes",
                                                  team, other, ms, c, lo, hi, s_sig, prm)})
        if g.totals:
            lo = None if t_lo is None else t_lo + t_shift
            hi = None if t_hi is None else t_hi + t_shift
            sections.append({"kind": "total", "title": "Total", "wkey": "wt",
                             "source": t_src, "has_model": t_model is not None,
                             "yes_means": "Over", "no_means": "Under",
                             "rows": _strike_rows("total" if t_fair is not None else "quotes",
                                                  "", "", g.totals, t_fair, lo, hi, t_sig, prm)})
        sections += _extra_sections(g, (extras or {}).get(g.key, []), s_fair, t_fair, False, prm)

        plays = [dict(r, market=s["kind"], section=s["title"]) for s in sections for r in s["rows"] if r["signal"]]
        best_s = max((r for r in plays if r["market"] == "spread"), key=lambda r: r["edge"], default=None)
        best_u = max((r for r in plays if r["market"] == "total"), key=lambda r: r["edge"], default=None)
        out.append({
            "key": g.key, "teams": [a, b],
            "tip": tip.isoformat() if tip else None, "tip_source": tip_source, "started": started,
            "match": hit[2] if hit else "",          # "both" team names lined up with the sportsbooks, or only "one"
            "spread": {"source": s_src, "books": s_books, "market": _favorite(g.teams, s_mkt),
                       "model": _favorite(g.teams, s_model), "fair": _favorite(g.teams, s_fair),
                       "kalshi": _favorite(g.teams, k_margin),
                       "m_market": _r(s_mkt, 3), "m_model": _r(s_model, 3), "m_kalshi": _r(k_margin, 3),
                       "m_model_raw": _r(s_raw, 3),      # the ratings blend before the big-spread correction
                       "range": None if s_lo is None else _r(s_hi - s_lo, 2)},
            "total": {"source": t_src, "books": t_books, "market": _r(t_mkt, 2), "model": _r(t_model, 2),
                      "fair": _r(t_fair, 2), "kalshi": _r(k_total, 2),
                      "range": None if t_lo is None else _r(t_hi - t_lo, 2)},
            # Do the three ratings systems all sit on one side of the sportsbook line?
            "consensus": model.consensus(mg, names, a, b, s_mkt if s_src == "books" else None,
                                         t_mkt if t_src == "books" else None),
            "plays": len(plays),
            "best_spread": best_s and {"edge": best_s["edge"], "bet": best_s["bet"]},
            "best_under": best_u and {"edge": best_u["edge"], "bet": best_u["bet"]},
            "sections": sections,
        })
    out.sort(key=lambda x: (x["tip"] is None, x["tip"] or "", x["key"]))
    return out


# --- The board at every slider position --------------------------------------

WEIGHTS = [i / 20 for i in range(21)]       # the slider's stops: 0%, 5%, ..., 100%
_DERIVED = ("take_yes", "take_no", "rest_yes", "rest_no", "signal", "bet", "edge")


def build_grid(games, odds_events, model_games, now: datetime, aliases=None,
               extras: dict | None = None, prm: Params | None = None) -> list[dict]:
    """build_board with, on every priced strike, `fg`: its fair Yes price at
    each weight in WEIGHTS. The page works out edges and flags from that and
    the quotes, so moving a slider or a threshold needs no server."""
    prm = prm or Params()
    out = None
    for w in WEIGHTS:
        b = build_board(games, odds_events, model_games, now,
                        Params(w, w, prm.spread_min, prm.under_min, prm.min_books, prm.max_age_hours),
                        aliases, extras)
        if out is None:
            out = b
            for g in out:
                for s in g["sections"]:
                    for r in s["rows"]:
                        for k in _DERIVED:
                            r.pop(k, None)
                        r["fg"] = None if r["fair_yes"] is None else []
        for g0, g in zip(out, b):
            for s0, s in zip(g0["sections"], g["sections"]):
                for r0, r in zip(s0["rows"], s["rows"]):
                    if r0["fg"] is not None:
                        r0["fg"].append(r["fair_yes"])
    return out or []


# --- A logged feed run -------------------------------------------------------

def _fl(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def board_from_snapshot(rows: list[dict], prm: Params | None = None) -> list[dict]:
    """The same shape as build_board, from one strikes_*.csv.gz of the feed.
    The fair center is the one the feed logged; the model sliders do not apply."""
    prm = prm or Params()
    games: dict[str, dict] = {}
    for r in rows:
        teams = r.get("teams", "").split(" vs ")
        if len(teams) != 2:
            continue
        g = games.setdefault(r["game"], {"teams": teams, "tip": r.get("tip_time") or None,
                                         "mins": _fl(r.get("minutes_to_tip")), "ladders": {}})
        g["ladders"].setdefault((r["market"], r.get("team", "")), []).append(r)
    out = []
    for key, g in games.items():
        a, b = g["teams"]
        started = g["mins"] is not None and g["mins"] <= 0
        sections, summary = [], {}
        for (kind, team), rs in sorted(g["ladders"].items(), key=lambda kv: (kv[0][0], kv[0][1] != a)):
            rs.sort(key=lambda r: _fl(r["strike"]) or 0.0)
            center, src = _fl(rs[0].get("fair_center")), rs[0].get("center_source") or None
            lo, hi = _fl(rs[0].get("book_low")), _fl(rs[0].get("book_high"))
            ms = [kalshi.Market(r["ticker"], _fl(r["strike"]) or 0.0, _fl(r["yes_bid"]), _fl(r["yes_ask"]),
                                _fl(r["yes_bid_size"]) or 0.0, _fl(r["yes_ask_size"]) or 0.0,
                                _fl(r["volume"]) or 0.0, team) for r in rs]
            other = b if team == a else a
            sig = src == "books" and not started
            rows_out = _strike_rows(kind, team, other, ms, center, lo, hi, sig, prm)
            if kind == "spread":
                sections.append({"kind": "spread", "title": f"{team} spread", "team": team, "other": other,
                                 "source": src, "has_model": False,
                                 "yes_means": f"{team} wins by more than the strike",
                                 "no_means": f"{other} gets the points", "rows": rows_out})
                if team == a or "spread" not in summary:
                    sgn = 1.0 if team == a else -1.0
                    kc = _fl(rs[0].get("kalshi_center"))
                    summary["spread"] = {
                        "source": src, "books": int(_fl(rs[0].get("books")) or 0),
                        "market": _favorite(g["teams"], None if center is None else sgn * center),
                        "model": None,
                        "fair": _favorite(g["teams"], None if center is None else sgn * center),
                        "kalshi": _favorite(g["teams"], None if kc is None else sgn * kc),
                        "m_market": None if center is None else sgn * center, "m_model": None,
                        "m_kalshi": None if kc is None else sgn * kc,
                        "range": None if lo is None or hi is None else _r(abs(hi - lo), 2)}
            else:
                sections.append({"kind": "total", "title": "Total", "source": src, "has_model": False,
                                 "yes_means": "Over", "no_means": "Under", "rows": rows_out})
                summary["total"] = {"source": src, "books": int(_fl(rs[0].get("books")) or 0),
                                    "market": center, "model": None, "fair": center,
                                    "kalshi": _fl(rs[0].get("kalshi_center")),
                                    "range": None if lo is None or hi is None else _r(hi - lo, 2)}
        empty = {"source": None, "books": 0, "market": None, "model": None, "fair": None,
                 "kalshi": None, "range": None, "m_market": None, "m_model": None, "m_kalshi": None}
        plays = [dict(r, market=s["kind"]) for s in sections for r in s["rows"] if r["signal"]]
        best_s = max((r for r in plays if r["market"] == "spread"), key=lambda r: r["edge"], default=None)
        best_u = max((r for r in plays if r["market"] == "total"), key=lambda r: r["edge"], default=None)
        out.append({"key": key, "teams": [a, b], "tip": g["tip"], "tip_source": "feed log",
                    "started": started, "spread": summary.get("spread", empty),
                    "total": summary.get("total", empty), "plays": len(plays),
                    "best_spread": best_s and {"edge": best_s["edge"], "bet": best_s["bet"]},
                    "best_under": best_u and {"edge": best_u["edge"], "bet": best_u["bet"]},
                    "sections": sections})
    out.sort(key=lambda x: (x["tip"] is None, x["tip"] or "", x["key"]))
    return out
