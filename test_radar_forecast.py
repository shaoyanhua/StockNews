import unittest
from datetime import date, timedelta, datetime
from unittest.mock import Mock, patch

import radar_forecast as f
from predict_updown import MARKET_TZ


def bar(start, end):
    return f.Bar(start, max(start, end), min(start, end), end, 100, 50 * (start + end))


def sessions(n=100):
    data = {}
    for i in range(n):
        day = (date(2026, 1, 1) + timedelta(days=i)).isoformat()
        # 两种可区分的早盘形态，之后的收益方向都与首根K线相反。
        early = 98 if i % 2 else 102
        data[day] = {s: bar(100, 100) for s in f.SLOTS}
        data[day]["09:45"] = bar(100, early)
        data[day]["10:00"] = bar(early, 100)
    return data


class ForecastTests(unittest.TestCase):
    def test_live_and_replay_use_only_information_at_cutoff(self):
        data = sessions()
        today = max(data)
        live = f.assess(data, today, "09:45", False)
        self.assertEqual(live["label"], "倾向上行")
        self.assertGreater(live["validation"]["hits"], live["validation"]["prior_hits"])
        self.assertNotIn("actual", live)
        self.assertEqual(f.assess(data, sorted(data)[-2], "09:45", False)["label"], "倾向下行")
        data["2099-01-01"] = data[today].copy()
        data[today]["15:00"] = bar(100, 90)
        self.assertEqual(f.assess(data, today, "09:45", False), live)
        review = f.assess(data, today, "09:45", True)
        self.assertEqual((review["label"], review["validation"]), (live["label"], live["validation"]))
        self.assertLess(review["actual"], 0)

    def test_forecast_abstains_when_majority_is_equally_good(self):
        data = sessions()
        for bars in data.values():
            bars["15:00"] = bar(100, 110)
        result = f.assess(data, max(data), "09:45", False)
        self.assertEqual(result["label"], "观望")
        self.assertEqual(result["validation"]["hits"], result["validation"]["prior_hits"])
        self.assertIn("基线", result["reason"])

    def test_candle_direction_and_remaining_move_have_distinct_targets(self):
        data = sessions()
        for bars in data.values():
            early = bars["09:45"].close
            # 阳线仍可在截时后下跌，阴线也可在截时后反弹。
            bars["15:00"] = bar(100, (early + 100) / 2)
        result = f.assess(data, max(data), "09:45", True)
        self.assertEqual(result["label"], "倾向上行")
        self.assertEqual(result["actual_candle"], "阴线")
        self.assertGreater(result["actual"], 0)

    def test_candle_requires_move_large_relative_to_remaining_volatility(self):
        data = {}
        for i in range(40):
            day = (date(2026, 1, 1) + timedelta(days=i)).isoformat()
            data[day] = {s: bar(100, 100) for s in f.SLOTS}
            data[day]["09:45"], data[day]["10:00"] = bar(100, 100.1), bar(100.1, 100)
        today = max(data)
        sigma = f._intraday_sigma(data, today)
        self.assertAlmostEqual(sigma, (2 * 0.1 ** 2 / 16) ** 0.5, places=3)
        for slot, close, label in [("13:15", 101, "倾向收阳"), ("13:15", 99, "倾向收阴"),
                                   ("13:15", 100.05, "观望"), ("14:45", 100.05, "倾向收阳"),
                                   ("14:45", 100, "观望")]:
            current = {s: bar(100, 100) for s in f.SLOTS}
            current[slot] = bar(100, close)
            candle = f._candle_forecast(current, slot, sigma)
            self.assertEqual(candle["label"], label, (slot, close, candle))
        # 同样的幅度，剩余时间越短越有把握
        near = f._candle_forecast({**{s: bar(100, 100) for s in f.SLOTS}, "14:45": bar(100, 100.05)}, "14:45", sigma)
        far = f._candle_forecast({**{s: bar(100, 100) for s in f.SLOTS}, "13:15": bar(100, 100.05)}, "13:15", sigma)
        self.assertGreater(near["prob"], far["prob"])
        self.assertEqual(f._candle_forecast({s: bar(100, 100) for s in f.SLOTS}, "10:00", None)["label"], "观望")
        self.assertIn("不足", f._candle_forecast({s: bar(100, 101) for s in f.SLOTS}, "10:00", None)["reason"])

    def test_candle_uses_only_prior_sessions_for_volatility(self):
        data = sessions()
        today = max(data)
        before = f._intraday_sigma(data, today)
        data[today]["14:45"] = bar(100, 130)
        data["2099-01-01"] = data[today].copy()
        self.assertEqual(f._intraday_sigma(data, today), before)
        self.assertIsNone(f._intraday_sigma(sessions(19), "2026-02-01"))

    def test_flat_or_missing_observations_cannot_imply_a_decline(self):
        data = sessions()
        today = max(data)
        for bars in data.values():
            bars["15:00"] = bars["09:45"]
        self.assertEqual(f.assess(data, today, "09:45", False)["label"], "观望")
        data[today]["09:45"] = None
        self.assertTrue(f.assess(data, today, "10:00", False)["retry"])
        short = sessions(30)
        self.assertIn("不足", f.assess(short, max(short), "09:45", False)["reason"])

    def test_clock_alignment_and_single_flight(self):
        pool = Mock()
        with patch.object(f, "_pool", pool), patch.object(f, "_pending", set()), patch.object(f, "_results", {}):
            for hm, expected in [("0934", None), ("0945", "09:45"), ("1200", "11:30"),
                                 ("1305", "11:30"), ("1444", "14:30"), ("1615", "14:45")]:
                now = datetime(2026, 12, 1, int(hm[:2]), int(hm[2:]), tzinfo=MARKET_TZ)
                stock = {"600000": {"stamp": "20261201" + hm + "00"}}
                result = f.forecast_snapshots(stock, now)["600000"]
                self.assertEqual(result.get("cutoff"), expected)
                if hm == "1615":
                    self.assertTrue(result["review"])
            pool.submit.assert_called_once()

    def test_failed_fetch_retries_and_success_reuses_prior_sessions(self):
        day = "2026-12-01"
        key = (day, "10:00", False)
        bars = {slot: bar(100, 101) for slot in f.SLOTS}
        with patch.object(f, "_history", {}), patch.object(f, "_results", {}), \
                patch.object(f, "_fetch_sessions", side_effect=[ValueError(), {day: bars}, {day: bars}]) as fetch:
            f._refresh("600000", key)
            self.assertTrue(f._results["600000"][2]["retry"])
            f._refresh("600000", key)
            f._refresh("600000", (day, "10:15", False))
            self.assertEqual([c.args[1] for c in fetch.call_args_list], [1600, 1600, 32])

    def test_mismatched_quote_suppresses_replay_and_recovers_when_sources_agree(self):
        now = datetime(2026, 12, 1, 16, 0, tzinfo=MARKET_TZ)
        key = ("2026-12-01", "14:45", True)
        ready = dict(label="观望", actual=1.0, open_price=100, close_price=101, review=True)
        q = dict(stamp="20261201150000", open=100, price=102)
        with patch.object(f, "_results", {"600000": (key, f.time.monotonic(), ready)}):
            for quote in (q, dict(q, open=99, price=101)):
                result = f.forecast_snapshots({"600000": quote}, now)["600000"]
                self.assertEqual(result["label"], "待核对")
                self.assertNotIn("actual", result)
            self.assertEqual(f.forecast_snapshots({"600000": dict(q, price=101)}, now)["600000"], ready)


if __name__ == "__main__":
    unittest.main()
