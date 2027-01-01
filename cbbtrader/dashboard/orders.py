"""The order sheet: the resting orders Kevin's rules produce for each game.

It only writes a list and a log of that list, so the identified trades can
be re-checked after the games. Nothing here can place an order.

Rules as he set them on 2026-12-28:
  - Pre-match only. Resting limit orders that cancel at tip. Hold to settlement.
  - At most $100 at risk on one game, shared by its spread and under orders
    and split in proportion to edge.
  - At most $400 of filled orders in a day.
  - Tails are the thesis, so tail orders are taken first.
  - No minimum size.

Choices made here to turn that into orders (not his, and easy to change):
  - An order posts one cent above the best bid on its side, as long as that
    price still leaves the edge cutoff after the maker fee: 1 cent on spreads,
    3 cents on unders. `max_price` is the highest price that still does, so
    that is where to stop when chasing a bid.
  - "Tail" means three or more strikes away from the strike nearest the fair
    line, the same cut the tail test used.
  - A game gets at most MAX_ORDERS orders: on each side of the spread and on
    the unders, the best tail line and the best line nearer the middle.
  - Dollars are rounded to the nearest $5 and contracts rounded down.
  - Fair prices are centered on the model's number (the 45/35/20 blend of
    EvanMiya, KenPom and Torvik in the model file) as the median, with the
    same curve as before around it (Rules.model_weight = 1). The sportsbook
    line is still needed: it must come from the same pull, and the
    consensus mark is measured against it.
  - Only sides the model file marks consensus yes get orders: all three
    ratings systems on that side of the sportsbook line (Rules.need_consensus).
  - Below 50 cents an order risks at most what would win $100 (risk =
    100 x price / (1 - price)). The dollars this frees are not moved to the
    game's other orders.
  - No order is posted below Rules.min_price (6 cents). Contracts follow from the
    per-game dollars alone.
"""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .. import pricing as p
from .model import _ET


@dataclass
class Rules:
    per_game: float = 100.0
    per_day: float = 400.0
    model_weight: float = 1.0       # 1 = the model's number is the median; 0 = the sportsbook line is
    min_price: float = 0.06         # never buy a side priced at 1 to 5 cents
    need_consensus: bool = True     # only sides where all three ratings systems agree
    win_cap: float = 100.0          # below win_cap_under, risk no more than wins this much
    win_cap_under: float = 0.50
    spread_min: float = 0.03        # edge per contract after the maker fee
    under_min: float = 0.03
    max_gap: float = 0.06           # skip a strike whose ask is more than this above its bid, or that lacks either
    max_edge: float = 0.15          # an edge this large or larger is taken as a pricing or quote error: no order
    tail_strikes: int = 3
    max_orders: int = 4
    round_to: float = 5.0

    def tag(self) -> str:
        """Names the rule set in the log, so rows written under other rules can be told apart."""
        return (f"game{self.per_game:g}-min{round(self.min_price * 100)}c-"
                f"{'consensus' if self.need_consensus else 'any'}-tail{self.tail_strikes}-"
                f"win{self.win_cap:g}under{round(self.win_cap_under * 100)}c-model{round(self.model_weight * 100)}-"
                f"edge{self.spread_min * 100:g}and{self.under_min * 100:g}to{self.max_edge * 100:g}c-gap{self.max_gap * 100:g}c")


def maker_edge(fair: float, price: float) -> float:
    return fair - price - p.fee_per_contract(price, maker=True)


def max_price(fair: float, minimum: float) -> float | None:
    """Highest whole-cent price that still leaves `minimum` after the maker fee."""
    for c in range(99, 0, -1):
        if maker_edge(fair, c / 100) >= minimum - 1e-9:
            return c / 100
    return None


def _hcap(x: float) -> str:
    return f"{'+' if x > 0 else '-'}{abs(x):g}"


def strikes_out(game: dict) -> dict[str, int]:
    """ticker -> how many strikes it sits from the strike nearest the fair
    line. Both teams' spread ladders are one ladder for this: "B wins by over
    3.5" is the strike at -3.5 on A's margin."""
    out: dict[str, int] = {}
    a = game["teams"][0]
    fair = game["spread"].get("fair")
    center = None if not fair else (fair["by"] if fair["team"] == a else -fair["by"])
    marks = [((r["strike"] if s["team"] == a else -r["strike"]), r["ticker"])
             for s in game["sections"] if s["kind"] == "spread" for r in s["rows"]]
    totals = [(r["strike"], r["ticker"]) for s in game["sections"] if s["kind"] == "total" for r in s["rows"]]
    for points, mid in ((marks, center), (totals, game["total"].get("fair"))):
        if not points or mid is None:
            continue
        points.sort()
        main = min(range(len(points)), key=lambda i: abs(points[i][0] - mid))
        for i, (_, ticker) in enumerate(points):
            out[ticker] = abs(i - main)
    return out


def _candidates(section: dict, rules: Rules, where: dict[str, int]) -> list[dict]:
    """Every bet one ladder offers that is worth resting, with where it sits."""
    rows = [r for r in section["rows"] if r.get("fair_yes") is not None]
    if not rows or section.get("source") != "books":
        return []
    if rules.model_weight > 0 and not section.get("has_model"):
        return []                       # priced off the model's number: no model number, no order
    spread = section["kind"] == "spread"
    minimum = rules.spread_min if spread else rules.under_min
    out = []
    for r in rows:
        away = where.get(r["ticker"], 0)
        if r["yes_bid"] is None or r["yes_ask"] is None or r["yes_ask"] - r["yes_bid"] > rules.max_gap + 1e-9:
            continue                    # thin or one-sided book: the quote says little about the price
        sides = [("yes", r["fair_yes"], r["yes_bid"], r["yes_ask"])] if spread else []
        no_bid = None if r["yes_ask"] is None else 1.0 - r["yes_ask"]
        no_ask = None if r["yes_bid"] is None else 1.0 - r["yes_bid"]
        sides.append(("no", 1.0 - r["fair_yes"], no_bid, no_ask))
        best = None
        for buy, fair, bid, ask in sides:
            post = round((bid or 0.0) + 0.01, 2)
            top = max_price(fair, minimum)
            if top is None or post > top or post < rules.min_price - 1e-9 or (ask is not None and post >= ask):
                continue
            edge = maker_edge(fair, post)
            if edge >= rules.max_edge - 1e-9:
                continue                # too good to be true
            if best is None or edge > best["edge"]:
                if spread:
                    team = section["team"] if buy == "yes" else section["other"]
                    bet = f"{team} {_hcap(-r['strike'] if buy == 'yes' else r['strike'])}"
                    side = team
                    market = f"{section['team']} wins by over {r['strike']:g} points"
                else:
                    bet, side, market = f"Under {r['strike']:g}", "Under", f"Over {r['strike']:g} points"
                best = {"bet": bet, "side": side, "kind": section["kind"], "ticker": r["ticker"],
                        "kalshi_market": market, "buy": buy, "post": post, "max_price": top,
                        "fair": round(fair, 4), "edge": round(edge, 4),
                        "bid": None if bid is None else round(bid, 2), "ask": None if ask is None else round(ask, 2),
                        "strikes_out": away, "tail": away >= rules.tail_strikes}
        if best:
            out.append(best)
    return out


def agreed(game: dict, order: dict) -> bool:
    """Is the side this order backs marked consensus yes for the game?"""
    marks = game.get("consensus") or {}
    if order["kind"] == "total":
        return marks.get("under") is True
    return (marks.get("spread") or {}).get(order["side"]) is True


def game_orders(game: dict, rules: Rules) -> list[dict]:
    """The orders for one game, sized to the per-game limit."""
    groups: dict[tuple, list[dict]] = {}
    where = strikes_out(game)
    for s in game["sections"]:
        if s["kind"] in ("spread", "total"):
            for c in _candidates(s, rules, where):
                if rules.need_consensus and not agreed(game, c):
                    continue
                groups.setdefault((c["side"], c["tail"]), []).append(c)
    picks = [max(g, key=lambda c: c["edge"]) for g in groups.values()]
    picks.sort(key=lambda c: (not c["tail"], -c["edge"]))          # tails first, then by edge
    picks = picks[:rules.max_orders]
    total = sum(c["edge"] for c in picks)
    out, left = [], rules.per_game
    for c in picks:
        dollars = rules.round_to * round(rules.per_game * c["edge"] / total / rules.round_to)
        dollars = min(dollars, left)                # rounding must never take a game past its limit
        if c["post"] < rules.win_cap_under:          # a long shot risks only what would win win_cap
            dollars = min(dollars, rules.win_cap * c["post"] / (1.0 - c["post"]))
        cost = c["post"] + p.fee_per_contract(c["post"], maker=True)
        contracts = math.floor(dollars / cost + 1e-9)
        if contracts < 1:
            continue
        left -= contracts * cost
        out.append(dict(c, contracts=contracts, dollars=round(contracts * cost, 2)))
    return out


MAX_PULL_GAP = 300      # seconds allowed between the Kalshi pull and the sportsbook pull


def same_pull(kalshi_at: datetime | None, lines_at: datetime | None, max_gap: float = MAX_PULL_GAP) -> str:
    """Empty when the sportsbook lines and the Kalshi prices came from one
    pull, otherwise the reason no trade may be identified."""
    if kalshi_at is None:
        return "No Kalshi prices were pulled."
    if lines_at is None:
        return "No sportsbook lines were pulled with these Kalshi prices."
    gap = (kalshi_at - lines_at).total_seconds()
    if abs(gap) > max_gap:
        return (f"The sportsbook lines were pulled {abs(gap) / 60:.0f} minutes "
                f"{'before' if gap > 0 else 'after'} the Kalshi prices.")
    return ""


def build(games: list[dict], now: datetime, rules: Rules | None = None, *,
          kalshi_at: datetime | None, lines_at: datetime | None) -> dict:
    """Order sheet for every game that has a sportsbook line and has not tipped.

    Trades are identified only when the sportsbook lines and the Kalshi prices
    came from the same pull. Otherwise the sheet is empty and says why."""
    rules = rules or Rules()
    sheet = []
    refused = same_pull(kalshi_at, lines_at)
    for g in ([] if refused else games):
        tip = datetime.fromisoformat(g["tip"]) if g.get("tip") else None
        if tip is None or tip <= now:
            continue
        if g.get("match", "both") != "both":
            continue                    # matched to the sportsbooks on one team name only: not safe to price
        orders = game_orders(g, rules)
        if orders:
            sheet.append({"key": g["key"], "teams": g["teams"], "tip": g["tip"],
                          "day": tip.astimezone(_ET).strftime("%Y-%m-%d"),
                          "best_edge": max(o["edge"] for o in orders),
                          "has_tail": any(o["tail"] for o in orders),
                          "dollars": round(sum(o["dollars"] for o in orders), 2), "orders": orders,
                          "model": {"spread": (g.get("spread") or {}).get("model"),     # {"team", "by"}: the model's median
                                    "total": (g.get("total") or {}).get("model")}})
    sheet.sort(key=lambda s: (s["day"], not s["has_tail"], -s["best_edge"]))
    iso = lambda t: t.isoformat(timespec="seconds") if t else None
    return {"now": now.isoformat(timespec="seconds"), "kalshi_at": iso(kalshi_at), "lines_at": iso(lines_at),
            "refused": refused,
            "rules": {"per_game": rules.per_game, "per_day": rules.per_day, "min_price": rules.min_price,
                      "need_consensus": rules.need_consensus, "tag": rules.tag(),
                      "model_weight": rules.model_weight,
                      "spread_min": rules.spread_min, "under_min": rules.under_min, "max_edge": rules.max_edge, "max_gap": rules.max_gap,
                      "tail_strikes": rules.tail_strikes},
            "games": sheet}


# --- The log of identified trades --------------------------------------------

LOG_FIELDS = ["identified_at", "lines_at", "day", "game", "teams", "tip_time", "bet", "kalshi_market", "ticker",
              "buy", "post_price", "max_price", "fair", "edge", "contracts", "dollars", "bid", "ask",
              "strikes_out", "tail", "rules", "posted_at", "posted", "filled", "fill_time", "counted", "result", "profit", "close", "cancelled_at"]


def log_rows(sheet: dict) -> list[dict]:
    """One row per identified order. The last three columns are for the
    re-check after the game and start empty."""
    out = []
    for g in sheet["games"]:
        for o in g["orders"]:
            out.append({"identified_at": sheet.get("kalshi_at") or sheet["now"], "lines_at": sheet.get("lines_at") or "", "day": g["day"],
                        "game": g["key"], "teams": " vs ".join(g["teams"]), "tip_time": g["tip"], "bet": o["bet"],
                        "kalshi_market": o["kalshi_market"], "ticker": o["ticker"], "buy": o["buy"],
                        "post_price": o["post"], "max_price": o["max_price"], "fair": o["fair"], "edge": o["edge"],
                        "contracts": o["contracts"], "dollars": o["dollars"],
                        "bid": "" if o["bid"] is None else o["bid"], "ask": "" if o["ask"] is None else o["ask"],
                        "strikes_out": o["strikes_out"], "tail": "yes" if o["tail"] else "no",
                        "rules": sheet.get("rules", {}).get("tag", ""),
                        "posted_at": "", "posted": "", "filled": "", "fill_time": "", "counted": "",
                        "result": "", "profit": ""})
    return out


def sync_log(folder: Path, sheet: dict) -> int:
    """Bring folder/<day>.csv in line with this pull's sheet, as a program working resting orders would.

    An order still wanted at the same price stays as it is. An open order the sheet no longer wants,
    or wants at another price, is cancelled as of this pull (`cancelled_at`), keeping whatever had
    filled. Every order on the sheet that is not already resting is added as a new row. Rows are never
    removed, and games that have tipped are left alone. When the pull was refused (sportsbook lines
    not from the same pull) nothing changes. Returns how many rows were added."""
    if sheet.get("refused"):
        return 0
    at = sheet.get("kalshi_at") or sheet["now"]
    now = datetime.fromisoformat(sheet["now"])
    want: dict[str, dict[tuple, dict]] = {}
    for r in log_rows(sheet):
        want.setdefault(r["day"], {})[(r["ticker"], r["buy"])] = r
    days = set(want) | ({p.stem for p in folder.glob("*.csv")} if folder.exists() else set())
    added = 0
    for day in sorted(days):
        path = folder / f"{day}.csv"
        old = []
        if path.exists():
            with path.open(newline="") as f:
                old = list(csv.DictReader(f))
        wanted, resting, changed = want.get(day, {}), set(), False
        for r in old:
            if r.get("cancelled_at") or r.get("result") or datetime.fromisoformat(r["tip_time"]) <= now:
                continue
            key = (r["ticker"], r["buy"])
            w = wanted.get(key)
            if w is not None and key not in resting and abs(float(w["post_price"]) - float(r["post_price"])) < 1e-9:
                resting.add(key)
            else:
                r["cancelled_at"], changed = at, True
        new = [w for key, w in wanted.items() if key not in resting]
        if new or changed:
            folder.mkdir(parents=True, exist_ok=True)
            with path.open("w", newline="") as f:
                w = csv.DictWriter(f, LOG_FIELDS, extrasaction="ignore", restval="")
                w.writeheader()
                w.writerows(old + new)
            added += len(new)
    return added
