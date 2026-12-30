"""Run with: python3 -m unittest discover -s tests -v"""
import unittest
from datetime import datetime, timedelta, timezone

from cbbtrader import consensus as cons
from cbbtrader import feed, kalshi, matching, oddsapi
from cbbtrader import pricing as p

NOW = datetime(2026, 12, 29, 18, 0, tzinfo=timezone.utc)
TIP = "2026-12-30T04:00:00Z"


def kalshi_market(ticker, sub, strike, bid, ask):
    return {"ticker": ticker, "status": "active", "strike_type": "greater", "floor_strike": strike,
            "yes_sub_title": sub, "yes_bid_dollars": f"{bid:.4f}", "yes_ask_dollars": f"{ask:.4f}",
            "yes_bid_size_fp": "100.00", "yes_ask_size_fp": "100.00", "volume_fp": "0.00",
            "occurrence_datetime": "2026-12-30T06:00:00Z"}


def kalshi_events(margin_ucla=6.5, total=145.5, half_spread=0.01):
    """Ladders priced by our own formula around the given centers."""
    sp, tot = [], []
    for k in (2.5, 5.5, 7.5, 10.5):
        f = p.prob_margin_over(margin_ucla, k)
        sp.append(kalshi_market(f"S-UCLA{k}", f"UCLA wins by over {k} points", k, f - half_spread, f + half_spread))
    for k in (1.5, 4.5):
        f = p.prob_margin_over(-margin_ucla, k)
        sp.append(kalshi_market(f"S-SDSU{k}", f"San Diego St. wins by over {k} points", k, f - half_spread, f + half_spread))
    for k in (139.5, 142.5, 145.5, 148.5, 151.5):
        f = p.prob_total_over(total, k)
        tot.append(kalshi_market(f"T-{k}", f"Over {k} points", k, f - half_spread, f + half_spread))
    return ([{"event_ticker": "KXNCAAMBSPREAD-26DEC29SDSUUCLA", "title": "San Diego St. vs UCLA: Spread", "markets": sp}],
            [{"event_ticker": "KXNCAAMBTOTAL-26DEC29SDSUUCLA", "title": "San Diego St. vs UCLA: Point Total", "markets": tot}])


def odds_payload(home_point=-6.5, total=145.5, books=4):
    bks = []
    for i in range(books):
        bks.append({"key": f"book{i}", "last_update": "2026-12-29T17:30:00Z", "markets": [
            {"key": "spreads", "outcomes": [{"name": "UCLA Bruins", "price": -110, "point": home_point},
                                            {"name": "San Diego St Aztecs", "price": -110, "point": -home_point}]},
            {"key": "totals", "outcomes": [{"name": "Over", "price": -110, "point": total},
                                           {"name": "Under", "price": -110, "point": total}]}]})
    return [{"id": "x1", "commence_time": TIP, "home_team": "UCLA Bruins",
             "away_team": "San Diego St Aztecs", "bookmakers": bks},
            {"id": "x2", "commence_time": TIP, "home_team": "Texas Tech Red Raiders",
             "away_team": "Miami (OH) RedHawks", "bookmakers": []}]


class Consensus(unittest.TestCase):
    def test_devig(self):
        self.assertAlmostEqual(cons.devig(-110, -110), 0.5)
        self.assertAlmostEqual(cons.devig(-150, 130), 0.6 / (0.6 + 100 / 230))

    def test_even_prices_return_the_line(self):
        self.assertAlmostEqual(cons.book_total(oddsapi.BookLine("b", 145.5, -110, -110, None)), 145.5, places=3)
        # Spreads: the center is the one that prices the book's own line at 50%.
        # It sits a little inside the line because of how overtime is handled.
        for point in (-6.5, 3.5, -18.5):
            m = cons.book_home_margin(oddsapi.BookLine("b", point, -110, -110, None))
            self.assertAlmostEqual(p.prob_margin_over(m, -point), 0.5, places=6)
            self.assertAlmostEqual(m, -point, delta=0.3)

    def test_whole_number_line_sits_on_the_number(self):
        self.assertAlmostEqual(cons.book_total(oddsapi.BookLine("b", 146, -110, -110, None)), 146.0, places=1)
        self.assertAlmostEqual(cons.book_home_margin(oddsapi.BookLine("b", -7, -110, -110, None)), 7.0, delta=0.15)

    def test_juice_moves_the_center(self):
        shaded = cons.book_total(oddsapi.BookLine("b", 145.5, -125, 105, None))
        self.assertGreater(shaded, 145.5)
        fav = cons.book_home_margin(oddsapi.BookLine("b", -6.5, -125, 105, None))
        self.assertGreater(fav, cons.book_home_margin(oddsapi.BookLine("b", -6.5, -110, -110, None)))

    def test_needs_enough_fresh_books(self):
        ev = oddsapi.parse(odds_payload(books=2))[0]
        self.assertIsNone(cons.consensus(ev.totals, "total", NOW))
        ev = oddsapi.parse(odds_payload(books=4))[0]
        self.assertEqual(cons.consensus(ev.totals, "total", NOW).books, 4)
        self.assertIsNone(cons.consensus(ev.totals, "total", NOW + timedelta(hours=6)))


class Matching(unittest.TestCase):
    def test_names(self):
        s = matching.team_score
        self.assertGreater(s("San Diego St.", "San Diego St Aztecs"), 0.9)
        self.assertGreater(s("St. Bonaventure", "St. Bonaventure Bonnies"), 0.9)
        self.assertGreater(s("NC St.", "NC State Wolfpack"), 0.9)
        self.assertGreater(s("Miami (FL)", "Miami Hurricanes"), 0.85)
        self.assertGreater(s("FDU", "Fairleigh Dickinson Knights"), 0.8)
        self.assertLess(s("UCLA", "USC Trojans"), 0.85)
        self.assertGreater(s("Texas", "Texas Longhorns"), s("Texas", "Texas Tech Red Raiders"))

    def test_longer_school_name_is_not_a_nickname(self):
        s = matching.team_score
        for kalshi_name, other in (("Delaware", "Delaware St Hornets"), ("Texas", "Texas Tech Red Raiders"),
                                   ("North Carolina", "North Carolina Central Eagles"),
                                   ("Texas", "Texas A&M Aggies"), ("Florida", "Florida Atlantic Owls")):
            self.assertLess(s(kalshi_name, other), 0.5, (kalshi_name, other))
        self.assertGreater(s("Delaware", "Delaware Blue Hens"), 0.9)
        self.assertGreater(s("Delaware St.", "Delaware St Hornets"), 0.9)
        self.assertGreater(s("Texas A&M", "Texas A&M Aggies"), 0.9)
        self.assertGreater(s("Florida Atlantic", "Florida Atlantic Owls"), 0.9)

    def test_one_name_is_never_a_match_for_the_feed(self):
        # The real case: Kalshi's Georgian Court vs Delaware against the books' Delaware St. vs Rutgers.
        tip = datetime(2026, 12, 30, 0, 0, tzinfo=timezone.utc)
        game = kalshi.Game("26DEC29GCUDEL", ("Georgian Court", "Delaware"), tip)
        ev = oddsapi.OddsEvent("d1", "Rutgers Scarlet Knights", "Delaware St Hornets", tip)
        self.assertIsNone(matching.match_game(game, [ev]))
        self.assertIsNone(matching.match_game(game, [ev], allow_one=True))   # the name rule alone stops it
        # A true one-name case is still refused unless asked for.
        game2 = kalshi.Game("x", ("Georgian Court", "Rutgers"), tip)
        self.assertIsNone(matching.match_game(game2, [ev]))

    def test_unmatched_game_lists_similar_sportsbook_games(self):
        tip = datetime(2026, 12, 30, 0, 0, tzinfo=timezone.utc)
        game = kalshi.Game("26DEC29GCUDEL", ("Georgian Court", "Delaware"), tip)
        events = [oddsapi.OddsEvent("d1", "Rutgers Scarlet Knights", "Delaware St Hornets", tip),
                  oddsapi.OddsEvent("d2", "UCLA Bruins", "San Diego St Aztecs", tip)]
        rows, unmatched = feed.build_rows([game], events, tip - timedelta(hours=5))
        self.assertEqual(len(unmatched), 1)
        self.assertNotIn("UCLA", unmatched[0])

    def test_event_label_in_title_is_dropped(self):
        sp, tot = kalshi_events()
        sp[0]["title"] = "First Four: San Diego St. vs UCLA: Spread"
        tot[0]["title"] = "First Four: San Diego St. vs UCLA: Point Total"
        g = kalshi.parse_events(sp, tot)[0]
        self.assertEqual(g.teams, ("San Diego St.", "UCLA"))
        self.assertEqual(len(g.spreads), 6)

    def test_alias_overrides(self):
        al = {"uva": "virginia cavaliers"}
        self.assertEqual(matching.team_score("UVA", "Virginia Cavaliers", al), 1.0)
        self.assertEqual(matching.team_score("UVA", "Virginia Tech Hokies", al), 0.0)

    def test_match_finds_home_side(self):
        games = kalshi.parse_events(*kalshi_events())
        ev, home_first, quality = matching.match_game(games[0], oddsapi.parse(odds_payload()))
        self.assertEqual((ev.id, home_first, quality), ("x1", False, "both"))

    def test_no_match_outside_time_window(self):
        games = kalshi.parse_events(*kalshi_events())
        events = oddsapi.parse(odds_payload())
        for e in events:
            e.commence += timedelta(days=2)
        self.assertIsNone(matching.match_game(games[0], events))


class Feed(unittest.TestCase):
    def rows(self, kalshi_kw=None, odds_kw=None, now=NOW):
        games = kalshi.parse_events(*kalshi_events(**(kalshi_kw or {})))
        rows, unmatched = feed.build_rows(games, oddsapi.parse(odds_payload(**(odds_kw or {}))), now)
        self.assertEqual(unmatched, [])
        return rows

    def test_agreement_gives_no_signals(self):
        rows = self.rows()
        self.assertEqual(len(rows), 11)
        self.assertTrue(all(r["center_source"] == "books" for r in rows))
        self.assertTrue(all(r["books_listed"] == 4 and r["books"] == 4 for r in rows))
        self.assertEqual([r for r in rows if r["signal"]], [])

    def test_spread_sign_follows_the_team(self):
        rows = self.rows()
        centers = {r["team"]: r["fair_center"] for r in rows if r["market"] == "spread"}
        self.assertAlmostEqual(centers["UCLA"], 6.5, delta=0.1)
        self.assertAlmostEqual(centers["San Diego St."], -6.5, delta=0.1)

    def test_books_higher_on_favorite_flags_favorite_side(self):
        sig = [r for r in self.rows(odds_kw={"home_point": -9.5}) if r["signal"]]
        self.assertTrue(sig)
        for r in sig:
            self.assertEqual(r["market"], "spread")
            self.assertEqual(r["signal"], "take_yes" if r["team"] == "UCLA" else "take_no")
            self.assertTrue(r["bet"].startswith("UCLA -" if r["team"] == "UCLA" else "UCLA +"))

    def test_only_unders_on_totals(self):
        high = [r for r in self.rows(odds_kw={"total": 152.5}) if r["signal"] and r["market"] == "total"]
        self.assertEqual(high, [])            # books higher than Kalshi is an over: excluded
        low = [r for r in self.rows(odds_kw={"total": 138.5}) if r["signal"] and r["market"] == "total"]
        self.assertTrue(low)
        self.assertTrue(all(r["signal"] == "take_no" and r["take_no"] >= 0.03 and r["bet"].startswith("Under")
                            for r in low))

    def test_too_few_books_falls_back_to_kalshi_center(self):
        rows = self.rows(odds_kw={"home_point": -9.5, "books": 2})
        self.assertTrue(all(r["center_source"] == "kalshi" and r["books_listed"] == 2 and not r["signal"]
                            for r in rows))

    def test_no_signals_after_tip(self):
        late = NOW + timedelta(hours=10, minutes=30)
        games = kalshi.parse_events(*kalshi_events())
        events = oddsapi.parse(odds_payload(home_point=-9.5))
        for e in events:
            for l in e.spreads + e.totals:
                l.updated = late
        rows, _ = feed.build_rows(games, events, late)
        self.assertTrue(rows)
        self.assertEqual([r for r in rows if r["signal"]], [])

    def test_without_odds_uses_kalshi_center_and_no_signals(self):
        games = kalshi.parse_events(*kalshi_events())
        rows, unmatched = feed.build_rows(games, [], NOW)
        self.assertTrue(all(r["center_source"] == "kalshi" and not r["signal"] for r in rows))
        self.assertEqual(unmatched, [])
        centers = {r["team"]: r["fair_center"] for r in rows if r["market"] == "spread"}
        self.assertAlmostEqual(centers["San Diego St."], -centers["UCLA"])   # no strikes of its own near 50 cents

    def test_empty_side_of_book_is_not_a_quote(self):
        self.assertIsNone(kalshi._price("0.0000"))
        self.assertIsNone(kalshi._price("1.0000"))
        self.assertEqual(kalshi._price("0.5300"), 0.53)


if __name__ == "__main__":
    unittest.main()
