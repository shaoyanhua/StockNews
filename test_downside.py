"""分时连续性、下行信号和概率的回归测试，全部使用本地样本。"""
from datetime import datetime, timedelta
import json
import unittest
from unittest.mock import patch

from downside import DownsideMonitor, peer_moves, price_signals, _peak_warning
from downside_model import apply_pool_validation, predict, publish, train
import live_feeds as feeds
import webapp


NOW = datetime(2026, 12, 11, 10, 30, tzinfo=webapp.MARKET_TZ)
DAY = NOW.date().isoformat()


def names(signals):
    return {s["name"] for s in signals}


class AlignmentTests(unittest.TestCase):
    def test_minute_alignment_ignores_post_market_future_and_noon(self):
        series = dict(date=DAY, prices=[("11:29", 99), ("11:30", 100), ("13:00", 900),
                                       ("13:01", 101), ("13:02", 102), ("15:01", 999)])
        self.assertEqual(feeds.minute_tail(series, 103, DAY, "13:01"), [99, 100, 103])
        self.assertEqual(feeds.minute_tail(series, 104, DAY, "13:03"), [99, 100, 101, 102, 104])
        self.assertFalse(feeds.minute_tail(series, 104, DAY, "13:04"))
        series["prices"].append(("11:30", 100))
        self.assertEqual(feeds.minute_tail(series, 104, DAY, "13:03"), [101, 102, 104])
        self.assertFalse(feeds.minute_tail(series, 100, DAY, "11:30"))

    def test_gap_invalidates_longer_window_only(self):
        s = dict(date=DAY, prices=[("10:25", 100), ("10:26", 100), ("10:28", 101), ("10:29", 100)])
        changes = feeds.minute_changes(s, 99, DAY, "10:30")
        self.assertEqual(changes["chg_1m"], -1)
        self.assertIsNone(changes["chg_5m"])
        self.assertFalse(feeds.minute_tail(s, 99, "2026-12-12", "10:30"))

    def test_stale_primary_falls_back_to_fresh_minutes(self):
        s = dict(date=DAY, prices=[("10:29", 100)])
        with patch.object(feeds, "market_now", return_value=NOW), patch.object(
                feeds, "_MINUTE_SOURCES", (lambda _: dict(s, date="2026-12-10"), lambda _: s)):
            self.assertEqual(feeds._current_minutes("x"), s)

    def test_day_with_duplicate_bar_not_used_for_training(self):
        rows = [dict(day=DAY+" "+hm, close=10) for hm in feeds.FIVE_MIN_ENDS]
        self.assertIn(DAY, feeds._complete_sessions(rows))
        rows[5] = rows[4]
        self.assertFalse(feeds._complete_sessions(rows))


class PriceTests(unittest.TestCase):
    def test_downturn_and_speed_are_separate(self):
        turned = [100, 100.3, 100.5, 100.8, 101, 101.4, 101.3, 101.05, 100.75]
        self.assertIn("下拐确认", names(price_signals(turned)))
        self.assertIn("下跌加速", names(price_signals([100, 99.95, 99.83, 99.55, 98.99])))
        slower = names(price_signals([100, 99, 98.6, 98.55]))
        self.assertIn("跌速放缓", slower)
        self.assertNotIn("下跌加速", slower)
        self.assertIn("暴跌确认", names(price_signals([100, 99.6, 99.1, 97.8])))
        self.assertFalse(price_signals([100]*30))

    def test_drift_and_breakout(self):
        drift = [100-.06*i for i in range(31)]
        self.assertIn("持续阴跌", names(price_signals(drift, .18, 100)))
        self.assertNotIn("持续阴跌", names(price_signals(drift, .18, 96)))
        self.assertNotIn("持续阴跌", names(price_signals([100]*13 + [98]*3)))
        self.assertIn("假突破", names(price_signals([100]*13+[101, 100.2, 99.8])))

    def test_sector_excludes_self_and_stale_peers(self):
        watch = [(c, c, "存储") for c in "abc"]
        obs = {c: ("10:30", [100, 99, 99, 99], -1) for c in "abc"}
        obs["a"] = ("10:30", [100]*4, 0)
        self.assertIn("板块跳水", names(peer_moves(watch, obs)["a"]["signals"]))
        obs["b"] = ("10:29", [100, 99, 99, 99], -1)
        self.assertNotIn("a", peer_moves(watch, obs))

    def test_small_rsi_gap_alone_does_not_trigger(self):
        peak = dict(first="10:00", second="10:20", second_high=101, factors=[], confirmed="10:30")
        snap = dict(confirmed=peak)
        self.assertIsNone(_peak_warning(snap, {}, 100))
        peak["factors"] = ["MACD", "缩量"]
        self.assertIsNotNone(_peak_warning(snap, {}, 100))
        self.assertIsNone(_peak_warning(snap, {}, 102))

    def test_forming_before_confirmation_and_expiration(self):
        c = list(range(100, 116))+[111, 109, 110, 113, 116, 112, 111]+[110]*7
        rows = [dict(day=DAY+" "+hm, close=x, high=x, volume=10) for hm, x in zip(feeds.FIVE_MIN_ENDS, c)]
        early = feeds.peak_snapshot(rows, DAY, 20)
        self.assertTrue(early["forming"])
        self.assertIsNone(early["confirmed"])
        self.assertIn("RSI", feeds.peak_snapshot(rows, DAY, 22)["confirmed"]["factors"])
        self.assertIsNone(feeds.peak_snapshot(rows, DAY, 28)["confirmed"])


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.monitor = DownsideMonitor()

    def assess(self, i, px=100, lone=False, flow=None):
        time = NOW+timedelta(minutes=i)
        return self.monitor.assess("a", time.date().isoformat(), time, [px]*16, 100,
                                   flow or {}, lone, {}, None, {})

    def test_flow_and_lone_reset_each_day(self):
        for i in range(6):
            r = self.assess(i, 99+i*.1, i == 0, dict(main_net_yi=1-i*.1, super_net_yi=.2-i*.1))
        self.assertTrue({"价涨资金退", "特大单转负"} <= names(r["signals"]))
        self.assertIn("独狼回落", names(self.assess(6, 98)["signals"]))
        self.assertIsNone(self.assess(5, 97))
        self.assertFalse(self.assess(1440, 97)["signals"])

    def test_recovery_and_observed_vwap_with_sampling_gaps(self):
        self.assess(0, 101)
        self.assertIn("跌破均价线", names(self.assess(1, 99)["signals"]))
        self.assess(2, 99.2)
        self.assess(3, 99.95)
        self.assertIn("破位走弱", names(self.assess(4, 98.8)["signals"]))
        self.assertEqual(self.assess(5, 101)["change"], -1)
        self.assertIsNone(self.assess(8, 99)["change"])
        self.assertFalse(self.assess(8, 99)["signals"])

    def test_radar_integrates_severe_alert_and_etfs(self):
        self.assertTrue(set(webapp.CATEGORIES["ETF"]) <= webapp.FOCUS)
        quote = dict(price=97, stamp="20261211103000", qdate=DAY, last_close=98, vol=15,
                     high=100, low=97, pct=-1, open=99, vwap=99)
        series = dict(prices=[("10:27", 100), ("10:28", 99.7), ("10:29", 99)], date=DAY, source="腾讯")
        with patch.multiple(webapp, market_now=lambda: NOW, WATCHLIST=[("300475", "香农芯创", "存储")],
                            realtime_quotes=lambda _: {"300475": quote}, _downside=self.monitor,
                            forecast_snapshots=lambda *_: {}, _trend_snapshots=lambda *_: {},
                            minute_series=lambda _: series, _em_cached=lambda _: {}, downside_context=lambda *_: {},
                            prior_flows=lambda *_: None, today_flow_backup=lambda *_: None,
                            top_divergence=lambda *_: None, expected_ranges=lambda *_: None, _wl_day={}):
            item = webapp.watchlist_run()["items"][0]
            self.assertEqual(item["alert"], "danger")
            self.assertIn("暴跌确认", item["alert_reason"])
            json.dumps(item, allow_nan=False)
            quote["vol"] = 0
            self.assertIsNone(webapp.watchlist_run()["items"][0]["risk"])


class ModelTests(unittest.TestCase):
    def test_replay_matches_independent_daily_refits(self):
        days = [[100-abs(i%18-9)*.3 for i in range(48)] for _ in range(41)]
        replay = {}
        train(days, replay)
        losses = []
        for d in range(33, 41):
            model, _ = train(days[:d])
            for i in range(3, 47):
                p = predict(model, i, days[d][i-3:i+1])["5"]
                if p["prob"] is not None:
                    y = days[d][i+1] < days[d][i]
                    losses.append((p["prob"]-y)**2)
        self.assertGreater(len(losses), 100)
        self.assertEqual(replay[5][0], len(losses))
        self.assertAlmostEqual(replay[5][1], sum(losses))

    def test_pool_requires_coverage_and_matching_dates(self):
        def context(date):
            return dict(branch="存储", downside=dict(dates=(date,), probabilities={"5": {"prob": .7}},
                        replay={n: (60, 11, 15) for n in (5, 15, 30)}))
        for other, expected in [("d1", .7), ("d2", None)]:
            items = [context("d1"), context("d1"), context(other)]
            apply_pool_validation(items, lambda b: b)
            self.assertEqual(items[0]["downside"]["probabilities"]["5"]["prob"], expected)
            self.assertNotIn("replay", items[0]["downside"])

    def test_missing_history_no_invented_probabilities_or_cross_day_targets(self):
        model, vol = train([[100]*48 for _ in range(20)])
        self.assertEqual(len(vol), 48)
        self.assertFalse(predict(model, 2, [100]*4))
        self.assertEqual(set(predict(model, 46, [100]*4)), {"5"})
        self.assertEqual(set(predict(model, 44, [100]*4)), {"5", "15"})
        self.assertEqual(set(predict(model, 41, [100]*4)), {"5", "15", "30"})
        self.assertTrue(all(r["prob"] is None for r in model.values()))

    def test_predictable_series_can_pass_validation(self):
        days = [[100+(1 if d % 2 else -1)*i*.2 for i in range(48)] for d in range(49)]
        model, _ = train(days)
        result = predict(model, 12, days[0][9:13])["5"]
        self.assertGreater(result["prob"], .8)
        self.assertLess(result["recent_brier"], result["recent_base"])
        self.assertGreaterEqual(result["recent_n"], 30)
        self.assertIsNone(publish({"5": result}, {5: (101, .26, .25)})["5"]["prob"])
        self.assertEqual(publish({"5": result}, {5: (101, .21, .25)})["5"]["prob"], result["prob"])
