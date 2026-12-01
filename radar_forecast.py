"""普通监视栏：用同股、同一盘中时点的历史样本估计截时价至收盘的方向。"""
import math
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import NamedTuple

import requests

from continuation_analysis import _nearest
from predict_updown import S, UA, quote_symbol


SLOTS = ("09:45", "10:00", "10:15", "10:30", "10:45", "11:00", "11:15", "11:30",
         "13:15", "13:30", "13:45", "14:00", "14:15", "14:30", "14:45", "15:00")
FEATURES = ("vwap_dist", "trend_15m", "range_pos")
SIDES = (-1, 0, 1)
NEIGHBORS = 25
MIN_TRAIN = 30
TEST_DAYS = 60


class Bar(NamedTuple):
    open: float
    high: float
    low: float
    close: float
    volume: float
    amount: float


def _fetch_sessions(code, count):
    response = S.get("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData",
                     params={"symbol": quote_symbol(code), "scale": 15, "ma": "no", "datalen": count},
                     headers={"User-Agent": UA}, timeout=(3, 6))
    response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list) or not rows:
        raise ValueError("无分钟线")
    sessions = {}
    for r in rows:
        stamp = datetime.fromisoformat(r["day"])
        day, hm = stamp.date().isoformat(), stamp.strftime("%H:%M")
        if hm not in SLOTS or stamp.second:
            continue
        bars = sessions.setdefault(day, {})
        try:
            bar = Bar(*(float(r[k]) for k in Bar._fields))
        except (KeyError, TypeError, ValueError):
            bars[hm] = None
            continue
        valid = (hm not in bars and all(map(math.isfinite, bar))
                 and 0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high
                 and bar.volume > 0 and bar.amount > 0)
        bars[hm] = bar if valid else None
    return sessions


def _snapshot(bars, cutoff):
    prefix = [bars.get(hm) for hm in SLOTS if hm <= cutoff]
    if not all(prefix):
        return None
    last = prefix[-1]
    high, low = max(b.high for b in prefix), min(b.low for b in prefix)
    vwap = sum(b.amount for b in prefix) / sum(b.volume for b in prefix)
    if not low * 0.999 <= vwap <= high * 1.001:
        return None
    prev = prefix[-2].close if len(prefix) > 1 else last.open
    return {"vwap_dist": (last.close / vwap - 1) * 100,
            "trend_15m": (last.close / prev - 1) * 100,
            "range_pos": (last.close - low) / (high - low) * 100 if high > low else 50}


def _sign(change):
    return (change > 0) - (change < 0)


def _distribution(rows):
    counts = Counter(r["side"] for r in rows)
    return {side: (counts[side] + 1) / (len(rows) + 3) for side in SIDES}


def _estimate(history, features):
    neighbors = _nearest(history, features, limit=NEIGHBORS, feature_names=FEATURES)
    probs = _distribution(neighbors)
    side = max(SIDES, key=probs.get)
    return (side if probs[side] >= 0.60 else 0), probs


def _wilson_lower(hits, n):
    p, z = hits / n, 1.96
    return (p + z*z/(2*n) - z*math.sqrt((p*(1-p) + z*z/(4*n))/n)) / (1 + z*z/n)


def _candle_forecast(rows, side):
    """预测收盘K线实体的方向，开盘价和截时价在预测时均已知。"""
    if not side:
        return {"label": "观望", "reason": "截时价与开盘价持平"}
    n = hits = baseline = 0
    counts = Counter()
    start = max(MIN_TRAIN, len(rows) - TEST_DAYS)
    for i, r in enumerate(rows):
        if i >= start and r["open_side"] == side:
            n += 1
            hits += r["candle"] == side
            # 同期基线仅使用验证日之前最常见的收盘K线方向。
            baseline += r["candle"] == max(SIDES, key=lambda s: counts[s])
        counts[r["candle"]] += 1
    result = {"label": "观望", "n": n, "hits": hits, "baseline": baseline}
    if n < 20:
        reason = "同向验证样本不足20次"
    elif hits <= baseline or _wilson_lower(hits, n) <= 0.5:
        reason = "收盘K线方向未显示足够优势"
    else:
        reason = "截时方向延续至收盘的历史验证通过"
        result["label"] = "倾向收阳" if side > 0 else "倾向收阴"
    return dict(result, reason=reason)


def _validate(rows, side):
    """只检验会发出方向的历史信号；每个验证日仅与更早的交易日比较。"""
    n = hits = prior_hits = trend_hits = side_n = side_hits = 0
    brier = prior_brier = 0.0
    for i in range(max(MIN_TRAIN, len(rows) - TEST_DAYS), len(rows)):
        r, history = rows[i], rows[:i]
        pred, probs = _estimate(history, r["features"])
        if not pred:
            continue
        prior = _distribution(history)
        actual = r["side"]
        n += 1
        hits += pred == actual
        prior_hits += max(SIDES, key=prior.get) == actual
        trend_hits += _sign(r["features"]["trend_15m"]) == actual
        if pred == side:
            side_n += 1
            side_hits += pred == actual
        brier += sum((probs[s] - (actual == s))**2 for s in SIDES)
        prior_brier += sum((prior[s] - (actual == s))**2 for s in SIDES)
    stats = dict(n=n, hits=hits, prior_hits=prior_hits, trend_hits=trend_hits,
                 side_n=side_n, side_hits=side_hits)
    if n < 20 or side_n < 12:
        return stats, "同股同刻的方向验证样本不足"
    if hits <= max(prior_hits, trend_hits) or brier >= prior_brier:
        return stats, "历史方向或概率表现未超过基线"
    if _wilson_lower(side_hits, side_n) <= 0.5:
        return stats, "该方向的历史命中优势不足"
    return stats, ""


def assess(sessions, day, cutoff, review):
    current = sessions.get(day, {})
    target = _snapshot(current, cutoff)
    result = dict(label="观望", cutoff=cutoff, review=review, date=day)
    if target is None:
        return dict(result, reason="当日截时分钟线待更新", retry=True)
    rows = []
    for d in sorted(k for k in sessions if k < day):
        bars = sessions[d]
        if not all(bars.get(hm) for hm in SLOTS):
            continue
        features = _snapshot(bars, cutoff)
        if features is not None:
            px, opening, closing = bars[cutoff].close, bars[SLOTS[0]].open, bars["15:00"].close
            rows.append({"features": features, "side": _sign(closing - px),
                         "open_side": _sign(px - opening), "candle": _sign(closing - opening)})
    opening = current[SLOTS[0]].open
    result.update(open_price=opening, cutoff_price=current[cutoff].close)
    if review and current.get("15:00"):
        closing = current["15:00"].close
        result["close_price"] = closing
        result["actual"] = round((closing / current[cutoff].close - 1) * 100, 2)
        result["actual_candle"] = {-1: "阴线", 0: "开收同价", 1: "阳线"}[_sign(closing - opening)]
    if len(rows) < MIN_TRAIN + 20:
        return dict(result, reason="完整历史交易日不足50天", history_n=len(rows))
    result["candle"] = _candle_forecast(rows, _sign(current[cutoff].close - opening))
    side, _ = _estimate(rows, target)
    if not side:
        return dict(result, reason="25个历史相似日未形成方向共识")
    validation, reason = _validate(rows, side)
    return dict(result, label="观望" if reason else ("倾向上行" if side > 0 else "倾向下行"),
                reason=reason or "同股同刻的历史样本有倾向，仅作观察", validation=validation)


_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="radar-forecast")
_lock = threading.Lock()
_pending = set()
_results = {}
_history = {}


def _refresh(code, key):
    day, cutoff, review = key
    result = dict(label="观望", reason="分钟行情暂不可用", date=day, cutoff=cutoff,
                  review=review, retry=True)
    try:
        cached_day, prior = _history.get(code, (None, {}))
        # 历史分钟线每天下载一次，此后每个完成时点只补当日数据。
        fresh = _fetch_sessions(code, 32 if cached_day == day else 1600)
        if cached_day != day:
            prior = {d: bars for d, bars in fresh.items() if d < day}
            if day in fresh:
                _history[code] = (day, prior)
        result = assess({**prior, day: fresh.get(day, {})}, day, cutoff, review)
        if review and "actual" not in result:
            result["retry"] = True
    except (requests.RequestException, ValueError, KeyError, TypeError, OverflowError):
        pass
    finally:
        with _lock:
            _pending.discard(code)
            _results[code] = (key, time.monotonic(), result)


def forecast_snapshots(current, now):
    day, wall = now.date().isoformat(), now.strftime("%H:%M")
    out = {}
    with _lock:
        for code, quote in current.items():
            stamp = quote["stamp"]
            hm = min(wall, stamp[8:10] + ":" + stamp[10:12])
            cutoff = max((s for s in SLOTS[:-1] if s <= hm), default=None)
            if cutoff is None:
                out[code] = dict(label="待开盘采样", reason="首个判断时点为09:45")
                continue
            key = (day, cutoff, wall >= "15:00")
            cached = _results.get(code)
            if cached and cached[0] == key:
                result = cached[2]
                for field, quote_field in (("open_price", "open"), ("close_price", "price")):
                    if field in result and (not quote.get(quote_field) or
                                            abs(result[field] - quote[quote_field]) > 0.0005):
                        result = dict(label="待核对", reason="分钟线与报价的开收盘价未对齐",
                                      date=day, cutoff=cutoff, review=key[2], retry=True)
                        break
                out[code] = result
                if not result.get("retry") or time.monotonic() - cached[1] < 45:
                    continue
            else:
                out[code] = dict(label="待验证", reason="正在核验同股同刻历史样本", cutoff=cutoff, review=key[2])
            if code not in _pending:
                _pending.add(code)
                _pool.submit(_refresh, code, key)
    return out
