"""Re-check the identified orders after their games: would they have filled,
how did they settle, and what does the daily limit leave?

Nothing here places or reads real orders. It is a paper test on Kalshi's
public trade history.

Fill test. An identified order is a resting bid on one side at its post
price, live from the moment it was identified until tip. A taker who sells
into that side at our price or lower would have traded with us, so every
public trade in that window where the taker took the other side at our price
or worse for them counts toward our fill, up to our size. This is generous in
one way (at exactly our price, other bids may have been ahead of us) and is
the usual first test of a resting order.

Daily limit. Fills are walked in time order within a game day. Once the
dollars filled reach the limit, everything still open is treated as
cancelled: later fills count for nothing.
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


def apply_limit(rows: list[dict], per_day: float) -> None:
    """Set `counted` (contracts that count after the daily limit) on the rows
    of one game day, walking fills in time order."""
    spent = 0.0
    for r in sorted((r for r in rows if r.get("fill_time")), key=lambda r: r["fill_time"]):
        post = float(r["post_price"])
        cost = post + p.fee_per_contract(post, maker=True)
        room = max(0.0, per_day - spent)
        counted = min(float(r["filled"]), room / cost)
        r["counted"] = f"{counted:.2f}"
        spent += counted * cost
    for r in rows:
        if r.get("filled") not in ("", None) and not r.get("fill_time"):
            r["counted"] = "0.00"


def update(folder: Path, now: datetime, per_day: float | None = None,
           trades=fetch_trades, results=None) -> int:
    """Fill in the re-check columns for every logged order whose game has
    tipped. Returns how many rows changed."""
    from . import tracker
    results = results or tracker.fetch_results
    per_day = orders.Rules().per_day if per_day is None else per_day
    changed = calls = 0
    for path in sorted(folder.glob("*.csv")) if folder.exists() else []:
        with path.open(newline="") as f:
            rows = list(csv.DictReader(f))
        touched = False
        for r in rows:
            if r.get("filled") in ("", None) and _when(r["tip_time"]) <= now:
                if calls:
                    time.sleep(PAUSE)
                calls += 1
                try:
                    ts = trades(r["ticker"], _when(r["identified_at"]), _when(r["tip_time"]))
                except Exception:
                    continue                        # try again on the next run
                got, first = fill(r["buy"], float(r["post_price"]), float(r["contracts"]), ts)
                r["filled"], r["fill_time"] = f"{got:.2f}", first
                touched = True
        open_ = [r for r in rows if r.get("filled") not in ("", None) and not r.get("result")]
        if open_:
            if calls:
                time.sleep(PAUSE)
            calls += 1
            try:
                res = results(sorted({r["ticker"] for r in open_}))
            except Exception:
                res = {}
            for r in open_:
                status, outcome = res.get(r["ticker"], ("", ""))
                if status == "finalized" and outcome in ("yes", "no"):
                    r["result"] = "won" if outcome == r["buy"] else "lost"
                    touched = True
        if touched or any(r.get("filled") not in ("", None) and r.get("counted") in ("", None) for r in rows):
            apply_limit(rows, per_day)
            for r in rows:
                if r.get("result") in ("won", "lost") and r.get("counted") not in ("", None):
                    r["profit"] = f"{profit(float(r['post_price']), float(r['counted']), r['result'] == 'won'):.2f}"
            with path.open("w", newline="") as f:
                w = csv.DictWriter(f, orders.LOG_FIELDS, extrasaction="ignore", restval="")
                w.writeheader()
                w.writerows(rows)
            changed += sum(1 for r in rows if r.get("filled") not in ("", None))
    return changed


def summary(folder: Path) -> dict:
    """Totals by game day for the page and the run log."""
    days = []
    for path in sorted(folder.glob("*.csv")) if folder.exists() else []:
        with path.open(newline="") as f:
            rows = list(csv.DictReader(f))
        done = [r for r in rows if r.get("filled") not in ("", None)]
        if not done:
            continue
        cost = lambda r, n: n * (float(r["post_price"]) + p.fee_per_contract(float(r["post_price"]), maker=True))
        graded = [r for r in done if r.get("result") in ("won", "lost")]
        days.append({
            "day": path.stem, "orders": len(rows), "checked": len(done),
            "filled": sum(1 for r in done if float(r["filled"]) > 0),
            "dollars_filled": round(sum(cost(r, float(r["filled"])) for r in done), 2),
            "dollars_counted": round(sum(cost(r, float(r.get("counted") or 0)) for r in done), 2),
            "won": sum(1 for r in graded if r["result"] == "won" and float(r.get("counted") or 0) > 0),
            "lost": sum(1 for r in graded if r["result"] == "lost" and float(r.get("counted") or 0) > 0),
            "profit": round(sum(float(r.get("profit") or 0) for r in graded), 2),
            "pending": len(done) - len(graded)})
    return {"days": days}
