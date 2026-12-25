# -*- coding: utf-8 -*-
"""本地股票监视系统，运行 python webapp.py 后访问 http://127.0.0.1:8688。"""
import json
import math
import os
import socket
import threading
import time
import traceback
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from statistics import median
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from predict_updown import (market_now, monitor_current, quote_stamp, require_history, MARKET_TZ,
                            CACHE, INDUSTRY_HISTORY, tdx_connect, _current_industry,
                            tencent_kline_vol, realtime_quotes,
                            _tencent_kline_bars, S, UA, RemoteDataError)
from announcement_sample import earnings_dates, notice_snapshot
from peer_divergence import PEER_GROUPS, peer_pattern
from radar_forecast import forecast_snapshots
from live_feeds import (minute_series, minute_tail, changes_from_tail, expected_ranges,
                        prior_flows, today_flow_backup, top_divergence, downside_context)
from downside import DownsideMonitor, peer_moves
from downside_model import apply_pool_validation
from news_factors import build_panel

_downside = DownsideMonitor()

PORT = int(os.environ.get("STOCKNEWS_PORT", "8688"))

# 换赛道雷达: 代码, 名称, 赛道分支 (AI硬件产业链观察池)
WATCHLIST = [
    ("300308", "中际旭创", "光模块"), ("300502", "新易盛", "光模块"),
    ("300394", "天孚通信", "光模块"),
    ("002463", "沪电股份", "PCB/CCL"), ("002916", "深南电路", "PCB/CCL"),
    ("600183", "生益科技", "PCB/CCL"), ("300476", "胜宏科技", "PCB/CCL"),
    ("301217", "铜冠铜箔", "PCB/CCL"),
    ("601138", "工业富联", "服务器/ODM"), ("002384", "东山精密", "精密制造"),
    ("688256", "寒武纪", "算力芯片"), ("688041", "海光信息", "算力芯片"),
    ("688008", "澜起科技", "存储接口"), ("603986", "兆易创新", "存储"),
    ("001309", "德明利", "存储"), ("301308", "江波龙", "存储"),
    ("002371", "北方华创", "半导体设备"), ("300604", "长川科技", "半导体设备"),
    ("688120", "华海清科", "半导体设备"), ("600584", "长电科技", "封测"),
    ("002156", "通富微电", "封测"), ("600206", "有研新材", "半导体材料"),
    ("688146", "中船特气", "半导体材料"), ("688432", "有研硅", "半导体材料"),
    ("600176", "中国巨石", "玻纤材料"),
    ("000636", "风华高科", "被动元件"),
    ("002428", "云南锗业", "稀有金属"), ("000657", "中钨高新", "稀有金属"),
    ("000725", "京东方A", "面板"),
    ("688143", "长盈通", "特种光纤"), ("603259", "药明康德", "医药/CXO"),
    ("300475", "香农芯创", "存储"), ("600487", "亨通光电", "光纤光缆"),
    ("603083", "剑桥科技", "光模块"), ("688655", "迅捷兴", "PCB/CCL"),
    ("688836", "宇树科技", "人形机器人"),
    ("688825", "长鑫科技", "存储"), ("688629", "华丰科技", "连接器"),
    ("688820", "盛合晶微", "封测"),
    ("688498", "源杰科技", "光芯片"), ("002475", "立讯精密", "精密制造"),
    ("688072", "拓荆科技", "半导体设备"), ("688012", "中微公司", "半导体设备"),
    ("603893", "瑞芯微", "算力芯片"), ("603119", "浙江荣泰", "绝缘材料"),
    ("688322", "奥比中光-W", "3D视觉"), ("600721", "百花医药", "医药/CXO"),
    # ETF: 价格3位小数, 东财个股资金流多半缺失(显示"资金数据缺"), 评分按缺失口径计
    ("588200", "科创芯片ETF嘉实", "ETF"), ("560780", "半导体设备ETF广发", "ETF"),
    ("515050", "通信ETF华夏", "ETF"), ("159530", "机器人ETF易方达", "ETF"),
    # ── 红利/防御 风向标(非交易标的) ──
    # 作用: 避险资金的去处。成长杀跌的同时红利吸金 = 资金在撤离风险资产,
    # 是"有重大利空"的经典特征。这几只不进强势榜(不是可切入方向), 只用来判断市场状态。
    #
    # 成分由 research_defensive_basket.py 实测选出(近250日中创业板跌≥3%的18天):
    # 只保留"逆势胜率≥60% 且 大跌日自身仍上涨"的, 每行业取最优。被实测淘汰的:
    #   保险(平安50%/太保50%/人寿61%但大跌日均为负, 与创业板相关系数为正 +0.13~+0.20
    #        —— 险资持有大量权益, 市场跌它自己也跌, 放进来会稀释信号)
    #   红利ETF 510880(胜率仅50% —— 上证红利指数混入钢铁/地产等周期股, 大跌时跟跌)
    #   中国移动(56%, 明显弱于中国电信67%)
    ("601939", "建设银行", "红利/防御"),   # 胜率83% 大跌日+1.19%
    ("601288", "农业银行", "红利/防御"),   # 胜率78% 大跌日+1.52%
    ("601088", "中国神华", "红利/防御"),   # 煤炭 72% +1.10%
    ("600900", "长江电力", "红利/防御"),   # 电力 72% +0.73%
    ("601919", "中远海控", "红利/防御"),   # 运输 67% +0.54%
    ("601728", "中国电信", "红利/防御"),   # 运营商 67% +0.71%
    ("601857", "中国石油", "红利/防御"),   # 石油 61% +1.01%
    # ── 大盘风向参考(非交易标的) ──
    # 保险不进红利/防御篮子(见上: 险资重仓权益, 大盘大跌时自己也跌, 会稀释避险信号),
    # 但保险股常被当作大盘/情绪的风向标, 单列一只龙头做观察参考。
    ("601318", "中国平安", "保险/大盘参考"),
]

# 风向标标的: 计入赛道统计与避险信号, 但排除出"当前强势"(它们不是可切入方向)
DEFENSIVE = {"601939", "601288", "601088", "600900", "601919", "601728", "601857"}
# 大盘风向参考: 不进强势榜, 也不计入成长/防御的风格对比
REFERENCE = {"601318"}

# 重点监视对象: 持仓/待买核心票, 跌幅达阈值立即告警
# "当前监视"筛选页: 你此刻盯着的几只(顺序即页面顺序)。改这里即可增删, 必须都在 WATCHLIST 里。
CURRENT_WATCH = ("300502", "300308", "300394", "688820", "600183", "300475")   # 新易盛/中际旭创/天孚通信/盛合晶微/生益科技/香农芯创

FOCUS = {"600183", "600176", "002916", "603986",
         "688256", "600206", "002384", "301217",
         "300394", "300502", "688825", "688820", "300475"}
FOCUS.update(code for code, _, branch in WATCHLIST if branch == "ETF")

MARKET_INDEX = "sh000300"
_PEER_CALENDAR = MARKET_INDEX
_wl_history = {}  # 记录每日行业表的刷新时间，失败后限频重试

# 普通监视栏的分类(每只票只归一类, 顺序即页面展示顺序)。WATCHLIST 的"赛道分支"是更细的
# 产业链位置, 用于赛道轮动统计; 这里是看盘时的筛选视角。新增观察池股票必须在此归类
# (test_webapp_reliability 校验每只恰好归一类)。
CATEGORIES = OrderedDict([
    ("ETF", ["588200", "560780", "515050", "159530"]),
    ("半导体和芯片", ["603986", "688008", "001309", "301308", "300475", "600584", "002156", "688820"]),
    ("光通信", ["300308", "300502", "300394", "603083", "600487", "688143"]),
    ("元件材料半导体设备", [
        "002463", "002916", "600183", "300476", "301217", "688655",   # PCB/CCL
        "002384", "000636", "000725", "688629",                      # 精密制造/被动元件/面板/连接器
        "600206", "688146", "688432", "600176", "002428", "000657",  # 材料/玻纤/稀有金属
        "002371", "300604", "688120", "688072", "688012",            # 半导体设备
        "002475", "603119"]),                                        # 精密制造/绝缘材料
    ("机器人", ["688836"]),
    ("国产替代", ["688256", "688041", "688825", "688498", "603893", "688322"]),
    ("银行红利防御", ["601939", "601288", "601088", "600900", "601919", "601728", "601857"]),
    ("大盘参考", ["601318"]),                                         # 中国平安(保险风向标)
    ("其他", ["601138", "603259", "600721"]),                        # 服务器/医药
])
CATEGORY_OF = {code: cat for cat, codes in CATEGORIES.items() for code in codes}

# 告警阈值(当日涨跌幅, 单位%)
ALERT_WARN = -3.0        # 警戒
ALERT_DANGER = -5.0      # 严重
# 多日移动止盈: 现价自近 TRAIL_DAYS 个交易日(含今日)最高价的回撤, 与按个股波动定的阈值 X 比较。
# 7/31 中船特气从+9%砸到-14%, 当日跌幅告警在前半段完全不响, 回撤告警能更早触发。
# 固定5%对高波动成长股太紧(日波动4~5%, 97%的持仓40日内都会触发, 之后91%又涨回卖价上方),
# 所以 X = 2×ATR14(占收盘价%), 限制在 [TRAIL_MIN, TRAIL_MAX]; 回撤≥X 第一批减仓, ≥2X 第二批。
# 上限取10%而不是15%: 近期波动极大(ETF日波动也有5~6%), 3×ATR 几乎全部顶在15%、第二批要30%才响, 太迟。
# 是否按牛熊切换档位, 在 research_stop_regime.py 里测过: 大盘信号(沪深300年线/MA60、创业板MA60、池内广度)
# 要么滞后到下跌结束(年线9月才转熊, 个股6月底已见顶), 要么牛市里频繁误触发、少赚近一半, 没有稳定改善,
# 因此不切换, 全程用同一档。该档(2×ATR, 5~10%, 第二批2X)在含牛熊的完整周期里收益与"不止损"相当、
# 最大回撤约为其1/3(样本仅一轮牛熊, 牛市段比3×ATR档少赚约14个点)。
# 回测与取舍见 research_trailing_stop.py / research_random_portfolio.py / research_stop_regime.py。
TRAIL_DAYS = 20
TRAIL_ATR_MULT = 2.0
TRAIL_MIN, TRAIL_MAX = 5.0, 10.0
TRAIL_SECOND = 2.0                  # 第二批减仓线 = TRAIL_SECOND × X
TRAIL_ATR_DAYS = 14

_wl_lock = threading.Lock()        # 守护雷达的采样状态和共享缓存
_wl_trend_cache = {}               # code -> (ts, trend_dict) 日线趋势判断, 10分钟缓存(日线口径变化慢)
_wl_day = {}                       # code -> 当日累计状态(资金峰值/首个VWAP/破线计数), 跨日自动重置
_WL_TREND_TTL = 600                # 趋势快照缓存有效期(秒)


def _em_batch_quote(codes):
    """东财批量资金流(单请求覆盖全池, 尽力而为)。返回 {code: {...}}，任一字段缺失记为None。
    仅用作主力资金增强信号；价格/涨幅一律以 realtime_quotes 为准(见 watchlist_run)。"""
    # 与 predict_updown.prefix 保持一致: 6/9/5(沪市ETF)开头为沪市
    secids = ",".join(f"{1 if c.startswith(('6', '9', '5')) else 0}.{c}" for c in codes)
    r = S.get("https://push2.eastmoney.com/api/qt/ulist.np/get", params={
        "fltt": "2",
        "fields": "f12,f13,f14,f2,f3,f8,f9,f23,f20,f62,f184,f66,f124",
        "secids": secids,
    }, headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"}, timeout=8)
    r.raise_for_status()
    out = {}
    for row in (r.json().get("data") or {}).get("diff") or []:
        code = row.get("f12")
        if not code or not row.get("f124"):
            continue

        def g(k, fields=row):
            try:
                v = float(fields[k])
                return v if math.isfinite(v) else None
            except (KeyError, TypeError, ValueError):
                return None

        try:
            stamp = datetime.fromtimestamp(float(row["f124"]), MARKET_TZ)
        except (ValueError, TypeError, OSError, OverflowError):
            continue

        mcap = g("f20")
        main_net = g("f62")
        super_net = g("f66")
        out[code] = {
            "stamp": stamp,
            "name": row.get("f14"), "price": g("f2"), "pct": g("f3"), "turnover": g("f8"),
            "pe": g("f9"), "pb": g("f23"),
            "mcap_yi": round(mcap / 1e8, 1) if mcap is not None else None,
            "main_net_yi": main_net / 1e8 if main_net is not None else None,
            "super_net_yi": round(super_net / 1e8, 2) if super_net is not None else None,
            "main_pct": g("f184"),
        }
    return out


_EM_TTL = 30            # 东财资金流缓存(秒): 页面3秒轮询, 但资金流只需30秒级刷新, 且避免触发风控
_EM_STALE_MAX = 300     # 东财连续失败时, 旧数据最多沿用的秒数
_wl_em = {"ts": 0.0, "ok_ts": 0.0, "data": {}}


_wl_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="stocknews-radar")
_wl_pending = set()
_earnings_cache = {}


def _attach_earnings(items):
    """日期接口独立刷新，不占用行情轮询时间。各榜单引用同一批股票对象。"""
    today = market_now().date()
    codes = tuple(sorted(it["code"] for it in items if it["branch"] != "ETF"))
    if not codes:
        return
    now = time.monotonic()
    with _wl_lock:
        for kind in ("forecast", "appointment"):
            cache = _earnings_cache.get(kind)
            if not cache or cache["key"] != (today, codes):
                cache = _earnings_cache[kind] = dict(key=(today, codes), due=0, status="loading", dates={})
            future = cache.get("future")
            if future and future.done():
                cache["future"] = None
                try:
                    cache.update(dates=future.result(), status="ok", due=now + 600)
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    cache.update(dates={}, status="error", due=now + 60)
            if not cache.get("future") and now >= cache["due"]:
                cache["future"] = _wl_pool.submit(earnings_dates, codes, today, kind)
            for it in items:
                if it["branch"] != "ETF":
                    it[kind + "_date"] = cache["dates"].get(it["code"]) if cache["status"] == "ok" else cache["status"]


def _refresh_flows(codes):
    data = {}
    try:
        data = _em_batch_quote(codes)
    except (OSError, ValueError, TypeError, KeyError):
        pass
    finally:
        with _wl_lock:
            if data:
                _wl_em["data"], _wl_em["ok_ts"] = data, time.time()
            _wl_em["ts"] = time.time()
            _wl_em["pending"] = False


def _em_cached(codes):
    """直接返回有效缓存；后台刷新不占用报价响应时间。"""
    now = time.time()
    with _wl_lock:
        if not _wl_em.get("pending") and now - _wl_em["ts"] >= _EM_TTL:
            _wl_em["pending"] = True
            _wl_pool.submit(_refresh_flows, codes)
        return _wl_em["data"] if now - _wl_em["ok_ts"] < _EM_STALE_MAX else {}


_TREND_NA = {"above_ma20": None, "above_ma60": None, "ma20_rising": None,
             "ret20_pct": None, "ret5_pct": None, "ext_from_high20_pct": None,
             "avg5_vol": None}


def _trend_features(cl):
    """从前复权收盘价序列(升序, 末位=评估日)算日线趋势特征。
    纯函数, 无IO无缓存 —— 回测通过传入历史切片复用同一套口径, 避免与线上实现漂移。"""
    ma = {n: math.fsum(cl[-n:]) / n if len(cl) >= n else None for n in (5, 10, 20, 60)}
    alignment = "均线交错"
    if ma[20] is None:
        alignment = "均线样本不足"
    elif ma[5] > ma[10] > ma[20]:
        alignment = "均线多头"
    elif ma[5] < ma[10] < ma[20]:
        alignment = "均线空头"
    if len(cl) < 25:
        return dict(_TREND_NA, ma=ma, alignment=alignment)
    price = cl[-1]
    ma20 = ma[20]
    ma20_5ago = math.fsum(cl[-25:-5]) / 20
    ma60 = ma[60]
    ret20 = price / cl[-21] - 1 if len(cl) >= 21 else None
    ret5 = price / cl[-6] - 1 if len(cl) >= 6 else None
    ext20 = price / max(cl[-20:]) - 1
    return {
        "ma": ma, "alignment": alignment, "ma20_falling": ma20 < ma20_5ago,
        "above_ma20": bool(price > ma20),
        "above_ma60": ma20 > ma60 if ma60 is not None else None,
        "ma20_rising": bool(ma20 > ma20_5ago),
        "ret20_pct": round(ret20 * 100, 1) if ret20 is not None else None,
        "ret5_pct": round(ret5 * 100, 1) if ret5 is not None else None,
        "ext_from_high20_pct": round(ext20 * 100, 1),
    }


def _refresh_trend(code, day):
    """取上一交易日及之前的日线素材，供后续轮询与实时价格合并。"""
    result = {"closes": [], "avg5_vol": None}
    try:
        raw = _tencent_kline_bars(code, n=70, fq="" if code == MARKET_INDEX else "qfq")
        bars = [(b[0], float(b[2])) for b in raw]
        require_history(dict(bars), day)
        result["dates"] = [d for d, _ in bars if d < day]
        result["closes"] = [c for d, c in bars if d < day]
        # 日线最高/最低价(与 closes 对齐), 供移动止盈估算近期高点与ATR
        result["highs"] = [float(b[3]) for b in raw if b[0] < day]
        result["lows"] = [float(b[4]) for b in raw if b[0] < day]
        result["previous_session"] = max(d for d, _ in bars if d < day)
        try:
            # 前5个完整交易日均量(手) —— 用于盘中算同时段量比
            vd = ({b[0]: float(b[5]) for b in raw} if code == MARKET_INDEX
                  else tencent_kline_vol(code, n=12))
            require_history(vd, day)
            v5 = [v for d, v in sorted(vd.items()) if d < day][-5:]
            result["avg5_vol"] = sum(v5) / 5 if len(v5) == 5 and min(v5) > 0 else None
        except Exception:
            pass
    except Exception:
        pass
    finally:
        with _wl_lock:
            previous = _wl_trend_cache.get(code)
            if previous and previous[2] == day and previous[1].get("closes"):
                # 前序完整交易日不会因本轮网络故障而改变。保留同一天已验证的历史。
                if not result["closes"]:
                    result = previous[1]
                elif result["avg5_vol"] is None:
                    result["avg5_vol"] = previous[1].get("avg5_vol")
            if not previous or previous[2] <= day:
                _wl_trend_cache[code] = (time.time(), result, day)
            _wl_pending.discard((day, code))


def _refresh_peer_industry(day):
    api = None
    try:
        api = tdx_connect()
        _current_industry(api)
    except (OSError, RuntimeError, RemoteDataError, ValueError):
        pass
    finally:
        with _wl_lock:
            _wl_history[day] = time.time()
            _wl_pending.discard((day, "industry"))
        if api is not None:
            api.disconnect()


@lru_cache(maxsize=4)
def _industry_codes(path, modified):
    result = {}
    for line in path.read_text(encoding="gbk", errors="ignore").splitlines():
        fields = line.split("|")
        if len(fields) >= 3 and fields[2].startswith("T"):
            result[fields[1]] = fields[2][:5]
    return result


def _peer_strength(watchlist, quotes, snaps, day):
    """只用当时已经归档的行业成员及同一交易日起点，剔除自身和 ETF。"""
    observed, industries = None, {}
    try:
        paths = [p for root in (INDUSTRY_HISTORY, Path(CACHE) / "industry")
                 for p in root.glob("????-??-??.cfg") if p.stem <= day]
        if paths:
            path = max(paths, key=lambda p: p.stem)
            industries = _industry_codes(path, path.stat().st_mtime_ns)
            observed = path.stem
    except OSError:
        pass
    calendar = snaps.get(_PEER_CALENDAR, {}).get("dates", [])
    result = {}
    for code, _, branch in watchlist:
        if branch == "ETF":
            continue
        quote, snap = quotes.get(code, {}), snaps.get(code, {})
        aligned = (quote.get("qdate") == day and (quote.get("price") or 0) > 0
                   and (quote.get("last_close") or 0) > 0)
        prices = dict(zip(snap.get("dates", []), snap.get("closes", [])))
        windows = {}
        for n in (5, 20):
            start = calendar[-n] if len(calendar) >= n else None
            ret = None
            if aligned and start and prices.get(start) and prices.get(calendar[-1]):
                ratio = prices[calendar[-1]] / prices[start] * quote["price"] / quote["last_close"]
                ret = round((ratio-1)*100, 2)
            windows[str(n)] = dict(start_date=start, return_pct=ret, peer_n=0, median_pct=None, excess_pp=None)
        result[code] = dict(industry=industries.get(code), membership_date=observed,
                            end_date=day if aligned else None, windows=windows, peer_total=0)
    for code, entry in result.items():
        if not entry["industry"]:
            continue
        peers = [p for c, p in result.items() if code != c and entry["industry"] == p["industry"]]
        entry["peer_total"] = len(peers)
        for n, window in entry["windows"].items():
            valid = [p["windows"][n]["return_pct"] for p in peers if p["windows"][n]["return_pct"] is not None]
            window["peer_n"] = len(valid)
            if valid:
                window["median_pct"] = round(median(valid), 2)
                if window["return_pct"] is not None:
                    window["excess_pp"] = round(window["return_pct"] - median(valid), 2)
    return result


def _trend_snapshots(codes, day):
    snapshots = {}
    now = time.time()
    with _wl_lock:
        for code in codes:
            cached = _wl_trend_cache.get(code)
            if cached and cached[2] == day:
                snapshots[code] = result = cached[1]
                ttl = _WL_TREND_TTL if result["closes"] and result["avg5_vol"] is not None else 30
                if now - cached[0] < ttl:
                    continue
            key = (day, code)
            if key not in _wl_pending:
                _wl_pending.add(key)
                _wl_pool.submit(_refresh_trend, code, day)
        if (_PEER_CALENDAR in codes and (day, "industry") not in _wl_pending
                and now - _wl_history.get(day, 0) > 1800
                and not (Path(CACHE) / "industry" / f"{day}.cfg").exists()):
            _wl_pending.add((day, "industry"))
            _wl_pool.submit(_refresh_peer_industry, day)
    return snapshots


def _classify_wave(trend, pct):
    """结合日线特征 + 今日实时涨幅, 判定主升浪。
    两条独立通路(任一满足即算主升浪):
      ① 建制型上升趋势: 站稳MA20/60, MA20已上行, 20日涨幅>12% — 适合慢牛/已确立的趋势
      ② V型暴力反弹: 5日涨幅>20%且今日仍在涨(>3%), 站稳MA20 — 不要求MA20已转向。
         股灾后大反攻期间MA20仍被崩盘那几天的低值拖累下行，若死守①会系统性错杀正在
         反攻的龙头(20日均线滞后于V型底几乎是必然, 不是①的判定失灵)。
    """
    above20, rising = trend.get("above_ma20"), trend.get("ma20_rising")
    if above20 is None:
        return "数据不足", False
    above60 = trend.get("above_ma60")
    ret20, ret5 = trend.get("ret20_pct"), trend.get("ret5_pct")
    established = bool(above20 and above60 and rising and ret20 is not None and ret20 > 12)
    breakout = bool(above20 and ret5 is not None and ret5 > 20 and pct is not None and pct > 3)
    if established or breakout:
        return "主升浪", True
    if above20 and rising:
        return "上升趋势", False
    if above20:
        return "弱势反弹", False
    return "调整/破位", False


def _momentum(changes):
    """近1/5/15个交易分钟的价格变化(来自逐分钟走势, 见 live_feeds.minute_changes) + 涨速档位。"""
    d5 = changes.get("chg_5m")
    if d5 is None:
        speed_label = "采样中"
    elif d5 >= 1.0:
        speed_label = "快速上涨"
    elif d5 >= 0.2:
        speed_label = "温和走强"
    elif d5 > -0.2:
        speed_label = "走平"
    elif d5 > -1.0:
        speed_label = "转弱"
    else:
        speed_label = "快速下跌"
    return dict(changes, speed_label=speed_label)


def _score_stock(pct, trend, mom, main_pct):
    """透明打分(条件+分值, 与共振评分同一套设计语言), 满分10分。"""
    conds = []

    def add(name, pts, met):
        conds.append({"name": name, "pts": pts, "met": met})

    # 趋势档位互斥计分: 直接取 _classify_wave 的最终档位, 避免V型反弹股(MA20尚未转向)
    # 同时命中"主升浪"与"弱势反弹"而重复加分。
    label = trend.get("label")
    add("主升浪(建制上升趋势 或 V型暴力反弹)", 3.5, None if label in (None, "数据不足") else label == "主升浪")
    add("上升趋势(站稳MA20且MA20上行, 未到主升浪强度)", 2.0, None if label in (None, "数据不足") else label == "上升趋势")
    add("弱势反弹(站稳MA20但MA20走平/下行)", 0.8, None if label in (None, "数据不足") else label == "弱势反弹")

    mp = main_pct
    add("主力净占比≥5%(大资金明显流入)", 3.0, None if mp is None else mp >= 5)
    add("主力净占比1~5%(资金温和流入)", 1.6, None if mp is None else 1 <= mp < 5)
    add("主力净占比<-1%(资金明显流出)", -1.5, None if mp is None else mp < -1)

    add("今日涨幅≥7%", 2.0, None if pct is None else pct >= 7)
    add("今日涨幅3~7%", 1.3, None if pct is None else 3 <= pct < 7)
    add("今日涨幅0~3%", 0.6, None if pct is None else 0 <= pct < 3)
    add("今日下跌", -1.2, None if pct is None else pct < 0)

    d5 = mom.get("chg_5m")
    add("快速上涨(近5分钟再涨≥1%)", 1.5, None if d5 is None else d5 >= 1.0)
    add("涨速走强(近5分钟+0.2~1%)", 0.8, None if d5 is None else 0.2 <= d5 < 1.0)
    add("涨速转弱(近5分钟-1~-0.2%)", -1.0, None if d5 is None else -1.0 < d5 <= -0.2)
    add("快速下跌(近5分钟≤-1%)", -1.8, None if d5 is None else d5 <= -1.0)

    raw = sum(c["pts"] for c in conds if c["met"])
    return max(0.0, min(10.0, round(raw, 1))), conds


def _minutes_traded(hm):
    """当日已交易分钟数(9:30-11:30 + 13:00-15:00 共240分钟)。"""
    t = int(hm[:2]) * 60 + int(hm[3:])
    if t <= 9 * 60 + 30:
        return 0
    if t <= 11 * 60 + 30:
        return t - (9 * 60 + 30)
    if t <= 13 * 60:
        return 120
    if t <= 15 * 60:
        return 120 + (t - 13 * 60)
    return 240


def _volume_ratio(lots, avg5_vol, hm):
    mins = _minutes_traded(hm)
    if lots is None or lots <= 0 or not avg5_vol or mins < 5:
        return None
    return lots / (avg5_vol * mins / 240)


def _market_assessment(q, history, today):
    """沪深300作为大盘代理。当天的指数只进入日线窗口一次。"""
    stamp = quote_stamp(q.get("stamp"))
    result = {"date": today, "trend": "待判断", "phase": "待判断", "pct": None,
              "quote_time": None, "ma20": None, "ma60": None, "vol_ratio": None,
              "reason": "等待当日沪深300行情"}
    if not stamp or stamp.strftime("%H:%M") < "09:30":
        return result
    px, pct = q["price"], q["pct"]
    features = _trend_features(history.get("closes", []) + [px])
    ma = features["ma"]
    hm = stamp.strftime("%H:%M")
    ratio = _volume_ratio(q.get("vol"), history.get("avg5_vol"), hm)
    result.update(price=px, pct=pct, quote_time=stamp.strftime("%Y-%m-%d %H:%M:%S"),
                  ma20=ma[20], ma60=ma[60], vol_ratio=ratio)
    if ma[60] is not None:
        if px > ma[20] > ma[60] and features["ma20_rising"]:
            result["trend"] = "偏牛"
        elif px < ma[20] < ma[60] and features["ma20_falling"]:
            result["trend"] = "偏熊"
        else:
            result["trend"] = "震荡"
    if pct <= -3:
        result.update(phase="暴跌", reason="沪深300当日跌幅达到3%")
    elif ma[60] is None:
        result["reason"] = "等待满60个交易日的指数日线"
    elif (_minutes_traded(hm) >= 30 and result["trend"] == "偏牛"
          and -2 < pct < 0 and ratio is not None and ratio < 0.8):
        result.update(phase="疑似良性洗盘", reason="趋势偏牛，指数守住20日线，缩量回调不足2%")
    elif (result["trend"] == "偏牛" and features["alignment"] == "均线多头"
          and pct >= 1 and ratio is not None and ratio >= 1.2):
        result.update(phase="疑似主升浪", reason="短中期均线多头排列，指数上涨至少1%，量比达到1.2")
    elif pct <= -0.5:
        result.update(phase="回调待确认", reason="指数回落，洗盘形态尚待确认")
    elif pct >= 0.5:
        result.update(phase="上涨观察", reason="指数上涨，主升浪条件尚未齐备")
    else:
        result.update(phase="窄幅震荡", reason="指数涨跌幅在±0.5%以内")
    return result


def _tape_reading(vol, turnover, trend, pct):
    """量价、换手和均线合看，独立于经过回测的既有评分。"""
    if vol["ratio"] is None or turnover is None or trend["ma"][20] is None or pct is None:
        return "综合依据不足"
    if turnover >= 5 and vol["tier"] == "high":
        if vol["warn"] or pct <= 0:
            return "放量高换手，留意抛压"
        return "放量高换手，多头活跃" if trend["alignment"] == "均线多头" else "放量高换手，均线尚有分歧"
    if pct > 0 and vol["tier"] == "high" and trend["alignment"] == "均线多头":
        return "量价配合，多头排列"
    if pct < 0 and vol["tier"] == "low" and trend.get("above_ma20"):
        return "缩量回踩，仍在20日线上"
    if pct < 0 and trend["alignment"] == "均线空头":
        return "均线空头，放量走弱" if vol["tier"] == "high" else "均线空头，价格承压"
    return vol["label"] + " · " + trend["alignment"]


def _volume_state(q, avg5_vol, pct, now_hm, dist_high20):
    """量能四象限(仅标注, 不计入评分)。

    为什么不计分: 三轮实证都判定不稳健 ——
      第一轮 低涨幅子样本 量比IC=-0.005, 前后两段符号相反(-0.080/+0.056)
      第二轮 强势票样本   IC=+0.036, 同号但过小
      第三轮 量×方向2x2   四格次日超额全在+0.04%~+0.17%, 胜率全是53~54%,
                         "放量上涨"(+0.10%)甚至不如"缩量上涨"(+0.17%)
    唯一有稳健数据支撑的是减分项「高位放量滞涨」(超额-0.33%, 胜率46%, 前后同号),
    故单独作为 warn 返回。

    量比口径: 同时段量比 = 当前累计量 /(前5日均量/240 × 已交易分钟数)。
    直接拿盘中累计量比全天均量会系统性偏小, 必须按已交易时长折算。
    成交量由 成交额/均价 反推(手), 以绕开腾讯v[6]在科创板是"股"、主板是"手"的单位坑。
    """
    amt_wan, vwap = q.get("amount_wan"), q.get("vwap")
    lots = amt_wan * 100 / vwap if amt_wan and vwap else None
    ratio = _volume_ratio(lots, avg5_vol, now_hm)
    if ratio is None:
        return {"lots": lots, "ratio": None, "label": "量能数据不足", "tier": "", "warn": ""}

    if ratio >= 1.5:
        tier, tname = "high", "放量"
    elif ratio < 0.8:
        tier, tname = "low", "缩量"
    else:
        tier, tname = "mid", "平量"
    direction = "上涨" if (pct or 0) > 0 else ("下跌" if (pct or 0) < 0 else "平盘")
    warn = ""
    if (tier == "high" and dist_high20 is not None and dist_high20 > -3
            and pct is not None and pct < 2):
        # 回测口径是「距高点>-3% 且 量比≥1.5 且 涨幅<2%」(含下跌), 条件不动;
        # 仅按实际涨跌调整措辞 —— 跌着还叫"滞涨"是自相矛盾的。
        warn = ("高位放量滞涨(疑派发)" if pct >= 0
                else "高位放量下跌(疑派发)")
    return {"lots": lots, "ratio": round(ratio, 2), "label": f"{tname}{direction}",
            "tier": tier, "warn": warn}


def _shape_state(code, q, main_pct, now_hm):
    """日内形态判别 -> 【突破冲高成功】/【继续强势】/【危险：回落走弱】

    依据来自两个真实案例的对照(中际旭创2026-08-04 全项成立 vs 寒武纪2026-08-13 全项失败):
      ① 现价在当日振幅的分位 ≥70%      (收在高位=买盘主导)
      ② 站上分时均价线 且 未持续破线    (破线后30分钟收不回=派发确认)
      ③ 分时均价线较当日首次观测抬升
      ④ 主力资金占比未从峰值大幅衰减    (看衰减速度, 不看绝对值)
      ⑤ 距日内高点回撤 <3%

    重要局限(已在返回值中标注):
      - 开盘15分钟内 VWAP≈现价, 各项不稳定 -> 09:45 前返回"观察中"
      - ④依赖服务端当日累计的资金峰值; 若服务是盘中才启动, 峰值不可靠 -> 标注数据不全
    """
    px, hi, lo, vwap = q.get("price"), q.get("high"), q.get("low"), q.get("vwap")
    if not (px and hi and lo and vwap):
        return {"state": "数据不足", "n": None, "conds": [], "partial": True}

    today = market_now().strftime("%Y-%m-%d")
    with _wl_lock:
        d = _wl_day.get(code)
        if not d or d["date"] != today or now_hm < d["last_seen"]:
            newer_sample = d and d["date"] == today and now_hm < d["last_seen"]
            d = {"date": today, "peak_main": None, "vwap_first": vwap,
                 "below_since": None, "cross_observed": False, "first_seen": now_hm,
                 "last_seen": now_hm, "first_flow": None}
            if not newer_sample:
                _wl_day[code] = d
            adjacent = False
        else:
            adjacent = _minutes_traded(now_hm) - _minutes_traded(d["last_seen"]) <= 3
        d["last_seen"] = now_hm
        if main_pct is not None:
            d["first_flow"] = d["first_flow"] or now_hm
            d["peak_main"] = main_pct if d["peak_main"] is None else max(d["peak_main"], main_pct)
        if px < vwap:
            if not adjacent or d["below_since"] is None:
                d["cross_observed"] = adjacent and d["below_since"] is None
                d["below_since"] = now_hm
        else:
            d["below_since"] = None
        snap = dict(d)

    if now_hm < "09:45":
        return {"state": "观察中", "n": None, "conds": [],
                "note": "开盘15分钟内均价线未成形", "partial": True}

    amp = hi - lo
    pos = ((px - lo) / amp * 100) if amp > 0 else 50.0
    dvw = (px / vwap - 1) * 100
    dhi = (px / hi - 1) * 100
    peak = snap["peak_main"]
    decay_ok = None
    if main_pct is not None:
        if main_pct <= 0:
            decay_ok = False
        elif now_hm > snap["first_flow"]:
            decay_ok = main_pct >= peak * 0.6
    # 破线持续时长 —— 按"交易分钟"算而非墙钟分钟: 11:25破线、13:05复查,
    # 墙钟差100分钟但真实交易只过了10分钟, 旧算法会把午休90分钟计入, 误触发≥60分钟的危险否决
    below_min = None
    if snap["below_since"]:
        below_min = max(0, _minutes_traded(now_hm) - _minutes_traded(snap["below_since"]))

    above_or_recent = True
    vw_txt = f"现价相对分时均价线{dvw:+.2f}%"
    if below_min is not None:
        above_or_recent = False if below_min >= 30 else (True if snap["cross_observed"] else None)
        vw_txt += f"，已连续观测线下{below_min}个交易分钟"
    conds = [
        {"name": f"现价处当日振幅{pos:.0f}%分位(≥70%强)", "met": pos >= 70},
        {"name": vw_txt, "met": above_or_recent},
        # 用开盘价作基准而非"服务首次观测到的均价": 开盘时均价≈开盘价, 均价高于开盘价即说明
        # 均价线已抬升。旧实现在服务盘中/盘后才启动时 vwap_first==vwap, 本条恒为False,
        # 导致晚启动时形态判定系统性偏空。开盘价缺失时才退回首次观测值。
        {"name": "分时均价线高于开盘价(均价线已抬升)",
         "met": vwap > (q.get("open") or snap["vwap_first"])},
        {"name": (f"主力占比{main_pct:+.1f}%，与已观测峰值{peak:+.1f}%比较"
                  if decay_ok is not None else "主力占比缺少可比较的观测"),
         "met": decay_ok},
        {"name": f"距日内高点{dhi:+.2f}%(>-3%)", "met": dhi > -3},
    ]
    n = sum(1 for c in conds if c["met"])
    missing = sum(c["met"] is None for c in conds)

    # 有没有发生过"冲高": 日内最高涨幅 ≥4%
    lc = q.get("last_close")
    surge = bool(lc and (hi / lc - 1) * 100 >= 4.0)

    if n >= 4:
        state = "突破冲高成功" if surge else "继续强势"
    elif missing and n + missing >= 3:
        state = "数据不足"
    elif n <= 2:
        state = "危险：回落走弱"
    else:
        halved = (main_pct is not None and peak is not None and peak > 0
                  and main_pct < peak * 0.5)
        state = "危险：回落走弱" if halved else "多空拉锯"

    # 分时均价线的一票否决权:
    # 它不是普通的1/5票 —— 均价线是当日全部买盘的平均成本, 跌破意味着当日买入者
    # 整体浮亏, 抛压会自我强化。两个对照案例的分水岭正在这里(旭创全天未破 /
    # 寒武纪10:00破后再没收回)。所以按破线时长做封顶降级, 而不是让其余4项把它稀释掉。
    if dvw < 0:
        if below_min is not None and below_min >= 60:
            state = "危险：回落走弱"
        elif below_min is not None and below_min >= 30:
            if state in ("突破冲高成功", "继续强势"):
                state = "多空拉锯"
        elif state == "突破冲高成功":
            state = "继续强势"     # 现价在均价线下方, 不能叫"突破成功"

    partial = bool(missing or snap["first_seen"] > "10:00")
    return {"state": state, "n": n, "available": len(conds) - missing,
            "conds": conds, "pos": round(pos, 0),
            "dvw": round(dvw, 2), "dhi": round(dhi, 2), "surge": surge,
            "peak_main": peak, "below_min": below_min, "partial": partial,
            "note": ("资金峰值不完整(服务启动较晚)" if snap["first_seen"] > "10:00" else "")}


TRAIL_ALIGN_TOL = 0.01      # 日线最后收盘与报价"昨收"允许的相对偏差(除权/过期会超出)


def _trail_stop(highs, lows, closes, live_high, price, last_close=None, params=None):
    """多日移动止盈。返回 {peak, dd, x, level, degraded}: peak=近20日最高价(含今日盘中高点),
    dd=现价较其回撤%, x=第一批减仓线%(2×ATR14, 限 5~10%), level: ''|'warn'(dd≤-x)|'danger'(dd≤-2x)。
    日线不可用、或最后收盘与报价昨收对不上(除权后未复权/数据过期会把高点算错, 引发假告警或漏告警)时,
    退化为只看今日高点、阈值取下限, degraded=True, 保证行情源异常时仍有告警且页面能看出已降级。
    params=(ATR倍数, 下限%, 上限%, 第二批倍数) 可覆盖默认档位(回测与按趋势切换档位用)。"""
    if not price:
        return None
    mult, lo, hi, second = params or (TRAIL_ATR_MULT, TRAIL_MIN, TRAIL_MAX, TRAIL_SECOND)
    usable = bool(highs and lows and closes and len(highs) == len(lows) == len(closes) > TRAIL_ATR_DAYS)
    if usable and last_close:
        usable = abs(closes[-1] / last_close - 1) <= TRAIL_ALIGN_TOL
    history = list(highs[-(TRAIL_DAYS - 1):]) if usable else []
    peak = max(history + [live_high or price, price])
    x = lo
    if usable:
        n = TRAIL_ATR_DAYS
        ranges = [max(highs[k], closes[k - 1]) - min(lows[k], closes[k - 1])
                  for k in range(len(closes) - n, len(closes))]
        x = min(hi, max(lo, mult * math.fsum(ranges) / n / closes[-1] * 100))
    dd = (price / peak - 1) * 100
    level = "danger" if dd <= -second * x else "warn" if dd <= -x else ""
    return {"peak": round(peak, 3), "dd": round(dd, 2), "x": round(x, 1), "second": round(second * x, 1),
            "level": level, "degraded": not usable}


def _alert_of(pct, trail):
    """告警判定。返回 (level, reason) —— level: ''|'warn'|'danger'。
    两类独立触发, 取更严重的一个:
      当日跌幅   pct <= -3% 警戒, <= -5% 严重
      移动止盈   自近20日高点回撤达第一批(X)/第二批(2X)减仓线(即便当日仍为正也告警)
    """
    hits = []
    if pct is not None:
        if pct <= ALERT_DANGER:
            hits.append(("danger", f"当日跌{abs(pct):.1f}%"))
        elif pct <= ALERT_WARN:
            hits.append(("warn", f"当日跌{abs(pct):.1f}%"))
    if trail and trail["level"]:
        danger = trail["level"] == "danger"
        line = trail["x"] * (2 if danger else 1)
        note = "（日线缺失/未对齐，按今日高点、下限阈值估算）" if trail.get("degraded") else ""
        hits.append((trail["level"], f"自{TRAIL_DAYS}日高点回撤{abs(trail['dd']):.1f}%，"
                                     f"达第{'二' if danger else '一'}批减仓线{line:.1f}%{note}"))
    if not hits:
        return "", ""
    if any(h[0] == "danger" for h in hits):
        return "danger", " · ".join(h[1] for h in hits)
    return "warn", " · ".join(h[1] for h in hits)


def _is_strong(score, label, pct, main_pct):
    """强势判定(驱动"醒目列出")。
    刻意不只卡总分线: 东财资金流经常拿不到(TLS指纹风控), 缺失时总分会被系统性压低最多3分,
    单卡分数线会在"资金数据可用/不可用"两种状态下表现不一致, 对换赛道决策是误导。
    所以用"实质条件 + 分数线"双重口径, 缺资金数据时仍能正确识别强势:
      必要条件: 趋势在上升通道(主升浪/上升趋势) 且 今日在涨
      再满足其一: 主升浪 / 分数≥6 / 资金明确流入(≥1%)
    """
    if label not in ("主升浪", "上升趋势"):
        return False
    if pct is None or pct <= 0:
        return False
    return bool(label == "主升浪" or score >= 6.0
                or (main_pct is not None and main_pct >= 1))


def _prior_days(closes, flows):
    """前两个交易日(旧→新)的涨跌幅(前复权收盘价算)与主力净流入(亿, 东财不可达时为 None)。"""
    if len(closes) < 3:
        return None
    pcts = ((closes[-2] / closes[-3] - 1) * 100, (closes[-1] / closes[-2] - 1) * 100)
    return [{"pct": round(pct, 2), "main_yi": main} for pct, main in zip(pcts, flows or (None, None))]


def _rotation_tag(prior, pct, main_pct):
    """前两日主力净流入天数 + 今日是否资金流入且上涨 -> 轮动状态。纯描述, 不是预测:
    research_prior_flow.py 回测, 前2日资金流入天数对当日超额涨幅无预测力(0/1/2天: -0.15/-0.28/+0.03%, 误差±0.2~0.3%)。"""
    if not prior or main_pct is None or pct is None or any(p["main_yi"] is None for p in prior):
        return None
    inflow_days = sum(p["main_yi"] > 0 for p in prior)
    today_in = main_pct > 0 and pct > 0
    if today_in:
        return "延续关注" if inflow_days == 2 else "轮动到"
    return "资金退潮" if inflow_days >= 1 else None


def _monitor_quote_current(stamp, now):
    return monitor_current(stamp, now)


def _trading_stamp(stamp):
    hm = stamp.strftime("%H:%M")
    if hm >= "15:00":
        return stamp.replace(hour=15, minute=0, second=0, microsecond=0)
    if "11:30" <= hm < "13:00":
        return stamp.replace(hour=11, minute=30, second=0, microsecond=0)
    return stamp


def _lone_strengths(current):
    """仅比较同交易日、同一分钟附近的有效成交行情。收盘后统一按15:00对齐。"""
    groups = {}
    for code, _, branch in WATCHLIST:
        group = PEER_GROUPS.get(branch)
        if group:
            groups.setdefault(group, []).append(code)
    observed = {code: _trading_stamp(quote_stamp(q["stamp"])) for code, q in current.items()
                if (q.get("vol") or 0) > 0}
    signals = {}
    for group, members in groups.items():
        for code in members:
            if code not in observed:
                continue
            moves = [current[c].get("pct") if c in observed and
                     abs((observed[c] - observed[code]).total_seconds()) <= 60 else None
                     for c in members if c != code]
            result = peer_pattern(current[code].get("pct"), moves)
            if result and result["kind"] == "lone":
                signals[code] = dict(result, group=group)
    return signals


def _bank_rotation(items):
    """只比较同步报价。农行涨幅较大是观察条件，不推断资金意图。"""
    bank = next((it for it in items if it["code"] == "601288"), None)
    if not bank or not bank["quote_current"] or bank["pct"] is None:
        return None
    stamp = _trading_stamp(datetime.fromisoformat(bank["quote_time"]))
    tech = [it for it in items if it["branch"] in PEER_GROUPS]
    aligned = [it for it in tech if it["quote_current"] and
               abs((_trading_stamp(datetime.fromisoformat(it["quote_time"])) - stamp).total_seconds()) <= 30]

    def compare(field):
        values = [it[field] for it in aligned if it[field] is not None]
        n = len(values)
        move = bank[field]
        row = dict(bank=move, covered=n, signal="", median=None)
        if move is None or n < 2 or n * 4 < len(tech) * 3:
            return row
        up = sum(v > 0 for v in values)
        down = sum(v < 0 for v in values)
        row.update(median=round(median(values), 2), up=up, down=down)
        if move > 0 and down * 5 >= n * 3:
            row["signal"] = "农行涨 · 科技走弱"
        elif move < 0 and up * 5 >= n * 3:
            row["signal"] = "农行跌 · 科技走强"
        return row

    return dict(total=len(tech), time=bank["quote_time"], day=compare("pct"),
                short=compare("chg_5m"), high=bank["pct"] >= 2)


def watchlist_run():
    """换赛道雷达: 观察池全量实时强度快照, 按综合评分降序 + 按赛道聚合。"""
    codes = [c for c, _, _ in WATCHLIST]
    try:
        rt = realtime_quotes([MARKET_INDEX, *codes])
    except (OSError, ValueError, RemoteDataError):
        rt = {}
    if not rt:
        raise RemoteDataError("腾讯及新浪均未返回观察池有效行情")
    now = market_now()
    current = {c: q for c, q in rt.items() if _monitor_quote_current(quote_stamp(q.get("stamp")), now)
               and (q.get("vol", 1) or 0) > 0}
    lone_strengths = _lone_strengths(current)
    flow_quotes = _em_cached(codes)

    today = now.date().isoformat()
    snaps = _trend_snapshots(current, today)
    market = _market_assessment(current.pop(MARKET_INDEX, {}), snaps.get(MARKET_INDEX, {}), today)
    trading = {c: q for c, q in current.items() if (q.get("vol") or 0) > 0}
    forecasts = forecast_snapshots(trading, now)
    flows = {c: f for c, f in flow_quotes.items() if c in current and _monitor_quote_current(f.get("stamp"), now)
             and abs((_trading_stamp(f["stamp"]) - _trading_stamp(quote_stamp(current[c]["stamp"]))).total_seconds()) <= 60}
    observations, sources = {}, {}
    for code, q in trading.items():
        stamp = _trading_stamp(quote_stamp(q["stamp"]))
        if abs((_trading_stamp(now)-stamp).total_seconds()) > 90:
            continue
        hm = stamp.strftime("%H:%M")
        series = minute_series(code)
        sources[code] = (series or {}).get("source")
        observations[code] = (hm, minute_tail(series, q.get("price"), today, hm, window=240), q.get("pct"))
    peers = peer_moves(WATCHLIST, observations)
    strength = _peer_strength(WATCHLIST, current, snaps, today)
    items = []
    for code, name, branch in WATCHLIST:
        original = rt.get(code) or {}
        stamp = quote_stamp(original.get("stamp"))
        q = current.get(code) or {}
        trading_stamp = _trading_stamp(stamp) if q else None
        now_hm = (trading_stamp or now).strftime("%H:%M")
        f = flows.get(code) or {}
        pct = q.get("pct")
        peak = top_divergence(code, today, now_hm) if code in observations else None
        main_pct = f.get("main_pct")
        prices = observations.get(code, (None, [], None))[1][-61:]
        mom = _momentum(changes_from_tail(prices))
        ranges = expected_ranges(code, today, now_hm) if code in observations else None
        context = downside_context(code, today, now_hm, peak) if code in observations else {}
        risk = _downside.assess(code, today, trading_stamp, prices, q.get("vwap"), f,
                                lone_strengths.get(code), peers.get(code, {}), peak, context) if prices else None
        divergence = risk["peak"] if risk else (peak or {}).get("confirmed")
        if not risk and divergence and ("RSI" not in divergence["factors"] and len(divergence["factors"]) < 2
                                        or q["price"] > divergence["second_high"]):
            divergence = None
        sn = snaps.get(code) or {}
        closes = sn.get("closes") or []
        dates = sn.get("dates", [])[-3:]
        calendar = snaps.get(MARKET_INDEX, {}).get("dates", [])[-3:]
        aligned = len(dates) == 3 and (not calendar or dates == calendar)
        prior_flow = prior_flows(code, today, dates[-2:]) if code in trading and aligned else None
        prior = _prior_days(closes, prior_flow["main"] if prior_flow else None) if q and aligned else None
        # 东财当日资金流缺失时的新浪备选(口径不同: 只展示, 不进评分/形态/强势判定)
        alt_flow = today_flow_backup(code, today) if code in trading and main_pct is None else None
        rotation_flow = None
        if prior_flow:
            if prior_flow["source"] == "东财":
                rotation_flow = main_pct
            elif prior_flow["source"] == "新浪" and alt_flow:
                rotation_flow = alt_flow["main_pct"]
        live_px = q.get("price")
        # 与盘中回测同口径: D-1序列 + 当前实时价。
        # 仅当行情确属今天才拼接: 盘前/休市日腾讯返回的"现价"就是昨收, 拼上去会让昨天
        # 在序列里出现两次, MA/5日涨幅/20日高点全部错位一天。
        if live_px and q.get("qdate") == today:
            trend = _trend_features(closes + [live_px])
        else:
            trend = _trend_features(closes)
        trend["avg5_vol"] = sn.get("avg5_vol")
        label, is_main_wave = _classify_wave(trend, pct)
        trend = dict(trend, label=label, is_main_wave=is_main_wave)
        score, conds = _score_stock(pct, trend, mom, main_pct)
        if main_pct is None:
            flow_label = "资金数据缺"
        elif main_pct >= 5:
            flow_label = "大幅流入"
        elif main_pct >= 1:
            flow_label = "温和流入"
        elif -1 < main_pct < 1:
            flow_label = "小幅流入" if main_pct > 0 else "小幅流出" if main_pct < 0 else "持平"
        else:
            flow_label = "流出"

        # 冲高回落: 现价相对日内最高价的回撤(告警只对重点监视对象生效)
        px = q.get("price")
        trail = _trail_stop(sn.get("highs"), sn.get("lows"), closes, q.get("high"), px, q.get("last_close"))
        drawdown = trail["dd"] if trail else None
        shape = _shape_state(code, q, main_pct, now_hm)
        vol = _volume_state(q, trend.get("avg5_vol"), pct, now_hm,
                            trend.get("ext_from_high20_pct"))
        turnover = q.get("turnover")
        if turnover is None:
            turnover = f.get("turnover")
        if turnover is not None and turnover < 0:
            turnover = None
        if code in FOCUS:
            alert, alert_reason = _alert_of(pct, trail)
            # 形态判定为走弱时也升级告警: 它比"当日跌3%"更早(寒武纪10:00破线时
            # 还涨着+3.58%, 当日跌幅告警要到收盘才响)
            if shape["state"].startswith("危险"):
                if not alert:
                    alert, alert_reason = "warn", "形态转弱(破均价线/资金衰减)"
                elif alert == "warn":
                    alert = "danger"
                    alert_reason += " · 形态转弱"
            if risk and risk["level"] == 3:
                reason = "、".join(s["name"] for s in risk["signals"] if s["level"] >= 2)
                alert_reason = " · ".join(filter(None, (alert_reason, reason)))
                alert = "danger"
        else:
            alert, alert_reason = "", ""

        items.append({
            "code": code, "name": q.get("name") or name, "branch": branch,
            "category": CATEGORY_OF.get(code, "其他"),
            "lone_strength": lone_strengths.get(code),
            "top_divergence": divergence if divergence and divergence["confirmed"] else None,
            "risk": risk, "downside": context,
            "peer_strength": strength.get(code),
            "five_minute_asof": peak["end"] if peak else None,
            "quote_time": stamp.strftime("%Y-%m-%d %H:%M:%S") if stamp else None,
            "quote_current": bool(q), "quote_source": original.get("source"), "price": original.get("price"), "pct": pct, "turnover": turnover,
            "volume_lots": vol["lots"], "ma": trend["ma"], "ma_alignment": trend["alignment"],
            "tape_reading": _tape_reading(vol, turnover, trend, pct),
            "forecast": forecasts.get(code, {"label": "观望", "reason": "缺少当日有效报价"}),
            "ranges": ranges, "prior": prior, "rotation": _rotation_tag(prior, pct, rotation_flow),
            "prior_flow_source": prior_flow["source"] if prior_flow else None,
            "alt_flow": alt_flow, "minute_source": sources.get(code),
            "mcap_yi": f.get("mcap_yi"),
            "main_net_yi": f.get("main_net_yi"), "main_pct": main_pct,
            "flow_time": f["stamp"].isoformat(timespec="seconds") if f else None,
            "super_net_yi": f.get("super_net_yi"),
            "flow_label": flow_label,
            "main_inflow": bool(main_pct is not None and main_pct > 0),
            "trend_label": trend.get("label", "数据不足"),
            "is_main_wave": bool(trend.get("is_main_wave")),
            "ret20_pct": trend.get("ret20_pct"),
            "ext_from_high20_pct": trend.get("ext_from_high20_pct"),
            "chg_1m": mom.get("chg_1m"), "chg_5m": mom.get("chg_5m"), "chg_15m": mom.get("chg_15m"),
            "speed_label": mom.get("speed_label"),
            "score": score, "conds": conds,
            "is_strong": (code not in DEFENSIVE | REFERENCE
                          and _is_strong(score, trend.get("label"), pct, main_pct)),
            "is_defensive": code in DEFENSIVE,
            "is_focus": code in FOCUS,
            "watch_rank": CURRENT_WATCH.index(code) if code in CURRENT_WATCH else None,
            "high": q.get("high"), "drawdown": drawdown, "trail": trail,
            "vwap": q.get("vwap"),
            "vol_ratio": vol["ratio"], "vol_label": vol["label"],
            "vol_tier": vol["tier"], "vol_warn": vol["warn"],
            "shape": shape["state"], "shape_n": shape.get("n"), "shape_available": shape.get("available"),
            "shape_conds": shape.get("conds", []),
            "shape_partial": shape.get("partial", False),
            "shape_note": shape.get("note", ""),
            "alert": alert, "alert_reason": alert_reason,
        })
    apply_pool_validation(items, lambda branch: "科技" if branch in PEER_GROUPS else branch)
    items.sort(key=lambda x: (not x["quote_current"], -x["score"]))

    sectors = OrderedDict()
    for it in items:
        if it["quote_current"]:
            sectors.setdefault(it["branch"], []).append(it)
    sector_list = []
    branch_sizes = Counter(branch for _, _, branch in WATCHLIST)
    for branch, arr in sectors.items():
        n = len(arr)
        avg_score = round(sum(x["score"] for x in arr) / n, 2)
        pct_vals = [x["pct"] for x in arr if x["pct"] is not None]
        avg_pct = round(sum(pct_vals) / len(pct_vals), 2) if pct_vals else None
        flow_n = sum(x["main_pct"] is not None for x in arr)
        inflow_n = sum(1 for x in arr if x["main_inflow"])
        strong_n = sum(1 for x in arr if x["is_strong"])
        net = [x["main_net_yi"] for x in arr if x["main_net_yi"] is not None]
        chg = [x["chg_5m"] for x in arr if x["chg_5m"] is not None]
        sector_list.append({"branch": branch, "n": n, "avg_score": avg_score,
                             "pool_n": branch_sizes[branch], "net_n": len(net),
                             "net_yi": sum(net) if net else None,
                             "chg_5m": sum(chg) / len(chg) if chg else None, "chg_n": len(chg),
                             "avg_pct": avg_pct, "inflow_n": inflow_n, "flow_n": flow_n,
                             "strong_n": strong_n})
    # 换赛道优先看"强势家数占比", 其次看均分: 一条赛道整体在动比个别票冲高更值得切入
    sector_list.sort(key=lambda x: (-(x["strong_n"] / x["n"]), -x["avg_score"]))

    # ── 避险信号 ──
    # 风格相对强弱只由价格计算；资金占比另列，并保留实际覆盖家数。
    dfs = [x for x in items if x["is_defensive"] and x["pct"] is not None]
    grw = [x for x in items if not x["is_defensive"] and x["code"] not in REFERENCE and x["pct"] is not None]
    risk = None
    if dfs and grw:
        d_pct = sum(x["pct"] for x in dfs) / len(dfs)
        g_pct = sum(x["pct"] for x in grw) / len(grw)
        spread = d_pct - g_pct
        d_in = sum(1 for x in dfs if x["main_inflow"])
        d_flow = [x["main_pct"] for x in dfs if x["main_pct"] is not None]
        d_flow_avg = (sum(d_flow) / len(d_flow)) if d_flow else None
        if d_pct > 0 and g_pct < 0 and spread >= 2.0:
            lvl, txt = "danger", "防御上涨、成长下跌，平均涨幅差达到2个百分点"
        elif d_pct > 0 and g_pct < 0:
            lvl, txt = "warn", "防御上涨、成长下跌"
        elif spread >= 2.0:
            lvl, txt = "warn", "防御平均涨幅领先成长至少2个百分点"
        elif g_pct > 0 and d_pct < g_pct:
            lvl, txt = "", "成长上涨，平均涨幅领先防御"
        else:
            lvl, txt = "", "无明显避险迹象"
        risk = {"level": lvl, "text": txt,
                "def_pct": round(d_pct, 2), "grow_pct": round(g_pct, 2),
                "spread": round(spread, 2),
                "def_inflow_n": d_in, "def_flow_n": len(d_flow), "def_n": len(dfs),
                "def_flow_avg": round(d_flow_avg, 1) if d_flow_avg is not None else None}

    strong = [it for it in items if it["is_strong"]]
    focus = [it for it in items if it["is_focus"]]
    focus.sort(key=lambda x: (x["branch"] != "ETF", x["pct"] if x["pct"] is not None else 0))
    factors = build_panel(items, observations, snaps, snaps.get(MARKET_INDEX, {}).get("dates", []), now)
    factor_by_code = {r["code"]: r for r in factors["focus"]}
    for it in focus:
        row = factor_by_code[it["code"]]
        it["factor_alert"] = row["alert"]
        it["factor_outlook"] = row["outlook"]
        if row["outlook"] == "利空后走弱":
            it["alert"] = it["alert"] or "warn"
            it["alert_reason"] = " · ".join(filter(None, (it["alert_reason"], "利空后走弱，关注均价线与同行")))
    alerts = [it for it in focus if it["alert"]]
    alerts.sort(key=lambda x: (x["alert"] != "danger",
                                x["pct"] if x["pct"] is not None else 0))
    covered_times = [it["quote_time"] for it in items if it["quote_current"]]
    quote_time = max(covered_times, default=None) or max((it["quote_time"] for it in items if it["quote_time"]), default=None)
    latest_day = quote_time[:10] if quote_time else None
    completed_day = latest_day
    if latest_day == today and now.hour < 15:
        completed_day = next((sn["previous_session"] for sn in snaps.values() if sn.get("previous_session")), None)
    flow_n = sum(it["main_pct"] is not None for it in items)
    return {"time": market_now().strftime("%H:%M:%S"),
            "quote_time": quote_time, "oldest_current": min(covered_times, default=None), "completed_day": completed_day,
            "live_session": bool(trading) and ("09:30" <= now.strftime("%H:%M") < "11:30"
                                              or "13:00" <= now.strftime("%H:%M") < "15:00"),
            "current_n": len(current), "trend_n": sum(it["trend_label"] != "数据不足" for it in items),
            "items": items, "sectors": sector_list, "market": market,
            "categories": list(CATEGORIES),
            "strong": strong, "strong_n": len(strong), "total_n": len(items),
            "focus": focus, "focus_n": len(focus),
            "news_factors": factors,
            "risk": risk, "bank_rotation": _bank_rotation(items),
            "alerts": alerts, "alert_n": len(alerts),
            # 行情缺失/过期的重点标的: 它们的告警是暂停的, 页面必须明说, 不能让人误以为"无告警=安全"
            "focus_stale": [it["name"] for it in focus if not it["quote_current"]],
            "trail_degraded_n": sum(1 for it in focus if it["trail"] and it["trail"]["degraded"]),
            "danger_n": sum(1 for a in alerts if a["alert"] == "danger"),
            "flow_ok": flow_n > 0, "flow_n": flow_n}


PAGE = """<!DOCTYPE html>
<html lang="zh"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>股票监视系统</title>
<style>
:root { --bg:#F7F6F3; --panel:#FFF; --ink:#26282D; --muted:#8A8175; --line:#E5E0D6;
  --up:#C2402F; --dn:#1E7F5C; --flat:#9A938A; --accent:#4A5878; }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--ink);
  font:15px/1.6 "Noto Sans SC","Microsoft YaHei",sans-serif; padding:1.2rem; }
select { font:inherit; padding:.25rem .5rem; border:1px solid var(--line);
  border-radius:4px; background:var(--bg); color:var(--ink); }
button { font:inherit; padding:.35rem 1rem; border:none; border-radius:4px;
  background:var(--accent); color:#fff; cursor:pointer; }
button:hover { opacity:.9; } button:disabled { opacity:.5; cursor:wait; }
.pos { color:var(--up)!important; } .neg { color:var(--dn)!important; }
.status { color:var(--muted); font-size:.85rem; }
.condlist { display:grid; grid-template-columns:repeat(auto-fill,minmax(min(100%,250px),1fr));
  gap:.35rem; margin:0 0 .8rem; }
.cond { display:flex; justify-content:space-between; gap:.5rem; font-size:.78rem;
  padding:.3rem .6rem; border-radius:4px; background:var(--bg); border:1px solid var(--line); }
.cond .pts { font-variant-numeric:tabular-nums; font-weight:600; }
.wltop { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,320px),1fr));
  gap:0 .8rem; align-items:start; }
.wltop > div:empty { display:none; }
.wlpanel { background:var(--panel); border:1px solid var(--line); border-radius:8px; padding:.8rem; }
.wlhead { display:flex; justify-content:space-between; align-items:baseline; margin-bottom:.5rem; gap:.5rem; }
.wlhead h2 { font-size:1rem; margin:0; }
.wlhead button { padding:.2rem .6rem; font-size:.75rem; }
.wlsectors { display:flex; flex-direction:column; gap:.28rem; margin-bottom:.7rem;
  border-bottom:1px dashed var(--line); padding-bottom:.6rem; }
.wlsecthead { display:flex; justify-content:space-between; align-items:baseline;
  cursor:pointer; user-select:none; font-size:.72rem; color:var(--muted);
  padding:.1rem .1rem .25rem; }
.wlsecthead:hover { color:var(--accent); }
.wlsecthead b { color:var(--ink); font-size:.78rem; }
.wlsecthead .chev { font-size:.68rem; white-space:nowrap; }
.wlsector { display:flex; align-items:baseline; gap:.4rem; font-size:.74rem; }
.wlsector-name { flex:0 0 68px; color:var(--muted); }
.wlsector-score { font-weight:800; font-size:1.05rem; font-variant-numeric:tabular-nums; width:2.6rem; }
.wlsector-meta { color:var(--muted); }
.wlrisk { border-radius:8px; padding:.5rem .6rem; margin-bottom:.7rem; font-size:.78rem;
  border:1px solid var(--line); background:var(--bg); }
.wlrisk.warn { border:2px solid #B8860B; background:rgba(184,134,11,.10); }
.wlrisk.danger { border:2px solid var(--up); background:rgba(194,64,47,.12);
  animation:wlpulse 1.8s ease-out infinite; }
.wlrisk .hd { font-weight:800; display:flex; justify-content:space-between;
  align-items:baseline; gap:.5rem; }
.wlrisk.danger .hd { color:var(--up); }
.wlrisk.warn .hd { color:#8a6508; }
.wlrisk .nums { color:var(--muted); font-size:.72rem; margin-top:.25rem;
  font-variant-numeric:tabular-nums; }
.wlrisk .nums b { color:var(--ink); }
@keyframes wlpulse { 0%,100%{box-shadow:0 0 0 0 rgba(194,64,47,.55);} 50%{box-shadow:0 0 0 7px rgba(194,64,47,0);} }
.wlalertbox { border:2px solid var(--up); background:rgba(194,64,47,.10); border-radius:8px;
  padding:.55rem .6rem; margin-bottom:.7rem; animation:wlpulse 1.8s ease-out infinite; }
.wlalertbox.warnonly { border-color:#B8860B; background:rgba(184,134,11,.10); animation:none; }
.wlalerttitle { font-size:.9rem; font-weight:800; color:var(--up); margin-bottom:.4rem;
  display:flex; justify-content:space-between; align-items:baseline; }
.wlalertbox.warnonly .wlalerttitle { color:#8a6508; }
.wlalerttitle small { font-weight:400; font-size:.68rem; color:var(--muted); }
.wlalertrow { display:flex; align-items:center; gap:.5rem; padding:.35rem .5rem;
  background:var(--panel); border-radius:5px; margin-bottom:.3rem;
  border-left:4px solid var(--up); }
.wlalertrow.warn { border-left-color:#B8860B; }
.wlalertrow:last-child { margin-bottom:0; }
.wlalertname { font-weight:700; font-size:.86rem; flex:1; min-width:0; }
.wlalertpct { font-variant-numeric:tabular-nums; font-weight:800; font-size:1.1rem; }
.wlalertwhy { font-size:.68rem; color:var(--muted); }
.wlfocusbox { border:1px solid var(--line); border-radius:8px; padding:.5rem .6rem;
  margin-bottom:.7rem; background:var(--bg); }
.wlfocustitle { font-size:.8rem; font-weight:700; margin-bottom:.35rem; color:var(--accent);
  display:flex; justify-content:space-between; align-items:baseline; }
.wlfocustitle small { font-weight:400; font-size:.68rem; color:var(--muted); }
.wlfocusrow { display:flex; align-items:center; gap:.4rem; font-size:.76rem;
  padding:.16rem 0; border-bottom:1px dotted var(--line); }
.wlfocusrow:last-child { border-bottom:none; }
.wlfocusrow .nm { flex:1; min-width:0; }
.earnings { display:block; color:#50617a; font-size:.72rem; font-weight:400; line-height:1.45;
  font-variant-numeric:tabular-nums; overflow-wrap:anywhere; }
.earnings .soon { color:#a62d12; background:#fff0d8; font-weight:700; }
.wlfocusrow .pc { font-variant-numeric:tabular-nums; font-weight:700; width:4.2rem; text-align:right; }
.wlfocusrow .dd { font-variant-numeric:tabular-nums; width:4.6rem; text-align:right; color:var(--muted); font-size:.7rem; }
.voltag { display:inline-block; font-size:.66rem; padding:.05rem .35rem; border-radius:3px;
  border:1px dashed var(--line); color:var(--muted); margin-left:.25rem; }
.voltag.v-high { border-color:var(--up); color:var(--up); }
.voltag.v-low { border-color:var(--accent); color:var(--accent); }
.voltag.v-warn { border-style:solid; background:rgba(184,134,11,.14);
  border-color:#B8860B; color:#8a6508; font-weight:700; }
.shape { display:inline-block; font-size:.68rem; padding:.06rem .4rem; border-radius:3px;
  font-weight:700; color:#fff; margin-left:.25rem; }
.shape.s-break { background:var(--up); }
.shape.s-strong { background:#1E7F5C; }
.shape.s-mix { background:#B8860B; }
.shape.s-weak { background:#7A2E22; }
.shape.s-wait { background:var(--flat); font-weight:400; }
.shape.partial { opacity:.72; }
.wlrow.focus { background:#fff; }
.wlrow.alertwarn { border-color:#B8860B; box-shadow:inset 3px 0 0 #B8860B; }
.wlrow.alertdanger { border-color:var(--up); box-shadow:inset 3px 0 0 var(--up); }
.focustag { display:inline-block; font-size:.62rem; padding:0 .3rem; border-radius:2px;
  background:var(--accent); color:#fff; vertical-align:middle; margin-left:.25rem; }
.wlstrongbox { border:2px solid var(--up); border-radius:8px; padding:.55rem .6rem .6rem;
  margin-bottom:.7rem; background:rgba(194,64,47,.05); }
.wlstrongbox.empty { border-color:var(--line); background:var(--bg); }
.wlstrongtitle { font-size:.85rem; font-weight:800; color:var(--up); margin-bottom:.45rem;
  display:flex; justify-content:space-between; align-items:baseline; }
.wlstrongbox.empty .wlstrongtitle { color:var(--muted); font-weight:600; }
.wlstrongtitle small { font-weight:400; font-size:.7rem; color:var(--muted); }
.wlstrongrow { display:flex; align-items:center; gap:.5rem; padding:.4rem .5rem;
  background:var(--panel); border:1px solid var(--line); border-radius:6px; margin-bottom:.35rem; }
.wlstrongrow:last-child { margin-bottom:0; }
.wlstrongscore { flex:0 0 3.1rem; font-size:2rem; font-weight:800; line-height:1;
  font-variant-numeric:tabular-nums; text-align:center; color:var(--up); }
.wlstrongmain { flex:1; min-width:0; }
.wlstrongname { font-size:.95rem; font-weight:700; }
.wlstrongname .wlbranch { font-size:.72rem; }
.wlstrongmeta { font-size:.72rem; color:var(--muted); margin-top:.1rem; }
.wlstrongpct { flex:0 0 auto; text-align:right; font-variant-numeric:tabular-nums; }
.wlstrongpct b { display:block; font-size:1.05rem; }
.wlstrongpct small { font-size:.68rem; color:var(--muted); }
.wlrow.strong { border-color:var(--up); box-shadow:inset 3px 0 0 var(--up); }
.wllist { display:flex; flex-direction:column; gap:.5rem; }
.wllisthead { font-size:.72rem; color:var(--muted); margin:.2rem 0 .1rem; }
.wlfilter { display:flex; flex-wrap:wrap; gap:.3rem; margin:.35rem 0 .5rem; }
.wlfilter button { font-size:.74rem; padding:.18rem .55rem; border-radius:12px; background:var(--panel);
  color:var(--ink); border:1px solid var(--line); }
.wlfilter button small { color:var(--muted); margin-left:.2rem; }
.wlfilter button.on { background:var(--accent); color:#fff; border-color:var(--accent); }
.wlfilter button.on small { color:#dfe4ee; }
.wlgrouphead { display:flex; justify-content:space-between; align-items:baseline; margin:.7rem 0 .25rem;
  padding:.2rem .1rem; border-bottom:2px solid var(--accent); font-size:.84rem; font-weight:700; color:var(--accent); }
.wlgrouphead small { font-weight:400; font-size:.72rem; color:var(--muted); }
.wlcat { display:inline-block; font-size:.62rem; padding:0 .3rem; border-radius:2px; margin-left:.25rem;
  border:1px solid var(--line); color:var(--muted); vertical-align:middle; }
.wlrow { background:var(--bg); border:1px solid var(--line); border-radius:6px;
  padding:.35rem .6rem; }
.wlline, .wlhdrrow { display:grid; align-items:center; column-gap:.45rem;
  grid-template-columns:2.8rem minmax(8rem,1.8fr) minmax(4.2rem,.85fr) minmax(3.3rem,1.1fr)
    repeat(2,minmax(3.3rem,.65fr)) minmax(4rem,.72fr) minmax(6rem,1.07fr) minmax(4.2rem,.68fr); }
.wlhdrrow { position:sticky; top:0; z-index:2; background:var(--panel); font-size:.7rem;
  color:var(--muted); padding:.3rem .6rem; border-bottom:1px solid var(--line); }
.wlhdrrow span, .wlcell { text-align:right; font-variant-numeric:tabular-nums; }
.wlhdrrow span:first-child, .wlhdrrow span:nth-child(2),
.wlhdrrow span:nth-child(8), .wlline > .wlnamecell { text-align:left; }
.wlcell { font-size:.94rem; font-weight:600; }
.wlcell small { display:block; font-size:.73rem; font-weight:400; color:var(--muted); }
.volcell .voltag { font-size:.73rem; }
.wlcell.wlpct { font-size:1.45rem; font-weight:800; }
.wlfocusrow .pc { font-size:.95rem; }
.wlline .wltags { margin:0; }
.wlwhy { display:flex; flex-wrap:wrap; align-items:center; gap:.25rem; margin-top:.25rem; }
.wlwhy .shape { margin-left:0; }
.wlwhy .wltag.up { color:var(--up); border-color:var(--up); }
.wlwhy .wltag.dn { color:var(--dn); border-color:var(--dn); }
.wlscore { font-size:1.25rem; font-weight:800; line-height:1.1;
  font-variant-numeric:tabular-nums; text-align:center; border-radius:6px; padding:.25rem 0; color:#fff; }
.wl-strong { background:var(--up); } .wl-mid { background:#B8860B; } .wl-weak { background:var(--dn); }
.wlbody { flex:1; min-width:0; }
.wlname { font-size:1.02rem; font-weight:700; }
.wlbranch { color:var(--muted); font-weight:400; font-size:.72rem; margin-left:.3rem; }
.wltags { display:flex; flex-wrap:wrap; gap:.3rem; margin:.3rem 0; }
.wltag { font-size:.68rem; padding:.1rem .4rem; border-radius:3px; background:var(--panel);
  border:1px solid var(--line); color:var(--muted); }
.wltag.wave { color:#fff; background:var(--up); border-color:var(--up); font-weight:700; }
.wltag.flow { color:var(--up); border-color:var(--up); }
.wltag.flowout { color:var(--dn); border-color:var(--dn); }
.signalwarn { display:inline-block; color:#fff; border-radius:4px; padding:.04rem .42rem;
  margin-left:.25rem; font-size:.84rem; font-weight:800; white-space:nowrap; vertical-align:middle; }
.signalwarn.lone { background:#934900; }
.signalwarn.peak { background:#a52236; }
.riskline { display:flex; flex-wrap:wrap; gap:.3rem; align-items:center; margin:.32rem 0;
  font-size:.76rem; color:var(--muted); font-variant-numeric:tabular-nums; }
.riskchip { font-weight:700; font-size:.78rem; border-radius:4px; padding:.09rem .42rem;
  display:inline-block; white-space:nowrap; background:#f7ecd1; color:#775200; }
.riskchip.r2 { color:#8f350b; background:#ffe2c9; }
.riskchip.r3 { color:white; background:#a52236; }
.riskchip.r0 { color:#16604c; background:#dbf1e9; }
.riskline small { margin-left:auto; }
.riskevidence { display:grid; gap:.15rem; font-size:.76rem; margin:.35rem 0; color:var(--ink); }
.newsFactors { margin:.5rem 0 .75rem; border:1px solid var(--line); border-radius:8px; background:var(--panel);
  font-size:.8rem; padding:.55rem .7rem; font-variant-numeric:tabular-nums; }
.newsFactors summary { cursor:pointer; line-height:1.8; }
.newsFactors small { color:var(--muted); font-size:.72rem; }
.newsFactors .nfscroll { overflow-x:auto; padding:.25rem 0; }
.newsFactors table { border-collapse:collapse; width:100%; white-space:nowrap; font-size:.76rem; }
.newsFactors td,.newsFactors th { text-align:right; padding:.29rem .43rem; border-bottom:1px solid var(--line); }
.newsFactors :is(td,th):first-child { position:sticky; left:0; text-align:left; background:var(--panel); }
.newsFactors tr.hot td { color:#9e2939; font-weight:700; }
.newsFactors .nfevent { margin:.35rem 0; padding:.3rem .5rem; background:var(--bg); overflow-wrap:anywhere; }
.newsFactors a { color:var(--accent); }
#wlWarnings:not(:empty) { border-left:4px solid #a52236; background:#fff6e8; padding:.4rem .6rem;
  margin:.35rem 0; font-size:.8rem; }
.wlnums { display:flex; justify-content:space-between; font-size:.78rem; font-variant-numeric:tabular-nums; }
.wlspeed { color:var(--muted); }
.wldetails { margin-top:.3rem; } .wldetails summary { font-size:.7rem; color:var(--muted); cursor:pointer; }
.wldetails .condlist { margin-top:.3rem; }
.marketpanel { background:var(--panel); border:1px solid var(--line); border-top:4px solid var(--accent);
  border-radius:8px; padding:1rem clamp(1rem,2vw,2.2rem); margin:0 0 1rem; }
.markethead,.marketchoices { display:flex; align-items:center; gap:.4rem 1.25rem; flex-wrap:wrap; }
.markethead h1 { margin:0; font-size:clamp(1.25rem,1.6vw,1.8rem); line-height:1.3; }
.marketchoices { gap:.55rem clamp(1.5rem,4vw,4rem); margin:.8rem 0; align-items:stretch; }
.marketchoices label { display:grid; grid-template-columns:auto auto; justify-content:start;
  align-items:center; gap:.24rem 1rem; font-size:.95rem; font-weight:600; }
.marketchoices strong { grid-column:1; color:#324464; font-size:clamp(1.9rem,2.8vw,2.75rem);
  line-height:1.18; font-weight:800; letter-spacing:-.025em; }
.marketchoices strong[data-tone="up"] { color:var(--up); }
.marketchoices strong[data-tone="down"] { color:var(--dn); }
.marketchoices select { grid-column:2; grid-row:2; font-size:.78rem; font-weight:400; }
.marketchoices small { font-size:.75rem; color:var(--muted); }
.marketchoices label + label { border-left:1px solid var(--line); padding-left:clamp(1.5rem,4vw,4rem); }
.discipline { flex:1 1 33rem; min-width:0; padding:.38rem .85rem; border-left:4px solid #bd1829;
  border-radius:6px; background:#fff2ef; color:#761626; font-weight:700;
  font-size:clamp(.9rem,1.12vw,1.08rem); line-height:1.45; text-align:center; align-content:center; }
.discipline .caption { display:inline-block; margin-right:.6rem; font-size:.78rem; color:#964035; }
.discipline .action { display:block; margin-top:.2rem; font-size:1.12em; }
.discipline b { display:inline-block; color:#c41127; font-size:1.55em; line-height:1.22; font-weight:900; }
.discipline b:last-child { background:#bb1025; color:white; padding:0 .25em .06em; border-radius:4px; }
@media(max-width:700px) {
  .marketchoices { display:grid; gap:.65rem; }
  .marketchoices label { justify-content:space-between; }
  .marketchoices label + label { padding:.65rem 0 0; border:0; border-top:1px solid var(--line); }
  .marketchoices strong { font-size:1.75rem; }
}
@media(max-width:480px) {
  .marketchoices label { grid-template-columns:minmax(0,1fr) auto; }
  .marketchoices strong { grid-column:1 / -1; grid-row:2; }
  .marketchoices select { grid-row:1; }
}
.marketmeta,.noticebox { color:var(--muted); font-size:.76rem; }
.noticebox { border-top:1px solid var(--line); padding-top:.4rem; margin-top:.45rem; }
.noticebox summary,.marketpanel summary { cursor:pointer; }
.noticebox a { color:var(--accent); }
.wlpanel { container:radar / inline-size; }
.wlpanel.interrupted :is(#wlList,#wlFilter,#wlListHead) { opacity:.56; }
.feedgap { background:#fff1e4; color:#922c18; border:1px solid #c2754f; border-radius:6px;
  margin:.45rem 0; padding:.48rem .65rem; font-size:.83rem; font-weight:700; }
.feedgap[hidden] { display:none; }
.wlfacts { display:flex; flex-wrap:wrap; align-items:flex-start;
  gap:.3rem 1.6rem; margin:.4rem 0; padding:.35rem 0; border-block:1px solid var(--line); font-size:.77rem; }
.wlfacts > div { flex:0 1 auto; min-width:0; }
.wlfacts small { display:block; font-size:.7rem; color:#625e58; }
.wlfacts b { font-weight:600; font-variant-numeric:tabular-nums; }
.maValue { display:inline-block; }
.wlforecast { border-left:3px solid var(--accent); padding-left:.5rem; }
.wlforecast b { color:#324464; font-size:.9rem; }
.horizons { display:flex; flex-wrap:wrap; gap:.4rem .72rem; margin:.1rem 0; }
.hz { display:flex; flex-direction:column; line-height:1.3; }
.hz i { font-style:normal; font-size:.68rem; color:var(--muted); }
.hz strong { font-size:.88rem; }
.hz small { font-size:.68rem; }
.forecastEvidence { color:#5d606a; font-size:.76rem; margin:.4rem 0; }
@container radar (max-width:720px) {
  .wlhdrrow { display:none; }
  .wlline { grid-template-columns:repeat(4,minmax(0,1fr)); row-gap:.3rem; }
  .wlnamecell { grid-column:span 2; }
  .wlline .wlcell { text-align:left; }
  .wlcell[data-label]::before { content:attr(data-label); display:block; font-size:.66rem; font-weight:400; color:var(--muted); }
  .wlline .volcell { grid-column:span 2; }
}
@container radar (max-width:430px) {
  .wlline { grid-template-columns:repeat(3,minmax(0,1fr)) 4.7rem; column-gap:.3rem; }
  .wlcell.wlpct { font-size:1.04rem; }
  .wlnamecell,.wltags { overflow-wrap:anywhere; }
}
</style></head><body>
<section class="marketpanel" aria-labelledby="marketHeading">
  <div class="markethead"><h1 id="marketHeading">当前大趋势</h1><span class="marketmeta" id="marketDay"></span></div>
  <div class="marketchoices">
    <label><span>中期趋势<small id="trendSource"></small></span><strong id="marketTrend">待判断</strong><select id="trendChoice" aria-label="手动设置中期趋势">
      <option value="">自动判断</option><option>偏牛</option><option>偏熊</option><option>震荡</option></select></label>
    <label><span>当日盘面<small id="phaseSource"></small></span><strong id="marketPhase">待判断</strong><select id="phaseChoice" aria-label="手动设置当日盘面">
      <option value="">自动判断</option><option>良性洗盘</option><option>主升浪</option><option>暴跌</option><option>震荡整理</option><option>回调待确认</option></select></label>
    <aside class="discipline"><span class="caption">纪律提醒</span>5星大利空（或流动性机构筹码或暴雷），或易中天急跌5%，<span class="action">立即抛，立即<b>减仓</b>，<b>减仓</b>！<b>减仓</b>！！！</span></aside>
  </div>
  <div class="marketmeta" id="marketEvidence">等待沪深300行情，可手动选择。</div>
  <details class="marketmeta"><summary>查看判定口径</summary>
    沪深300点位高于20日线、20日线高于60日线且较5个交易日前上行，判为偏牛；反向判为偏熊。
    偏牛时，均线多头、涨幅≥1%且估算量比≥1.2，标为疑似主升浪；交易满30分钟、缩量（量比&lt;0.8）且回调不足2%，标为疑似良性洗盘。
    指数跌幅≥3%标为暴跌。盘中均线按现价估算，手动选择保存在当前浏览器，当日有效。</details>
  <div class="noticebox"><span id="forecastSeason" style="color:#a62d12;font-weight:700"></span><span id="earningsError"></span><span id="noticeSummary">今日公告样本加载中…</span>
    <details id="noticeDetails" hidden><summary>查看命中标题</summary><ul id="noticeHits"></ul></details></div>
</section>
<main class="wlpanel">
    <div id="feedGap" class="feedgap" role="status" hidden></div>
    <details class="newsFactors" id="newsPanel"><summary id="newsHeadline">科技链情绪 · 因子采样中</summary>
      <div id="newsDetail"></div></details>
    <div class="wlhead">
      <h2>换赛道雷达</h2>
      <span>
        <button onclick="refreshWatchlist()">刷新</button>
        <span class="status" id="wlStatus">加载中…</span>
      </span>
    </div>
    <div id="bankRotation"></div>
    <div class="wltop">
      <div id="wlRisk"></div>
      <div id="wlAlerts"></div>
      <div id="wlFocus"></div>
      <div id="wlStrong"></div>
    </div>
    <div class="wlsectors" id="wlSectors"></div>
    <div id="wlWarnings"></div>
    <div class="wllisthead" id="wlListHead"></div>
    <div class="wlfilter" id="wlFilter" role="group" aria-label="按分类筛选"></div>
    <div class="wllist" id="wlList"></div>
</main>
<script>
const $ = id => document.getElementById(id);
function showFactors(p) {
  const box = $('newsDetail'), head = $('newsHeadline');
  if (!p) { head.textContent = '科技链情绪 · 暂无同步数据'; box.replaceChildren(); return; }
  const val = (x,unit='%') => x == null ? '—' : sgn(x,unit);
  const c = p.chain;
  const ratio = (n,total) => total ? n+'/'+total : '—';
  const heat = c.phase==='同步急跌' ? 3 : ['同步转弱','弱势震荡','高位回落'].includes(c.phase) ? 2 : c.phase==='同步走强' ? 0 : 1;
  const evidence = p.events.length ? ' · 消息 '+p.events.length+' 条' : '';
  head.innerHTML = `<b>科技链情绪</b>　今日${c.mood}　<span class="riskchip r${heat}">${c.phase}</span>　覆盖 ${c.covered}/${c.total}
   　近5分中位 ${val(c.m5)}　下跌 ${ratio(c.down,c.m5_n)}　均价线下 ${ratio(c.below,c.vwap_n)}
   　<b>重点预警 ${p.alerts.length}</b>${evidence}　<small>展开看分组、重点标的和消息反应</small>`;
  function element(tag, text, parent=box, cls='') {
    const node = document.createElement(tag);
    node.textContent = text;
    node.className = cls;
    parent.append(node);
    return node;
  }
  const left = box.querySelector('.nfscroll')?.scrollLeft || 0;
  box.replaceChildren();
  element('small', '北京时间 '+p.asof.slice(0,19).replace('T',' ')+' · 观察池等权统计，ETF 单列。'+c.outlook+'。');
  if (p.error) element('div',p.error);
  if (!p.events.length) element('div','尚无同步的相关消息记录，行情异动仍独立监视。');
  for (const e of p.events) {
    const line = element('div', e.published.slice(5,16).replace('T',' ')+' · '+e.status+' · '+e.impact+' · '+e.targets.join('、')+'　',box,'nfevent');
    const link = element('a', e.title,line);
    if (e.url.startsWith('https://') || e.url.startsWith('http://')) { link.href=e.url; link.target='_blank'; link.rel='noopener noreferrer'; }
    const metrics = [['pre15','前15分'],['5','后5分'],['15','后15分'],['30','后30分'],['now','至今'],['since_close','较消息日收盘']];
    const stats = metrics.filter(([key])=>e.tech_reaction[key].n).map(([key,label])=>{
      const x=e.tech_reaction[key]; return label+' '+val(x.median)+' ('+x.n+'只)';
    });
    if (stats.length) element('div','关联科技股中位数 · '+stats.join('　'),line);
    const affected = p.focus.flatMap(r=>r.events.filter(x=>x.id===e.id && (x.reaction.now!=null || x.reaction.since_close!=null))
      .map(x=>r.name+' '+(x.reaction.day ? '第'+x.reaction.day+'交易日较消息日收盘 '+val(x.reaction.since_close) : '消息后 '+val(x.reaction.now))));
    if (affected.length) element('small',affected.join('　'),line);
    if (!stats.length && !affected.length) element('small','　无可对齐的当日分时窗口',line);
  }
  if (c.covered) element('div', '行情 '+c.quote_start.slice(11)+'–'+c.quote_end.slice(11)+' · 连涨后3日内 '+ratio(c.after_rally,c.rhythm_n)
    +' · 高风险 '+c.high_risk+' 只 · 量比中位数 '+(c.vol_ratio==null?'—':c.vol_ratio.toFixed(2)));
  const scroll = element('div','',box,'nfscroll');
  function table(headers, rows) {
    const table = element('table','',scroll);
    const tr = element('tr','',table);
    headers.forEach(h=>element('th',h,tr));
    for (const [hot,...cells] of rows) {
      const row=element('tr','',table,hot?'hot':'');
      cells.forEach(x=>element('td',x??'—',row));
    }
  }
  table(['科技链分组','全天','短线','覆盖','今日中位','近5分','近15分','5分下跌','均价线下','净流入家数'],
    [['科技链整体',c],...Object.entries(p.groups)].map(([name,g])=>[g.phase==='同步急跌',name,g.mood,g.phase,
      g.covered+'/'+g.total,val(g.pct),val(g.m5),val(g.m15),ratio(g.down,g.m5_n),ratio(g.below,g.vwap_n),ratio(g.inflow,g.flow_n)]));
  const rows = p.focus.slice().sort((a,b)=>Number(b.alert)-Number(a.alert));
  table(['重点标的','短线观察','节奏','前2日','近5分','近15分','距均价','量比','主力占比','高点回撤','行情时间'],
    rows.map(r=>[r.alert,r.name,r.outlook,r.rhythm || (r.cycle ? '此前连涨 '+r.cycle.streak+' 日':'—'),
      val(r.cycle?.prior2),val(r.m5),val(r.m15),val(r.vwap_gap),r.vol_ratio==null?'—':r.vol_ratio.toFixed(2),
      val(r.main_pct),val(r.drawdown),r.current?r.quote_time.slice(11):'无当日行情']));
  scroll.scrollLeft = left;
  element('small','观察未来 5–30 个交易分钟。消息窗口只描述价格变化，待核实消息不升级告警。资金为行情商估算，缺少数据用 — 表示。');
}
function sgn(v, suf) { return (v>0?'+':'') + v.toFixed(2) + (suf||''); }
function cls(v) { return v>0 ? 'pos' : (v<0 ? 'neg' : ''); }
async function apiJson(url, timeoutMs) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(url, {signal: controller.signal});
    const raw = await resp.text();
    let data;
    try { data = JSON.parse(raw); }
    catch (_) { throw new Error(`监视服务返回了无效数据（HTTP ${resp.status}）`); }
    if (!resp.ok || data.error) throw new Error(data.error || `监视服务错误（HTTP ${resp.status}）`);
    return data;
  } catch (e) {
    if (e.name === 'AbortError')
      throw new Error('远端行情响应超时，请稍后重试；本次刷新已取消');
    if (e instanceof TypeError) {
      throw new Error('监视服务连接已中断；请运行 start_webapp.ps1，并查看 webapp.current.stderr.log');
    }
    throw e;
  } finally { clearTimeout(timer); }
}
function condRow(c) {
  if (c.met === null) return `<div class="cond"><span>· ${c.name}</span><span class="pts">依据不足 · 未计分</span></div>`;
  const icon = c.met ? (c.pts > 0 ? '✓' : '⚠') : '·';
  const vc = c.met ? (c.pts > 0 ? 'pos' : 'neg') : '';
  return `<div class="cond"><span>${icon} ${c.name}</span>`+
    `<span class="pts ${vc}">${c.met ? (c.pts > 0 ? '+' : '') + c.pts : '未计分'}</span></div>`;
}
function scoreCls(s) { return s >= 7 ? 'wl-strong' : (s >= 4 ? 'wl-mid' : 'wl-weak'); }
const WL_SPEED_ICON = {'快速上涨':'⏫','温和走强':'↗','走平':'→','转弱':'↘','快速下跌':'⏬',
  '采样中':'…','行情数据缺':'?'};
const cnCalendar = new Intl.DateTimeFormat('sv-SE', {timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'});
let marketDay = '', marketAuto = null;
function syncMarketDay() {
  const day = cnCalendar.format(new Date());
  if (day === marketDay) return;
  marketDay = day;
  marketAuto = null;
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem('wlMarketChoice')) || {}; } catch (_) {}
  for (const id of ['trendChoice','phaseChoice']) {
    $(id).value = saved.day === day ? saved[id] || '' : '';
  }
  $('marketDay').textContent = day + ' · 沪深300';
  const md = day.slice(5);
  $('forecastSeason').textContent = md >= '12-18' || md <= '01-31'
    ? '1月年度业绩预告窗口（符合条件的公司） · ' : '';
  renderMarket();
}
function renderMarket(failed=false) {
  const m = marketAuto || {};
  $('marketTrend').textContent = $('trendChoice').value || m.trend || '待判断';
  $('marketPhase').textContent = $('phaseChoice').value || m.phase || '待判断';
  $('trendSource').textContent = $('trendChoice').value ? ' · 手动' : '';
  $('phaseSource').textContent = $('phaseChoice').value ? ' · 手动' : '';
  for (const [id,value] of [['marketTrend',$('trendChoice').value || m.trend],['marketPhase',$('phaseChoice').value || m.phase]]) {
    $(id).dataset.tone = ['偏牛','主升浪','疑似主升浪','上涨观察'].includes(value) ? 'up'
      : ['偏熊','暴跌'].includes(value) ? 'down' : '';
  }
  const info = [];
  if (m.quote_time) info.push(m.quote_time.slice(11) + ' 行情', '指数 ' + m.price.toFixed(2) + '（' + sgn(m.pct,'%') + '）');
  if (m.ma20 != null) info.push('MA20 ' + m.ma20.toFixed(2));
  if (m.ma60 != null) info.push('MA60 ' + m.ma60.toFixed(2));
  if (m.vol_ratio != null) info.push('估算量比 ' + m.vol_ratio.toFixed(2));
  info.push(m.reason ? '自动参考 · ' + m.reason : (failed ? '行情暂不可用，可手动选择' : '等待当日行情，可手动选择'));
  $('marketEvidence').textContent = info.join(' · ');
}
for (const id of ['trendChoice','phaseChoice']) {
  $(id).addEventListener('change', () => {
    const value = $(id).value;
    syncMarketDay();
    $(id).value = value;
    try { localStorage.setItem('wlMarketChoice', JSON.stringify({day:marketDay,
      trendChoice:$('trendChoice').value, phaseChoice:$('phaseChoice').value})); } catch (_) {}
    renderMarket();
  });
}
let noticeDue = 0, noticeDay = '', noticeBusy = false;
async function refreshNotices() {
  if (noticeBusy || (noticeDay === marketDay && Date.now() < noticeDue)) return;
  noticeBusy = true;
  if (noticeDay !== marketDay) {
    $('noticeSummary').textContent = '今日公告样本加载中…';
    $('noticeDetails').hidden = true;
  }
  noticeDay = marketDay;
  try {
    const n = await apiJson('/api/notices', 12000);
    if (!n.available || n.date !== marketDay) throw new Error();
    const totals = n.today_n ? `疑似利好 ${n.positive} 条 · 疑似利空 ${n.negative} 条` : '样本内暂无今日披露';
    $('noticeSummary').textContent = `公告标题初筛　${totals}　·　东财最近 ${n.sample_n} 份A股公告，今日披露 ${n.today_n} 份 · ${n.asof}`;
    $('noticeHits').replaceChildren(...n.hits.map(hit => {
      const li = document.createElement('li');
      const title = document.createElement(hit.url ? 'a' : 'span');
      title.textContent = hit.title;
      if (hit.url) { title.href = hit.url; title.target = '_blank'; title.rel = 'noopener noreferrer'; }
      li.append(hit.time + ' · ' + hit.side + '　', title);
      return li;
    }));
    $('noticeDetails').hidden = !n.hits.length;
    noticeDue = Date.now() + 300000;
  } catch (_) {
    $('noticeSummary').textContent = '今日公告样本暂不可用';
    $('noticeDetails').hidden = true;
    noticeDue = Date.now() + 30000;
  } finally { noticeBusy = false; }
}
function sectorFlow(s) {
  if (s?.net_yi == null) return '主力资金数据缺';
  const net = s.net_yi, abs = Math.abs(net);
  const amount = abs >= 1 ? abs.toFixed(2)+'亿' : (abs*10000).toLocaleString('zh-CN',{maximumFractionDigits:2})+'万';
  const direction = net > 0 ? '净流入 ' : net < 0 ? '净流出 ' : '净额 ';
  return `样本${direction}${amount}元（${s.net_n}/${s.pool_n}只）`;
}
function sectorChange(s) {
  return s?.chg_5m == null ? '近5分待采样' : `近5分钟均涨跌 ${sgn(s.chg_5m,'%')}（${s.chg_n}/${s.pool_n}只）`;
}
function wlSectorRow(s) {
  const pctTxt = s.avg_pct === null || s.avg_pct === undefined ? '—' : sgn(s.avg_pct, '%');
  // 红利/防御是风向标不是可切入方向, 不显示"强势N/N"(它永远是0, 显示出来是误导)
  const strongTxt = s.branch === '红利/防御' ? '<b>风向标</b>'
    : (s.strong_n > 0 ? `<b style="color:var(--up)">强势${s.strong_n}/${s.n}</b>`
                      : `强势0/${s.n}`);
  return `<div class="wlsector">
    <span class="wlsector-name">${s.branch}</span>
    <span class="wlsector-score" style="color:${s.avg_score>=7?'var(--up)':(s.avg_score>=4?'#B8860B':'var(--dn)')}">${s.avg_score.toFixed(1)}</span>
    <span class="wlsector-meta">${strongTxt} · 均涨${pctTxt} · ${sectorFlow(s)} · ${sectorChange(s)}</span>
  </div>`;
}
// 赛道列表折叠: 默认只显示最强的一个, 避免14条赛道把下面的强势榜/个股列表挤出视野。
// 展开状态存 localStorage, 刷新和30秒轮询都不会重置。
let _wlSecOpen = false;
try { _wlSecOpen = localStorage.getItem('wlSecOpen') === '1'; } catch (_) {}
let _wlLastData = null;
function wlSectorsBox(d) {
  const list = d.sectors || [];
  if (!list.length) return '';
  const top = list[0];
  // 折叠态: 整个列表隐藏, 只留一行摘要(最强赛道名+分数+均涨), 不占版面
  if (!_wlSecOpen) {
    const pct = (top.avg_pct === null || top.avg_pct === undefined)
      ? '' : ` ${sgn(top.avg_pct, '%')}`;
    return `<div class="wlsecthead" onclick="toggleSectors()">
      <span>最强赛道 <b>${top.branch}</b>
        <span style="color:${top.avg_score>=7?'var(--up)':(top.avg_score>=4?'#B8860B':'var(--dn)')};font-weight:700">
        ${top.avg_score.toFixed(1)}</span>${pct} · ${sectorFlow(top)}</span>
      <span class="chev">赛道 ${list.length} 条 ▼</span></div>`;
  }
  return `<div class="wlsecthead" onclick="toggleSectors()">
      <span><b>板块轮动</b> · 观察池内同组标的</span>
      <span class="chev">收起 ▲</span></div>` + list.map(wlSectorRow).join('');
}
function toggleSectors() {
  _wlSecOpen = !_wlSecOpen;
  try { localStorage.setItem('wlSecOpen', _wlSecOpen ? '1' : '0'); } catch (_) {}
  if (_wlLastData) $('wlSectors').innerHTML = wlSectorsBox(_wlLastData);
}
function earningsLine(it) {
  if (it.branch === 'ETF') return '';
  function label(entry, forecast) {
    if (!Array.isArray(entry)) return '';
    const [day, period] = entry;
    const days = (Date.parse(day) - Date.parse(marketDay)) / 86400000;
    if (!(days >= 0 && days <= 14)) return '';
    const quarter = {'03':'一季','06':'半年','09':'三季','12':'年度'}[period.slice(5,7)];
    const report = period.slice(0,4) + '年' + quarter;
    const name = forecast ? (days === 0 ? '今日已发业绩预告' : '业绩预告') : '财报预约';
    return '<span class="soon" title="' + report + (forecast ? '业绩预告公告日' : '定期报告预约披露日，可能变更') + '">' +
      name + (forecast && days === 0 ? '' : ' ' + day.slice(5)) + '</span>';
  }
  const labels = [label(it.forecast_date,true), label(it.appointment_date,false)].filter(Boolean);
  return labels.length ? '<span class="earnings">' + labels.join(' · ') + '</span>' : '';
}
function wlStrongRow(it) {
  const pctTxt = it.pct===null||it.pct===undefined ? '—' : sgn(it.pct,'%');
  const chg5 = it.chg_5m == null ? '' : ` ${sgn(it.chg_5m,'%')}`;
  const flowTxt = it.main_pct!=null
    ? `资金${sgn(it.main_pct,'%')}` : it.flow_label;
  return `<div class="wlstrongrow">
    <div class="wlstrongscore">${it.quote_current ? it.score.toFixed(1) : "—"}</div>
    <div class="wlstrongmain">
      <div class="wlstrongname">${it.name}${warningTags(it)}<span class="wlbranch">${it.branch}</span></div>
      ${earningsLine(it)}
      <div class="wlstrongmeta">${it.is_main_wave?'⚡主升浪':it.trend_label} · ${flowTxt} ·
        ${WL_SPEED_ICON[it.speed_label]||'·'}${it.speed_label}${chg5}</div>
    </div>
    <div class="wlstrongpct"><b class="${cls(it.pct)}">${pctTxt}</b>
      <small>${it.price!=null?it.price.toFixed(it.branch === 'ETF' ? 3 : 2):'—'}</small></div>
  </div>`;
}
const rotationNotified = new Map();
let lastRotation = '';
function showBankRotation(d) {
  const box = $('bankRotation'), r = d.bank_rotation;
  box.replaceChildren();
  box.className = 'wlrisk';
  if (!r) {
    box.textContent = '农业银行与科技链 · 农行报价缺失或过期，联动提醒暂停';
    return;
  }
  const signals = [];
  if (r.high) signals.push('农行涨幅达 2% · 留意科技能否接力，蓄力假设待验证');
  const lines = [];
  for (const [label, row] of [['当日', r.day], ['近5分钟', r.short]]) {
    if (row.signal) signals.push(label + ' ' + row.signal);
    const bank = row.bank == null ? '待采样' : sgn(row.bank,'%');
    const tech = row.median == null ? '联动待确认' :
      '科技中位数 ' + sgn(row.median,'%') + ' · ' + row.up + '涨 ' + row.down + '跌';
    lines.push(label + ' 农行 ' + bank + ' · ' + tech + '（' + row.covered + '/' + r.total + '）');
  }
  const title = document.createElement('div'), detail = document.createElement('div');
  title.className = 'hd';
  detail.className = 'nums';
  if (signals.length) box.classList.add('warn');
  const text = signals.join('　') || (r.day.median == null ? '等待同步行情' : '暂未见明显反向联动');
  title.textContent = (signals.length ? '⚠ ' : '') + '农业银行与科技链 · ' + text;
  detail.textContent = (d.live_session ? '' : '非交易时段快照 · ') + r.time + '　' + lines.join('　｜　');
  box.title = '科技链有效覆盖至少75%，报价相差不超过30秒，至少60%与农行反向才提示。农行当日涨幅达到2%单独提醒。';
  box.append(title, detail);
  if (!d.live_session) return;
  const key = signals.join('|');
  if (key === lastRotation) return;
  lastRotation = key;
  if (!key || !window.Notification || Notification.permission !== 'granted') return;
  if (Date.now() - (rotationNotified.get(key) || 0) < 600000) return;
  try {
    new Notification(title.textContent, {body:detail.textContent, tag:'wl-bank-rotation'});
    rotationNotified.set(key, Date.now());
  } catch (_) {}
}
function wlRiskBox(d) {
  const r = d.risk;
  if (!r) return '';
  const icon = r.level === 'danger' ? '🔴' : (r.level === 'warn' ? '🟡' : '🟢');
  const flow = (r.def_flow_avg === null || r.def_flow_avg === undefined)
    ? '资金数据缺' : `红利主力均值 <b>${sgn(r.def_flow_avg,'%')}</b>`;
  return `<div class="wlrisk ${r.level}">
    <div class="hd"><span>${icon} ${r.text}</span>
      <span style="font-weight:400;font-size:.68rem;color:var(--muted)">避险信号</span></div>
    <div class="nums">红利 <b class="${cls(r.def_pct)}">${sgn(r.def_pct,'%')}</b> ·
      成长 <b class="${cls(r.grow_pct)}">${sgn(r.grow_pct,'%')}</b> ·
      剪刀差 <b class="${cls(r.spread)}">${sgn(r.spread,'%')}</b> ·
      流入 <b>${r.def_flow_n ? `${r.def_inflow_n}/${r.def_flow_n}（有资金数据）` : '未知'}</b> · ${flow}</div>
  </div>`;
}
function wlAlertBox(d) {
  // 行情缺失/过期的重点标的告警是暂停的: 明说, 不能让"无告警"被误读成安全
  const stale = (d.focus_stale && d.focus_stale.length)
    ? `<div class="wlalertrow warn"><span class="wlalertname">⚠️ 行情缺失/过期，告警暂停：${d.focus_stale.join('、')}</span></div>` : '';
  const degraded = d.trail_degraded_n
    ? `<div class="wlalertrow warn"><span class="wlalertname">ℹ️ ${d.trail_degraded_n} 只日线缺失/未对齐，止盈线已降级为今日高点+5%估算</span></div>` : '';
  if (!d.alerts || !d.alerts.length)
    return `<div class="wlfocusbox"><div class="wlfocustitle">
      <span>${d.focus_stale && d.focus_stale.length ? "重点行情不全 · 已覆盖标的暂无告警" : "重点监视 · 已覆盖数据暂无告警"}</span>
      <small>阈值 跌3%警戒 / 跌5%严重 / 自20日高点回撤达减仓线(2倍ATR, 5~10%)</small></div>${stale}${degraded}</div>`;
  const onlyWarn = d.danger_n === 0;
  const rows = d.alerts.map(it => `<div class="wlalertrow ${it.alert}">
      <span class="wlalertname">${it.alert==='danger'?'🔴':'🟡'} ${it.name}${warningTags(it)}
        <span class="wlalertwhy">${it.alert_reason}</span>${earningsLine(it)}</span>
      <span class="wlalertpct ${cls(it.pct)}">${sgn(it.pct,'%')}</span>
    </div>`).join('');
  return `<div class="wlalertbox${onlyWarn?' warnonly':''}">
    <div class="wlalerttitle">
      <span>⚠️ 告警 ${d.alert_n} 只${d.danger_n?`（严重 ${d.danger_n}）`:''}</span>
      <small>重点监视 ${d.focus_n} 只</small></div>
    ${rows}${stale}${degraded}</div>`;
}
function loneEvidence(it) {
  const s = it.lone_strength;
  return `${s.group}同行中位数 ${sgn(s.median,'%')}，领先 ${s.lead.toFixed(2)} 个百分点；` +
    `涨幅达 2% 的同行 ${s.following}/${s.covered} 只，有效报价 ${s.covered}/${s.total} 只`;
}
function peakEvidence(it) {
  const p = it.top_divergence;
  return `5分钟波峰 ${p.first}（${p.first_high} 元）→ ${p.second}（${p.second_high} 元），` +
    `RSI(14) ${p.first_rsi} → ${p.second_rsi}，${p.factors.join('、')}背离，${p.confirmed} 确认`;
}
function warningTags(it) {
  const peak = it.top_divergence ? `<span class="signalwarn peak" title="${peakEvidence(it)}">⚠ 顶背离</span>` : '';
  const lone = it.lone_strength ? `<span class="signalwarn lone" title="${loneEvidence(it)}">⚠ 独狼</span>` : '';
  return peak + lone;
}
const loneNotified = new Map();
function showSignalWarnings(d) {
  const marked = d.items.filter(it => it.lone_strength || it.top_divergence || it.risk?.level === 3)
    .sort((a,b) => (b.risk?.level||0) - (a.risk?.level||0));
  const marketOpen = d.live_session && !(d.time >= '11:30' && d.time < '13:00');
  const panel = $('wlWarnings');
  panel.replaceChildren();
  if (marked.length) {
    const heading = document.createElement('b');
    heading.textContent = marketOpen ? '盘中警告 · 下行风险与高位异动' : '最近行情警告';
    panel.append(heading);
    for (const it of marked) {
      const line = document.createElement('div');
      line.textContent = it.name + ' ' + sgn(it.pct,'%') + ' ';
      line.insertAdjacentHTML('beforeend', warningTags(it));
      const evidence = [];
      if (it.risk?.level === 3) evidence.push('高风险 · ' + it.risk.signals.filter(s=>s.level>=2).map(s=>s.name).join('、'));
      if (it.top_divergence) evidence.push(peakEvidence(it));
      if (it.lone_strength) evidence.push(loneEvidence(it));
      line.append('　' + evidence.join(' · '));
      panel.append(line);
    }
  }
  if (marketOpen && window.Notification && Notification.permission === 'granted') {
    for (const it of marked) {
      if (!it.lone_strength) continue;
      const day = it.quote_time.slice(0, 10);
      if (loneNotified.get(it.code) === day) continue;
      try {
        new Notification(`独狼 · 高抛观察　${it.name} ${sgn(it.pct,'%')}`,
          {body:loneEvidence(it), tag:'wl-lone-' + it.code});
        loneNotified.set(it.code, day);
      } catch (_) {}
    }
  }
}
function wlFocusBox(d) {
  if (!d.focus || !d.focus.length) return '';
  const rows = d.focus.map(it => {
    const dd = (it.drawdown===null||it.drawdown===undefined) ? '' : `${it.drawdown.toFixed(1)}%`;
    const mark = it.alert === 'danger' ? '🔴' : (it.alert === 'warn' ? '🟡' : '·');
    return `<div class="wlfocusrow">
      <span class="nm">${mark} ${it.name}${warningTags(it)} ${riskLine(it,true)}${shapeTag(it)}${it.vol_warn?volTag(it):''}${earningsLine(it)}</span>
      <span class="dd" title="${it.trail ? `自近20日高点 ${it.trail.peak} 回撤；第一批减仓线 -${it.trail.x}%，第二批 -${it.trail.second}%（2倍ATR，限5~10%）` : '行情不足，无法计算'}">${dd}</span>
      <span class="pc ${cls(it.pct)}">${it.pct===null?'—':sgn(it.pct,'%')}</span>
    </div>`;
  }).join('');
  return `<div class="wlfocusbox"><div class="wlfocustitle">
    <span>🎯 重点监视 ${d.focus_n} 只</span><small>右列为20日高点回撤 · ETF 置顶，组内按涨幅升序</small>
    </div>${rows}</div>`;
}
function wlStrongBox(d) {
  const note = d.flow_ok ? '' : ' · 东财资金流暂不可达，已按趋势+涨速口径判定';
  if (!d.strong || !d.strong.length) {
    return `<div class="wlstrongbox empty"><div class="wlstrongtitle">
      <span>当前无强势标的</span><small>${d.total_n}只在监视${note}</small></div>
      <div class="wlstrongmeta" style="font-size:.74rem;color:var(--muted)">
      判定：趋势处上升通道(主升浪/上升趋势) 且 今日上涨 且 (主升浪 / 评分≥6 / 资金流入≥1%)</div></div>`;
  }
  return `<div class="wlstrongbox"><div class="wlstrongtitle">
    <span>🔥 当前强势 ${d.strong.length}/${d.total_n}</span>
    <small>观察池强势样本${note}</small></div>
    ${d.strong.map(wlStrongRow).join('')}</div>`;
}
const SHAPE_CLS = {'突破冲高成功':'s-break','继续强势':'s-strong','多空拉锯':'s-mix',
  '危险：回落走弱':'s-weak','观察中':'s-wait','数据不足':'s-wait'};
function shapeTag(it) {
  if (!it.shape) return '';
  const c = SHAPE_CLS[it.shape] || 's-wait';
  const n = (it.shape_n === null || it.shape_n === undefined) ? '' : ` ${it.shape_n}/${it.shape_available}`;
  const t = it.shape_note ? ` title="${it.shape_note}"` : '';
  return `<span class="shape ${c}${it.shape_partial?' partial':''}"${t}>${it.shape}${n}</span>`;
}
// 量能标签: 仅标注不计分(三轮实证均判定对次日收益无稳健预测力),
// 唯一例外是"高位放量滞涨"(超额-0.33%,胜率46%,前后两段同号)单独高亮为警示。
function volTag(it) {
  if (!it.vol_label) return '';
  if (it.vol_warn)
    return `<span class="voltag v-warn">${it.vol_ratio.toFixed(2)}× · ${it.vol_warn}</span>`;
  if (it.vol_ratio === null || it.vol_ratio === undefined)
    return `<span class="voltag" title="盘中不足5分钟或缺日均量">${it.vol_label}</span>`;
  const c = it.vol_tier === 'high' ? 'v-high' : (it.vol_tier === 'low' ? 'v-low' : '');
  return `<span class="voltag ${c}" title="同时段量比(已按已交易时长折算), 不计入评分">`
    + `${it.vol_label} ${it.vol_ratio.toFixed(2)}</span>`;
}
// 分钟走势单元格: 现价相对近N个交易分钟前的涨跌%, 分钟线暂不可用时显示"—"
function wlTrendCell(v, label, extra) {
  return `<div class="wlcell ${cls(v)}" data-label="近${label}涨跌">${v == null ? '—' : sgn(v, '%')}${extra || ''}</div>`;
}
function riskLine(it, compact=false) {
  const r = it.risk;
  if (!r) return compact ? '' : '<div class="riskline">' + (it.quote_current ? '分时待采样或数据中断' : '缺少当日行情 · 分时预警暂停') + '</div>';
  const tags = r.signals.filter(s=>s.name!=='顶背离');
  const chip = s => `<span class="riskchip r${s.level}" title="${s.reason}">${s.name}</span>`;
  if (compact) return tags.length ? chip(tags[0]) : '';
  const move = r.change == null ? '' : r.change > 0 ? ' ↑ 风险上升' : r.change < 0 ? ' ↓ 风险缓解' : ' → 维持';
  if (!r.level && !tags.length && !(r.change < 0)) return r.minutes < 15 ?
    `<div class="riskline">连续分时 ${r.minutes} 分钟 · 长窗口采样中</div>` : '';
  const level = ['暂无触发','留意','中风险','高风险'][r.level];
  return `<div class="riskline"><b class="riskchip r${r.level}">${level}${move}</b>${tags.map(chip).join('')}
    <small>${r.asof} · 与上一交易分钟比较</small></div>`;
}
function riskEvidence(it) {
  const r = it.risk, ctx = it.downside || {}, peer = it.peer_strength;
  const lines = (r?.signals || []).map(s=>`<div><b>${s.name}</b> · ${s.reason}</div>`);
  if (r) lines.push(`<div>${it.minute_source}连续分时 ${r.minutes} 分钟 · ${r.sigma ? '历史分钟波动估计 '+r.sigma.toFixed(2)+'%' : '使用默认波动阈值'} · 风险等级描述当前走势</div>`);
  if (peer?.industry) {
    for (const [n,w] of Object.entries(peer.windows)) {
      if (w.excess_pp != null) lines.push(`<div>近${n}日相对同业 ${sgn(w.excess_pp,' 个百分点')} · 同业中位数 ${sgn(w.median_pct,'%')}（观察池 ${w.peer_n} 只，行业快照 ${peer.membership_date}）</div>`);
    }
  }
  for (const [n,p] of Object.entries(ctx.probabilities||{})) {
    const score = (p.brier == null ? '' : ` · Brier ${p.brier}，基准 ${p.baseline}（越低越好）`)
      + (p.recent_n == null ? '' : ` · 近8日 ${p.recent_n} 个不重叠窗口`)
      + (p.recent_brier == null ? '' : `，Brier ${p.recent_brier}，基准 ${p.recent_base}`);
    const pool = p.pool_n ? ` · 观察池近8日 ${p.pool_n} 个候选窗口，Brier ${p.pool_brier}，基准 ${p.pool_base}` : '';
    lines.push(`<div>${ctx.asof} 起 ${n} 分钟 · ${p.pool_reason ? p.pool_reason+' · ' : ''}个股${p.reason} · 同类样本 ${p.n}，逐日验证 ${p.tests}${score}${pool}</div>`);
  }
  return `<div class="riskevidence">${lines.join('')}</div>`;
}
const HORIZONS = [['h5','5分钟'],['h15','15分钟'],['h30','30分钟'],['hc','至收盘']];
function horizonHtml(fc, ranges, ctx={}) {
  const side = {'倾向上行':['看涨','pos'],'倾向下行':['看跌','neg']}[fc.label] || ['方向不明',''];
  if (ranges && !Object.keys(ranges).length) return '<span class="hz"><strong>已收盘</strong></span>';
  return HORIZONS.map(([key, name]) => {
    const r = ranges?.[key];
    const p = ctx.probabilities?.[key.slice(1)];
    if (key !== 'hc' && ((ctx.probabilities && !p) || Number(key.slice(1)) > ctx.remaining)) return '';
    const [word, c] = key === 'hc' ? side : p?.prob != null ?
      [`下跌概率 ${Math.round(p.prob*100)}%`,p.prob>=.6?'neg':''] : ['方向不明',''];
    const tip = (p ? `相对 ${ctx.asof} 的 ${ctx.anchor} 元，期末收低的估计概率。${p.pool_reason||p.reason}。` : '')
      + (r == null ? '' : `同股近20日同时段绝对波动的80%分位为 ${r.toFixed(2)}%`);
    return `<span class="hz" title="${tip}"><i>${name}</i><strong class="${c}">${word}</strong>`
      + `<small>${r == null ? (key==='h30' && ctx.asof ? ctx.asof+' 起' : '—') : '±' + r.toFixed(2) + '%'}</small></span>`;
  }).join('');
}
// 前2日涨跌与主力净流入: 用于看今天是否轮动到。仅描述, 回测前2日资金对当日涨幅无预测力。
function priorHtml(it) {
  const p = it.prior;
  if (!p) return `<div><b>前2日</b><small>日线数据加载中</small></div>`;
  const day = (r, name) => `${name} <span class="${cls(r.pct)}">${sgn(r.pct,'%')}</span> 主力`
    + (r.main_yi == null ? '—' : `<span class="${cls(r.main_yi)}">${sgn(r.main_yi,'亿')}</span>`);
  const tagCls = {'轮动到':'up','延续关注':'up','资金退潮':'dn'}[it.rotation] || '';
  const tag = it.rotation ? `<span class="wltag ${tagCls}">${it.rotation}</span>` : '';
  const src = it.prior_flow_source === '新浪' ? '（主力资金为新浪口径，东财不可达时的备选）' : '';
  return `<div title="${src}轮动到=前2日主力净流入不足2天、今日资金流入且上涨；延续关注=前2日连续净流入、今日仍流入上涨；资金退潮=前2日有净流入、今日资金未流入或下跌。仅描述，回测中前2日资金对当日涨幅无预测力。">
    <b>${day(p[1], '昨')} ${tag}</b><small>${day(p[0], '前')}</small></div>`;
}
// 评分依据: 命中的条件常显, 完整条件(含未命中) + 形态判定五项放进折叠区。
// 3秒重绘会重建DOM, 展开状态按code记住, 否则点开后立刻被收起。
const _wlOpen = new Set();
function wlToggle(code, open) { if (open) _wlOpen.add(code); else _wlOpen.delete(code); }
function wlRow(it, sector, showCat) {
  const fc = it.forecast;
  const candle = fc.candle;
  const candleWhy = candle?.reason || fc.reason;
  const sure = {'倾向收阳':['今日大概率收阳','pos'],'倾向收阴':['今日大概率收阴','neg']}[candle?.label];
  const sureLine = sure ? `<small class="${sure[1]}" title="${candleWhy}">${sure[0]} · 把握${Math.round(candle.prob*100)}%</small>` : '';
  const observed = fc.actual_candle ? `<small>今日实际收${{'阳线':'阳','阴线':'阴'}[fc.actual_candle] || '平'}</small>` : '';
  const digits = /^(5|159)/.test(it.code) ? 3 : 2;
  const averages = [5,10,20,60].map(n =>
    `<span class="maValue">MA${n} ${it.ma[n] == null ? '—' : it.ma[n].toFixed(digits)}</span>`).join('　');
  const turnover = it.turnover == null ? '—' : it.turnover.toFixed(2)+'%';
  const volume = it.volume_lots == null ? '—' : (it.volume_lots/10000).toFixed(2)+'万手';
  const waveTag = it.is_main_wave ? '<span class="wltag wave">⚡主升浪</span>' :
    `<span class="wltag">${it.trend_label}</span>`;
  const flowTag = (it.main_pct == null && it.alt_flow) ?
    `<span class="wltag ${it.alt_flow.main_pct > 0 ? 'flow' : ''}" title="东财资金流不可达，改用新浪口径（与东财数值不完全一致，只展示，不计入评分和强势判定）">资金(新浪) ${sgn(it.alt_flow.main_pct,'%')}</span>` :
    it.main_inflow ?
    `<span class="wltag flow">✓资金流入${it.main_pct!=null?' '+it.main_pct.toFixed(1)+'%':''}</span>` :
    `<span class="wltag ${it.main_pct < 0 ? 'flowout' : ''}">${it.flow_label}</span>`;
  const pctTxt = it.pct===null||it.pct===undefined ? '—' : sgn(it.pct,'%');
  const px = it.price!=null ? it.price.toFixed(/^(5|159)/.test(it.code) ? 3 : 2) : '—';
  const speed = `${WL_SPEED_ICON[it.speed_label]||'·'}${it.speed_label}`;
  const sup = it.super_net_yi;
  const supCell = `<div class="wlcell ${cls(sup)}" data-label="特大资金">${sup == null ? '—' : sgn(sup,'亿')}</div>`;
  const metChips = (it.conds||[]).filter(c => c.met).map(c =>
    `<span class="wltag ${c.pts>0?'up':'dn'}">${c.name} ${c.pts>0?'+':''}${c.pts}</span>`).join('');
  const shapeHtml = (it.shape_conds||[]).map(c =>
    `<div class="cond"><span>${c.met === null ? '缺' : (c.met?'✓':'·')} ${c.name}</span></div>`).join('');
  const rowCls = (it.is_strong?' strong':'') + (it.is_focus?' focus':'')
    + (it.alert==='danger'?' alertdanger':(it.alert==='warn'?' alertwarn':''));
  return `<div class="wlrow${rowCls}">
    <div class="wlline">
      <div class="wlscore ${scoreCls(it.score)}">${it.quote_current ? it.score.toFixed(1) : "—"}</div>
      <div class="wlnamecell"><div class="wlname">${it.name}${warningTags(it)}${it.is_focus?'<span class="focustag">重点</span>':''}${showCat?`<span class="wlcat">${it.category}</span>`:''}<span class="wlbranch">${it.branch}</span></div>
        <div class="wlbranch" style="margin:0">${it.code} · ${it.quote_source || ""} ${it.quote_time || "行情缺失"}${it.quote_current ? "" : "（无有效现行情）"}</div>
        ${earningsLine(it)}</div>
      <div class="wlcell wlpct ${cls(it.pct)}" data-label="涨跌幅">${pctTxt}</div>
      <div class="wlcell" data-label="现价">${px}</div>
      ${wlTrendCell(it.chg_1m,'1分钟')}
      ${wlTrendCell(it.chg_5m,'5分钟',`<small>${speed}</small>`)}
      ${wlTrendCell(it.chg_15m,'15分钟')}
      <div class="wlcell volcell" style="text-align:left" data-label="估算量比">${volTag(it) || '—'}</div>
      ${supCell}
    </div>
    ${riskLine(it)}
    <div class="wlfacts">
      <div class="wlforecast">
        <div class="horizons" title="${fc.reason || ''}">${it.quote_current ? horizonHtml(fc, it.ranges, it.downside) : '无当日有效报价'}</div>
        ${fc.review ? observed : sureLine}</div>
      <div title="累计换手率达到5%标记为高换手。量比按前五个交易日均量和已交易分钟数折算。">
        <b>${it.tape_reading}</b><small>成交量 ${volume}　换手率 ${turnover}</small></div>
      <div title="个股前复权日K，盘中以最新价估算。多头为MA5＞MA10＞MA20，空头反向。">
        <b>${it.ma_alignment}</b><small>${averages}</small></div>
      ${priorHtml(it)}
      <div><b>${it.branch === 'ETF' ? '跨行业ETF组' : it.branch} · ${sectorFlow(sector)}</b><small>观察池轮动 · ${sectorChange(sector)}</small></div>
    </div>
    <div class="wlwhy">${it.factor_alert ? '<span class="riskchip r2">'+it.factor_outlook+'</span>' : ''}${shapeTag(it)}${waveTag}${flowTag}${metChips}</div>
    <details class="wldetails" ${_wlOpen.has(it.code)?'open':''}
        ontoggle="wlToggle('${it.code}', this.open)"><summary>走势验证 / 全部评分条件 / 形态判定</summary>
      ${riskEvidence(it)}
      <div class="forecastEvidence"><b>走势判断口径</b> · 下跌概率以最后完整5分钟线的收盘价为起点，估算指定周期末收低的概率。
        样本不足或未通过验证时不报概率。± 为历史绝对波动的80%分位。至收盘采用25个同股同刻相似日投票，通过逐日验证才显示方向。
        “今日大概率收阳/阴”比较截时价和今开，估算收盘仍在今开同侧的概率。达到 90% 才显示，不能据此判断今后涨跌。
        ${candleWhy}${fc.cutoff_price != null ? `开盘 ${fc.open_price.toFixed(digits)}，截时 ${fc.cutoff_price.toFixed(digits)}。` : ''}</div>
      <div class="condlist">${(it.conds||[]).map(condRow).join('')}</div>
      ${shapeHtml?`<div class="condlist">${shapeHtml}</div>`:''}</details>
  </div>`;
}
const WL_HDR = `<div class="wlhdrrow"><span>评分</span><span>股票</span><span>涨跌幅</span>
  <span>现价</span><span title="现价相对1个交易分钟前的涨跌%">近1分钟</span>
  <span title="现价相对5个交易分钟前的涨跌% + 涨速判断">近5分钟</span>
  <span title="现价相对15个交易分钟前的涨跌%">近15分钟</span>
  <span style="text-align:left" title="同时段量比, 对比前5日均量, 不计入评分">量能(量比)</span>
  <span title="东财特大单当日净流入累计">特大资金</span></div>`;
// 告警去重: 同一只票在同一告警级别下只提醒一次, 升级(warn->danger)会再提醒一次,
// 避免30秒轮询把同一个告警反复弹出来。
const _wlNotified = {};
const WL_CLEAR_AFTER = 5 * 60 * 1000;   // 告警解除满5分钟才算"重置", 阈值附近来回波动不会反复响铃
let _wlAudio = null;
function wlBeep(danger) {
  try {  // WebAudio 蜂鸣: 复用同一个 AudioContext(浏览器限制数量, 每次新建几次后就静音)
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return;
    if (!_wlAudio) _wlAudio = new Ctx();
    if (_wlAudio.state === 'suspended') _wlAudio.resume();
    const o = _wlAudio.createOscillator(), g = _wlAudio.createGain(), t0 = _wlAudio.currentTime;
    o.type = 'sine';
    o.frequency.value = danger ? 880 : 620;
    g.gain.setValueAtTime(0.09, t0);
    g.gain.exponentialRampToValueAtTime(0.001, t0 + 0.45);
    o.connect(g); g.connect(_wlAudio.destination);
    o.start(); o.stop(t0 + 0.45);
  } catch (_) {}
}
function notifyAlerts(d) {
  if (!d.live_session || (d.time >= '11:30' && d.time < '13:00')) return;
  const fresh = [], now = Date.now();
  for (const it of d.focus) {
    if (!it.quote_current) continue;
    const prev = _wlNotified[it.code];
    if (!it.alert) {
      if (prev && !prev.clearedAt) prev.clearedAt = now;
      if (prev && now - prev.clearedAt >= WL_CLEAR_AFTER) delete _wlNotified[it.code];
      continue;
    }
    const day = it.quote_time.slice(0, 10);
    if (!prev || prev.day !== day || (prev.level === 'warn' && it.alert === 'danger')) fresh.push(it);
    _wlNotified[it.code] = {day, level: (prev && prev.day === day && prev.level === 'danger') ? 'danger' : it.alert};
  }
  if (!fresh.length) return;
  for (const x of fresh) {
    try {
      if (window.Notification && Notification.permission === 'granted')
        new Notification(`${x.alert === 'danger' ? '🔴' : '🟡'} ${x.name} ${sgn(x.pct,'%')}`,
          {body: x.alert_reason, tag: 'wl-alert-' + x.code, requireInteraction: x.alert === 'danger'});
    } catch (_) {}
  }
  wlBeep(fresh.some(x => x.alert === 'danger'));
}
let _wlTimer = null, _wlBusy = false;
const WL_POLL_VISIBLE = 3000, WL_POLL_HIDDEN = 10000;   // 切到别的标签页/最小化时降频但不停: 止损告警不能因为没盯着页面就哑掉
// 普通监视栏筛选: 全部(重点监视置顶, 其余按分类分组) / 仅重点监视 / 单个分类。选择记在浏览器里。
// 服务端 items 已按评分降序, 这里只做过滤与分组, 不改组内顺序(重点监视优先用稳定排序)。
let _wlFilter = 'all';
try { _wlFilter = localStorage.getItem('wlFilter') || 'all'; } catch (_) {}
function wlSetFilter(f) {
  _wlFilter = f;
  try { localStorage.setItem('wlFilter', f); } catch (_) {}
  if (_wlLastData) wlRenderList(_wlLastData);
}
$('wlFilter').addEventListener('click', e => {
  const b = e.target.closest('button[data-f]');
  if (b) wlSetFilter(b.dataset.f);
});
function wlGroup(title, arr, row) {
  if (!arr.length) return '';
  const pcts = arr.filter(it => it.quote_current && it.pct != null).map(it => it.pct);
  const avg = pcts.length ? pcts.reduce((a, b) => a + b, 0) / pcts.length : null;
  return `<div class="wlgrouphead"><span>${title}</span><small>${arr.length} 只${avg == null ? '' :
    ` · 平均 <span class="${cls(avg)}">${sgn(avg,'%')}</span>`}</small></div>` + arr.map(it => row(it)).join('');
}
function wlRenderList(d) {
  const cats = d.categories;
  if (!['all', 'watching', 'focus','risk'].includes(_wlFilter) && !cats.includes(_wlFilter)) _wlFilter = 'all';
  const risky = it => it.factor_alert || it.risk?.level >= 2 || it.lone_strength || it.top_divergence || it.alert;
  const n = f => d.items.filter(f).length;
  const chips = [['all', '全部', d.items.length], ['watching', '当前监视', n(it => it.watch_rank != null)],
    ['focus', '★重点监视', n(it => it.is_focus)], ['risk','⚠ 风险',n(risky)],
    ...cats.map(c => [c, c, n(it => it.category === c)])].filter(c => c[2] > 0 || c[0] === 'risk');
  $('wlFilter').innerHTML = chips.map(([key, label, count]) =>
    `<button data-f="${key}" class="${key === _wlFilter ? 'on' : ''}">${label}<small>${count}</small></button>`).join('');
  const sectors = new Map(d.sectors.map(s => [s.branch, s]));
  const row = (it, showCat) => wlRow(it, sectors.get(it.branch), showCat);
  const focus = d.items.filter(it => it.is_focus).sort((a,b)=>(b.branch==='ETF')-(a.branch==='ETF'));
  let html;
  if (_wlFilter === 'risk') {
    const rank = it => it.alert==='danger' ? 4 : it.risk?.level || 1;
    html = wlGroup('风险观察',d.items.filter(risky).sort((a,b)=>rank(b)-rank(a)),it=>row(it,true))
      || '<div class="wlgrouphead">已覆盖行情暂无中高风险、独狼或顶背离提示</div>';
  } else if (_wlFilter === 'watching') {
    html = wlGroup('当前监视', d.items.filter(it => it.watch_rank != null).sort((a, b) => a.watch_rank - b.watch_rank),
      it => row(it, true));
  } else if (_wlFilter === 'focus') {
    html = wlGroup('★ 重点监视', focus.slice().sort((a, b) => cats.indexOf(a.category) - cats.indexOf(b.category)),
      it => row(it, true));
  } else if (_wlFilter === 'all') {
    html = wlGroup('★ 重点监视', focus, it => row(it, true)) + cats.map(c =>
      wlGroup(c, d.items.filter(it => it.category === c && !it.is_focus), row)).join('');
  } else {
    const arr = d.items.filter(it => it.category === _wlFilter).sort((a, b) => b.is_focus - a.is_focus);
    html = wlGroup(_wlFilter, arr, it => row(it, false));
  }
  $('wlList').innerHTML = WL_HDR + html;
}
function feedStatus(d) {
  const missing = d?.focus.filter(x=>x.quote_current && x.chg_5m==null).map(x=>x.name) || [];
  const gap = $('feedGap');
  document.querySelector('.wlpanel').classList.toggle('interrupted', !d);
  gap.textContent = !d ? '行情连接中断 · 实时告警暂停，列表为上次快照' :
    !d.current_n ? '暂无当日有效行情 · 历史报价仅供查阅，实时告警暂停' :
    !d.live_session ? '非连续交易时段 · 当前显示最近快照，实时告警暂停' :
    missing.length ? '重点分时尚未连续覆盖 5 分钟，部分信号暂停 · '+missing.join('、') : '';
  gap.hidden = !gap.textContent;
}
async function refreshWatchlist() {
  syncMarketDay();
  refreshNotices();
  if (_wlBusy) return;   // 3秒轮询下, 上一次未返回就跳过, 避免请求堆积
  _wlBusy = true;
  try {
    const d = await apiJson('/api/watchlist', 12500);
    syncMarketDay();
    marketAuto = d.market.date === marketDay ? d.market : null;
    renderMarket();
    feedStatus(d);
    const span = d.oldest_current && d.oldest_current!==d.quote_time ? d.oldest_current+' 至 '+d.quote_time.slice(11) : d.quote_time;
    $('wlStatus').textContent = `行情 ${span || "未知"} · 报价 ${d.current_n}/${d.total_n} · 分时 ${d.items.filter(it => it.chg_5m!=null).length}/${d.total_n} · 5分钟线 ${d.items.filter(it => it.five_minute_asof).length}/${d.total_n} · 趋势 ${d.trend_n}/${d.total_n} · 资金 ${d.flow_n}/${d.total_n} · 页面刷新 ${d.time}`;
    _wlLastData = d;
    showFactors(d.news_factors);
    $('earningsError').textContent = d.items.some(it => it.forecast_date === 'error' || it.appointment_date === 'error')
      ? '部分披露日期待核实 · ' : '';
    showBankRotation(d);
    $('wlRisk').innerHTML = wlRiskBox(d);
    $('wlAlerts').innerHTML = wlAlertBox(d);
    $('wlFocus').innerHTML = wlFocusBox(d);
    // 标签页标题带告警数, 不切窗口也能看见
    document.title = d.alert_n ? `🔴${d.alert_n} 股票监视系统` : (d.focus_stale && d.focus_stale.length ? '⚠️行情不全 股票监视系统' : '股票监视系统');
    notifyAlerts(d);
    showSignalWarnings(d);
    $('wlStrong').innerHTML = wlStrongBox(d);
    $('wlSectors').innerHTML = wlSectorsBox(d);
    $('wlListHead').textContent = `普通监视栏 · ${d.total_n} 只 · 重点监视置顶，组内按形态与资金评分降序 · 1/5/15分钟为近N个交易分钟的价格涨跌% · 行情每3秒刷新，资金流每30秒更新`;
    wlRenderList(d);
  } catch (e) {
    marketAuto = null;
    renderMarket(true);
    feedStatus(null);
    for (const id of ['bankRotation','wlWarnings','wlAlerts','wlRisk','wlFocus','wlStrong','wlSectors']) $(id).replaceChildren();
    $('bankRotation').className = '';
    showFactors(null);
    const last = _wlLastData ? ` · 保留上次快照 ${_wlLastData.quote_time}` : '';
    $('wlStatus').textContent = `刷新失败: ${e.message}${last}`;
    document.title = '⛔行情中断 告警暂停';
  } finally { _wlBusy = false; }
}
function wlStart() {
  refreshWatchlist();
  if (_wlTimer) clearInterval(_wlTimer);
  _wlTimer = setInterval(refreshWatchlist, document.hidden ? WL_POLL_HIDDEN : WL_POLL_VISIBLE);
}
document.addEventListener('visibilitychange', wlStart);
// 浏览器通知与声音都需要用户手势后才允许, 首次点击页面时申请一次
document.addEventListener('click', function _once() {
  try { if (window.Notification && Notification.permission === 'default')
    Notification.requestPermission(); } catch (_) {}
  document.removeEventListener('click', _once);
}, {once: true});
wlStart();
</script></body></html>"""

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"[web] {args[0] if args else ''}")

    def _send(self, body, ctype="application/json; charset=utf-8", status=200):
        data = body.encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    def _send_error(self, exc):
        if isinstance(exc, RemoteDataError):
            message, status = f"远端行情暂不可用：{exc}", 502
        else:
            message, status = f"内部错误: {type(exc).__name__}: {exc}", 500
        self._send(json.dumps({"error": message}, ensure_ascii=False), status=status)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/api/health":
            self._send(json.dumps({
                "ok": True, "pid": os.getpid(),
                "time": market_now().isoformat(timespec="seconds")
            }, ensure_ascii=False))
            return
        if u.path == "/":
            self._send(PAGE, "text/html; charset=utf-8")
            return
        if u.path == "/api/notices":
            self._send(json.dumps(notice_snapshot(), ensure_ascii=False))
            return
        if u.path == "/api/watchlist":
            try:
                snapshot = watchlist_run()
                _attach_earnings(snapshot["items"])
                self._send(json.dumps(snapshot, ensure_ascii=False, allow_nan=False))
            except Exception as e:
                traceback.print_exc()
                self._send_error(e)
            return
        self._send('{"error":"not found"}', status=404)


class MonitorServer(ThreadingHTTPServer):
    # Windows 的 SO_REUSEADDR 允许两个实例同时绑定，导致请求落到旧进程。
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


if __name__ == "__main__":
    try:
        with MonitorServer(("127.0.0.1", PORT), Handler) as server:
            print(f"股票监视系统已启动: http://127.0.0.1:{PORT} (PID {os.getpid()})", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        print("\n股票监视系统已停止", flush=True)
