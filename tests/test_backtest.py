import unittest
from datetime import datetime, timedelta, timezone

from cbbtrader import pricing as p
from cbbtrader.backtest import data as d
from cbbtrader.backtest import replay as r

TIP = datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)   # 7 PM ET on Dec 19
T = d.utc_ts(TIP)


def opener(**kw):
    base = dict(event_id="e", home="Home U Cats", away="Away St Dogs", tip=TIP,
                captured=TIP - timedelta(hours=24), book_margin=5.0, book_total=140.0,
                model_margin=5.0, model_total=140.0, home_score=70.0, away_score=60.0)
    base.update(kw)
    return d.Opener(**base)


def strike(k, kind, bars, result=True, flipped=False):
    return d.Strike(f"T{k}", kind, k, flipped, result, 100.0, bars)


def flat(bid, ask, hours=(13, 7, 4, 2, 1, 0)):
    return [(T - h * 3600, bid, ask, None, None) for h in hours]


class Loading(unittest.TestCase):
    def test_away_ladder_becomes_home_strike(self):
        m = {"ticker": "X", "kind": "spread", "team": "Away", "strike": "3.5",
             "result": "yes", "volume": "10"}
        bar = {"end_ts": "100", "bid": "0.30", "ask": "0.34", "trade_low": "0.31", "trade_high": "0.33"}
        s = d._strike(m, [bar], home_is_first=True, teams=("Home", "Away"))
        self.assertEqual(s.strike, -3.5)
        self.assertFalse(s.result_yes)            # away won by 4+, so home margin is not over -3.5
        ts, bid, ask, lo, hi = s.bars[0]
        self.assertAlmostEqual(bid, 0.66)
        self.assertAlmostEqual(ask, 0.70)
        self.assertAlmostEqual(lo, 0.67)
        self.assertAlmostEqual(hi, 0.69)

    def test_opener_center_from_even_prices_is_near_the_line(self):
        rows = [{"selection": "H", "home_team": "H", "line": "-6.5", "odds": "-110"},
                {"selection": "A", "home_team": "H", "line": "6.5", "odds": "-110"}]
        self.assertAlmostEqual(d._side_center("spread", rows), 6.5, delta=0.3)
        rows = [{"selection": "Over", "home_team": "H", "line": "150.5", "odds": "-110"},
                {"selection": "Under", "home_team": "H", "line": "150.5", "odds": "-110"}]
        self.assertAlmostEqual(d._side_center("total", rows), 150.5, delta=0.3)

    def test_quotes_ignore_stale_and_future_bars(self):
        s = strike(4.5, "spread", [(T - 5 * 3600, 0.4, 0.5, None, None), (T + 3600, 0.9, 0.95, None, None)])
        self.assertEqual(d.quotes_at([s], T - 3600), [])
        self.assertEqual(d.quotes_at([s], T - 5 * 3600)[0][1:], (0.4, 0.5))


class Bets(unittest.TestCase):
    def game(self, spreads=(), totals=(), **kw):
        return d.ReplayGame(opener(**kw), "G", list(spreads), list(totals))

    def test_take_buys_the_cheap_side_at_the_ask_with_fee(self):
        fair = p.prob_margin_over(5.0, 4.5)
        s = strike(4.5, "spread", flat(fair - 0.10, fair - 0.06))
        v = r.Variation("opener", 0.0, 6, "take")
        (b,) = r.bets_for_game(self.game([s]), v)
        self.assertEqual(b.side, "home")
        self.assertAlmostEqual(b.price, fair - 0.06)
        self.assertAlmostEqual(b.edge, 0.06 - p.fee_per_contract(fair - 0.06))
        self.assertTrue(b.won)
        self.assertAlmostEqual(b.pnl, (1 - b.cost) / b.cost)
        self.assertAlmostEqual(b.close, fair - 0.08)

    def test_no_bet_inside_the_fee(self):
        fair = p.prob_margin_over(5.0, 4.5)
        s = strike(4.5, "spread", flat(fair - 0.02, fair + 0.02))
        self.assertEqual(r.bets_for_game(self.game([s]), r.Variation("opener", 0.0, 6, "take")), [])

    def test_no_bet_before_the_model_number_existed(self):
        fair = p.prob_margin_over(5.0, 4.5)
        s = strike(4.5, "spread", flat(fair - 0.10, fair - 0.06))
        g = self.game([s], captured=TIP - timedelta(hours=3))
        self.assertEqual(r.bets_for_game(g, r.Variation("opener", 0.0, 6, "take")), [])

    def test_totals_are_unders_only(self):
        fair = p.prob_total_over(140.0, 139.5)
        cheap_over = strike(139.5, "total", flat(fair - 0.12, fair - 0.08))
        self.assertEqual(r.bets_for_game(self.game(totals=[cheap_over]), r.Variation("opener", 0.0, 6, "take")), [])
        dear_over = strike(139.5, "total", flat(fair + 0.08, fair + 0.12), result=False)
        (b,) = r.bets_for_game(self.game(totals=[dear_over]), r.Variation("opener", 0.0, 6, "take"))
        self.assertEqual((b.side, b.won), ("under", True))
        self.assertAlmostEqual(b.price, 1 - (fair + 0.08))

    def test_resting_bid_needs_a_trade_through_it(self):
        fair = p.prob_margin_over(5.0, 4.5)
        bid, ask = round(fair - 0.10, 2), round(fair - 0.04, 2)
        v = r.Variation("opener", 0.0, 6, "rest")
        untouched = strike(4.5, "spread", flat(bid, ask))
        self.assertEqual(r.bets_for_game(self.game([untouched]), v), [])
        bars = flat(bid, ask)
        bars[3] = (bars[3][0], bid, ask, bid, bid + 0.02)        # traded at the old bid, below ours
        (b,) = r.bets_for_game(self.game([strike(4.5, "spread", bars)]), v)
        self.assertAlmostEqual(b.price, bid + 0.01)
        self.assertAlmostEqual(b.fee, p.fee_per_contract(bid + 0.01, maker=True))

    def test_kalshi_base_moves_toward_the_model(self):
        # Kalshi centered on 5; a model at 9 makes home strikes look cheap.
        ladder = [strike(k, "spread", flat(p.prob_margin_over(5.0, k) - 0.01, p.prob_margin_over(5.0, k) + 0.01))
                  for k in (2.5, 4.5, 6.5, 8.5)]
        g = self.game(ladder, model_margin=9.0)
        self.assertEqual(r.bets_for_game(g, r.Variation("kalshi", 0.0, 6, "take")), [])
        bets = r.bets_for_game(g, r.Variation("kalshi", 1.0, 6, "take"))
        self.assertEqual([b.side for b in bets], ["home"])


    def test_books_base_takes_the_first_signal_in_the_window_once(self):
        fair = p.prob_margin_over(5.0, 4.5)
        s = strike(4.5, "spread", flat(fair - 0.10, fair - 0.06))
        g = self.game([s], book_margin=None, model_margin=None)
        g.books = [(T - 7 * 3600, 5.0, None),      # before the 6 hour window
                   (T - 4 * 3600, 5.0, None), (T - 2 * 3600, 5.0, None),
                   (T - 60, 5.0, None)]            # too close to tip
        bets = r.bets_for_game(g, r.Variation("books", 0.0, 6, "take"))
        self.assertEqual(len(bets), 1)
        self.assertEqual(r.decision_times(g, r.Variation("books", 0.0, 6, "take")), g.books[1:3])


class History(unittest.TestCase):
    def test_plan_respects_the_credit_cap_and_the_cache(self):
        from datetime import date
        from cbbtrader.backtest import oddsapi_history as h
        times = h.snapshot_times(date(2026, 12, 1), date(2026, 12, 2), [13, 19])
        self.assertEqual(len(times), 4)
        self.assertEqual(times[0].hour, 18)        # 1 PM Eastern is 18:00 UTC in December
        have = {int(times[0].timestamp())}
        self.assertEqual(h.plan(times, have, 45), times[1:3])   # 45 credits buys two snapshots
        self.assertEqual(h.plan(times, have, 10), [])

    def test_snapshot_rows_and_consensus(self):
        import gzip, csv, tempfile
        from pathlib import Path
        from cbbtrader.backtest import oddsapi_history as h
        asked = TIP - timedelta(hours=4)
        def book(key, point):
            return {"key": key, "last_update": (asked - timedelta(minutes=5)).isoformat(), "markets": [
                {"key": "spreads", "outcomes": [{"name": "H", "price": -110, "point": -point},
                                                {"name": "A", "price": -110, "point": point}]}]}
        payload = {"timestamp": asked.isoformat(), "data": [
            {"id": "ev1", "home_team": "H", "away_team": "A", "commence_time": TIP.isoformat(),
             "bookmakers": [book("a", 6.5), book("b", 6.5), book("c", 7.5)]}]}
        rows = h.rows_from(asked, payload)
        self.assertEqual(len(rows), 3)
        with tempfile.TemporaryDirectory() as tmp:
            with gzip.open(Path(tmp) / "book_history.csv.gz", "wt", newline="") as f:
                w = csv.DictWriter(f, fieldnames=h.FIELDS)
                w.writeheader()
                w.writerows(rows)
            books = d.load_book_history(Path(tmp))
        (ts, margin, total), = books["ev1"]
        self.assertEqual(ts, d.utc_ts(asked))
        self.assertAlmostEqual(margin, 6.5, delta=0.3)
        self.assertIsNone(total)


class Stats(unittest.TestCase):
    def test_ratio_clusters_by_day(self):
        mean, se, n = r.ratio({"a": [(1.0, 1.0), (1.0, 1.0)], "b": [(-1.0, 1.0), (-1.0, 1.0)]})
        self.assertEqual((mean, n), (0.0, 4))
        self.assertAlmostEqual(se, 2 ** 0.5 / 2 * 2 ** 0.5)   # two days of +1 and -1: se = 1.0

    def test_slope_recovers_a_line(self):
        pts = [(str(i % 5), float(i), 0.3 * i + 2.0) for i in range(20)]
        b, se, n = r.slope(pts)
        self.assertAlmostEqual(b, 0.3)
        self.assertAlmostEqual(se, 0.0, places=9)


if __name__ == "__main__":
    unittest.main()
