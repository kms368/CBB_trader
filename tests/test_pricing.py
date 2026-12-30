"""Run with: python3 -m unittest discover -s tests -v"""
import unittest
from cbbtrader import pricing as p


class Margin(unittest.TestCase):
    def test_two_sides_sum_to_one(self):
        for m in (-22, -6.5, 0, 3, 14.5):
            for k in (-20.5, -3.5, -0.5, 0.5, 2.5, 7, 11.5):
                self.assertAlmostEqual(
                    p.prob_margin_over(m, k) + p.prob_margin_over(-m, -k - 1e-6 if k == int(k) else -k), 1.0, places=6)

    def test_no_tie(self):
        self.assertAlmostEqual(p.prob_margin_over(4, 0.5), p.prob_margin_over(4, -0.5), places=12)
        self.assertAlmostEqual(p.prob_win(0), 0.5, places=9)

    def test_monotone_in_strike(self):
        ks = [x + 0.5 for x in range(-40, 40)]
        pr = [p.prob_margin_over(5, k) for k in ks]
        self.assertTrue(all(a >= b for a, b in zip(pr, pr[1:])))

    def test_wider_for_big_spreads(self):
        self.assertGreater(p.margin_sd(25), p.margin_sd(2))


class Total(unittest.TestCase):
    def test_median(self):
        self.assertAlmostEqual(p.prob_total_over(145.5, 145.5), 0.5, places=6)

    def test_high_tail_fatter_than_low(self):
        self.assertGreater(p.prob_total_over(145.5, 185.5), p.prob_total_under(145.5, 105.5))

    def test_monotone(self):
        pr = [p.prob_total_over(150, k + 0.5) for k in range(90, 220)]
        self.assertTrue(all(a >= b for a, b in zip(pr, pr[1:])))


class Fees(unittest.TestCase):
    def test_fee(self):
        self.assertAlmostEqual(p.fee_per_contract(0.5), 0.0175)
        self.assertAlmostEqual(p.order_fee(0.5, 100), 1.75)
        self.assertAlmostEqual(p.order_fee(0.5, 1), 0.02)
        self.assertAlmostEqual(p.fee_per_contract(0.5, maker=True), 0.004375)

    def test_edges(self):
        e = p.evaluate(0.60, p.StrikeQuote(7.5, 0.53, 0.56))
        self.assertAlmostEqual(e.take_yes, 0.60 - 0.56 - 0.07 * 0.56 * 0.44)
        self.assertAlmostEqual(e.take_no, 0.40 - 0.47 - 0.07 * 0.47 * 0.53)
        self.assertAlmostEqual(e.rest_yes, 0.60 - 0.54 - 0.0175 * 0.54 * 0.46)

    def test_implied_center_round_trip(self):
        qs = [p.StrikeQuote(k, p.prob_total_over(151.2, k) - 0.01, p.prob_total_over(151.2, k) + 0.01)
              for k in (139.5, 145.5, 148.5, 151.5, 154.5, 160.5)]
        self.assertAlmostEqual(p.implied_center(qs, "total"), 151.2, places=3)


class ModelCenter(unittest.TestCase):
    def test_small_spreads_left_alone(self):
        for m in (-13.0, -3.0, 0.0, 5.5, 13.0):
            self.assertEqual(p.model_center(m), m)

    def test_big_spreads_move_toward_the_favorite(self):
        self.assertAlmostEqual(p.model_center(18.0), 18.9)
        self.assertAlmostEqual(p.model_center(-25.0), -27.16)
        # Stops growing at a 30 point spread: 0.18 * (30 - 13) = 3.06 from there on.
        self.assertAlmostEqual(p.model_center(30.0), 33.06)
        self.assertAlmostEqual(p.model_center(40.0), 43.06)
        self.assertGreater(p.prob_margin_over(p.model_center(25.0), 24.5), p.prob_margin_over(25.0, 24.5) + 0.05)


if __name__ == "__main__":
    unittest.main()
