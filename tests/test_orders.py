import json
import unittest
from datetime import datetime
from pathlib import Path

from cbbtrader import kalshi, oddsapi
from cbbtrader import pricing as p
from cbbtrader.dashboard import board, orders, server

SAMPLE = json.loads((Path(server.HERE) / "sample" / "sample.json").read_text())
NOW = datetime.fromisoformat(SAMPLE["captured_at"])


def games_board(marks=None):
    """The sample board. `marks` sets every game's consensus marks: the sample
    has no ratings, so on its own every mark is None."""
    games = kalshi.parse_events(SAMPLE["kalshi"]["KXNCAAMBSPREAD"], SAMPLE["kalshi"]["KXNCAAMBTOTAL"])
    b = board.build_board(games, oddsapi.parse(SAMPLE["odds"]), [], NOW)
    for g in b:
        if marks is not None:
            g["consensus"] = marks(g)
    return b


def sheet(kalshi_at=NOW, lines_at=NOW, marks=None, **kw):
    kw.setdefault("need_consensus", marks is not None)     # most tests are about the other rules
    kw.setdefault("model_weight", 0.0)                     # and price off the sportsbook line
    kw.setdefault("max_gap", 1.0)                          # the sample books are thin: the gap rule has its own test
    return orders.build(games_board(marks), NOW, orders.Rules(**kw), kalshi_at=kalshi_at, lines_at=lines_at)


class Orders(unittest.TestCase):
    def test_a_wide_bid_ask_gap_is_skipped(self):
        self.assertEqual(orders.Rules().max_gap, 0.06)
        every = [o for g in sheet()["games"] for o in g["orders"]]
        tight = [o for g in sheet(max_gap=0.06)["games"] for o in g["orders"]]
        self.assertTrue(any(o["ask"] - o["bid"] > 0.06 for o in every))
        self.assertTrue(tight and all(o["ask"] - o["bid"] <= 0.06 + 1e-9 for o in tight))
        self.assertEqual(sheet(max_gap=0.0)["games"], [])

    def test_an_edge_of_fifteen_cents_or_more_is_left_out(self):
        loose = [o["edge"] for g in sheet(max_edge=1.0)["games"] for o in g["orders"]]
        tight = [o["edge"] for g in sheet(max_edge=0.06)["games"] for o in g["orders"]]
        self.assertTrue(any(e >= 0.06 for e in loose))
        self.assertTrue(tight and all(e < 0.06 for e in tight))

    def test_every_order_obeys_the_rules(self):
        s = sheet()
        self.assertTrue(s["games"])
        for g in s["games"]:
            self.assertLessEqual(g["dollars"], 100 + 1e-6)
            self.assertLessEqual(len(g["orders"]), 4)
            for o in g["orders"]:
                minimum = 0.03
                self.assertLess(o["edge"], 0.15)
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
        for g in sheet(win_cap_under=0.0)["games"]:         # before the long-shot cap, which cuts by price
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

    def test_only_consensus_yes_sides_get_orders(self):
        self.assertTrue(orders.Rules().need_consensus)
        everything = sheet()
        sides = {(g["key"], o["side"]) for g in everything["games"] for o in g["orders"]}
        self.assertTrue(any(s == "Under" for _, s in sides) and any(s != "Under" for _, s in sides))
        # No ratings at all: nothing is identified.
        self.assertEqual(sheet(need_consensus=True)["games"], [])
        # Only the first team of each game is marked yes.
        first = sheet(marks=lambda g: {"spread": {g["teams"][0]: True, g["teams"][1]: False}, "under": False})
        got = {(g["key"], o["side"]) for g in first["games"] for o in g["orders"]}
        self.assertTrue(got)
        self.assertEqual(got, {(k, s) for k, s in sides if s != "Under" and s == dict(
            (g["key"], g["teams"][0]) for g in games_board())[k]})
        for g in first["games"]:
            self.assertLessEqual(g["dollars"], 100 + 1e-6)
        # Only unders marked yes.
        under = sheet(marks=lambda g: {"spread": {t: None for t in g["teams"]}, "under": True})
        self.assertEqual({o["side"] for g in under["games"] for o in g["orders"]}, {"Under"})

    def test_consensus_mark_follows_the_three_ratings_systems(self):
        from cbbtrader.dashboard import model
        text = ("Game,Team,Game Time,market_spread,model_spread,spread_kenpom,spread_evanmiya,spread_barttorvik,"
                "market_total,model_total,projected_total_kenpom,projected_total_evanmiya,projected_total_barttorvik\n"
                "A vs. B,A,Dec 28 07:00PM ET,-5.5,-7,-6,-8,-7.5,150,146,148,149,145\n"
                "A vs. B,B,Dec 28 07:00PM ET,5.5,7,6,8,7.5,150,146,148,149,145\n")
        mg = model.parse(text, NOW)[0]
        names = {"a": "A", "b": "B"}
        self.assertEqual(model.consensus(mg, names, "a", "b", 5.5, 150),
                         {"spread": {"a": True, "b": False}, "under": True})
        self.assertEqual(model.consensus(mg, names, "a", "b", 7.0, 148.5),        # the systems straddle both lines
                         {"spread": {"a": False, "b": False}, "under": False})
        self.assertEqual(model.consensus(mg, names, "a", "b", 9.0, 140),
                         {"spread": {"a": False, "b": True}, "under": False})
        self.assertEqual(model.consensus(None, names, "a", "b", 5.5, 150),
                         {"spread": {"a": None, "b": None}, "under": None})
        gap = model.parse(text.replace(",-6,-8,-7.5,", ",-6,,-7.5,").replace(",148,149,145", ",148,,145"), NOW)[0]
        self.assertEqual(model.consensus(gap, names, "a", "b", 5.5, 150)["spread"]["a"], None)
        self.assertEqual(model.consensus(gap, names, "a", "b", 5.5, 150)["under"], None)

    def test_long_shots_risk_only_what_wins_100(self):
        free = {(g["key"], o["ticker"], o["buy"]): o for g in sheet(win_cap_under=0.0)["games"] for o in g["orders"]}
        capped = {(g["key"], o["ticker"], o["buy"]): o for g in sheet()["games"] for o in g["orders"]}
        cut = 0
        for k, o in capped.items():
            if o["post"] < 0.50:
                self.assertLessEqual(o["dollars"], 100 * o["post"] / (1 - o["post"]) + 1e-6)
                self.assertLessEqual(o["contracts"] * (1 - o["post"]), 100 + 1e-6)      # wins at most $100
                cut += o["dollars"] < free[k]["dollars"]
            else:
                self.assertEqual(o["dollars"], free[k]["dollars"])                     # the rest are unchanged
        self.assertTrue(cut)
        self.assertEqual(orders.Rules().win_cap, 100.0)

    def test_games_matched_on_one_team_name_get_no_orders(self):
        b = games_board()
        keep = b[0]["key"]
        for g in b[1:]:
            g["match"] = "one"
        s = orders.build(b, NOW, orders.Rules(need_consensus=False), kalshi_at=NOW, lines_at=NOW)
        self.assertTrue({g["key"] for g in s["games"]} <= {keep})
        self.assertTrue(all(g["match"] == "both" for g in games_board() if g["spread"]["source"] == "books"))

    def test_prices_are_centered_on_the_models_number(self):
        from cbbtrader.dashboard import model
        self.assertEqual(orders.Rules().model_weight, 1.0)
        self.assertNotEqual(orders.Rules().tag(), orders.Rules(model_weight=0.0).tag())
        games = kalshi.parse_events(SAMPLE["kalshi"]["KXNCAAMBSPREAD"], SAMPLE["kalshi"]["KXNCAAMBTOTAL"])
        mgs = model.parse(SAMPLE["model_csv"], NOW)
        prm = board.Params(w_spread=1.0, w_total=1.0)
        b = board.build_board(games, oddsapi.parse(SAMPLE["odds"]), mgs, NOW, prm)
        with_model = [g for g in b if g["spread"]["m_model"] is not None and g["spread"]["source"] == "books"]
        self.assertTrue(with_model)
        for g in with_model:                                    # the fair line is the model's, not the market's
            fair = g["spread"]["fair"]
            signed = fair["by"] if fair["team"] == g["teams"][0] else -fair["by"]
            self.assertAlmostEqual(signed, g["spread"]["m_model"], places=1)
        rules = orders.Rules(need_consensus=False)
        s = orders.build(b, NOW, rules, kalshi_at=NOW, lines_at=NOW)
        priced = {g["key"] for g in b if any(x.get("has_model") for x in g["sections"])}
        self.assertTrue(s["games"])
        self.assertTrue({g["key"] for g in s["games"]} <= priced)
        # A game with no model number gets nothing, even with a sportsbook line.
        none = board.build_board(games, oddsapi.parse(SAMPLE["odds"]), [], NOW, prm)
        self.assertEqual(orders.build(none, NOW, rules, kalshi_at=NOW, lines_at=NOW)["games"], [])

    def test_nothing_is_posted_below_the_minimum_price(self):
        self.assertEqual(orders.Rules().min_price, 0.06)
        loose = [o["post"] for g in sheet(min_price=0.0)["games"] for o in g["orders"]]
        floor = sorted(loose)[len(loose) // 2]                      # a floor that bites on the sample
        self.assertTrue(any(x < floor for x in loose))
        tight = sheet(min_price=floor)
        self.assertTrue(tight["games"])
        for g in tight["games"]:
            self.assertTrue(all(o["post"] >= floor for o in g["orders"]))
            self.assertLessEqual(g["dollars"], 100 + 1e-6)

    def test_log_holds_a_game_once_and_starts_over_when_rules_change(self):
        import csv
        import tempfile
        read = lambda tmp: [r for f in Path(tmp).glob("*.csv") for r in csv.DictReader(f.read_text().splitlines())]
        old = sheet(min_price=0.0)
        posts = sorted(o["post"] for g in old["games"] for o in g["orders"])
        floor = posts[len(posts) // 2]
        with tempfile.TemporaryDirectory() as tmp:
            orders.append_log(Path(tmp), old)
            # Same rules, different lines on a later run: nothing is added to a logged game.
            later = sheet(min_price=0.0)
            for g in later["games"]:
                for o in g["orders"]:
                    o["ticker"] += "-LATER"
            self.assertEqual(orders.append_log(Path(tmp), later), 0)
            # New rules: games that have not tipped are identified again under them.
            orders.append_log(Path(tmp), sheet(min_price=floor))
            rows = read(tmp)
            self.assertTrue(rows)
            self.assertTrue(all(float(r["post_price"]) >= floor for r in rows))
            self.assertEqual({r["rules"] for r in rows}, {orders.Rules(min_price=floor, need_consensus=False, model_weight=0.0, max_gap=1.0).tag()})
            per_game = {}
            for r in rows:
                per_game[r["game"]] = per_game.get(r["game"], 0) + float(r["dollars"])
            self.assertTrue(all(v <= 100 + 1e-6 for v in per_game.values()))
            # Once the games have tipped, a rule change leaves their rows alone.
            after = sheet()
            after["now"] = "2027-06-01T00:00:00+00:00"
            orders.append_log(Path(tmp), after)
            self.assertEqual(read(tmp), rows)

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
