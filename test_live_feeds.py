import time
import unittest
from datetime import date, timedelta

import live_feeds as lf
import webapp


def rows_for(days, closes):
    """days 个完整交易日的5分钟线 JSON 行; closes(day_index, bar_index) -> 收盘价。"""
    out = []
    for d in range(days):
        day = (date(2026, 1, 1) + timedelta(days=d)).isoformat()
        for i in range(lf.DAY_BARS):
            out.append({"day": f"{day} 09:35:00", "close": str(closes(d, i))})
    return out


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


class PriorDayTests(unittest.TestCase):
    def test_pct_from_closes_and_flows_optional(self):
        got = webapp._prior_days([10, 11, 12.1], [1.5, -0.5])
        self.assertEqual(got, [{"pct": 10.0, "main_yi": 1.5}, {"pct": 10.0, "main_yi": -0.5}])
        self.assertEqual(webapp._prior_days([10, 11, 12.1], None)[1]["main_yi"], None)
        self.assertIsNone(webapp._prior_days([10, 11], [1, 2]))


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
