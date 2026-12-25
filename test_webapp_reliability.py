"""交易时点、数据回退及预测页面的回归检查。"""
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from announcement_sample import count_notices, earnings_dates
import predict_updown as p
import resistance_levels as levels
import webapp


NOW = datetime(2026, 11, 26, 10, 30, tzinfo=p.MARKET_TZ)


class MarketDataTests(unittest.TestCase):
    @patch("announcement_sample.S.get")
    def test_earnings_uses_notice_not_period_or_future_date(self, get):
        rows = [dict(SECURITY_CODE="300502", REPORT_DATE="2026-12-31", NOTICE_DATE=day)
                for day in ("2026-10-29", "2026-11-27", "2026-11-02")]
        get.return_value.json.side_effect = [
            dict(success=True, result=dict(pages=2, data=part)) for part in (rows[:2], rows[2:])]
        self.assertEqual(earnings_dates(["300502"], NOW.date(), "forecast"),
                         {"300502": ("2026-11-02", "2026-12-31")})

    @patch("announcement_sample.S.get")
    def test_next_report_excludes_published_and_past_appointments(self, get):
        rows = [dict(SECURITY_CODE="600721", REPORT_DATE="2026-12-31", APPOINT_PUBLISH_DATE=day,
                     ACTUAL_PUBLISH_DATE=actual) for day, actual in (
                         ("2027-04-15", None), ("2026-11-25", None),
                         ("2026-11-26", "2026-11-26"), ("2027-03-10", None))]
        get.return_value.json.return_value = dict(success=True, result=dict(pages=1, data=rows))
        self.assertEqual(earnings_dates(["600721"], NOW.date(), "appointment"),
                         {"600721": ("2027-03-10", "2026-12-31")})

    def test_bank_rotation_uses_independent_windows_and_excludes_nontech(self):
        def quote(code, branch, day, short, time="10:30:00"):
            return dict(code=code, branch=branch, pct=day, chg_5m=short,
                        quote_time="2026-12-24 " + time, quote_current=True)

        bank = quote("601288", "红利/防御", 2, -.3)
        tech = [quote(str(i), "光模块", -1, .4) for i in range(3)]
        tech.append(quote("4", "半导体设备", 1, -.5, "10:29:00"))
        others = [quote("600721", "医药/CXO", 1, -.2), quote("515050", "ETF", 1, -.2)]
        items = [bank, *tech, *others]
        result = webapp._bank_rotation(items)
        self.assertEqual((result["total"], result["day"]["covered"]), (4, 3))
        self.assertTrue(result["high"])
        self.assertIn("科技走弱", result["day"]["signal"])
        self.assertIn("科技走强", result["short"]["signal"])
        tech[0]["quote_current"] = False
        self.assertFalse(webapp._bank_rotation(items)["day"]["signal"])
        bank["quote_current"] = False
        self.assertIsNone(webapp._bank_rotation(items))

    def test_bank_alone_does_not_imply_reversal(self):
        items = [dict(code=code, branch=branch, pct=3, chg_5m=None, quote_current=True,
                      quote_time="2026-12-24 09:31:10")
                 for code, branch in [("601288", "红利/防御"), ("688498", "光芯片"), ("300502", "光模块")]]
        result = webapp._bank_rotation(items)
        self.assertTrue(result["high"])
        self.assertFalse(result["day"]["signal"])
        self.assertIsNone(result["short"]["median"])

    def test_only_one_listener_per_port(self):
        with webapp.MonitorServer(("127.0.0.1", 0), webapp.Handler) as first:
            with self.assertRaises(OSError):
                webapp.MonitorServer(first.server_address, webapp.Handler).server_close()

    def test_both_quote_sources_failed(self):
        with patch.object(p, "tencent_realtime", side_effect=requests.Timeout("timeout")), \
                patch.object(p, "sina_quotes", side_effect=requests.ConnectionError("offline")), \
                self.assertLogs(p.__name__, level="WARNING") as logs:
            self.assertEqual(p.realtime_quotes(["300475"]), {})
        self.assertIn("Tencent: Timeout", logs.output[0])
        self.assertIn("Sina: ConnectionError", logs.output[0])

    def test_removed_prediction_endpoints_return_not_found(self):
        handler = object.__new__(webapp.Handler)
        handler._send = Mock()
        for path in ("predict", "resonance", "continuation", "continuation_group", "top"):
            handler.path = "/api/" + path + "?code=600000"
            handler.do_GET()
            self.assertEqual(handler._send.call_args.kwargs["status"], 404)

    def test_auction_and_unfinished_close_do_not_enter_monitor(self):
        close = NOW.replace(hour=15, minute=2)
        self.assertFalse(webapp._monitor_quote_current(close.replace(hour=14, minute=59), close))
        self.assertTrue(webapp._monitor_quote_current(close.replace(minute=0), close))
        auction = NOW.replace(hour=9, minute=28)
        self.assertFalse(webapp._monitor_quote_current(auction, auction))
        self.assertEqual(webapp._trading_stamp(close.replace(hour=16)).strftime("%H:%M:%S"), "15:00:00")
        self.assertEqual(webapp._trading_stamp(close.replace(hour=12)).strftime("%H:%M:%S"), "11:30:00")

    def test_shape_does_not_infer_a_continuous_break_from_two_distant_samples(self):
        quote = dict(price=99, vwap=100, open=98, last_close=100, high=102, low=97)
        with patch.object(webapp, "_wl_day", {}):
            for hm in ("10:00", "11:10"):
                shape = webapp._shape_state("600000", quote, 2, hm)
                self.assertIsNone(shape["conds"][1]["met"])
                self.assertEqual(shape["below_min"], 0)
            webapp._shape_state("600000", dict(quote, price=101), 2, "11:11")
            shape = webapp._shape_state("600000", quote, 2, "11:12")
            self.assertTrue(shape["conds"][1]["met"])

    def test_absent_score_inputs_remain_unknown(self):
        score, conditions = webapp._score_stock(None, {"label": "数据不足"}, {}, None)
        self.assertEqual(score, 0)
        self.assertTrue(all(c["met"] is None for c in conditions))

    def test_ma_windows_use_available_sessions(self):
        for n in (4, 5, 10, 19, 20, 25, 59, 60):
            closes = list(range(1, n + 1))
            ma = webapp._trend_features(closes)["ma"]
            for window in (5, 10, 20, 60):
                self.assertEqual(ma[window], n - (window - 1) / 2 if n >= window else None)

    def test_market_phase_requires_confirming_evidence(self):
        q = dict(stamp="20261126103000", price=159, pct=-1, vol=15)
        history = dict(closes=list(range(100, 160)), avg5_vol=100)
        def read(changes, hist=history):
            return webapp._market_assessment(dict(q, **changes), hist, "2026-11-26")
        self.assertEqual(read({})["phase"], "疑似良性洗盘")
        self.assertEqual(read({"vol": None})["phase"], "回调待确认")
        self.assertEqual(read({"pct": 2, "vol": 50})["phase"], "疑似主升浪")
        self.assertEqual(read({"pct": -3}, {})["phase"], "暴跌")
        self.assertEqual(read({}, {})["trend"], "待判断")
        self.assertEqual(read({"price": 99}, dict(history, closes=list(range(160, 100, -1))))["trend"], "偏熊")
        self.assertEqual(read({"stamp": "20261126092500"})["phase"], "待判断")

    def test_every_watchlist_stock_has_exactly_one_category(self):
        codes = [c for c, _, _ in webapp.WATCHLIST]
        listed = [c for members in webapp.CATEGORIES.values() for c in members]
        self.assertEqual(sorted(listed), sorted(codes))      # 不漏、不重、不多
        self.assertEqual({c for c in listed if webapp.CATEGORY_OF[c] == "银行红利防御"}, webapp.DEFENSIVE)
        self.assertEqual(webapp.CATEGORIES["ETF"], [c for c, _, b in webapp.WATCHLIST if b == "ETF"])
        self.assertTrue(webapp.FOCUS <= set(codes))

    def test_current_watch_tab_codes_are_all_in_the_pool_without_duplicates(self):
        codes = {c for c, _, _ in webapp.WATCHLIST}
        self.assertTrue(set(webapp.CURRENT_WATCH) <= codes)
        self.assertEqual(len(set(webapp.CURRENT_WATCH)), len(webapp.CURRENT_WATCH))

    def test_watchlist_synthesis_uses_only_covered_stocks(self):
        watch = [("600001", "甲", "芯片"), ("600002", "乙", "芯片"), ("600003", "丙", "芯片")]
        q = dict(stamp="20261126103000", qdate="2026-11-26", price=15, pct=1,
                 amount_wan=15, vwap=15, turnover=None)
        quotes = {"600001": q, "600002": dict(q, turnover=0), "600003": dict(q, stamp="20261125150000")}
        hist = {"closes": [10] * 60, "avg5_vol": 100}
        flows = {"600001": dict(stamp=NOW, turnover=5.6, main_net_yi=-0.003),
                 "600002": dict(stamp=NOW, turnover=6, main_net_yi=None),
                 "600003": dict(stamp=NOW, turnover=7, main_net_yi=10)}
        with patch.object(webapp, "WATCHLIST", watch), patch.object(webapp, "market_now", return_value=NOW), \
                patch.object(webapp, "realtime_quotes", return_value=quotes), \
                patch.object(webapp, "_trend_snapshots", return_value={"600001": hist, "600002": hist}), \
                patch.object(webapp, "forecast_snapshots", return_value={}), \
                patch.object(webapp, "_em_cached", return_value=flows), patch.object(webapp, "minute_series", return_value=None), patch.object(webapp, "expected_ranges", return_value=None), patch.object(webapp, "prior_flows", return_value=None), patch.object(webapp, "today_flow_backup", return_value=None):
            radar = webapp.watchlist_run()
        items = {r["code"]: r for r in radar["items"]}
        first = items["600001"]
        self.assertEqual((first["turnover"], first["volume_lots"], first["vol_ratio"]), (5.6, 100, 4))
        self.assertEqual(first["ma"][5], 11)
        self.assertIn("高换手", first["tape_reading"])
        self.assertEqual(items["600002"]["turnover"], 0)
        self.assertIsNone(items["600003"]["turnover"])
        sector, = radar["sectors"]
        self.assertEqual((sector["net_yi"], sector["net_n"], sector["pool_n"]), (-0.003, 1, 3))
        self.assertIsNone(sector["chg_5m"])
        self.assertEqual(radar["market"]["trend"], "待判断")

    def test_index_exchange_and_nullable_turnover_survive_quote_parsing(self):
        fields = [""] * 40
        fields[2:5] = ["000300", "10", "10"]
        fields[30], fields[32] = "20261126103000", "0"
        response = Mock()
        response.content = ('v_sh000300="' + '~'.join(fields) + '";').encode()
        with patch.object(p.S, "get", return_value=response) as get:
            result = p.tencent_realtime(["sh000300"])
        self.assertTrue(get.call_args.args[0].endswith("q=sh000300"))
        self.assertIsNone(result["sh000300"]["turnover"])

    def test_announcement_counts_use_publication_time_and_unique_articles(self):
        base = dict(art_code="AN1", display_time="2026-11-26 09:00:00:123", title="业绩预增",
                    codes=[{"stock_code": "600000"}])
        rows = [base, base, dict(base, art_code="AN2", title="债务逾期"),
                dict(base, art_code="AN3", title="业绩预增更正"),
                dict(base, art_code="AN4", display_time="2026-11-26 11:00:00:000"),
                dict(base, art_code="AN5", display_time="2026-11-25 11:00:00:000")]
        result = count_notices(rows, NOW)
        self.assertEqual((result["sample_n"], result["today_n"], result["positive"], result["negative"]),
                         (5, 3, 1, 1))
        self.assertTrue(result["hits"][0]["url"].endswith("600000/AN1.html"))
        with self.assertRaises(ValueError):
            count_notices([], NOW)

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


class StopAlertEndToEndTests(unittest.TestCase):
    """止盈止损告警从行情到 watchlist_run 输出的整条链路: 触发、降级、对不齐、行情缺失都要可见。"""

    def run_radar(self, quotes, history, focus):
        watch = [(code, f"票{code[-1]}", "芯片") for code in quotes] + [("600009", "缺行情", "芯片")]
        with patch.object(webapp, "WATCHLIST", watch), patch.object(webapp, "FOCUS", focus | {"600009"}),                 patch.object(webapp, "market_now", return_value=NOW),                 patch.object(webapp, "realtime_quotes", return_value=quotes),                 patch.object(webapp, "_trend_snapshots", return_value=history),                 patch.object(webapp, "forecast_snapshots", return_value={}),                 patch.object(webapp, "_em_cached", return_value={}),                 patch.object(webapp, "minute_series", return_value=None),                 patch.object(webapp, "expected_ranges", return_value=None),                 patch.object(webapp, "prior_flows", return_value=None),                 patch.object(webapp, "today_flow_backup", return_value=None),                 patch.object(webapp, "_shape_state", return_value={"state": "观察中", "conds": [], "partial": True}):
            return webapp.watchlist_run()

    def quote(self, price, high, last_close=100.0):
        return dict(stamp="20261126102900", qdate="2026-11-26", price=price, pct=round((price / last_close - 1) * 100, 2),
                    high=high, low=price, last_close=last_close, open=last_close, amount_wan=15, vwap=price,
                    turnover=None, name="测试")

    def history(self, last_close=100.0):
        n = 30
        return {"highs": [105.0] * n, "lows": [95.0] * n, "closes": [100.0] * (n - 1) + [last_close], "avg5_vol": 100}

    def test_multiday_drawdown_alerts_even_when_today_is_green(self):
        # 20日高点105, ATR约10%: 阈值X=15%(上限); 现价88 -> 回撤-16.2% 触发第一批; 今日+0%以内
        quotes = {"600001": self.quote(price=100.5, high=101), "600002": self.quote(price=88, high=100.5)}
        quotes["600002"]["pct"] = 0.3
        radar = self.run_radar(quotes, {"600001": self.history(), "600002": self.history()}, {"600001", "600002"})
        by = {it["code"]: it for it in radar["items"]}
        self.assertEqual(by["600001"]["alert"], "")
        self.assertEqual(by["600002"]["alert"], "warn")
        self.assertIn("第一批减仓线", by["600002"]["alert_reason"])
        self.assertEqual((radar["alert_n"], radar["danger_n"]), (1, 0))

    def test_second_batch_is_danger(self):
        quotes = {"600001": self.quote(price=70, high=100.5)}
        quotes["600001"]["pct"] = 0.3
        radar = self.run_radar(quotes, {"600001": self.history()}, {"600001"})
        self.assertEqual(radar["items"][0]["alert"], "danger")
        self.assertEqual(radar["danger_n"], 1)

    def test_stale_focus_quote_is_reported_instead_of_silently_skipped(self):
        radar = self.run_radar({"600001": self.quote(price=100.5, high=101)}, {"600001": self.history()}, {"600001"})
        self.assertEqual(radar["focus_stale"], ["缺行情"])

    def test_missing_history_degrades_but_still_alerts_and_is_flagged(self):
        quotes = {"600001": self.quote(price=94, high=100.5)}
        quotes["600001"]["pct"] = 0.3
        radar = self.run_radar(quotes, {}, {"600001"})
        item = radar["items"][0]
        self.assertEqual(item["alert"], "warn")              # 今日高点回撤-6.5% ≥ 下限5%
        self.assertTrue(item["trail"]["degraded"])
        self.assertIn("日线缺失", item["alert_reason"])
        self.assertEqual(radar["trail_degraded_n"], 1)

    def test_history_not_aligned_with_quote_last_close_is_not_trusted(self):
        # 日线最后收盘50, 报价昨收100(例如除权未复权): 不能用105的"高点"算, 否则会漏掉/误报
        radar = self.run_radar({"600001": self.quote(price=94, high=100.5)}, {"600001": self.history(last_close=50.0)}, {"600001"})
        self.assertTrue(radar["items"][0]["trail"]["degraded"])
        self.assertEqual(radar["items"][0]["trail"]["peak"], 100.5)


if __name__ == "__main__":
    unittest.main()
