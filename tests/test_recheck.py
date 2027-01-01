import csv
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from cbbtrader import pricing as p
from cbbtrader.dashboard import orders, recheck


def trade(at, taker, yes):
    return {"created_time": at, "taker_side": taker, "count_fp": "40.00",
            "yes_price_dollars": f"{yes:.4f}", "no_price_dollars": f"{1 - yes:.4f}"}


def row(game, ticker, buy, post, contracts, day="2026-12-28"):
    r = {k: "" for k in orders.LOG_FIELDS}
    r.update(identified_at="2026-12-28T17:40:00+00:00", lines_at="2026-12-28T17:40:05+00:00", day=day, game=game,
             teams="A vs B", tip_time="2026-12-29T00:00:00+00:00", bet="x", ticker=ticker, buy=buy,
             post_price=str(post), contracts=str(contracts), dollars="0", rules="t", edge="0.02", tail="no", fair="0.55")
    return r


class Fill(unittest.TestCase):
    def test_a_no_bid_fills_when_takers_buy_yes_down_to_its_price(self):
        ts = [trade("t1", "yes", 0.57),      # taker bought yes, paid the no side 43: above our 42, not us
              trade("t2", "no", 0.58),       # taker bought no: never a sale to a no bid
              trade("t3", "yes", 0.58),      # no side at 42: ours
              trade("t4", "yes", 0.60)]      # no side at 40: through our price
        self.assertEqual(recheck.fill("no", 0.42, 170, ts), (80.0, "t3"))
        self.assertEqual(recheck.fill("no", 0.42, 50, ts), (50.0, "t3"))
        self.assertEqual(recheck.fill("no", 0.39, 50, ts), (0.0, ""))

    def test_a_yes_bid_fills_when_takers_buy_no_down_to_its_price(self):
        ts = [trade("t1", "no", 0.25), trade("t2", "no", 0.24), trade("t3", "yes", 0.20)]
        self.assertEqual(recheck.fill("yes", 0.24, 100, ts), (40.0, "t2"))

    def test_profit_is_after_the_maker_fee(self):
        fee = p.fee_per_contract(0.42, maker=True)
        self.assertAlmostEqual(recheck.profit(0.42, 100, True), round(100 * (0.58 - fee), 2))
        self.assertAlmostEqual(recheck.profit(0.42, 100, False), round(-100 * (0.42 + fee), 2))
        self.assertEqual(str(recheck.profit(0.42, 0, False)), "0.0")


class Update(unittest.TestCase):
    def setUp(self):
        self._pause, recheck.PAUSE = recheck.PAUSE, 0.0
        self.addCleanup(setattr, recheck, "PAUSE", self._pause)

    def run_update(self, rows, trades, results, per_day=400.0, now="2026-12-29T12:00:00+00:00", mids={}):
        with tempfile.TemporaryDirectory() as tmp:
            with (Path(tmp) / "2026-12-28.csv").open("w", newline="") as f:
                w = csv.DictWriter(f, orders.LOG_FIELDS)
                w.writeheader()
                w.writerows(rows)
            seen = []
            def look(ticker, start, end):
                seen.append((ticker, start.isoformat(), end.isoformat()))
                return [x for x in trades.get(ticker, []) if start.isoformat() <= x["created_time"] <= end.isoformat()]
            n = recheck.update(Path(tmp), datetime.fromisoformat(now), per_day, trades=look, results=lambda ts: results,
                               close_mid=lambda ts, tip: {t: mids[t] for t in ts if t in mids})
            out = list(csv.DictReader((Path(tmp) / "2026-12-28.csv").read_text().splitlines()))
            return n, out, recheck.summary(Path(tmp)), seen

    def test_fills_results_and_profit_are_written(self):
        rows = [row("G1", "T1", "no", 0.42, 100), row("G2", "T2", "yes", 0.24, 100)]
        hit = lambda at: trade(at, "yes", 0.60)
        trades = {"T1": [hit("2026-12-28T20:00:00+00:00"), hit("2026-12-28T21:00:00+00:00"), hit("2026-12-28T21:30:00+00:00")]}
        n, out, s, _ = self.run_update(rows, trades, {"T1": ("finalized", "no"), "T2": ("finalized", "no")})
        self.assertEqual(n, 2)
        self.assertEqual((out[0]["posted"], out[0]["filled"], out[0]["result"]), ("100", "100.00", "won"))
        self.assertEqual(float(out[0]["profit"]), recheck.profit(0.42, 100, True))
        self.assertEqual((out[1]["posted"], out[1]["filled"], out[1]["result"], float(out[1]["profit"])),
                         ("100", "0.00", "lost", 0.0))
        self.assertEqual((s["days"][0]["posted"], s["days"][0]["filled"], s["days"][0]["won"], s["days"][0]["lost"]), (2, 1, 1, 0))

    def test_resting_plus_filled_never_passes_the_daily_limit(self):
        # Three $90 orders against a $150 limit. A (best edge) is posted whole, B gets what is left,
        # C waits. Everything that is posted fills, so nothing ever comes back and C is never posted.
        a, b, c = row("G1", "T1", "no", 0.90, 100), row("G2", "T2", "no", 0.90, 100), row("G3", "T3", "no", 0.90, 100)
        a["edge"], b["edge"], c["edge"] = "0.05", "0.04", "0.03"
        hit = lambda at: [trade(at, "yes", 0.10)] * 3
        trades = {t: hit("2026-12-28T19:00:00+00:00") for t in ("T1", "T2", "T3")}
        res = {t: ("finalized", "no") for t in ("T1", "T2", "T3")}
        _, out, s, _ = self.run_update([c, b, a], trades, res, per_day=150.0)
        by = {r["ticker"]: r for r in out}
        cost = 0.90 + p.fee_per_contract(0.90, maker=True)
        self.assertEqual(by["T1"]["posted"], "100")
        self.assertEqual(int(by["T2"]["posted"]), int((150 - 100 * cost) / cost))
        self.assertEqual((by["T3"]["posted"], by["T3"]["filled"], float(by["T3"]["profit"])), ("0", "0.00", 0.0))
        self.assertLessEqual(s["days"][0]["dollars_posted"], 150.0)
        self.assertLessEqual(s["days"][0]["dollars_counted"], 150.0)

    def test_a_waiting_order_is_posted_when_an_earlier_one_expires_unfilled(self):
        a, b = row("G1", "T1", "no", 0.90, 100), row("G2", "T2", "no", 0.90, 100)
        a["edge"], b["edge"] = "0.05", "0.03"
        a["tip_time"], b["tip_time"] = "2026-12-28T22:00:00+00:00", "2026-12-29T02:00:00+00:00"
        early, late = "2026-12-28T21:00:00+00:00", "2026-12-28T23:00:00+00:00"
        trades = {"T2": [trade(early, "yes", 0.10), trade(late, "yes", 0.10)]}        # A never fills
        _, out, _, seen = self.run_update([a, b], trades, {}, per_day=91.0)        # room for one order at a time
        by = {r["ticker"]: r for r in out}
        self.assertEqual((by["T1"]["posted"], by["T1"]["filled"]), ("100", "0.00"))
        self.assertEqual(by["T2"]["posted_at"], "2026-12-28T22:00:00+00:00")           # A's tip freed the room
        self.assertEqual(by["T2"]["filled"], "40.00")                                  # only the trade after posting
        self.assertEqual(len([x for x in seen if x[0] == "T2"]), 1)                    # one lookup per market

    def test_tails_are_first_in_line_then_the_largest_edge(self):
        a, b, c = row("G1", "T1", "no", 0.90, 100), row("G2", "T2", "no", 0.90, 100), row("G3", "T3", "no", 0.90, 100)
        a["edge"], b["edge"], c["edge"] = "0.09", "0.02", "0.05"
        b["tail"] = "yes"
        _, out, _, _ = self.run_update([a, b, c], {}, {}, per_day=91.0, now="2026-12-28T20:00:00+00:00")
        self.assertEqual({r["ticker"]: r["posted"] != "0" for r in out}, {"T1": False, "T2": True, "T3": False})

    def test_profit_follows_the_new_fill_when_an_old_day_is_redone(self):
        r = row("G1", "T1", "no", 0.42, 100)
        r.update(filled="100.00", result="won", profit="57.26")          # checked before posting was modelled
        _, out, _, _ = self.run_update([r], {}, {})                       # no trades now, and results unavailable
        self.assertEqual((out[0]["posted"], out[0]["filled"], out[0]["result"], float(out[0]["profit"])),
                         ("100", "0.00", "won", 0.0))

    def test_the_summary_can_start_at_a_game_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            for day in ("2026-12-28", "2026-12-29"):
                with (Path(tmp) / f"{day}.csv").open("w", newline="") as f:
                    w = csv.DictWriter(f, orders.LOG_FIELDS)
                    w.writeheader()
                    w.writerows([dict(row("G1", "T1", "no", 0.42, 100), posted="100", filled="0.00")])
            self.assertEqual([d["day"] for d in recheck.summary(Path(tmp))["days"]], ["2026-12-28", "2026-12-29"])
            self.assertEqual([d["day"] for d in recheck.summary(Path(tmp), "2026-12-29")["days"]], ["2026-12-29"])

    def test_fills_lists_only_orders_that_filled(self):
        a, b = row("G1", "T1", "no", 0.50, 100), row("G2", "T2", "no", 0.42, 100)
        with tempfile.TemporaryDirectory() as tmp:
            with (Path(tmp) / "2026-12-31.csv").open("w", newline="") as f:
                w = csv.DictWriter(f, orders.LOG_FIELDS)
                w.writeheader()
                w.writerows([dict(a, posted="100", filled="99.00", result="lost", profit="-49.93"), dict(b, posted="100", filled="0.00")])
            got = recheck.fills(Path(tmp))
            self.assertEqual([(x["teams"] if "teams" in x else "", x["filled"], x["result"], x["profit"]) for x in got],
                             [(got[0]["teams"], 99.0, "lost", -49.93)])
            self.assertAlmostEqual(got[0]["dollars"], 99 * (0.50 + p.fee_per_contract(0.50, maker=True)), places=2)
            self.assertEqual(recheck.fills(Path(tmp), "2027-01-01"), [])

    def test_a_cancelled_order_stops_filling_and_frees_its_room(self):
        a, b = row("G1", "T1", "no", 0.90, 100), row("G1", "T1", "no", 0.89, 100)
        a["cancelled_at"] = b["identified_at"] = "2026-12-28T20:00:00+00:00"
        hit = lambda at, yes: trade(at, "yes", yes)
        trades = {"T1": [hit("2026-12-28T19:00:00+00:00", 0.10), hit("2026-12-28T21:00:00+00:00", 0.10), hit("2026-12-28T21:30:00+00:00", 0.11)]}
        _, out, s, _ = self.run_update([a, b], trades, {}, per_day=400.0)
        self.assertEqual((out[0]["posted"], out[0]["filled"]), ("100", "40.00"))        # only the trade before the cancel
        cost = lambda x: x + p.fee_per_contract(x, maker=True)
        room = int((100 - 40 * cost(0.90)) / cost(0.89))                                # what the game's $100 has left
        self.assertEqual(int(out[1]["posted"]), room)
        self.assertEqual(out[1]["posted_at"], "2026-12-28T20:00:00+00:00")
        self.assertEqual(out[1]["filled"], "40.00")                                     # the 21:30 trade is at 89, the 21:00 one at 90
        self.assertEqual(s["days"][0]["orders"], 1)                                     # one line, priced twice

    def test_a_game_never_holds_more_than_its_limit(self):
        a, b, c = row("G1", "T1", "no", 0.50, 150), row("G1", "T2", "no", 0.50, 150), row("G2", "T3", "no", 0.50, 150)
        a["edge"], b["edge"], c["edge"] = "0.09", "0.08", "0.03"
        _, out, _, _ = self.run_update([a, b, c], {}, {}, per_day=400.0, now="2026-12-28T20:00:00+00:00")
        cost = 0.50 + p.fee_per_contract(0.50, maker=True)
        by = {r["ticker"]: int(r["posted"]) for r in out}
        self.assertEqual(by["T1"], 150)                                                 # $75.66
        self.assertLessEqual((by["T1"] + by["T2"]) * cost, 100.0)
        self.assertGreater(by["T2"], 0)
        self.assertEqual(by["T3"], 150)                                                 # the other game is not held up

    def test_closing_price_is_for_the_side_bought(self):
        rows = [row("G1", "T1", "no", 0.42, 100), row("G2", "T2", "yes", 0.24, 100), row("G3", "T3", "no", 0.30, 100)]
        _, out, _, _ = self.run_update(rows, {}, {}, mids={"T1": 0.55, "T2": 0.30})
        self.assertEqual([r["close"] for r in out], ["0.4500", "0.3000", "none"])

    def test_tracker_is_the_orders_log(self):
        won, lost, idle = row("G1", "T1", "no", 0.50, 100), row("G2", "T2", "no", 0.50, 100), row("G3", "Under 150.5", "no", 0.50, 100)
        won["edge"], lost["edge"], idle["edge"] = "0.04", "0.07", "0.12"
        idle["bet"], lost["tail"] = "Under 150.5", "yes"
        with tempfile.TemporaryDirectory() as tmp:
            with (Path(tmp) / "2026-12-31.csv").open("w", newline="") as f:
                w = csv.DictWriter(f, orders.LOG_FIELDS)
                w.writeheader()
                w.writerows([dict(won, posted="100", filled="100.00", result="won", close="0.5500"),
                             dict(lost, posted="100", filled="50.00", result="lost", close="0.4500"),
                             dict(idle, posted="0", filled="0.00", result="won", close="none")])
            d = recheck.track(Path(tmp), "2026-12-30", datetime.fromisoformat("2027-01-01T00:00:00+00:00"))
            top = d["summary"][0]
            self.assertEqual((top["orders"], top["posted"], top["filled"], top["won"], top["lost"]), (3, 2, 2, 1, 1))
            self.assertEqual((top["all_won"], top["all_lost"], top["closes"], top["beat_close"]), (2, 1, 2, 1))
            self.assertAlmostEqual(top["profit"], recheck.profit(0.5, 100, True) + recheck.profit(0.5, 50, False), places=2)
            self.assertAlmostEqual(top["clv"], 0.0)
            labels = {(x["group"], x["label"]): x["orders"] for x in d["summary"][1:]}
            self.assertEqual(labels[("Market", "Unders")], 1)
            self.assertEqual(labels[("Distance", "Tails (3+ strikes out)")], 1)
            self.assertEqual((labels[("Edge", "3 to 5.9c")], labels[("Edge", "6 to 9.9c")], labels[("Edge", "10c and up")]), (1, 1, 1))
            self.assertEqual(len(d["orders"]), 3)
            self.assertEqual(recheck.track(Path(tmp), "2027-01-01", datetime.fromisoformat("2027-01-01T00:00:00+00:00"))["orders"], [])

    def test_a_finished_day_is_left_alone(self):
        r = row("G1", "T1", "no", 0.42, 100)
        r.update(posted="100", filled="7.00", result="won", profit="1.00", close="0.5000")
        n, out, _, seen = self.run_update([r], {}, {})
        self.assertEqual((n, seen, out[0]["filled"]), (0, [], "7.00"))


if __name__ == "__main__":
    unittest.main()
