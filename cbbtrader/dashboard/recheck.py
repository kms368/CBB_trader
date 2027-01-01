"""Paper-trade the identified orders: which would have been posted, which
would have filled, how they settled.

Nothing here places or reads real orders. It is a test on Kalshi's public
trade history.

Posting, in priority order within the daily limit. The dollars at risk on a
game day (filled dollars plus the dollars of orders still resting) never
exceed the limit. Orders wait in priority order, tails first and then the
largest edge. Whenever there is room, the first in line is posted, cut down
if only part of it fits. Room opens only when a posted order expires at tip
with some of it unfilled. An order still waiting at its tip is never posted.
Because nothing is ever resting beyond the limit, fills cannot pass it.

Fill test. A posted order is a resting bid on one side at its post price,
live from the moment it was posted until tip. A taker who sells into that
side at our price or lower would have traded with us, so every public trade
in that window where the taker took the other side at our price or worse for
them counts toward our fill, up to the size posted. At exactly our price
other bids may have been ahead of us, so this is somewhat generous.
"""
from __future__ import annotations

import csv
import time
from datetime import datetime, timezone
from pathlib import Path

from .. import kalshi
from .. import pricing as p
from . import orders

PAUSE = 1.2             # Kalshi's public limit is about one call a second


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def fetch_trades(ticker: str, start: datetime, end: datetime, get=kalshi._get) -> list[dict]:
    """Every public trade in one market between two times, oldest first."""
    out, cursor = [], ""
    for page in range(50):
        if page:
            time.sleep(PAUSE)
        prm = {"ticker": ticker, "min_ts": int(start.timestamp()), "max_ts": int(end.timestamp()), "limit": 1000}
        if cursor:
            prm["cursor"] = cursor
        d = get("markets/trades", prm)
        out += d.get("trades", [])
        cursor = d.get("cursor") or ""
        if not cursor or not d.get("trades"):
            break
    out.sort(key=lambda t: t["created_time"])
    return out


def fill(buy: str, post: float, contracts: float, trades: list[dict]) -> tuple[float, str]:
    """(contracts filled, time the fill began). `buy` is the side we bid on."""
    got, first = 0.0, ""
    for t in trades:
        if t.get("taker_side") == buy:                      # the taker bought our side: not a sale to us
            continue
        price = float(t["yes_price_dollars" if buy == "yes" else "no_price_dollars"])
        if price <= post + 1e-9:
            got += float(t.get("count_fp") or t.get("count") or 0)
            first = first or t["created_time"]
            if got >= contracts:
                break
    return min(got, float(contracts)), first


def profit(post: float, filled: float, won: bool) -> float:
    fee = p.fee_per_contract(post, maker=True)
    return round(filled * ((1.0 - post) if won else -post) - filled * fee, 2) + 0.0     # no "-0.00"


def _patiently(trades, ticker: str, start: datetime, end: datetime, tries: int = 4) -> list[dict]:
    """One trade lookup, waiting and trying again when Kalshi says slow down."""
    for n in range(tries):
        try:
            return trades(ticker, start, end)
        except Exception:
            if n == tries - 1:
                raise
            time.sleep(PAUSE * 5 * (n + 1))
    return []


def priority(r: dict) -> tuple:
    """Who is posted first: tails, then the largest edge."""
    return (r.get("tail") != "yes", -float(r["edge"]), r["identified_at"], r["ticker"])


def ends(r: dict) -> datetime:
    """When an order stops resting: at tip, or when a later pull cancelled it."""
    tip = _when(r["tip_time"])
    return min(tip, _when(r["cancelled_at"])) if r.get("cancelled_at") else tip


def lines(rows: list[dict]) -> list[dict]:
    """One row per line (market and side), the first time it was identified. A line re-priced on a
    later pull has several rows; counts of orders and the if-all-had-filled record use one each."""
    seen, out = set(), []
    for r in sorted(rows, key=lambda r: r["identified_at"]):
        key = (r["ticker"], r["buy"])
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def simulate(rows: list[dict], now: datetime, per_day: float, trades=fetch_trades, per_game: float | None = None) -> int:
    """Walk one game day's orders through time and set posted_at, posted,
    filled and fill_time on each. Filled plus resting dollars never pass
    per_day for the day or per_game for a game. Returns how many trade
    lookups it made (one per market, reused by every order on it)."""
    per_game = orders.Rules().per_game if per_game is None else per_game
    calls = 0
    for r in rows:
        r.update(posted_at="", posted="0", filled="0.00", fill_time="", counted="0.00")
    cost = lambda r: float(r["post_price"]) + p.fee_per_contract(float(r["post_price"]), maker=True)
    first_seen: dict[str, datetime] = {}
    for r in rows:
        first_seen[r["ticker"]] = min(first_seen.get(r["ticker"], _when(r["identified_at"])), _when(r["identified_at"]))
    tape: dict[str, list[dict]] = {}

    def window(r: dict, start: datetime, end: datetime) -> list[dict]:
        nonlocal calls
        if r["ticker"] not in tape:
            if calls:
                time.sleep(PAUSE)
            calls += 1
            tape[r["ticker"]] = _patiently(trades, r["ticker"], first_seen[r["ticker"]], now)
        return [x for x in tape[r["ticker"]] if start <= _when(x["created_time"]) <= end]

    times = sorted({_when(r["identified_at"]) for r in rows} | {ends(r) for r in rows})
    used, waiting, live = 0.0, [], []
    game_used: dict[str, float] = {}
    for t in [x for x in times if x <= now]:
        for r in [x for x in live if ends(x) <= t]:                   # tip or cancel: the unfilled part comes back
            back = (float(r["posted"]) - float(r["filled"])) * cost(r)
            used -= back
            game_used[r["game"]] -= back
            live.remove(r)
        waiting += [r for r in rows if _when(r["identified_at"]) == t]
        waiting = sorted((r for r in waiting if ends(r) > t), key=priority)
        i = 0
        while i < len(waiting):
            r = waiting[i]
            if int((per_day - used) / cost(r) + 1e-9) < 1:
                break                                               # the line waits behind its first order
            n = min(int(float(r["contracts"])), int((per_day - used) / cost(r) + 1e-9),
                    int((per_game - game_used.get(r["game"], 0.0)) / cost(r) + 1e-9))
            if n < 1:
                i += 1                                              # this game is full: the next order may still fit
                continue
            waiting.pop(i)
            got, first = fill(r["buy"], float(r["post_price"]), n, window(r, t, min(ends(r), now)))
            r.update(posted_at=t.isoformat(timespec="seconds"), posted=str(n), filled=f"{got:.2f}",
                     fill_time=first, counted=f"{got:.2f}")
            used += n * cost(r)
            game_used[r["game"]] = game_used.get(r["game"], 0.0) + n * cost(r)
            live.append(r)
    return calls


def update(folder: Path, now: datetime, per_day: float | None = None,
           trades=fetch_trades, results=None, close_mid=None) -> int:
    """Bring every game day that is not finished up to date: which orders
    were posted, their fills so far, and results once games settle. A day is
    finished when every order on it has a result. Returns the rows written."""
    from . import tracker
    results = results or tracker.fetch_results
    per_day = orders.Rules().per_day if per_day is None else per_day
    changed = 0
    for path in sorted(folder.glob("*.csv")) if folder.exists() else []:
        with path.open(newline="") as f:
            rows = list(csv.DictReader(f))
        if not rows or all(r.get("result") and r.get("posted") not in ("", None) and r.get("close") for r in rows):
            continue                                # finished (days checked before posting was modelled are redone once)
        try:
            simulate(rows, now, per_day, trades)
        except Exception as e:
            print(f"  re-check of {path.stem} put off: {type(e).__name__}")
            continue                                # leave the file as it was; try again next run
        tipped = [r for r in rows if _when(r["tip_time"]) <= now]
        if tipped:
            time.sleep(PAUSE)
            try:
                res = results(sorted({r["ticker"] for r in tipped}))
            except Exception:
                res = {}
            for r in tipped:
                status, outcome = res.get(r["ticker"], ("", ""))
                if status == "finalized" and outcome in ("yes", "no"):
                    r["result"] = "won" if outcome == r["buy"] else "lost"
        closes(tipped, close_mid or tracker.fetch_close_mid)
        for r in rows:                              # always from the fill just worked out, never a stored figure
            r["profit"] = (f"{profit(float(r['post_price']), float(r['filled']), r['result'] == 'won'):.2f}"
                           if r.get("result") in ("won", "lost") else "")
        with path.open("w", newline="") as f:
            w = csv.DictWriter(f, orders.LOG_FIELDS, extrasaction="ignore", restval="")
            w.writeheader()
            w.writerows(rows)
        changed += len(rows)
    return changed


def closes(tipped: list[dict], close_mid) -> None:
    """Fill in Kalshi's price for each order's side just before tip, for closing line value."""
    by_tip: dict[str, list[dict]] = {}
    for r in tipped:
        if not r.get("close"):
            by_tip.setdefault(r["tip_time"], []).append(r)
    for tip, group in sorted(by_tip.items()):
        time.sleep(PAUSE)
        try:
            mids = close_mid(sorted({r["ticker"] for r in group}), _when(tip))
        except Exception:
            continue                                # the price history is a nice-to-have: try again next run
        for r in group:
            mid = mids.get(r["ticker"])
            r["close"] = "none" if mid is None else f"{mid if r['buy'] == 'yes' else 1.0 - mid:.4f}"


TIERS = {
    "Market": lambda r: "Unders" if r["bet"].startswith("Under ") else "Spreads",
    "Distance": lambda r: "Tails (3+ strikes out)" if r.get("tail") == "yes" else "Near the line",
    "Edge": lambda r: "3 to 5.9c" if float(r["edge"]) < 0.06 else "6 to 9.9c" if float(r["edge"]) < 0.10 else "10c and up",
    "Price": lambda r: ("6 to 24c" if float(r["post_price"]) < 0.25 else "25 to 49c" if float(r["post_price"]) < 0.50
                        else "50 to 74c" if float(r["post_price"]) < 0.75 else "75c and up"),
}


def _line(label: str, group: str, rows: list[dict]) -> dict:
    cost = lambda r, n: n * (float(r["post_price"]) + p.fee_per_contract(float(r["post_price"]), maker=True))
    graded = [r for r in lines(rows) if r.get("result") in ("won", "lost")]      # each line once, as first identified
    filled = [r for r in rows if r.get("result") in ("won", "lost") and float(r.get("filled") or 0) > 0]
    risk = sum(cost(r, float(r["filled"])) for r in filled)
    gain = sum(profit(float(r["post_price"]), float(r["filled"]), r["result"] == "won") for r in filled)
    all_risk = sum(cost(r, float(r["contracts"])) for r in graded)
    all_gain = sum(profit(float(r["post_price"]), float(r["contracts"]), r["result"] == "won") for r in graded)
    clv = [float(r["close"]) - float(r["post_price"]) for r in lines(rows) if r.get("close") not in ("", None, "none")]
    return {"label": label, "group": group, "orders": len(lines(rows)),
            "posted": len(lines([r for r in rows if float(r.get("posted") or 0) > 0])),
            "filled": len(lines([r for r in rows if float(r.get("filled") or 0) > 0])),
            "won": sum(1 for r in filled if r["result"] == "won"), "lost": sum(1 for r in filled if r["result"] == "lost"),
            "dollars": round(risk, 2), "profit": round(gain, 2), "roi": round(gain / risk, 4) if risk else None,
            "all_won": sum(1 for r in graded if r["result"] == "won"), "all_lost": sum(1 for r in graded if r["result"] == "lost"),
            "all_roi": round(all_gain / all_risk, 4) if all_risk else None,
            "clv": round(sum(clv) / len(clv), 4) if clv else None, "closes": len(clv), "beat_close": sum(1 for x in clv if x > 0)}


def track(folder: Path, since_day: str, now: datetime) -> dict:
    """The Tracker tab: every paper order identified under the order rules from since_day on, with
    what was posted, what filled, the result and the closing price, and the record broken down."""
    rows = []
    for path in sorted(folder.glob("*.csv")) if folder.exists() else []:
        if path.stem >= since_day:
            with path.open(newline="") as f:
                rows.extend(csv.DictReader(f))
    lines = [_line("All orders", "", rows)]
    for group, key in TIERS.items():
        names: dict[str, list[dict]] = {}
        for r in rows:
            names.setdefault(key(r), []).append(r)
        order = ["Spreads", "Unders", "Tails (3+ strikes out)", "Near the line", "3 to 5.9c", "6 to 9.9c", "10c and up",
                 "6 to 24c", "25 to 49c", "50 to 74c", "75c and up"]
        lines += [_line(n, group, names[n]) for n in order if n in names]
    num = lambda x: float(x) if x not in ("", None, "none") else None
    out = [{"day": r["day"], "tip_time": r["tip_time"], "teams": r["teams"], "bet": r["bet"], "buy": r["buy"],
            "tail": r.get("tail") == "yes", "post": float(r["post_price"]), "fair": float(r["fair"]), "edge": float(r["edge"]),
            "contracts": float(r["contracts"]), "posted": num(r.get("posted")) or 0.0, "filled": num(r.get("filled")) or 0.0,
            "close": num(r.get("close")), "result": r.get("result") or "", "profit": num(r.get("profit")),
            "identified_at": r["identified_at"], "cancelled": bool(r.get("cancelled_at"))} for r in rows]
    out.sort(key=lambda r: (r["tip_time"], r["teams"], r["bet"]), reverse=True)
    return {"now": now.isoformat(timespec="seconds"), "since_day": since_day, "summary": lines, "orders": out}


def summary(folder: Path, since_day: str = "") -> dict:
    """Totals by game day for the page and the run log, for game days from since_day on."""
    days = []
    for path in sorted(folder.glob("*.csv")) if folder.exists() else []:
        with path.open(newline="") as f:
            rows = list(csv.DictReader(f)) if path.stem >= since_day else []
        done = [r for r in rows if r.get("filled") not in ("", None)]
        if not done:
            continue
        cost = lambda r, n: n * (float(r["post_price"]) + p.fee_per_contract(float(r["post_price"]), maker=True))
        graded = [r for r in done if r.get("result") in ("won", "lost")]
        days.append({
            "day": path.stem, "orders": len(lines(rows)), "checked": len(done),
            "posted": len(lines([r for r in done if float(r.get("posted") or r["contracts"]) > 0])),
            "dollars_posted": round(sum(cost(r, float(r.get("posted") or r["contracts"])) for r in done), 2),
            "filled": len(lines([r for r in done if float(r["filled"]) > 0])),
            "dollars_filled": round(sum(cost(r, float(r["filled"])) for r in done), 2),
            "dollars_counted": round(sum(cost(r, float(r.get("counted") or 0)) for r in done), 2),
            "won": sum(1 for r in graded if r["result"] == "won" and float(r.get("counted") or 0) > 0),
            "lost": sum(1 for r in graded if r["result"] == "lost" and float(r.get("counted") or 0) > 0),
            "profit": round(sum(float(r.get("profit") or 0) for r in graded), 2),
            "pending": sum(1 for r in done if float(r["filled"]) > 0 and r not in graded)})
    return {"days": days}


def fills(folder: Path, since_day: str = "") -> list[dict]:
    """Every order with a fill, newest game day first, so each day's total can be traced on the page."""
    out = []
    for path in sorted(folder.glob("*.csv"), reverse=True) if folder.exists() else []:
        if path.stem < since_day:
            continue
        with path.open(newline="") as f:
            rows = [r for r in csv.DictReader(f) if float(r.get("filled") or 0) > 0]
        for r in sorted(rows, key=lambda r: (r["tip_time"], r["teams"], r["bet"])):
            post = float(r["post_price"])
            n = float(r["filled"])
            out.append({"day": path.stem, "teams": r["teams"], "bet": r["bet"], "buy": r["buy"], "post": post,
                        "posted": float(r.get("posted") or r["contracts"]), "filled": n,
                        "dollars": round(n * (post + p.fee_per_contract(post, maker=True)), 2),
                        "tail": r.get("tail") == "yes", "fill_time": r.get("fill_time", ""),
                        "result": r.get("result") or "", "profit": float(r["profit"]) if r.get("profit") else None})
    return out


def status(folder: Path) -> dict:
    """ticker|side -> where that order stands, for the Orders tab."""
    out = {}
    for path in sorted(folder.glob("*.csv")) if folder.exists() else []:
        with path.open(newline="") as f:
            for r in csv.DictReader(f):
                if r.get("result") or r.get("cancelled_at") or r.get("posted") in ("", None):
                    continue
                out[f'{r["ticker"]}|{r["buy"]}'] = {"posted": int(float(r["posted"])), "filled": float(r["filled"] or 0)}
    return out
