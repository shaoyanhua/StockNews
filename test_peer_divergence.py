import unittest
from unittest.mock import patch

from peer_divergence import peer_pattern
from research_lone_strength import observation
import webapp


class PeerDivergenceTests(unittest.TestCase):
    def test_relative_strength_and_participation_boundaries(self):
        self.assertEqual(peer_pattern(5, [0, 1, 2])["kind"], "lone")
        self.assertEqual(peer_pattern(9, [2.1, 3, .5])["kind"], "together")
        self.assertIsNone(peer_pattern(4.99, [0, 0]))
        self.assertIsNone(peer_pattern(6, [0, None, None]))
        self.assertIsNone(peer_pattern(6, [0, 0, None, None]))

    def test_radar_ignores_missing_stale_and_suspended_peers(self):
        watchlist = [(str(i), str(i), "存储") for i in range(5)] + [("etf", "基金", "ETF")]
        def quote(pct, stamp="20261210103000", vol=30):
            return dict(pct=pct, stamp=stamp, vol=vol)
        current = {"0": quote(6), "1": quote(-1), "2": quote(.5), "3": quote(0),
                   "4": quote(8, "20261210102700"), "etf": quote(10)}
        with patch.object(webapp, "WATCHLIST", watchlist):
            signals = webapp._lone_strengths(current)
            self.assertEqual(set(signals), {"0"})
            self.assertEqual((signals["0"]["covered"], signals["0"]["total"]), (3, 4))
            current["3"] = quote(0, vol=0)
            self.assertFalse(webapp._lone_strengths(current))

    def test_event_uses_only_first_hour_and_excludes_its_old_high(self):
        stock = {"daily": {"d0": [50, 50], "d1": [52.5, 52], "d2": [49.5, 49]},
                 "hours": {"d1": {"10:30": [105, 106, 125], "11:30": [106, 106, 107],
                                  "14:00": [106, 105, 108], "15:00": [105, 104, 105]}}}
        row = observation(stock, "d0", "d1", "d2")
        self.assertEqual(row["pct"], 6)
        self.assertAlmostEqual(row["giveback"], (104/108-1)*100)
        del stock["hours"]["d1"]["15:00"]
        partial = observation(stock, "d0", "d1", None)
        self.assertEqual(partial["pct"], 6)
        self.assertIsNone(partial["giveback"])
        self.assertIsNone(partial["next_move"])
