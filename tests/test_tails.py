import unittest

from cbbtrader.backtest import data as d
from cbbtrader.backtest import tails as t
from tests.test_backtest import T, flat, opener, strike


def ladder():
    """Home favoured by about 5: home-margin strikes with prices falling as the strike rises."""
    quotes = {-4.5: (0.78, 0.80), 0.5: (0.63, 0.65), 4.5: (0.50, 0.52), 8.5: (0.36, 0.38), 12.5: (0.22, 0.24)}
    return [strike(k, "spread", flat(bid, ask), result=k < 10) for k, (bid, ask) in quotes.items()]


class TailsTest(unittest.TestCase):
    def positions(self):
        g = d.ReplayGame(opener(), "G", ladder(), [])
        return [x for x in t.positions_for_game(g) if x.when == 3]

    def test_steps_wings_and_long_shots(self):
        ps = self.positions()
        self.assertEqual(len(ps), 10)
        by = {(x.wing, x.longshot, x.steps): x for x in ps}
        far_fav = by[("fav", True, 2)]            # home to win by over 12.5
        self.assertAlmostEqual(far_fav.mid, 0.23)
        self.assertFalse(far_fav.won)
        self.assertFalse(far_fav.dog_side)
        dog_plus = by[("fav", False, 2)]          # the other side of the same strike
        self.assertAlmostEqual(dog_plus.mid, 0.77)
        self.assertTrue(dog_plus.won and dog_plus.dog_side)
        self.assertTrue(by[("dog", True, 2)].dog_side)   # away to cover -4.5: long shot on the dog wing
        self.assertEqual(sum(x.wing == "main" for x in ps), 2)

    def test_resting_price_and_scores(self):
        ps = self.positions()
        x = next(x for x in ps if x.wing == "fav" and x.longshot and x.steps == 1)   # over 8.5 at 36/38
        self.assertAlmostEqual(x.rest_price, 0.37)
        self.assertFalse(x.rest_filled)           # no trades in the bars
        s = t.score([x])
        self.assertAlmostEqual(s["cal"][0], 1 - 0.37)
        self.assertEqual(s["rest"][2], 0)
        self.assertIn("Tail test", t.report(ps, 1, 1, "2026-12-07"))


if __name__ == "__main__":
    unittest.main()
