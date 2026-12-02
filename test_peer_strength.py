"""观察池同业相对强弱的交易日、复权和样本覆盖检查。"""
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import webapp


class PeerStrengthTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.enterContext(patch.object(webapp, "INDUSTRY_HISTORY", root))
        self.enterContext(patch.object(webapp, "CACHE", folder.name))
        members = ("600001", "600002", "600003", "600004", "600005", "588200")
        self.watchlist = [(c, c, "ETF" if c == "588200" else "分支") for c in members]
        snapshot = "".join(f"1|{c}|{'T1216' if c == '600004' else 'T1203'}01\n"
                           for c in members if c != "600005")
        (root / "2026-11-01.cfg").write_text(snapshot, encoding="ascii")
        (root / "2026-12-01.cfg").write_text(snapshot.replace("T1203", "T0000"), encoding="ascii")
        self.now = datetime(2026, 11, 30, 10, 30, tzinfo=webapp.MARKET_TZ)
        days = [self.now.date() - timedelta(days=i) for i in range(32, 0, -1)]
        self.dates = [d.isoformat() for d in days if d.weekday() < 5]
        self.snaps = {code: {"dates": list(self.dates), "closes": [100] * len(self.dates)}
                      for code in (*members, webapp._PEER_CALENDAR)}
        self.quotes = {c: {"qdate": "2026-11-30", "price": 100, "last_close": 100,
                           "stamp": "20261130103000", "pct": 0} for c in members}

    def test_watchlist_compares_adjusted_returns_to_other_industry_members(self):
        # 模拟除权时的历史/实时报价尺度，个股五日/二十日分别 +10% 和 +37.5%。
        self.quotes["600001"].update(price=55, last_close=50)
        self.snaps["600001"]["closes"][-20] = 80
        self.quotes["600002"]["price"] = 101
        self.quotes["600003"]["price"] = 105
        with patch.object(webapp, "WATCHLIST", self.watchlist), \
                patch.object(webapp, "market_now", return_value=self.now), \
                patch.object(webapp, "realtime_quotes", return_value=self.quotes), \
                patch.object(webapp, "_trend_snapshots", return_value=self.snaps), \
                patch.object(webapp, "_em_cached", return_value={}), patch.object(webapp, "_wl_history", {}):
            items = {it["code"]: it["peer_strength"] for it in webapp.watchlist_run()["items"]}
        target = items["600001"]
        self.assertEqual((target["industry"], target["membership_date"], target["peer_total"]),
                         ("T1203", "2026-11-01", 2))
        self.assertEqual(target["windows"]["5"],
                         {"start_date": self.dates[-5], "return_pct": 10.0,
                          "peer_n": 2, "median_pct": 3.0, "excess_pp": 7.0})
        self.assertEqual(target["windows"]["20"]["excess_pp"], 34.5)
        self.assertEqual(target["end_date"], "2026-11-30")
        self.assertIsNone(items["588200"])
        self.assertEqual(items["600004"]["peer_total"], 0)
        self.assertIsNone(items["600004"]["windows"]["5"]["excess_pp"])
        self.assertIsNone(items["600005"]["industry"])
        self.assertEqual(items["600005"]["windows"]["20"]["return_pct"], 0.0)

    def test_trading_dates_and_current_quotes_limit_each_horizons_peer_count(self):
        self.quotes["600003"]["qdate"] = self.dates[-1]
        del self.snaps["600002"]["closes"][-5]
        del self.snaps["600002"]["dates"][-5]
        result = webapp._peer_strength(self.watchlist, self.quotes, self.snaps, "2026-11-30")
        target = result["600001"]["windows"]
        self.assertEqual(target["5"]["peer_n"], 0)
        self.assertIsNone(target["5"]["median_pct"])
        self.assertEqual((target["20"]["peer_n"], target["20"]["median_pct"]), (1, 0.0))
        self.assertIsNone(result["600003"]["end_date"])
        self.assertIsNone(result["600003"]["windows"]["20"]["return_pct"])

    def test_cold_or_missing_calendar_reports_unavailable_windows(self):
        result = webapp._peer_strength(self.watchlist, self.quotes, {}, "2026-11-30")
        for key in ("5", "20"):
            self.assertEqual(result["600001"]["windows"][key],
                             {"start_date": None, "return_pct": None, "peer_n": 0,
                              "median_pct": None, "excess_pp": None})

    def test_industry_refresh_is_scheduled_once_and_closes_the_connection(self):
        pool, api = Mock(), Mock()
        day = "2026-11-30"
        with patch.object(webapp, "_wl_pool", pool), patch.object(webapp, "_wl_pending", set()), \
                patch.object(webapp, "_wl_trend_cache", {}), patch.object(webapp, "tdx_connect", return_value=api), \
                patch.object(webapp, "_current_industry", side_effect=webapp.RemoteDataError("offline")) as refresh:
            for _ in range(2):
                self.assertEqual(webapp._trend_snapshots([webapp._PEER_CALENDAR], day), {})
            self.assertEqual(pool.submit.call_count, 2)
            pool.submit.assert_called_with(webapp._refresh_peer_industry, day)
            webapp._refresh_peer_industry(day)
            refresh.assert_called_once_with(api)
            api.disconnect.assert_called_once()
            self.assertNotIn((day, "industry"), webapp._wl_pending)
            entry = webapp._peer_strength(self.watchlist, self.quotes, self.snaps, day)["600001"]
            self.assertEqual(entry["membership_date"], "2026-11-01")
