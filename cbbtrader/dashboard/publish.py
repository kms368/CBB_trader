"""One scheduled run: fetch once, write the feed log, and build the board as
a static web page for GitHub Pages.

    ODDS_API_KEY=... python3 -m cbbtrader.dashboard.publish --out data --site site

The site folder gets index.html, board.json, sample.json and tracker.json
(the log of flagged plays, graded; kept in the log folder under tracker/). The page works
out edges and flags itself, so it needs no server. Read-only: no orders.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from .. import feed, kalshi, matching, oddsapi
from . import board, model, orders, recheck, server, tracker


def collect(now: datetime) -> tuple[dict, list, dict, list, dict, dict]:
    """(raw Kalshi events by series, odds events, odds quota, model games,
    errors, the time each of "kalshi" and "odds" was pulled)."""
    raw, errors, missed, pulled = {}, {}, [], {}
    for i, series in enumerate(board.ALL_SERIES):
        if i:
            time.sleep(1.5)
        try:
            raw[series] = kalshi.fetch_open_events(series)
        except Exception as e:
            if series in (kalshi.SPREAD_SERIES, kalshi.TOTAL_SERIES):
                raise                           # no board without spreads and totals
            raw[series] = []
            missed.append(board.EXTRA_SERIES[series])
        if series == kalshi.TOTAL_SERIES:
            pulled["kalshi"] = datetime.now(timezone.utc)
    if missed:
        errors["extras"] = ", ".join(missed)
    odds_events, quota = [], {}
    if os.environ.get("ODDS_API_KEY"):
        try:
            odds_events, quota = oddsapi.fetch()
            pulled["odds"] = datetime.now(timezone.utc)
        except Exception as e:
            errors["odds"] = str(e)
    try:
        model_games = model.fetch(now)
    except Exception as e:
        model_games, errors["model"] = [], type(e).__name__
    return raw, odds_events, quota, model_games, errors, pulled


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="", help="feed log folder; leave empty to skip the log")
    ap.add_argument("--site", default="site", help="folder for the static page")
    ap.add_argument("--aliases", default="data/team_aliases.csv")
    args = ap.parse_args(argv)

    now = datetime.now(timezone.utc)
    raw, odds_events, quota, model_games, errors, pulled = collect(now)
    games = kalshi.parse_events(raw[kalshi.SPREAD_SERIES], raw[kalshi.TOTAL_SERIES])
    aliases = matching.load_aliases(args.aliases)
    print(f"Kalshi: {len(games)} games with open spread or total markets")
    print(f"Odds API: {len(odds_events)} games, {quota.get('remaining')} requests left this month"
          if odds_events or quota else "No sportsbook lines this run")
    for k, v in errors.items():
        print(f"  problem with {k}: {v}")

    if args.out:
        rows, unmatched = feed.build_rows(games, odds_events, now, aliases)
        snap, sig = feed.write_outputs(rows, Path(args.out), now)
        print(f"Logged {len(rows)} strikes to {snap}")
        for label in unmatched:
            print(f"  no sportsbook match: {label}")
        print(f"{sum(1 for r in rows if r['signal'])} strikes pass the rules (appended to {sig})")

    stamp = now.isoformat(timespec="seconds")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    payload = {
        "source": "live", "now": stamp, "clock": "wall", "sliders": True,
        "status": {"busy": False, "kalshi_at": stamp, "model_at": None if "model" in errors else stamp,
                   "odds_at": stamp if odds_events else None,
                   "odds_key": bool(os.environ.get("ODDS_API_KEY")),
                   "odds_remaining": quota.get("remaining"), "errors": errors,
                   "run_url": f"https://github.com/{repo}/actions/workflows/feed.yml" if repo else None},
        "games": board.build_grid(games, odds_events, model_games, now, aliases, board.parse_extras(raw)),
    }
    site = Path(args.site)
    site.mkdir(parents=True, exist_ok=True)
    (site / "board.json").write_text(json.dumps(payload, separators=(",", ":")))
    (site / "sample.json").write_text(json.dumps(server.sample_payload(), separators=(",", ":")))
    shutil.copyfile(server.HERE / "static" / "index.html", site / "index.html")
    (site / ".nojekyll").write_text("")
    # Trades are identified only from sportsbook lines pulled in this same run.
    # Fair prices are centered on the model's number; the sportsbook line gates and marks consensus.
    rules = orders.Rules()
    prm = board.Params(w_spread=rules.model_weight, w_total=rules.model_weight)
    sheet = orders.build(board.build_board(games, odds_events, model_games, now, prm, aliases), now, rules,
                         kalshi_at=pulled.get("kalshi"), lines_at=pulled.get("odds") if odds_events else None)
    if sheet["refused"]:
        print(f"No trades identified: {sheet['refused']}")
    logged = orders.append_log(Path(args.out) / "orders", sheet) if args.out else 0
    if args.out:
        try:                                    # the re-check must never stop the log or the board
            n = recheck.update(Path(args.out) / "orders", now)
            sheet["recheck"] = recheck.summary(Path(args.out) / "orders", tracker.SINCE_DAY)
            sheet["status"] = recheck.status(Path(args.out) / "orders")
            sheet["fills"] = recheck.fills(Path(args.out) / "orders", tracker.SINCE_DAY)
            print(f"Re-check: {n} orders brought up to date")
        except Exception as e:
            print(f"  problem with re-check: {type(e).__name__}: {e}")
    (site / "orders.json").write_text(json.dumps(sheet, separators=(",", ":")))
    print(f"Order sheet: {sum(len(g['orders']) for g in sheet['games'])} orders on {len(sheet['games'])} games, "
          f"{logged} new in the log")
    if args.out:
        try:                                    # a tracker problem must never stop the log or the board
            # The Tracker tab is the paper orders log under the order rules. The older play log
            # (data/tracker/plays.csv, bought at the ask off the sportsbook line) is kept but no longer added to.
            (site / "tracker.json").write_text(json.dumps(
                recheck.track(Path(args.out) / "orders", tracker.SINCE_DAY, now), separators=(",", ":")))
        except Exception as e:
            print(f"  problem with tracker: {type(e).__name__}: {e}")
    print(f"Board written to {site}/ ({len(payload['games'])} games)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
