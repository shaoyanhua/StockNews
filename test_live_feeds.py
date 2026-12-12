import time
import unittest
from datetime import date, timedelta
from unittest.mock import Mock, patch

import live_feeds as lf
import webapp


def rows_for(days, closes):
    """days 个完整交易日的5分钟线 JSON 行; closes(day_index, bar_index) -> 收盘价。"""
    out = []
    for d in range(days):
        day = (date(2026, 1, 1) + timedelta(days=d)).isoformat()
        for i in range(lf.DAY_BARS):
            out.append({"day": f"{day} {lf.FIVE_MIN_ENDS[i]}:00", "close": str(closes(d, i))})
    return out


class PeakWarningTests(unittest.TestCase):
    day = "2026-12-11"

    def setUp(self):
        closes = list(range(100, 116)) + [111, 109, 110, 113, 116, 112, 111] + [110] * 7
        self.rows = [dict(day=f"{self.day} {hm}:00", close=px, high=px, volume=10)
                     for hm, px in zip(lf.FIVE_MIN_ENDS, closes)]

    def test_requires_two_closed_bars_after_second_peak(self):
        self.assertIsNone(lf.peak_snapshot(self.rows, self.day, 21)["signal"])
        sig = lf.peak_snapshot(self.rows, self.day, 22)["signal"]
        self.assertEqual((sig["first_high"], sig["second_high"]), (115, 116))
        self.assertGreater(sig["first_rsi"], sig["second_rsi"])
        self.assertEqual(sig["confirmed"], lf.FIVE_MIN_ENDS[22])
        self.assertIsNone(lf.peak_snapshot(self.rows, self.day, 28)["signal"])

    def test_invalidation_missing_data_and_clean_recovery(self):
        self.rows[23]["high"] = 118
        self.assertIsNone(lf.peak_snapshot(self.rows, self.day, 23)["signal"])
        del self.rows[18]
        self.assertIsNone(lf.peak_snapshot(self.rows, self.day, 22)["signal"])
        with self.assertRaises(ValueError):
            lf.peak_snapshot(self.rows, self.day, 18)
        with self.assertRaises(ValueError):
            lf.peak_snapshot(self.rows, "2026-12-12", 22)


class MinuteChangeTests(unittest.TestCase):
    series = {"date": "2026-12-02",
              "prices": [("11:28", 10.0), ("11:29", 10.1), ("11:30", 10.2), ("13:01", 10.3), ("13:02", 10.4), ("13:03", 10.5)]}

    def test_windows_count_trading_minutes_and_skip_lunch(self):
        got = lf.minute_changes(self.series, 10.5, "2026-12-02", "13:03")
        self.assertEqual(got["chg_1m"], round((10.5 / 10.4 - 1) * 100, 2))
        self.assertEqual(got["chg_5m"], round((10.5 / 10.0 - 1) * 100, 2))
        self.assertIsNone(got["chg_15m"])

    def test_stale_or_other_day_series_is_not_used(self):
        self.assertIsNone(lf.minute_changes(self.series, 10.5, "2026-12-02", "13:10")["chg_1m"])
        self.assertIsNone(lf.minute_changes(self.series, 10.5, "2026-12-03", "13:03")["chg_1m"])
        self.assertIsNone(lf.minute_changes(None, 10.5, "2026-12-02", "13:03")["chg_5m"])


class RangeTests(unittest.TestCase):
    def test_bar_index_maps_clock_to_last_completed_bar(self):
        got = {hm: lf.bar_index(hm) for hm in ("09:34", "09:35", "09:39", "11:29", "11:30", "12:30", "13:05", "14:59", "15:00")}
        self.assertEqual(got, {"09:34": None, "09:35": 0, "09:39": 0, "11:29": 22, "11:30": 23,
                               "12:30": 23, "13:05": 24, "14:59": 46, "15:00": 47})

    def test_band_is_quantile_of_forward_absolute_move(self):
        # 每根K线固定涨0.5%: 未来5分钟=0.5%, 15分钟≈1.5%, 至收盘随剩余根数递减
        rows = rows_for(25, lambda d, i: round(100 * 1.005 ** i, 6))
        table = lf.range_table(rows, "2026-02-01")
        self.assertEqual(len(table), lf.DAY_BARS - 1)
        self.assertEqual(table[10][0], 0.5)
        self.assertAlmostEqual(table[10][1], 1.51, places=2)
        self.assertGreater(table[10][2], table[40][2])

    def test_insufficient_history_gives_no_band(self):
        self.assertIsNone(lf.range_table(rows_for(10, lambda d, i: 100), "2026-02-01"))


class AsyncCacheTests(unittest.TestCase):
    def wait(self, cache, key, token=None):
        for _ in range(100):
            value = cache.get(key, token)
            if value is not None:
                return value
            time.sleep(0.02)

    def test_first_get_triggers_fetch_and_later_gets_use_cache(self):
        calls = []
        cache = lf.AsyncCache(lambda key: calls.append(key) or {"v": 1}, ttl=3600)
        self.assertIsNone(cache.get("a"))
        self.assertEqual(self.wait(cache, "a"), {"v": 1})
        cache.get("a")
        self.assertEqual(calls, ["a"])

    def test_token_change_discards_old_value_and_failure_keeps_it(self):
        state = {"fail": False}

        def fetch(key):
            if state["fail"]:
                raise ValueError("down")
            return {"day": key}
        cache = lf.AsyncCache(fetch, ttl=0, retry=0)
        self.assertEqual(self.wait(cache, "a", "d1"), {"day": "a"})
        state["fail"] = True
        time.sleep(0.1)
        self.assertEqual(cache.get("a", "d1"), {"day": "a"})
        self.assertIsNone(cache.get("a", "d2"))


class FallbackSourceTests(unittest.TestCase):
    def response(self, payload):
        r = Mock()
        r.json.return_value = payload
        return r

    def test_first_available_skips_failed_sources_and_raises_when_all_fail(self):
        def down(key):
            raise lf.requests.ConnectionError("blocked")
        self.assertEqual(lf._first_available([down, lambda k: k * 2], 3, "x"), 6)
        with self.assertRaises(ValueError):
            lf._first_available([down, down], 3, "分钟走势")

    def test_sina_minutes_keep_latest_day_only(self):
        rows = [{"day": "2026-12-01 15:00:00", "close": "9"}, {"day": "2026-12-02 09:31:00", "close": "10"},
                {"day": "2026-12-02 09:32:00", "close": "10.5"}]
        with patch.object(lf.S, "get", return_value=self.response(rows)):
            got = lf._fetch_minutes_sina("300502")
        self.assertEqual(got, {"date": "2026-12-02", "prices": [("09:31", 10.0), ("09:32", 10.5)], "source": "新浪"})
        self.assertEqual(lf.minute_changes(got, 10.5, "2026-12-02", "09:32")["chg_1m"], 5.0)

    def test_sina_flow_is_oldest_first_and_uses_main_tier(self):
        rows = [{"opendate": "2026-12-02", "r0_net": "-440363419", "r0_ratio": "-0.0244", "changeratio": "0.0048"},
                {"opendate": "2026-12-01", "r0_net": "-2071144320", "r0_ratio": "-0.0977", "changeratio": "-0.081"}]
        with patch.object(lf.S, "get", return_value=self.response(rows)):
            got = lf.fetch_daily_flow_sina("300502")
        self.assertEqual([r["date"] for r in got], ["2026-12-01", "2026-12-02"])
        self.assertEqual((got[0]["main_yi"], got[0]["main_pct"], got[0]["pct"]), (-20.71, -9.77, -8.1))

    def test_prior_flows_falls_back_to_sina_when_eastmoney_is_down(self):
        sina = [{"date": "2026-11-30", "main_yi": -1.0}, {"date": "2026-12-01", "main_yi": 2.0},
                {"date": "2026-12-02", "main_yi": 3.0}]

        def eastmoney_down(code):
            raise lf.requests.ConnectionError("reset")
        sources = (("东财", eastmoney_down), ("新浪", lambda code: sina))
        with patch.object(lf, "_FLOW_SOURCES", sources):
            self.assertEqual(lf._flow_history("300502"), {"source": "新浪", "rows": sina})
            cache = lf.AsyncCache(lf._flow_history, ttl=3600)
            cache.get("300502", "2026-12-02")
            time.sleep(0.2)
            with patch.object(lf, "_prior", cache):
                self.assertEqual(lf.prior_flows("300502", "2026-12-02"), {"main": [-1.0, 2.0], "source": "新浪"})


class PriorDayTests(unittest.TestCase):
    def test_pct_from_closes_and_flows_optional(self):
        got = webapp._prior_days([10, 11, 12.1], [1.5, -0.5])
        self.assertEqual(got, [{"pct": 10.0, "main_yi": 1.5}, {"pct": 10.0, "main_yi": -0.5}])
        self.assertEqual(webapp._prior_days([10, 11, 12.1], None)[1]["main_yi"], None)
        self.assertIsNone(webapp._prior_days([10, 11], [1, 2]))


class TrailStopTests(unittest.TestCase):
    def history(self, spread, n=30):
        """每日收盘100, 日内高低各偏离 spread/2 -> ATR≈spread%。"""
        return [100 + spread / 2] * n, [100 - spread / 2] * n, [100.0] * n

    def test_threshold_scales_with_volatility_and_is_clamped(self):
        for spread, expected in ((1, 5.0), (3, 6.0), (8, 10.0)):
            highs, lows, closes = self.history(spread)
            self.assertEqual(webapp._trail_stop(highs, lows, closes, 100, 100)["x"], expected)

    def test_two_batches_measured_from_multi_day_high(self):
        highs, lows, closes = self.history(3)
        highs[-17] = 120                                  # 17个交易日前的高点(在20日窗口内、ATR窗口外)
        self.assertEqual(webapp._trail_stop(highs, lows, closes, 101, 115)["level"], "")     # -4.2% < 6%
        self.assertEqual(webapp._trail_stop(highs, lows, closes, 101, 108)["level"], "warn")  # -10% ≥ 6%
        stop = webapp._trail_stop(highs, lows, closes, 101, 100)                             # -16.7% ≥ 12%
        self.assertEqual(stop["second"], 12.0)
        self.assertEqual((stop["peak"], stop["level"]), (120, "danger"))
        # 可按参数切换档位(回测用): 3倍ATR、上限15% 时 X=9%
        wide = webapp._trail_stop(highs, lows, closes, 101, 108, params=(3.0, 5.0, 15.0, 2.0))
        self.assertEqual((wide["x"], wide["level"]), (9.0, "warn"))

    def test_peak_window_excludes_old_highs_and_includes_today(self):
        highs, lows, closes = self.history(3, n=40)
        highs[-25] = 200                                  # 超出20日窗口
        self.assertEqual(webapp._trail_stop(highs, lows, closes, 101.5, 100)["peak"], 101.5)
        self.assertEqual(webapp._trail_stop(highs, lows, closes, 130, 100)["peak"], 130)

    def test_missing_history_falls_back_to_today_high_and_floor(self):
        stop = webapp._trail_stop(None, None, None, 110, 104)
        self.assertEqual((stop["peak"], stop["x"], stop["level"]), (110, 5.0, "warn"))
        self.assertIsNone(webapp._trail_stop(None, None, None, 110, None))

    def test_alert_reason_names_the_batch(self):
        level, reason = webapp._alert_of(1.0, {"dd": -10.0, "x": 9.0, "level": "warn"})
        self.assertEqual((level, reason), ("warn", "自20日高点回撤10.0%，达第一批减仓线9.0%"))
        level, reason = webapp._alert_of(-4.0, {"dd": -19.0, "x": 9.0, "level": "danger"})
        self.assertEqual(level, "danger")
        self.assertIn("第二批减仓线18.0%", reason)
        self.assertEqual(webapp._alert_of(1.0, {"dd": -2.0, "x": 9.0, "level": ""}), ("", ""))


class RotationTests(unittest.TestCase):
    def prior(self, a, b):
        return [{"main_yi": a}, {"main_yi": b}]

    def test_tags(self):
        tag = webapp._rotation_tag
        self.assertEqual(tag(self.prior(-1, -2), 2.0, 3.0), "轮动到")
        self.assertEqual(tag(self.prior(1, 2), 2.0, 3.0), "延续关注")
        self.assertEqual(tag(self.prior(1, -2), -1.0, -3.0), "资金退潮")
        self.assertIsNone(tag(self.prior(-1, -2), -1.0, -3.0))
        self.assertIsNone(tag(self.prior(1, 2), 2.0, None))
        self.assertIsNone(tag([{"main_yi": None}, {"main_yi": 1}], 2.0, 3.0))
        self.assertIsNone(tag(None, 2.0, 3.0))


if __name__ == "__main__":
    unittest.main()
