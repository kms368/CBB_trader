import unittest
from datetime import datetime, timezone

from cbbtrader import pricing as p
from cbbtrader.dashboard import tracker as t

NOW = datetime(2026, 12, 29, 6, 0, tzinfo=timezone.utc)


def sig(at, strike, signal, bid, ask, bet, edge, *, market="spread", team="Oklahoma", size=500,
        game="26DEC28ULMOKLA", tip="2026-12-29T01:00+00:00", source="books"):
    return {"captured_at": at, "game": game, "teams": "Louisiana-Monroe vs Oklahoma", "tip_time": tip,
            "market": market, "team": team, "strike": str(strike), "ticker": f"T-{market}-{strike}",
            "yes_bid": str(bid), "yes_ask": str(ask), "yes_bid_size": str(size), "yes_ask_size": str(size),
            "center_source": source, "books": "9", "fair_yes": "0.50", "take_yes": str(edge),
            "take_no": str(edge), "signal": signal, "bet": bet}


class Logging(unittest.TestCase):
    def test_the_page_shows_only_plays_made_under_the_current_rules(self):
        base = dict(tip_time="2026-12-31T23:00+00:00", status="open", units="")
        plays = [dict(base, id="old", logged_at="2026-12-29T10:00:00+00:00", price="0.40", edge="0.05"),
                 dict(base, id="cheap", logged_at="2026-12-31T10:00:00+00:00", price="0.05", edge="0.05"),
                 dict(base, id="thin", logged_at="2026-12-31T10:00:00+00:00", price="0.40", edge="0.02"),
                 dict(base, id="huge", logged_at="2026-12-31T10:00:00+00:00", price="0.40", edge="0.20"),
                 dict(base, id="good", logged_at="2026-12-31T10:00:00+00:00", price="0.40", edge="0.05")]
        self.assertEqual([pl["id"] for pl in t.current(plays)], ["good"])

    def test_a_price_under_six_cents_is_no_play(self):
        rows = [sig("2026-12-28T02:00:00+00:00", 8.5, "take_no", 0.95, 0.96, "Louisiana-Monroe +8.5: buy No at 0.05", 0.04)]
        self.assertEqual(t.add_plays([], rows), 0)

    def test_a_wide_bid_ask_gap_is_no_play(self):
        rows = [sig("2026-12-28T02:00:00+00:00", 150.5, "take_no", 0.40, 0.47, "Under 150.5: buy No at 0.60", 0.05, market="total", team="")]
        self.assertEqual(t.add_plays([], rows), 0)

    def test_plays_need_three_cents_and_under_fifteen(self):
        at = "2026-12-28T02:00:00+00:00"
        rows = [sig(at, 8.5, "take_no", 0.92, 0.93, "Louisiana-Monroe +8.5: buy No at 0.08", 0.02),
                sig(at, 150.5, "take_no", 0.40, 0.42, "Under 150.5: buy No at 0.60", 0.15, market="total", team="")]
        self.assertEqual(t.add_plays([], rows), 0)

    def test_one_play_per_side_on_the_best_line(self):
        rows = [sig("2026-12-28T02:00:00+00:00", 8.5, "take_no", 0.92, 0.93, "Louisiana-Monroe +8.5: buy No at 0.08", 0.035),
                sig("2026-12-28T02:00:00+00:00", 12.5, "take_no", 0.90, 0.91, "Louisiana-Monroe +12.5: buy No at 0.10", 0.042),
                sig("2026-12-28T02:00:00+00:00", 150.5, "take_no", 0.40, 0.42, "Under 150.5: buy No at 0.60", 0.04, market="total", team="")]
        plays = []
        self.assertEqual(t.add_plays(plays, rows), 2)
        spread = next(pl for pl in plays if pl["market"] == "spread")
        self.assertEqual((spread["bet"], spread["buy"], spread["price"]), ("Louisiana-Monroe +12.5", "no", 0.10))
        self.assertEqual(spread["side"], "Louisiana-Monroe")
        self.assertEqual(spread["day"], "2026-12-28")            # 8 PM Eastern on the 28th
        self.assertEqual(next(pl for pl in plays if pl["market"] == "total")["side"], "Under")

    def test_a_logged_play_is_never_replaced(self):
        first = [sig("2026-12-28T02:00:00+00:00", 8.5, "take_no", 0.92, 0.93, "Louisiana-Monroe +8.5: buy No at 0.08", 0.035)]
        later = [sig("2026-12-28T10:00:00+00:00", 12.5, "take_no", 0.90, 0.91, "Louisiana-Monroe +12.5: buy No at 0.10", 0.05)]
        plays = []
        t.add_plays(plays, first)
        self.assertEqual(t.add_plays(plays, first + later), 0)
        self.assertEqual(plays[0]["bet"], "Louisiana-Monroe +8.5")

    def test_thin_quotes_and_kalshi_only_centers_are_skipped(self):
        rows = [sig("2026-12-28T02:00:00+00:00", 8.5, "take_yes", 0.40, 0.42, "Oklahoma -8.5: buy Yes at 0.42", 0.03, size=3),
                sig("2026-12-28T02:00:00+00:00", 9.5, "take_yes", 0.40, 0.42, "Oklahoma -9.5: buy Yes at 0.42", 0.03,
                    source="kalshi", game="OTHER")]
        plays = []
        self.assertEqual(t.add_plays(plays, rows), 0)

    def test_the_other_side_of_a_game_is_its_own_play(self):
        rows = [sig("2026-12-28T02:00:00+00:00", 8.5, "take_yes", 0.40, 0.42, "Oklahoma -8.5: buy Yes at 0.42", 0.03),
                sig("2026-12-28T10:00:00+00:00", 20.5, "take_no", 0.80, 0.82, "Louisiana-Monroe +20.5: buy No at 0.20", 0.04)]
        plays = []
        self.assertEqual(t.add_plays(plays, rows), 2)
        self.assertEqual({pl["side"] for pl in plays}, {"Oklahoma", "Louisiana-Monroe"})


class Grading(unittest.TestCase):
    def play(self, **kw):
        base = {"id": "g|spread|A", "day": "2026-12-28", "tip_time": "2026-12-29T01:00+00:00", "market": "spread",
                "ticker": "T1", "buy": "no", "price": "0.20", "edge": "0.02", "status": "open",
                "close": "", "clv": "", "units": ""}
        return dict(base, **kw)

    def test_win_loss_units_and_clv(self):
        plays = [self.play(), self.play(id="g|spread|B", ticker="T2", buy="yes", price="0.60")]
        n = t.grade(plays, NOW, results=lambda tk: {"T1": ("finalized", "no"), "T2": ("finalized", "no")},
                    close_mid=lambda tk, tip: {"T1": 0.75, "T2": 0.66})
        self.assertEqual(n, 4)
        won, lost = plays
        cost = 0.20 + p.fee_per_contract(0.20)
        self.assertEqual(won["status"], "won")
        self.assertAlmostEqual(won["units"], 0.5 * (1 - cost) / cost, places=3)
        self.assertAlmostEqual(won["clv"], 0.05, places=4)       # No closed at 25 cents, bought at 20
        self.assertEqual((lost["status"], lost["units"]), ("lost", -0.5))
        self.assertAlmostEqual(lost["clv"], 0.06, places=4)

    def test_games_not_tipped_are_left_alone(self):
        plays = [self.play(tip_time="2026-12-30T01:00+00:00")]
        boom = lambda *a: (_ for _ in ()).throw(AssertionError("should not be called"))
        self.assertEqual(t.grade(plays, NOW, results=boom, close_mid=boom), 0)

    def test_unsettled_stays_open_and_a_missing_close_is_not_asked_again(self):
        plays = [self.play()]
        t.grade(plays, NOW, results=lambda tk: {"T1": ("closed", "")}, close_mid=lambda tk, tip: {})
        self.assertEqual((plays[0]["status"], plays[0]["close"]), ("open", "none"))
        calls = []
        t.grade(plays, NOW, results=lambda tk: {"T1": ("finalized", "yes")},
                close_mid=lambda tk, tip: calls.append(tk) or {})
        self.assertEqual((plays[0]["status"], calls), ("lost", []))

    def test_summary_counts_and_groups(self):
        plays = [self.play(status="won", units="0.4", clv="0.02", edge="0.015"),
                 self.play(status="lost", units="-0.5", clv="-0.01", edge="0.04", day="2026-12-29", price="0.50"),
                 self.play(market="total", edge="0.07", price="0.85")]
        rows = t.summarize(plays)
        top = rows[0]
        self.assertEqual((top["plays"], top["open"], top["won"], top["lost"], top["units"]), (3, 1, 1, 1, -0.1))
        self.assertAlmostEqual(top["roi"], -0.1, places=6)
        self.assertEqual((top["closes"], top["beat_close"]), (2, 1))
        labels = [(r["group"], r["label"], r["plays"]) for r in rows[1:]]
        self.assertIn(("Market", "Unders", 1), labels)
        self.assertIn(("Edge when logged", "1 to 2.9%", 1), labels)
        self.assertIn(("Edge when logged", "6% and up", 1), labels)
        self.assertIn(("Price paid", "20 to 80 cents", 2), labels)
        self.assertIn(("Price paid", "over 80 cents", 1), labels)


if __name__ == "__main__":
    unittest.main()
