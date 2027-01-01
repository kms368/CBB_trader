"""Local web server for the trading board.

    python3 -m cbbtrader.dashboard

Opens http://127.0.0.1:8765 in the browser. Read-only: it fetches public
Kalshi quotes, sportsbook lines (if ODDS_API_KEY is in a local .env file) and
the public model file. It places no orders and listens on this machine only.
The Odds API key stays in this process and is never sent to the browser.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import os
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .. import kalshi, matching, oddsapi
from . import board, model

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
FEED_REF = "origin/feed-data"


def load_env(path: Path) -> None:
    """KEY=value lines from a local .env file, without overriding the shell."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip().removeprefix("export ").strip(), v.strip().strip("'\""))


class State:
    """Everything fetched, kept in memory so the sliders never trigger a fetch."""

    def __init__(self, odds_max_age_min: float = 0.0):
        self.lock = threading.Lock()
        self.busy = False
        self.raw: dict[str, list[dict]] = {}
        self.kalshi_at = self.odds_at = self.model_at = None
        self.odds_events: list = []
        self.odds_quota: dict = {}
        self.model_games: list = []
        self.errors: dict[str, str] = {}
        self.odds_max_age_min = odds_max_age_min

    def refresh(self, force_odds: bool = False) -> None:
        with self.lock:
            if self.busy:
                return
            self.busy = True
        try:
            now = datetime.now(timezone.utc)
            raw, errors = {}, {}
            missed = []
            for i, series in enumerate(board.ALL_SERIES):
                if i:
                    time.sleep(1.5)                 # public rate limit is about one call a second
                try:
                    raw[series] = kalshi.fetch_open_events(series)
                except Exception as e:
                    raw[series] = self.raw.get(series, [])
                    if series in (kalshi.SPREAD_SERIES, kalshi.TOTAL_SERIES):
                        errors["kalshi"] = f"{type(e).__name__} {getattr(e, 'code', '')}".strip()
                    else:
                        missed.append(board.EXTRA_SERIES[series])
                if series == kalshi.TOTAL_SERIES:
                    # Spreads and totals are in: show them now, the rest follows.
                    with self.lock:
                        self.raw = {**self.raw, **raw}
                        if "kalshi" not in errors:
                            self.kalshi_at = now
            if missed:
                errors["extras"] = ", ".join(missed)
            try:
                model_games, model_at = model.fetch(now), now
            except Exception as e:
                errors["model"] = type(e).__name__
                model_games, model_at = self.model_games, self.model_at
            odds_events, odds_at, quota = self.odds_events, self.odds_at, self.odds_quota
            if os.environ.get("ODDS_API_KEY"):
                stale = odds_at is None or (now - odds_at).total_seconds() > self.odds_max_age_min * 60
                if force_odds or stale:
                    try:
                        odds_events, quota = oddsapi.fetch()
                        odds_at = now
                    except Exception as e:
                        errors["odds"] = str(e)
            with self.lock:
                self.raw, self.model_games, self.model_at = raw, model_games, model_at
                self.odds_events, self.odds_at, self.odds_quota = odds_events, odds_at, quota
                if "kalshi" not in errors:
                    self.kalshi_at = now
                self.errors = errors
        finally:
            with self.lock:
                self.busy = False


def _iso(t):
    return t.isoformat(timespec="seconds") if t else None


def live_payload(state: State, prm: board.Params) -> dict:
    with state.lock:
        raw, odds, mg = state.raw, state.odds_events, state.model_games
        status = {"busy": state.busy, "kalshi_at": _iso(state.kalshi_at), "odds_at": _iso(state.odds_at),
                  "model_at": _iso(state.model_at), "odds_key": bool(os.environ.get("ODDS_API_KEY")),
                  "odds_remaining": state.odds_quota.get("remaining"), "errors": dict(state.errors)}
    games = kalshi.parse_events(raw.get(kalshi.SPREAD_SERIES, []), raw.get(kalshi.TOTAL_SERIES, []))
    aliases = matching.load_aliases(REPO / "data" / "team_aliases.csv")
    now = datetime.now(timezone.utc)
    return {"source": "live", "now": _iso(now), "clock": "wall", "status": status, "sliders": True,
            "games": board.build_grid(games, odds, mg, now, aliases, board.parse_extras(raw))}


def sample_payload(prm: board.Params | None = None) -> dict:
    d = json.loads((HERE / "sample" / "sample.json").read_text())
    now = datetime.fromisoformat(d["captured_at"])
    games = kalshi.parse_events(d["kalshi"].get(kalshi.SPREAD_SERIES, []), d["kalshi"].get(kalshi.TOTAL_SERIES, []))
    return {"source": "sample", "now": _iso(now), "clock": "fixed", "sliders": True,
            "status": {"note": "Sample data: real Kalshi quotes captured " + d["captured_at"][:16].replace("T", " ")
                               + " UTC, with made-up sportsbook lines and model numbers."},
            "games": board.build_grid(games, oddsapi.parse(d["odds"]), model.parse(d["model_csv"], now),
                                      now, None, board.parse_extras(d["kalshi"]))}


# --- Logged feed runs --------------------------------------------------------

def _git(*args: str, binary: bool = False):
    r = subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError((r.stderr.decode("utf-8", "replace").strip().splitlines() or ["git failed"])[-1])
    return r.stdout if binary else r.stdout.decode("utf-8", "replace")


def list_snapshots(sync: bool = False) -> dict:
    """Runs logged by the 15-minute feed: local files under data/snapshots,
    and the feed-data branch as last fetched (sync=True fetches it first)."""
    note = ""
    if sync:
        try:
            _git("fetch", "origin", "feed-data:refs/remotes/origin/feed-data")
        except Exception as e:
            note = f"Could not fetch the feed-data branch: {e}"
    found = {}
    try:
        for line in _git("ls-tree", "-r", "--name-only", FEED_REF, "data/snapshots").splitlines():
            if line.endswith(".csv.gz"):
                found["git:" + line] = line
    except Exception:
        note = note or "The feed-data branch has not been fetched yet. Press Sync."
    for f in sorted((REPO / "data" / "snapshots").glob("*/strikes_*.csv.gz")):
        found.setdefault("file:" + f.relative_to(REPO).as_posix(), f.relative_to(REPO).as_posix())
    runs = []
    for ref, path in found.items():
        day, name = path.split("/")[-2:]
        t = name.removeprefix("strikes_").removesuffix("Z.csv.gz")
        runs.append({"ref": ref, "at": f"{day}T{t[:2]}:{t[2:4]}:{t[4:6]}+00:00"})
    runs.sort(key=lambda r: r["at"], reverse=True)
    return {"runs": runs, "note": note}


def read_snapshot(ref: str) -> list[dict]:
    kind, _, path = ref.partition(":")
    parts = Path(path).parts
    if (len(parts) != 4 or parts[:2] != ("data", "snapshots") or ".." in parts
            or not parts[3].startswith("strikes_") or not parts[3].endswith(".csv.gz")):
        raise ValueError("not a snapshot path")
    blob = _git("show", f"{FEED_REF}:{path}", binary=True) if kind == "git" else (REPO / path).read_bytes()
    return list(csv.DictReader(io.StringIO(gzip.decompress(blob).decode("utf-8"))))


def snapshot_payload(ref: str, prm: board.Params) -> dict:
    rows = read_snapshot(ref)
    at = rows[0]["captured_at"] if rows else None
    return {"source": "snapshot", "now": at, "clock": "fixed", "sliders": False,
            "status": {"note": f"Logged feed run from {at}. Fair centers are the ones the feed logged."},
            "games": board.board_from_snapshot(rows, prm)}


def orders_payload(state: State) -> dict:
    from . import orders
    with state.lock:
        raw, odds, at, kalshi_at = state.raw, state.odds_events, state.odds_at, state.kalshi_at
        models = state.model_games
    games = kalshi.parse_events(raw.get(kalshi.SPREAD_SERIES, []), raw.get(kalshi.TOTAL_SERIES, []))
    now = datetime.now(timezone.utc)
    rules = orders.Rules()
    prm = board.Params(w_spread=rules.model_weight, w_total=rules.model_weight)
    return orders.build(board.build_board(games, odds, models, now, prm,
                                          matching.load_aliases(REPO / "data" / "team_aliases.csv")), now, rules,
                        kalshi_at=kalshi_at, lines_at=at if odds else None)


def tracker_payload() -> dict:
    """The play log as the scheduled run last wrote it to the feed-data branch."""
    import tempfile
    from pathlib import Path
    from . import recheck, tracker
    with tempfile.TemporaryDirectory() as tmp:
        for name in _git("ls-tree", "--name-only", FEED_REF, "data/orders/").split():
            (Path(tmp) / Path(name).name).write_text(_git("show", f"{FEED_REF}:{name}"))
        return recheck.track(Path(tmp), tracker.SINCE_DAY, datetime.now(timezone.utc))


# --- HTTP --------------------------------------------------------------------

def _params(q: dict) -> board.Params:
    def num(name, default, lo, hi):
        try:
            return min(max(float(q.get(name, [default])[0]), lo), hi)
        except ValueError:
            return default
    return board.Params(w_spread=num("ws", 0.0, 0.0, 1.0), w_total=num("wt", 0.0, 0.0, 1.0),
                        spread_min=num("smin", 0.01, -1.0, 1.0), under_min=num("umin", 0.03, -1.0, 1.0))


def make_handler(state: State):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):          # keep the terminal quiet
            pass

        def _send(self, code, body: bytes, ctype="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj).encode())

        def _local(self) -> bool:
            # Requests must be addressed to this machine and, when a browser
            # names the page that sent them, come from the board's own page.
            host = (self.headers.get("Host") or "").split(":")[0]
            origin = self.headers.get("Origin")
            own = origin is None or urllib.parse.urlparse(origin).hostname in ("127.0.0.1", "localhost")
            return host in ("127.0.0.1", "localhost") and own

        def do_GET(self):
            if not self._local():
                return self._json({"error": "local use only"}, 403)
            url = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(url.query)
            try:
                if url.path in ("/", "/index.html"):
                    return self._send(200, (HERE / "static" / "index.html").read_bytes(), "text/html; charset=utf-8")
                if url.path == "/api/board":
                    source, prm = q.get("source", ["live"])[0], _params(q)
                    if source == "sample":
                        return self._json(sample_payload(prm))
                    if source == "snapshot":
                        return self._json(snapshot_payload(q.get("ref", [""])[0], prm))
                    return self._json(live_payload(state, prm))
                if url.path == "/api/orders":
                    return self._json(orders_payload(state))
                if url.path == "/api/tracker":
                    return self._json(tracker_payload())
                if url.path == "/api/snapshots":
                    return self._json(list_snapshots(q.get("sync", ["0"])[0] == "1"))
                return self._json({"error": "not found"}, 404)
            except Exception as e:
                return self._json({"error": f"{type(e).__name__}: {e}"}, 500)

        def do_POST(self):
            if not self._local():
                return self._json({"error": "local use only"}, 403)
            url = urllib.parse.urlparse(self.path)
            if url.path == "/api/refresh":
                force = urllib.parse.parse_qs(url.query).get("odds", ["0"])[0] == "1"
                threading.Thread(target=state.refresh, args=(force,), daemon=True).start()
                return self._json({"started": True})
            return self._json({"error": "not found"}, 404)

    return Handler


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true", help="do not open the browser")
    ap.add_argument("--no-fetch", action="store_true", help="start without fetching (sample and logged runs only)")
    ap.add_argument("--odds-max-age", type=float, default=0.0,
                    help="minutes a refresh may reuse sportsbook lines. The default 0 pulls them with every "
                         "Kalshi pull (2 credits each); above 5 the order sheet refuses to identify trades")
    args = ap.parse_args(argv)

    load_env(REPO / ".env")
    state = State(args.odds_max_age)
    if not args.no_fetch:
        threading.Thread(target=state.refresh, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(state))
    url = f"http://127.0.0.1:{args.port}"
    print(f"CBB board running at {url}  (Ctrl+C to stop)")
    if not os.environ.get("ODDS_API_KEY"):
        print("No ODDS_API_KEY in .env: using the sportsbook line from the public model file instead.")
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    return 0
