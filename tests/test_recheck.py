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
             post_price=str(post), contracts=str(contracts), dollars="0", rules="t")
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
    def run_update(self, rows, trades, results, per_day=400.0, now="2026-12-29T12:00:00+00:00"):
        with tempfile.TemporaryDirectory() as tmp:
            with (Path(tmp) / "2026-12-28.csv").open("w", newline="") as f:
                w = csv.DictWriter(f, orders.LOG_FIELDS)
                w.writeheader()
                w.writerows(rows)
            n = recheck.update(Path(tmp), datetime.fromisoformat(now), per_day,
                               trades=lambda t, a, b: trades.get(t, []), results=lambda ts: results)
            out = list(csv.DictReader((Path(tmp) / "2026-12-28.csv").read_text().splitlines()))
            return n, out, recheck.summary(Path(tmp))

    def test_fills_results_and_profit_are_written(self):
        rows = [row("G1", "T1", "no", 0.42, 100), row("G2", "T2", "yes", 0.24, 100)]
        trades = {"T1": [trade("2026-12-28T20:00:00Z", "yes", 0.60), trade("2026-12-28T21:00:00Z", "yes", 0.60),
                         trade("2026-12-28T21:30:00Z", "yes", 0.60)]}
        n, out, s = self.run_update(rows, trades, {"T1": ("finalized", "no"), "T2": ("finalized", "no")})
        self.assertEqual(n, 2)
        self.assertEqual((out[0]["filled"], out[0]["counted"], out[0]["result"]), ("100.00", "100.00", "won"))
        self.assertEqual(float(out[0]["profit"]), recheck.profit(0.42, 100, True))
        self.assertEqual((out[1]["filled"], out[1]["counted"], out[1]["result"], float(out[1]["profit"])),
                         ("0.00", "0.00", "lost", 0.0))
        self.assertEqual((s["days"][0]["filled"], s["days"][0]["won"], s["days"][0]["lost"]), (1, 1, 0))

    def test_daily_limit_stops_counting_fills_in_time_order(self):
        rows = [row("G1", "T1", "no", 0.90, 100), row("G2", "T2", "no", 0.90, 100), row("G3", "T3", "no", 0.90, 100)]
        hit = lambda at: [trade(at, "yes", 0.10)] * 3
        trades = {"T1": hit("2026-12-28T22:00:00Z"), "T2": hit("2026-12-28T19:00:00Z"), "T3": hit("2026-12-28T20:00:00Z")}
        res = {t: ("finalized", "no") for t in ("T1", "T2", "T3")}
        _, out, s = self.run_update(rows, trades, res, per_day=150.0)
        cost = 0.90 + p.fee_per_contract(0.90, maker=True)
        self.assertEqual(out[1]["counted"], "100.00")                         # first to fill
        self.assertAlmostEqual(float(out[2]["counted"]), (150 - 100 * cost) / cost, places=1)
        self.assertEqual(out[0]["counted"], "0.00")                           # after the limit: cancelled
        self.assertAlmostEqual(s["days"][0]["dollars_counted"], 150.0, places=1)
        self.assertEqual(float(out[0]["profit"]), 0.0)

    def test_games_that_have_not_tipped_are_left_alone(self):
        n, out, s = self.run_update([row("G1", "T1", "no", 0.42, 100)], {}, {}, now="2026-12-28T20:00:00+00:00")
        self.assertEqual((n, out[0]["filled"], s["days"]), (0, "", []))


if __name__ == "__main__":
    unittest.main()
