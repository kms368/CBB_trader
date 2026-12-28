import json
import unittest
from datetime import datetime
from pathlib import Path

from cbbtrader import kalshi, oddsapi
from cbbtrader import pricing as p
from cbbtrader.dashboard import board, orders, server

SAMPLE = json.loads((Path(server.HERE) / "sample" / "sample.json").read_text())
NOW = datetime.fromisoformat(SAMPLE["captured_at"])


def sheet(kalshi_at=NOW, lines_at=NOW, **kw):
    games = kalshi.parse_events(SAMPLE["kalshi"]["KXNCAAMBSPREAD"], SAMPLE["kalshi"]["KXNCAAMBTOTAL"])
    b = board.build_board(games, oddsapi.parse(SAMPLE["odds"]), [], NOW)
    return orders.build(b, NOW, orders.Rules(**kw), kalshi_at=kalshi_at, lines_at=lines_at)


class Orders(unittest.TestCase):
    def test_every_order_obeys_the_rules(self):
        s = sheet()
        self.assertTrue(s["games"])
        for g in s["games"]:
            self.assertLessEqual(g["dollars"], 100 + 5)             # rounding to $5 can nudge it
            self.assertLessEqual(len(g["orders"]), 4)
            for o in g["orders"]:
                minimum = 0.03 if o["kind"] == "total" else 0.01
                self.assertGreaterEqual(orders.maker_edge(o["fair"], o["post"]), minimum - 1e-6)
                self.assertGreaterEqual(o["max_price"], o["post"])
                self.assertLess(orders.maker_edge(o["fair"], o["max_price"] + 0.01), minimum)
                if o["ask"] is not None:
                    self.assertLess(o["post"], o["ask"])            # resting, never crossing
                if o["kind"] == "total":
                    self.assertEqual(o["buy"], "no")                # unders only
                cost = o["post"] + p.fee_per_contract(o["post"], maker=True)
                self.assertAlmostEqual(o["dollars"], round(o["contracts"] * cost, 2), places=2)

    def test_tails_come_first_and_money_follows_edge(self):
        for g in sheet()["games"]:
            tails = [o["tail"] for o in g["orders"]]
            self.assertEqual(tails, sorted(tails, reverse=True))
            for a in g["orders"]:
                for b in g["orders"]:
                    if a["edge"] > b["edge"] + 0.005:
                        self.assertGreaterEqual(a["dollars"] + 5, b["dollars"])

    def test_per_game_limit_is_a_setting(self):
        for g in sheet(per_game=40)["games"]:
            self.assertLessEqual(g["dollars"], 45)

    def test_nothing_after_tip_or_without_a_sportsbook_line(self):
        games = kalshi.parse_events(SAMPLE["kalshi"]["KXNCAAMBSPREAD"], SAMPLE["kalshi"]["KXNCAAMBTOTAL"])
        no_books = board.build_board(games, [], [], NOW)
        self.assertEqual(orders.build(no_books, NOW, kalshi_at=NOW, lines_at=NOW)["games"], [])
        b = board.build_board(games, oddsapi.parse(SAMPLE["odds"]), [], NOW)
        self.assertEqual(orders.build(b, datetime.fromisoformat("2027-01-05T00:00:00+00:00"),
                                      kalshi_at=NOW, lines_at=NOW)["games"], [])

    def test_strikes_out_counts_across_both_teams_ladders(self):
        games = kalshi.parse_events(SAMPLE["kalshi"]["KXNCAAMBSPREAD"], SAMPLE["kalshi"]["KXNCAAMBTOTAL"])
        g = board.build_board(games, oddsapi.parse(SAMPLE["odds"]), [], NOW)[0]
        where = orders.strikes_out(g)
        spread = [r["ticker"] for s in g["sections"] if s["kind"] == "spread" for r in s["rows"]]
        self.assertEqual(sorted(where[t] for t in spread)[0], 0)
        self.assertEqual(sum(1 for t in spread if where[t] == 0), 1)
        self.assertLess(max(where[t] for t in spread), len(spread))

    def test_no_trades_unless_lines_and_prices_come_from_one_pull(self):
        from datetime import timedelta
        self.assertEqual(sheet()["refused"], "")
        self.assertTrue(sheet(lines_at=NOW - timedelta(minutes=2))["games"])
        for lines_at in (None, NOW - timedelta(hours=6), NOW - timedelta(minutes=6), NOW + timedelta(minutes=6)):
            s = sheet(lines_at=lines_at)
            self.assertEqual(s["games"], [])
            self.assertTrue(s["refused"])
        self.assertIn("360 minutes before", sheet(lines_at=NOW - timedelta(hours=6))["refused"])
        self.assertTrue(sheet(kalshi_at=None)["refused"])

    def test_nothing_is_posted_below_the_minimum_price(self):
        self.assertEqual(orders.Rules().min_price, 0.06)
        loose = [o["post"] for g in sheet(min_price=0.0)["games"] for o in g["orders"]]
        floor = sorted(loose)[len(loose) // 2]                      # a floor that bites on the sample
        self.assertTrue(any(x < floor for x in loose))
        tight = sheet(min_price=floor)
        self.assertTrue(tight["games"])
        for g in tight["games"]:
            self.assertTrue(all(o["post"] >= floor for o in g["orders"]))
            self.assertLessEqual(g["dollars"], 100 + 5)

    def test_log_holds_a_game_once_and_redoes_games_below_the_minimum(self):
        import csv
        import tempfile
        old = sheet(min_price=0.0)
        posts = sorted(o["post"] for g in old["games"] for o in g["orders"])
        floor = posts[len(posts) // 2]
        with tempfile.TemporaryDirectory() as tmp:
            orders.append_log(Path(tmp), old)
            orders.append_log(Path(tmp), sheet(min_price=floor))
            rows = [r for f in Path(tmp).glob("*.csv") for r in csv.DictReader(f.read_text().splitlines())]
            self.assertTrue(rows)
            self.assertTrue(all(float(r["post_price"]) >= floor for r in rows))
            per_game = {}
            for r in rows:
                per_game[r["game"]] = per_game.get(r["game"], 0) + float(r["dollars"])
            self.assertTrue(all(v <= 105 for v in per_game.values()))
            # Rows that a later run added to a logged game (the first version did this) are removed.
            f = sorted(Path(tmp).glob("*.csv"))[0]
            extra = dict(rows[0], identified_at="2099-01-01T00:00:00+00:00", ticker="LATER", dollars="50")
            with f.open("a", newline="") as h:
                csv.DictWriter(h, orders.LOG_FIELDS).writerow(extra)
            orders.append_log(Path(tmp), sheet(min_price=floor))
            self.assertNotIn("LATER", f.read_text())
            # A later run with different lines adds nothing for a game already logged.
            self.assertEqual(orders.append_log(Path(tmp), sheet(min_price=floor, tail_strikes=99)), 0)

    def test_log_keeps_each_trade_as_first_identified(self):
        import csv
        import tempfile
        s1 = sheet()
        with tempfile.TemporaryDirectory() as tmp:
            n = orders.append_log(Path(tmp), s1)
            self.assertEqual(n, sum(len(g["orders"]) for g in s1["games"]))
            later = sheet()
            later["now"] = "2026-12-27T00:00:00+00:00"
            for g in later["games"]:
                for o in g["orders"]:
                    o["post"] = 0.99
            self.assertEqual(orders.append_log(Path(tmp), later), 0)
            rows = [r for f in Path(tmp).glob("*.csv") for r in csv.DictReader(f.read_text().splitlines())]
            self.assertEqual(len(rows), n)
            self.assertTrue(all(r["identified_at"] == s1["now"] and r["post_price"] != "0.99" for r in rows))
            self.assertTrue(all(r["filled"] == r["result"] == r["profit"] == "" for r in rows))


if __name__ == "__main__":
    unittest.main()
