import json
import unittest
from datetime import datetime, timezone
from pathlib import Path

from cbbtrader import kalshi, oddsapi
from cbbtrader import pricing as p
from cbbtrader.dashboard import board, model, server

SAMPLE = json.loads((Path(server.HERE) / "sample" / "sample.json").read_text())
NOW = datetime.fromisoformat(SAMPLE["captured_at"])


def sample_board(**kw):
    games = kalshi.parse_events(SAMPLE["kalshi"]["KXNCAAMBSPREAD"], SAMPLE["kalshi"]["KXNCAAMBTOTAL"])
    return board.build_board(games, oddsapi.parse(SAMPLE["odds"]), model.parse(SAMPLE["model_csv"], NOW),
                             NOW, board.Params(**kw))


class ModelFile(unittest.TestCase):
    def test_spreads_become_margins_and_tip_gets_a_year(self):
        text = ("Game,Game Time,Team,market_spread,model_spread,market_total,model_total\n"
                "A Hawks vs. B Owls,Dec 29 06:00PM ET,A Hawks,-1.5,6.05,160.5,158.2\n"
                "A Hawks vs. B Owls,Dec 29 06:00PM ET,B Owls,1.5,-6.05,160.5,158.2\n"
                "C Rams vs. D Bears,Dec 29 08:00PM ET,C Rams,-9.5,,148.5,\n")
        games = model.parse(text, datetime(2026, 12, 26, tzinfo=timezone.utc))
        g = games[0]
        self.assertEqual(g.market_margin["A Hawks"], 1.5)
        self.assertEqual(g.model_margin["A Hawks"], -6.05)
        self.assertEqual(g.model_margin["B Owls"], 6.05)
        self.assertEqual(g.tip, datetime(2026, 12, 29, 23, 0, tzinfo=timezone.utc))
        self.assertEqual(games[1].model_margin, {})
        self.assertIsNone(games[1].model_total)


class Board(unittest.TestCase):
    def test_every_game_is_priced_off_books(self):
        b = sample_board()
        self.assertEqual(len(b), 4)
        for g in b:
            self.assertEqual(g["spread"]["source"], "books")
            self.assertEqual(g["total"]["source"], "books")
            self.assertEqual(g["spread"]["fair"], g["spread"]["market"])     # weight 0

    def test_flags_follow_the_rules(self):
        for g in sample_board():
            for s in g["sections"]:
                for r in s["rows"]:
                    if s["kind"] == "total":
                        self.assertIn(r["signal"], ("", "take_no"))          # unders only
                        if r["signal"]:
                            self.assertGreaterEqual(r["take_no"], 0.03)
                    elif s["kind"] == "spread":
                        if r["signal"]:
                            self.assertGreaterEqual(r[r["signal"]], 0.01)
                    else:
                        self.assertEqual(r["signal"], "")

    def test_edge_matches_the_pricing_module(self):
        g = sample_board()[0]
        s = g["sections"][0]
        team_is_fav = g["spread"]["fair"]["team"] == g["teams"][0]
        center = g["spread"]["fair"]["by"] * (1 if team_is_fav else -1)
        r = next(r for r in s["rows"] if r["yes_ask"] is not None)
        fair = p.prob_margin_over(center, r["strike"])
        self.assertAlmostEqual(r["fair_yes"], fair, places=2)
        self.assertAlmostEqual(r["take_yes"], fair - r["yes_ask"] - p.fee_per_contract(r["yes_ask"]), places=2)

    def test_model_weight_moves_fair_toward_the_model(self):
        base, moved = sample_board()[0], sample_board(w_spread=0.5)[0]
        a = base["teams"][0]
        signed = lambda f: f["by"] if f["team"] == a else -f["by"]
        mkt, mdl = signed(base["spread"]["market"]), signed(base["spread"]["model"])
        self.assertAlmostEqual(signed(moved["spread"]["fair"]), (mkt + mdl) / 2, places=1)

    def test_no_flags_when_the_center_is_kalshis_own(self):
        games = kalshi.parse_events(SAMPLE["kalshi"]["KXNCAAMBSPREAD"], SAMPLE["kalshi"]["KXNCAAMBTOTAL"])
        b = board.build_board(games, [], [], NOW)
        self.assertTrue(all(g["spread"]["source"] == "kalshi" and g["plays"] == 0 for g in b))

    def test_no_flags_after_tip(self):
        games = kalshi.parse_events(SAMPLE["kalshi"]["KXNCAAMBSPREAD"], SAMPLE["kalshi"]["KXNCAAMBTOTAL"])
        late = datetime(2027, 1, 5, tzinfo=timezone.utc)
        b = board.build_board(games, oddsapi.parse(SAMPLE["odds"]), [], late,
                              board.Params(max_age_hours=1e6))
        self.assertTrue(all(g["started"] and g["plays"] == 0 for g in b))

    def test_team_totals_add_up(self):
        # The two teams' median scores should sum to about the game total.
        over_a = board.prob_team_total_over(6.0, 150.0, 77.5)
        over_b = board.prob_team_total_over(-6.0, 150.0, 71.5)
        self.assertAlmostEqual(over_a, 0.5, delta=0.03)
        self.assertAlmostEqual(over_b, 0.5, delta=0.03)
        self.assertGreater(board.prob_team_total_over(6.0, 150.0, 60.5),
                           board.prob_team_total_over(6.0, 150.0, 90.5))

    def test_extras_tolerate_unknown_layouts(self):
        raw = {"KXNCAAMBGAME": [{"event_ticker": "KXNCAAMBGAME-26DEC29UVACLEM", "markets": [
                   {"ticker": "W1", "status": "active", "yes_sub_title": "Virginia",
                    "yes_bid_dollars": "0.80", "yes_ask_dollars": "0.83"}]}],
               "KXNCAAMB1HTOTAL": [{"event_ticker": "KXNCAAMB1HTOTAL-26DEC29UVACLEM", "markets": [
                   {"ticker": "H1", "status": "active", "yes_sub_title": "Over 65.5 points",
                    "strike_type": "greater", "floor_strike": 65.5, "yes_bid_dollars": "0.45"}]}]}
        games = kalshi.parse_events(SAMPLE["kalshi"]["KXNCAAMBSPREAD"], SAMPLE["kalshi"]["KXNCAAMBTOTAL"])
        b = board.build_board(games, oddsapi.parse(SAMPLE["odds"]), [], NOW, extras=board.parse_extras(raw))
        g = next(g for g in b if g["key"] == "26DEC29UVACLEM")
        extra = {s["title"]: s for s in g["sections"] if s["kind"] == "extra"}
        self.assertIsNotNone(extra["Winner"]["rows"][0]["fair_yes"])
        self.assertIsNone(extra["1st half total"]["rows"][0]["fair_yes"])
        self.assertTrue(all(r["signal"] == "" for s in extra.values() for r in s["rows"]))


class Grid(unittest.TestCase):
    def test_grid_holds_the_fair_price_at_every_slider_stop(self):
        games = kalshi.parse_events(SAMPLE["kalshi"]["KXNCAAMBSPREAD"], SAMPLE["kalshi"]["KXNCAAMBTOTAL"])
        grid = board.build_grid(games, oddsapi.parse(SAMPLE["odds"]), model.parse(SAMPLE["model_csv"], NOW), NOW)
        at = {0: sample_board(), 3: sample_board(w_spread=0.15, w_total=0.15), 20: sample_board(w_spread=1, w_total=1)}
        for i, ref in at.items():
            for g, h in zip(grid, ref):
                for s, t in zip(g["sections"], h["sections"]):
                    for r, q in zip(s["rows"], t["rows"]):
                        self.assertEqual(len(r["fg"]), 21)
                        self.assertEqual(r["fg"][i], q["fair_yes"])

    def test_published_site_is_complete(self):
        import tempfile
        from unittest import mock
        from cbbtrader.dashboard import publish
        raw = {s: SAMPLE["kalshi"].get(s, []) for s in board.ALL_SERIES}
        at = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(publish, "collect", return_value=(
                    raw, oddsapi.parse(SAMPLE["odds"]), {}, [], {}, {"kalshi": at, "odds": at})):
            publish.main(["--site", tmp + "/site", "--out", tmp + "/log"])
            site = Path(tmp) / "site"
            sheet = json.loads((site / "orders.json").read_text())
            self.assertEqual(sheet["refused"], "")
            self.assertEqual(sheet["kalshi_at"], sheet["lines_at"])
            d = json.loads((site / "board.json").read_text())
            self.assertEqual(len(d["games"]), 4)
            self.assertTrue((site / "index.html").exists() and (site / "sample.json").exists())
            self.assertEqual(len(list((Path(tmp) / "log" / "snapshots").glob("*/strikes_*.csv.gz"))), 1)


class Snapshot(unittest.TestCase):
    def test_logged_run_round_trips(self):
        from cbbtrader import feed
        games = kalshi.parse_events(SAMPLE["kalshi"]["KXNCAAMBSPREAD"], SAMPLE["kalshi"]["KXNCAAMBTOTAL"])
        rows, _ = feed.build_rows(games, oddsapi.parse(SAMPLE["odds"]), NOW, spread_min=board.Params().spread_min)
        rows = [{k: "" if v is None else str(v) for k, v in r.items()} for r in rows]
        logged = {g["key"]: g for g in board.board_from_snapshot(rows)}
        live = {g["key"]: g for g in sample_board()}
        self.assertEqual(set(logged), set(live))
        for key in live:
            self.assertEqual(logged[key]["plays"], sum(1 for r in rows if r["game"] == key and r["signal"]))
            self.assertEqual(logged[key]["plays"], live[key]["plays"])

    def test_snapshot_paths_are_confined(self):
        for bad in ("git:../../etc/passwd", "file:data/snapshots/../../.env",
                    "file:.env", "git:data/snapshots/2026-12-26/other.txt"):
            with self.assertRaises(ValueError):
                server.read_snapshot(bad)


if __name__ == "__main__":
    unittest.main()
