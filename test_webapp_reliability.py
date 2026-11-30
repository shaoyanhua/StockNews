"""交易时点、数据回退及预测页面的回归检查。"""
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import predict_updown as p
import resistance_levels as levels
import webapp


NOW = datetime(2026, 11, 26, 10, 30, tzinfo=p.MARKET_TZ)


class MarketDataTests(unittest.TestCase):
    def test_freshness_uses_session_clock(self):
        for hour, minute, stamp, expected in [
                (10, 30, "20261126102500", False), (10, 30, "20261126102925", True),
                (10, 30, "20261125103000", False), (10, 30, "20261126123000", False),
                (12, 15, "20261126113000", True), (16, 0, "20261126150000", True),
                (16, 0, "20261126113000", False)]:
            with self.subTest(stamp=stamp, hour=hour):
                self.assertEqual(p.quote_current(p.quote_stamp(stamp), NOW.replace(hour=hour, minute=minute)), expected)

    def test_failed_primary_uses_same_adjustment_and_normalizes_star_volume(self):
        response = Mock()
        response.json.return_value = {"rc": 0, "data": {"code": "688256", "market": 1,
                                     "klines": ["2026-11-25,100,101,102,99,120,1212000"]}}
        with tempfile.TemporaryDirectory() as cache, patch.object(p, "CACHE", cache), \
                patch.object(p.S, "get", side_effect=[requests.ConnectionError(), response]) as get:
            bars = p._tencent_kline_bars("688256", 8, "qfq")
            self.assertEqual(float(bars[-1][5]), 12000)
            self.assertEqual(get.call_args.kwargs["params"]["fqt"], 1)

    def test_sina_factors_apply_from_effective_date(self):
        quotes, factors = Mock(), Mock()
        quotes.json.return_value = [dict(day=d, open="100", high="102", low="99", close="100", volume="200")
                                    for d in ("2026-11-24", "2026-11-25")]
        factors.text = 'var sz300308qfq={"data":[{"d":"2026-11-25","f":"1"},{"d":"1900-01-01","f":"2"}]}'
        with patch.object(p.S, "get", side_effect=[quotes, factors]):
            bars = p.sina_daily("sz300308", 2, "qfq")
        self.assertEqual([row[2] for row in bars], [50, 100])
        self.assertEqual(bars[0][5], 2)

    def test_quotes_fill_only_stale_or_missing_rows(self):
        def quote(stamp, source):
            return {"stamp": stamp, "source": source}
        primary = {"600000": quote("20261126102959", "腾讯"),
                   "600001": quote("20261125150000", "腾讯")}
        fallback = {"600001": quote("20261126102958", "新浪"),
                    "600002": quote("20261127150000", "新浪")}
        with patch.object(p, "market_now", return_value=NOW), \
                patch.object(p, "tencent_realtime", return_value=primary), \
                patch.object(p, "sina_quotes", return_value=fallback) as secondary:
            quotes = p.realtime_quotes(["600000", "600001", "600002"])
        secondary.assert_called_once_with(["600001", "600002"])
        self.assertEqual({c: q["source"] for c, q in quotes.items()}, {"600000": "腾讯", "600001": "新浪"})

    def test_industry_membership_cannot_select_later_revision(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(p, "CACHE", tmp), \
                patch.object(p, "INDUSTRY_HISTORY", Path(tmp, "references")):
            archive = Path(tmp, "industry")
            archive.mkdir()
            for day, peer in [("2026-07-18", "600001"), ("2026-11-26", "600002")]:
                Path(archive, day + ".cfg").write_bytes(f"1|600000|T1203x\n1|{peer}|T1203x".encode())
            _, peers, audit = p.industry_for_window(None, "600000", "2026-08-25", live=False)
            self.assertEqual(peers, ["600001"])
            self.assertTrue(audit["point_in_time"])
            _, _, early = p.industry_for_window(None, "600000", "2026-06-16", live=False)
            self.assertFalse(early["point_in_time"])

    def test_incomplete_inputs_cannot_trigger_resonance(self):
        stocks = [{"code": code, "date": "2026-11-25", "prob_up": 0.8,
                   "quality": {"model_guard": None}, "features": {"main": 1, "board": 2}}
                  for code, _, _ in webapp.RES_STOCKS]
        extras = [{"branch": branch, "vwap_above": True, "amt": 2, "amt_prev": 1,
                   "gap_up": True, "below_open": False} for _, _, branch in webapp.RES_STOCKS]
        indices = {name: 0.1 for _, name in webapp.INDEX_SYMBOLS}
        self.assertTrue(webapp.resonance_summary(stocks, extras, indices, "10:30")["signal_eligible"])
        stocks[0]["quality"]["model_guard"] = "收涨模型未超过方向基线"
        extras[1]["amt_prev"] = None
        result = webapp.resonance_summary(stocks, extras, {"上证指数": 0.1}, "10:30")
        self.assertFalse(result["signal_eligible"])
        self.assertIn("仅供观察", result["band"])
        self.assertEqual(sum(c["met"] is None for c in result["conds"]), 3)
        self.assertIn("已收盘", webapp.resonance_summary(stocks, extras, indices, "15:00")["band"])

    def test_current_dated_ticks_refresh_and_never_freeze_in_cache(self):
        api = Mock()
        api.get_transaction_data.return_value = []
        tick = {"time": "10:30", "price": 101, "vol": 10, "buyorsell": 0}
        api.get_history_transaction_data.side_effect = [[tick], [dict(tick, price=102)]]
        with tempfile.TemporaryDirectory() as cache, patch.object(p, "CACHE", cache), \
                patch.object(p, "market_now", return_value=NOW):
            self.assertEqual(p.today_ticks(api, "688256")[0]["price"], 101)
            self.assertEqual(p.today_ticks(api, "688256")[0]["price"], 102)
        self.assertEqual(api.get_history_transaction_data.call_args.args[-1], 20261126)

    def test_incomplete_historical_cache_is_replaced(self):
        tick = {"time": "09:30", "price": 100, "vol": 2, "buyorsell": 0}
        api = Mock()
        api.get_history_transaction_data.return_value = [tick, dict(tick, time="15:00")]
        with tempfile.TemporaryDirectory() as cache, patch.object(p, "CACHE", cache), \
                patch.object(p, "market_now", return_value=NOW):
            path = Path(cache, "ticks_688256_20261125.csv")
            path.write_text("09:30,100,2,0\n", encoding="utf8")
            ticks = p.day_ticks(api, "688256", 20261125)
            self.assertEqual(ticks[-1]["time"], "15:00")
            self.assertIn("15:00", path.read_text(encoding="utf8"))

    def test_morning_index_excludes_afternoon_and_close(self):
        api = Mock()
        api.get_history_minute_time_data.return_value = [{"price": 101}] * 60 + [{"price": 80}] * 180
        with patch.object(levels, "tdx_connect", return_value=api), \
                patch.object(levels, "dated_bars", return_value=[["2026-11-24", 0, 100], ["2026-11-25", 0, 80]]):
            self.assertEqual(set(levels.index_snapshot("2026-11-25", "10:30").values()), {1.0})

    def test_missing_flow_cannot_promote_a_borderline_shape_alert(self):
        q = {"price": 100, "open": 99, "high": 106, "low": 98, "vwap": 99.5, "last_close": 100}
        with patch.object(webapp, "_wl_day", {}):
            unknown = webapp._shape_state("600000", q, None, "10:30")
            weak = webapp._shape_state("600000", q, -2, "10:30")
        self.assertEqual((unknown["state"], unknown["n"], unknown["available"]), ("数据不足", 2, 4))
        self.assertEqual(weak["state"], "危险：回落走弱")

    def test_cold_trend_returns_immediately_and_only_schedules_once(self):
        pool = Mock()
        available = {"closes": [100], "avg5_vol": 12}
        cache = {"600000": (500, available, "2026-11-25")}
        with patch.object(webapp, "_wl_pool", pool), patch.object(webapp, "_wl_pending", set()), \
                patch.object(webapp, "_wl_trend_cache", cache), patch.object(webapp.time, "time", return_value=501):
            for _ in range(2):
                self.assertEqual(webapp._trend_snapshots(["600000"], "2026-11-26"), {})
            pool.submit.assert_called_once_with(webapp._refresh_trend, "600000", "2026-11-26")
            cache["600000"] = (501, available, "2026-11-26")
            self.assertEqual(webapp._trend_snapshots(["600000"], "2026-11-26"), {"600000": available})

    def test_stale_stock_excluded_from_watchlist_signals(self):
        quotes = {"688256": {"stamp": "20261125103000", "price": 100, "pct": -9, "qdate": "2026-11-25"}}
        with patch.object(webapp, "market_now", return_value=NOW), \
                patch.object(webapp, "WATCHLIST", [("688256", "寒武纪", "芯片")]), \
                patch.object(webapp, "realtime_quotes", return_value=quotes), \
                patch.object(webapp, "_em_cached", return_value={}):
            radar = webapp.watchlist_run()
        self.assertEqual(radar["completed_day"], "2026-11-25")
        self.assertFalse(radar["live_session"])
        self.assertEqual(radar["current_n"], 0)
        self.assertEqual(radar["alerts"], [])
        self.assertEqual(radar["sectors"], [])
        self.assertFalse(radar["items"][0]["quote_current"])
        self.assertEqual(radar["items"][0]["quote_time"], "2026-11-25 10:30:00")

    def test_live_training_excludes_partial_target_bar(self):
        dates = [(NOW.date() - timedelta(days=i)).isoformat() for i in reversed(range(31))]
        bars = [(d, 100 + i % 3) for i, d in enumerate(dates)]
        target = {"time": "10:30", "price": 101, "vol": 10, "buyorsell": 0}
        q = dict(stamp="20261126103000", qdate=dates[-1], last_close=100, pct=1, name="测试")
        def historical_ticks(api, code, day):
            self.assertLess(day, 20261126)
            return [target]
        with ExitStack() as stack:
            for name, value in dict(market_now=NOW, previous_session=dates[-2], tencent_kline=bars,
                                    tdx_connect=Mock(), industry_for_window=("T", ["600001"], {"point_in_time": True, "snapshot": dates[0], "anchor": dates[6]}),
                                    historical_proxies=["600001"], live_ticks_at=[target],
                                    realtime_quotes={"600000": q, "600001": q},
                                    proxy_pct_at=1.0, em_flow_check=None).items():
                stack.enter_context(patch.object(p, name, return_value=value))
            stack.enter_context(patch.object(p, "day_ticks", side_effect=historical_ticks))
            result = p.run_prediction("600000", cutoff="10:30", train=24)
        self.assertEqual(result["model"]["validation"]["to"], dates[-2])
        self.assertEqual(result["model"]["validation"]["n"], 8)
        self.assertEqual(result["date"], dates[-1])
        self.assertIn("样本不足", result["advice"])


if __name__ == "__main__":
    unittest.main()
