"""The tracker: every play the rules flagged, graded once Kalshi settles it.

A play is logged the first time a side of a game passes the rules in a feed
run: one play per team's spread ladder and one per game's unders, on the
line with the best edge that had enough contracts offered. It is never
re-entered or moved afterwards, so the record cannot be flattered later.

Each play risks a flat 0.5 units at the logged Kalshi price plus the taker
fee. Grading uses Kalshi's own settlement. Closing line value is the Kalshi
price of the same contract in the last minutes before tip, against the price
logged. Read-only on Kalshi; it places no orders.

    python3 -m cbbtrader.dashboard.tracker --data feed-data/data --site site
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .. import kalshi
from .. import pricing as p
from .model import _ET

STAKE = 0.5                 # units risked per play
MIN_SIZE = 10.0             # contracts that must be offered at the logged price
FIELDS = ["id", "logged_at", "day", "game", "teams", "tip_time", "market", "side", "bet", "ticker",
          "buy", "strike", "price", "fair", "edge", "size", "books", "status", "close", "clv", "units"]
# The page shows only plays made under the current rules: logged after the bid-ask gap rule went live,
# and inside today's price and edge limits. Older plays stay in the log file, off the page.
SINCE = "2026-12-30T22:45:00+00:00"
MIN_PRICE = 0.06                     # no play priced below 6 cents
MAX_GAP = 0.06                       # no play on a strike whose bid and ask are further apart than this
MIN_EDGE, MAX_EDGE = 0.03, 0.15      # plays need 3 cents of edge; 15 cents or more is taken as an error
EDGE_TIERS = ((0.0, "under 1%"), (0.01, "1 to 2.9%"), (0.03, "3 to 5.9%"), (0.06, "6% and up"))
PRICE_BANDS = ((0.0, "under 20 cents"), (0.20, "20 to 80 cents"), (0.80, "over 80 cents"))


def _fl(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _when(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


# --- Logging plays -----------------------------------------------------------

def _candidate(r: dict) -> dict | None:
    """One flagged strike from the feed's signal log, as a possible play."""
    yes = r.get("signal") == "take_yes"
    bid, ask = _fl(r.get("yes_bid")), _fl(r.get("yes_ask"))
    price = ask if yes else (None if bid is None else 1.0 - bid)
    fair_yes, edge = _fl(r.get("fair_yes")), _fl(r.get(r.get("signal", "")))
    tip = _when(r.get("tip_time", ""))
    if price is None or fair_yes is None or edge is None or tip is None or r.get("center_source") != "books":
        return None
    if bid is None or ask is None or ask - bid > MAX_GAP + 1e-9 or price < MIN_PRICE - 1e-9:
        return None
    if r.get("match") == "one":             # paired with the sportsbooks on one team name only: can be the wrong game
        return None
    label = (r.get("bet") or "").split(":")[0].strip()
    side = "Under" if r["market"] == "total" else label.rsplit(" ", 1)[0]
    return {
        "id": f"{r['game']}|{r['market']}|{side}", "logged_at": r["captured_at"],
        "day": tip.astimezone(_ET).strftime("%Y-%m-%d"), "game": r["game"], "teams": r["teams"],
        "tip_time": tip.isoformat(timespec="minutes"), "market": r["market"], "side": side, "bet": label,
        "ticker": r["ticker"], "buy": "yes" if yes else "no", "strike": r["strike"],
        "price": round(price, 2), "fair": round(fair_yes if yes else 1.0 - fair_yes, 4),
        "edge": round(edge, 4), "size": _fl(r.get("yes_ask_size" if yes else "yes_bid_size")) or 0.0,
        "books": r.get("books", ""), "status": "open", "close": "", "clv": "", "units": "",
    }


def add_plays(plays: list[dict], signal_rows: list[dict], min_size: float = MIN_SIZE) -> int:
    """Append the plays in signal_rows that are not logged yet. Returns how many."""
    have = {pl["id"] for pl in plays}
    runs: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for r in signal_rows:
        c = _candidate(r)
        if c and c["size"] >= min_size and MIN_EDGE - 1e-9 <= c["edge"] < MAX_EDGE - 1e-9:
            runs[c["logged_at"]][c["id"]].append(c)
    added = 0
    for at in sorted(runs):
        for pid, cands in runs[at].items():
            if pid in have:
                continue
            plays.append(max(cands, key=lambda c: c["edge"]))
            have.add(pid)
            added += 1
    return added


# --- Grading -----------------------------------------------------------------

def cost(price: float) -> float:
    return price + p.fee_per_contract(price)


def units_for(price: float, won: bool) -> float:
    """Profit in units on a play that risked STAKE at this price plus fee."""
    c = cost(price)
    return STAKE * (1.0 - c) / c if won else -STAKE


def fetch_results(tickers: list[str]) -> dict[str, tuple[str, str]]:
    """ticker -> (status, result). Result is 'yes', 'no' or '' until settled."""
    out = {}
    for i in range(0, len(tickers), 50):
        if i:
            time.sleep(1.2)
        page = kalshi._get("markets", {"tickers": ",".join(tickers[i:i + 50]), "limit": 200})
        for m in page.get("markets", []):
            out[m["ticker"]] = (m.get("status", ""), m.get("result", ""))
    return out


def _quote(text) -> float | None:
    """A bar's closing quote. Zero is a real value here: no bid on a long shot."""
    try:
        v = float(text)
    except (TypeError, ValueError):
        return None
    return v if 0.0 <= v <= 1.0 else None


def fetch_close_mid(tickers: list[str], tip: datetime) -> dict[str, float]:
    """ticker -> mid of Kalshi's Yes bid and ask in the last bar at or before
    tip: minute bars over the last hour, else hourly bars over six hours
    (Kalshi writes a bar only when something changed)."""
    end = int(tip.timestamp())
    out: dict[str, float] = {}
    for n, (span, period) in enumerate(((3600, 1), (6 * 3600, 60))):
        need = [t for t in tickers if t not in out]
        if not need:
            break
        if n:
            time.sleep(1.2)
        page = kalshi._get("markets/candlesticks", {"market_tickers": ",".join(need), "start_ts": end - span,
                                                    "end_ts": end, "period_interval": period})
        for mk in page.get("markets", []):
            for c in reversed(mk.get("candlesticks", [])):
                bid = _quote((c.get("yes_bid") or {}).get("close_dollars"))
                ask = _quote((c.get("yes_ask") or {}).get("close_dollars"))
                if bid is not None and ask is not None and ask > bid:
                    out[mk["market_ticker"]] = (bid + ask) / 2
                    break
    return out


def grade(plays: list[dict], now: datetime, results=fetch_results, close_mid=fetch_close_mid) -> int:
    """Fill in the closing price and the result of plays whose game has tipped.
    Returns how many plays changed."""
    changed = 0
    tipped = [pl for pl in plays if pl["status"] == "open" and (_when(pl["tip_time"]) or now) <= now]
    by_tip = defaultdict(list)
    for pl in tipped:
        if pl["close"] in ("", None):
            by_tip[pl["tip_time"]].append(pl)
    for i, (tip, group) in enumerate(sorted(by_tip.items())):
        if i:
            time.sleep(1.2)
        try:
            mids = close_mid([pl["ticker"] for pl in group], _when(tip))
        except Exception as e:                       # the price history is a nice-to-have
            print(f"  closing prices for {tip}: {type(e).__name__}", file=sys.stderr)
            continue
        for pl in group:
            mid = mids.get(pl["ticker"])
            if mid is None:
                pl["close"] = "none"                 # looked, nothing quoted: do not ask again
            else:
                side_close = mid if pl["buy"] == "yes" else 1.0 - mid
                pl["close"], pl["clv"] = round(side_close, 4), round(side_close - float(pl["price"]), 4)
            changed += 1
    if tipped:
        res = results([pl["ticker"] for pl in tipped])
        for pl in tipped:
            status, result = res.get(pl["ticker"], ("", ""))
            if result in ("yes", "no"):
                won = result == pl["buy"]
                pl["status"], pl["units"] = ("won" if won else "lost"), round(units_for(float(pl["price"]), won), 4)
                changed += 1
            elif status in ("finalized", "settled") and result:
                pl["status"], pl["units"] = "void", 0.0   # settled some other way: stake returned
                changed += 1
    return changed


# --- Summary -----------------------------------------------------------------

def _mean_se(values_by_day: dict[str, list[float]]) -> tuple[float | None, float | None]:
    """Mean with a standard error that treats one day of games as one
    observation, since plays on the same slate win and lose together."""
    days = [(sum(v), len(v)) for v in values_by_day.values() if v]
    n = sum(k for _, k in days)
    if not n:
        return None, None
    mean = sum(s for s, _ in days) / n
    g = len(days)
    if g < 2:
        return mean, None
    return mean, math.sqrt(g / (g - 1) * sum((s - mean * k) ** 2 for s, k in days)) / n


def _tier(x: float, tiers) -> str:
    name = tiers[0][1]
    for lo, label in tiers:
        if x >= lo - 1e-9:
            name = label
    return name


def _line(label: str, plays: list[dict]) -> dict:
    done = [pl for pl in plays if pl["status"] in ("won", "lost")]
    roi_days, clv_days = defaultdict(list), defaultdict(list)
    for pl in done:
        roi_days[pl["day"]].append(float(pl["units"]) / STAKE)
    with_close = [pl for pl in plays if _fl(pl["clv"]) is not None]
    for pl in with_close:
        clv_days[pl["day"]].append(float(pl["clv"]))
    roi, roi_se = _mean_se(roi_days)
    clv, clv_se = _mean_se(clv_days)
    return {"label": label, "plays": len(plays), "open": sum(pl["status"] == "open" for pl in plays),
            "won": sum(pl["status"] == "won" for pl in done), "lost": sum(pl["status"] == "lost" for pl in done),
            "units": round(sum(float(pl["units"]) for pl in done), 2), "roi": roi, "roi_se": roi_se,
            "clv": clv, "clv_se": clv_se, "closes": len(with_close),
            "beat_close": sum(float(pl["clv"]) > 0 for pl in with_close), "days": len(roi_days)}


def summarize(plays: list[dict]) -> list[dict]:
    """Rows for the tracker table: everything, then by market, edge and price."""
    out = [dict(_line("All plays", plays), group="")]
    for name, fn in (("Market", lambda pl: "Spreads" if pl["market"] == "spread" else "Unders"),
                     ("Edge when logged", lambda pl: _tier(float(pl["edge"]), EDGE_TIERS)),
                     ("Price paid", lambda pl: _tier(float(pl["price"]), PRICE_BANDS))):
        groups: dict[str, list[dict]] = {}
        for pl in plays:
            groups.setdefault(fn(pl), []).append(pl)
        order = [t[1] for t in EDGE_TIERS + PRICE_BANDS] + ["Spreads", "Unders"]
        for label in sorted(groups, key=order.index):
            out.append(dict(_line(label, groups[label]), group=name))
    return out


# --- Files -------------------------------------------------------------------

def load_plays(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def save_plays(path: Path, plays: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(plays)


def current(plays: list[dict]) -> list[dict]:
    """The plays made under the rules as they stand now."""
    keep = []
    for pl in plays:
        price, edge = _fl(pl.get("price")), _fl(pl.get("edge"))
        when = _when(pl.get("logged_at", ""))
        if (when and when >= _when(SINCE) and price is not None and price >= MIN_PRICE - 1e-9
                and edge is not None and MIN_EDGE - 1e-9 <= edge < MAX_EDGE - 1e-9):
            keep.append(pl)
    return keep


def payload(plays: list[dict], now: datetime) -> dict:
    plays = current(plays)
    return {"now": now.isoformat(timespec="seconds"), "stake": STAKE, "min_size": MIN_SIZE, "since": SINCE,
            "summary": summarize(plays),
            "plays": sorted(plays, key=lambda pl: (pl["tip_time"], pl["logged_at"]), reverse=True)}


def update(data: Path, site: Path | None, now: datetime | None = None) -> dict:
    """Log new plays from data/signals, grade what has tipped, save
    data/tracker/plays.csv and, when asked, site/tracker.json."""
    now = now or datetime.now(timezone.utc)
    path = data / "tracker" / "plays.csv"
    plays = load_plays(path)
    rows = []
    for f in sorted((data / "signals").glob("*.csv")):
        with f.open(newline="") as fh:
            rows.extend(csv.DictReader(fh))
    # Drop open plays from games paired with the sportsbooks on one team name only.
    weak = {r["game"] for r in rows if r.get("match") == "one"}
    plays[:] = [pl for pl in plays if not (pl["status"] == "open" and pl["game"] in weak)]
    added = add_plays(plays, rows)
    graded = grade(plays, now)
    save_plays(path, plays)
    out = payload(plays, now)
    if site is not None:
        site.mkdir(parents=True, exist_ok=True)
        (site / "tracker.json").write_text(json.dumps(out, separators=(",", ":")))
    print(f"Tracker: {len(plays)} plays ({added} new, {graded} updates)")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", default="data", help="the feed log folder (holds signals/ and tracker/)")
    ap.add_argument("--site", default="", help="also write tracker.json to this folder")
    args = ap.parse_args(argv)
    update(Path(args.data), Path(args.site) if args.site else None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
