"""离线回归，覆盖换源、时效、消息窗口、网络中断和重试。"""
from datetime import datetime, timedelta
from unittest import TestCase
from unittest.mock import Mock, patch

import live_feeds as lf
import news_factors
import predict_updown as quotes
import webapp
from scripts import cross_market_snapshot as cross
from downside_model import train


NOW = datetime(2026, 12, 11, 10, 30, tzinfo=quotes.MARKET_TZ)


class QuoteTests(TestCase):
    def test_cross_market_retries_one_timeout_but_not_rate_limits(self):
        with patch.object(cross.time, "sleep"), patch.object(cross.requests, "get") as get:
            good = Mock()
            get.side_effect = [cross.requests.Timeout(), good]
            self.assertIs(cross.request_quote("https://example.org/"), good)
            self.assertEqual(get.call_count, 2)
            get.reset_mock()
            get.side_effect = cross.requests.HTTPError(response=Mock(status_code=429))
            with self.assertRaises(cross.requests.HTTPError):
                cross.request_quote("https://example.org/")
            get.assert_called_once()

    def test_sina_index_uses_same_volume_units_as_reference_daily_bars(self):
        v = ["测试", "3976.23", "3980", "3989.75", "3995.91", "3952.37", "0", "0",
             "227797541", "469912000000"] + ["0"] * 20 + ["2026-12-11", "15:00:00"]
        body = ('var hq_str_sh000300="' + ','.join(v) + '";').encode("gbk")
        with patch.object(quotes.S, "get", return_value=Mock(content=body)):
            q = quotes.sina_quotes(["sh000300"])["sh000300"]
        self.assertEqual(q["vol"], 227797541)
        self.assertIsNone(q["vwap"])
        self.assertEqual(webapp._volume_ratio(q["vol"], 227797541, "15:00"), 1)

    def test_invalid_vwap_and_invalid_range(self):
        v = [""] * 40
        v[2:7] = ["300475", "100", "99", "99", "100"]
        v[30], v[32], v[33], v[34], v[37] = "20261211103000", "1.01", "101", "99", "0.5"
        def fetch():
            body = ('v_sz300475="' + "~".join(v) + '";').encode()
            with patch.object(quotes.S, "get", return_value=Mock(content=body)):
                return quotes.tencent_realtime(["300475"])
        self.assertIsNone(fetch()["300475"]["vwap"])
        v[3] = "103"
        self.assertFalse(fetch())

    def test_session_boundaries_and_late_quotes(self):
        def at(h, m):
            return NOW.replace(hour=h, minute=m)
        for stamp, wall, accepted in [
            (at(10,28), NOW, False), (at(10,29), NOW, True),
            (NOW+timedelta(seconds=3), NOW, False),
            (at(11,29), at(12,10), False), (at(11,30), at(12,10), True),
            (at(12,59), at(13,0), False), (at(13,0), at(13,1), True),
            (at(14,59), at(15,0), False), (at(15,0), at(16,10), True),
        ]:
            with self.subTest(stamp=stamp, wall=wall):
                self.assertEqual(webapp._monitor_quote_current(stamp, wall), accepted)

    def test_stale_primary_replaced_without_dropping_good_rows(self):
        primary = {"a": {"stamp":"20261211102800"}, "b": {"stamp":"20261211103000"},
                   "c": {"stamp":"20261211103030"}, "d": {"stamp":"20261211103000", "vol":0}}
        good = {"stamp":"20261211103000", "vol":100}
        with patch.object(quotes, "market_now", return_value=NOW), \
                patch.object(quotes, "tencent_realtime", return_value=primary), \
                patch.object(quotes, "sina_quotes", return_value=dict.fromkeys("acd", good)) as backup:
            result = quotes.realtime_quotes(list("abcd"))
        backup.assert_called_once_with(["a","c","d"])
        self.assertEqual(result["b"], primary["b"])
        for c in "acd":
            self.assertEqual(result[c], good)


class DataIntegrityTests(TestCase):
    def test_failure_does_not_renew_last_success_or_wedge_worker(self):
        fetch = Mock(side_effect=["ok", ValueError(), RuntimeError(), "recovered"])
        cache = lf.AsyncCache(fetch, ttl=5, retry=5, max_age=8)
        with patch.object(lf.time, "monotonic", return_value=10) as clock:
            cache._run("a", None)
            clock.return_value = 16
            cache._run("a", None)
            self.assertEqual(cache.get("a"), "ok")
            clock.return_value = 19
            self.assertIsNone(cache.get("a"))
            cache._pending.add("a")
            with self.assertLogs(level="ERROR"):
                cache._run("a", None)
            self.assertNotIn("a", cache._pending)
            cache._run("a", None)
            self.assertEqual(cache.get("a"), "recovered")

    def test_same_day_trend_history_survives_transient_failure(self):
        old = dict(closes=[99,100], avg5_vol=12)
        trends = {"a": (0, old, "2026-12-11")}
        with patch.object(webapp, "_wl_trend_cache", trends), \
                patch.object(webapp, "_tencent_kline_bars", side_effect=OSError()):
            webapp._refresh_trend("a","2026-12-11")
            self.assertEqual(trends["a"][1], old)
            webapp._refresh_trend("a","2026-12-14")
            self.assertFalse(trends["a"][1]["closes"])

    def test_flow_must_match_calendar(self):
        data = {"source":"新浪", "rows":[{"date":"2026-12-08","main_yi":1},{"date":"2026-12-10","main_yi":2}]}
        with patch.object(lf._prior, "get", return_value=data):
            self.assertIsNone(lf.prior_flows("a","2026-12-11", ["2026-12-09","2026-12-10"]))

    def test_no_shortened_fifteen_minute_horizon(self):
        with patch.object(lf._ranges, "get", return_value=([(1,2,3)]*47,)):
            self.assertIn("h15", lf.expected_ranges("a", "2026-12-11", "14:45"))
            self.assertNotIn("h15", lf.expected_ranges("a", "2026-12-11", "14:50"))

    def test_pool_cannot_count_overlapping_predictions(self):
        replay = {}
        train([[100-abs(i%18-9)*.3 for i in range(48)] for _ in range(41)], replay)
        for m in (5,15,30):
            self.assertLessEqual(replay[m][0], 8*(240//m))

    def test_news_on_minute_boundary_uses_completed_post_event_minutes(self):
        e = dict(published="2026-12-11T10:00:00+08:00")
        prices = [100,101,102,103,104,105,106,107]
        self.assertNotIn("5", news_factors._response(e, "10:05", prices[:-1]))
        obs = news_factors._response(e, "10:06", prices)
        self.assertEqual((obs["base"], obs["5"]), ("09:59",6.0))

    def test_disconnect_during_headers_or_body_stops_response(self):
        for location in ("headers", "body"):
            h = object.__new__(webapp.Handler)
            h.send_response = Mock()
            h.send_header = Mock()
            h.end_headers = Mock()
            h.wfile = Mock()
            (h.end_headers if location == "headers" else h.wfile.write).side_effect = ConnectionAbortedError()
            h._send("{}")
            self.assertTrue(h.close_connection)
            h.send_response.assert_called_once()
