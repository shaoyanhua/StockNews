import unittest
from datetime import datetime

import news_factors as nf


NOW = datetime(2026, 12, 11, 10, 35, 30, tzinfo=nf.MARKET_TZ)
CAL = ["2026-12-08", "2026-12-09", "2026-12-10"]


def stock(code, branch="光模块"):
    return dict(code=code, name=code, branch=branch, is_focus=True, quote_current=True,
                quote_time="2026-12-11 10:35:30", pct=1, price=98, high=101, vwap=100,
                chg_1m=-.2, chg_5m=-.9, chg_15m=-1, vol_ratio=.7, rotation=None,
                risk=None, quote_source="测试", minute_source="测试")


def event(time="2026-12-11 10:00:15", status="已核实", scope="科技链"):
    return nf.event_record(["demo", time, status, "利空", scope, "https://example.org/news", "测试"],
                           [("a", "a", "光模块")], NOW)


def panel(items, news, active=None):
    obs = {r["code"]: ("10:35", [100]*61 + [99]*4 + [98], 1) for r in items
           if active is None or r["code"] in active}
    snaps = {r["code"]: dict(dates=CAL, closes=[97, 98, 100]) for r in items}
    return nf.build_panel(items, obs, snaps, CAL, NOW, {"demo": news})


class FactorTests(unittest.TestCase):
    def test_calendar_gaps_and_rotation(self):
        self.assertIsNone(nf.cycle({"dates":CAL[1:], "closes":[98,100]}, CAL))
        snap = dict(dates=CAL+["2026-12-11"], closes=[97,98,100,99])
        self.assertEqual(nf.cycle(snap, snap["dates"])["since"], 2)

    def test_coverage_and_etf_separation(self):
        items = [stock(k) for k in "abcd"] + [stock("e", "ETF")]
        data = panel(items, event(), "abe")
        self.assertEqual((data["chain"]["total"], data["chain"]["covered"]), (4,2))
        self.assertEqual(data["chain"]["phase"], "覆盖不足")
        self.assertEqual(len(data["focus"]), 5)
        self.assertFalse(data["focus"][-1]["events"])
        self.assertFalse(data["focus"][2]["alert"])
        self.assertEqual(panel(items, event(), "abc")["chain"]["phase"], "同步急跌")

    def test_weak_day_and_intraday_bounce_are_distinct(self):
        items = [dict(stock(k), pct=-4, chg_5m=.3) for k in "abc"]
        chain = panel(items, event())["chain"]
        self.assertEqual((chain["mood"], chain["phase"]), ("普跌", "低位回升"))

    def test_news_requires_target_verification_and_reaction(self):
        it = stock("a")
        self.assertFalse(panel([it], event(status="待核实"))["alerts"])
        self.assertFalse(panel([it], event(scope="存储"))["alerts"])
        r = panel([it], event())["focus"][0]
        self.assertEqual(r["outlook"], "利空后走弱")
        self.assertTrue(r["alert"])
        self.assertEqual(r["rhythm"], "连涨后转弱")
        it["vwap"] = 97
        self.assertFalse(panel([it], event())["alerts"])

    def test_overnight_followup_not_mixed_with_intraday(self):
        data = panel([stock("a")], event("2026-12-09 14:00"))
        reaction = data["focus"][0]["events"][0]["reaction"]
        self.assertEqual(reaction["day"], 2)
        self.assertAlmostEqual(reaction["since_close"], 3.06)
        self.assertNotIn("now", reaction)
        self.assertFalse(data["alerts"])
        self.assertFalse(panel([stock("a")], event("2026-12-08 14:00"))["events"])

    def test_lunch_and_no_unfinished_window(self):
        e = dict(published="2026-12-11T11:25:20+08:00")
        r = nf._response(e, "13:11", [100]*31+[101])
        self.assertEqual((r["elapsed"], r["15"], r["now"]), (16,0,1))
        self.assertNotIn("30", r)
        self.assertFalse(nf._response(e, "13:11", [100]*4))
        r = nf._response(dict(published="2026-12-11T12:25:00+08:00"), "13:06", [100]*7)
        self.assertEqual(r["base"], "11:30")
        self.assertIn("5", r)

    def test_no_future_event_and_no_arbitrary_scope(self):
        with self.assertRaises(ValueError):
            event("2026-12-11 10:36")
        with self.assertRaises(ValueError):
            event(scope="未匹配")

    def test_change_excludes_stale_or_other_day(self):
        data = panel([stock("a")], event())
        before = panel([stock("a")], event())
        before["asof"] = "2026-12-11T10:30:00+08:00"
        self.assertIsNone(nf.delta(data, before))
        before["focus"][0].update(quote_time="2026-12-11 10:30:00", pct=2)
        self.assertEqual(nf.delta(data, before)["changes"]["a"]["pct_change_pp"], -1)
        before["asof"] = "2026-12-10T10:30:00+08:00"
        self.assertIsNone(nf.delta(data, before))
