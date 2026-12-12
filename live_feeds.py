"""普通监视栏的短周期数据源: 分钟走势、未来波动区间、前两日涨跌与主力资金。

三者都不阻塞报价响应: get() 立即返回已有值, 过期后在线程池里补取。"""
import math
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from downside_model import predict, train
from predict_updown import S, UA, market_now, quote_symbol

DAY_BARS = 48                  # 每个交易日的5分钟K线数(09:35 … 15:00)
RANGE_DAYS = 20                # 估算波动区间所用的前序完整交易日数
RANGE_QUANTILE = 0.8           # 区间覆盖概率: 实际波动落在 ±区间 内的把握
RANGE_SPAN = 1                 # 同一时点前后各取几根K线一并统计, 增加样本
MINUTE_WINDOWS = (1, 5, 15)    # 页面展示的分钟走势窗口


class AsyncCache:
    """get(key, token) 立即返回缓存值; 超过 ttl 或 token 变化(如换日)时后台补取。
    补取失败保留旧值(token 未变时), 并在 retry 秒后再试。"""

    def __init__(self, fetch, ttl, retry=60, workers=3, max_age=None):
        self._fetch, self._ttl, self._retry = fetch, ttl, retry
        self._max_age = max_age
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="stocknews-feed")
        self._lock = threading.Lock()
        self._data = {}
        self._pending = set()
        self._retry_at = {}

    def get(self, key, token=None):
        now = time.monotonic()
        with self._lock:
            stamp, value, cached_token = self._data.get(key, (-math.inf, None, None))
            if cached_token != token or (self._max_age is not None and now-stamp >= self._max_age):
                value = None
            ttl = self._ttl() if callable(self._ttl) else self._ttl
            ready = cached_token != token or now >= self._retry_at.get(key, stamp + ttl)
            if key not in self._pending and ready:
                self._pending.add(key)
                self._pool.submit(self._run, key, token)
            return value

    def _run(self, key, token):
        try:
            value = self._fetch(key)
        except NETWORK_ERRORS:
            value = None
        except Exception:
            # 线程池没有调用方读取 Future，意外的解析错误也必须释放 pending 并留下记录。
            logging.exception("异步数据刷新失败 %s", key)
            value = None
        with self._lock:
            self._pending.discard(key)
            stamp, old, old_token = self._data.get(key, (-math.inf, None, None))
            if value is not None:
                self._retry_at.pop(key, None)
                self._data[key] = (time.monotonic(), value, token)
            else:
                self._retry_at[key] = time.monotonic() + self._retry
                self._data[key] = (stamp, old, token) if old_token == token else (-math.inf, None, token)


def _throttled(fetch, gap, cooldown):
    """串行取数、请求间隔 gap 秒; 网络层失败(被限流/断连)后整体冷却 cooldown 秒, 不再继续冲击。
    腾讯 ifzq 与东财对高频请求会直接 501/断连, 且同一域名上页面既有的日K、资金流也会一起受影响。"""
    lock = threading.Lock()
    blocked_until = [0.0]

    def wrapper(key):
        with lock:
            if time.monotonic() < blocked_until[0]:
                raise ValueError("数据源冷却中")
            try:
                return fetch(key)
            except requests.RequestException:
                blocked_until[0] = time.monotonic() + cooldown
                raise
            finally:
                time.sleep(gap)
    return wrapper


# 每类数据都有备选来源: 主源失败(限流/断连)时按顺序试下一个, 返回值带 "source" 供页面标注。
# 主源各自限速并带冷却, 备选源同样; 全部失败才显示"—"。
NETWORK_ERRORS = (requests.RequestException, ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError)


def _first_available(sources, key, what):
    for fetch in sources:
        try:
            return fetch(key)
        except NETWORK_ERRORS:
            continue
    raise ValueError(f"{what}所有来源均不可用")


# ── 分钟走势(腾讯逐分钟 -> 新浪1分钟线) ─────────────────────────────────────────────

def _fetch_minutes(code):
    symbol = quote_symbol(code)
    r = S.get("https://web.ifzq.gtimg.cn/appstock/app/minute/query", params={"code": symbol},
              headers={"User-Agent": UA}, timeout=(2, 4))
    r.raise_for_status()
    data = r.json()["data"][symbol]["data"]
    prices = []
    for line in data["data"]:
        hm, price = line.split()[:2]
        price = float(price)
        if math.isfinite(price) and price > 0:
            prices.append((f"{hm[:2]}:{hm[2:]}", price))
    if not prices:
        raise ValueError("无分钟走势")
    d = data["date"]
    return {"date": f"{d[:4]}-{d[4:6]}-{d[6:]}", "prices": prices, "source": "腾讯"}


def _fetch_minutes_sina(code):
    """新浪1分钟K线(时间为该分钟结束时刻, 取收盘价), 只保留最新一个交易日。"""
    r = S.get("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData",
              params={"symbol": quote_symbol(code), "scale": 1, "ma": "no", "datalen": 300},
              headers={"User-Agent": UA}, timeout=(3, 6))
    r.raise_for_status()
    rows = r.json()
    if not isinstance(rows, list) or not rows:
        raise ValueError("无分钟走势")
    day = rows[-1]["day"][:10]
    prices = []
    for row in rows:
        price = float(row["close"])
        if row["day"][:10] == day and math.isfinite(price) and price > 0:
            prices.append((row["day"][11:16], price))
    if not prices:
        raise ValueError("无分钟走势")
    return {"date": day, "prices": prices, "source": "新浪"}


def _minute_ttl():
    """交易中每分钟刷新一次; 午休/收盘后分钟线不再变化, 半小时一次即可。"""
    now = market_now()
    return 60 if "09:30" <= now.strftime("%H:%M") < "11:31" or "13:00" <= now.strftime("%H:%M") < "15:01" else 1800


_MINUTE_SOURCES = (_throttled(_fetch_minutes, gap=0.15, cooldown=300),
                   _throttled(_fetch_minutes_sina, gap=0.15, cooldown=300))


def _current_minutes(code):
    """主源成功响应但时间落后时也要尝试备选。"""
    now = market_now()
    hm = now.strftime("%H:%M")
    hm = "11:30" if "11:30" <= hm <= "13:00" else min(hm, "15:00")
    day = now.date().isoformat()
    best, coverage = None, -1
    for fetch in _MINUTE_SOURCES:
        try:
            series = fetch(code)
            if series["date"] != day:
                continue
            n = len(minute_tail(series, 1, day, hm))
            if n > coverage:
                best, coverage = series, n
            if n >= min(31, MINUTE_SLOT.get(hm, 0)+1):
                break
        except NETWORK_ERRORS:
            continue
    if best is None:
        raise ValueError("暂无当日分钟行情")
    return best


_minutes = AsyncCache(_current_minutes, ttl=_minute_ttl, retry=20, workers=1)


def minute_series(code):
    return _minutes.get(code, market_now().date().isoformat())


def _clock_minutes(hm):
    return int(hm[:2]) * 60 + int(hm[3:5])


MINUTE_ENDS = ("09:30",) + tuple(f"{m // 60:02d}:{m % 60:02d}" for start in (570, 780)
                                  for m in range(start + 1, start + 121))
MINUTE_SLOT = {hm: i for i, hm in enumerate(MINUTE_ENDS)}


def minute_tail(series, price, day, hm, window=60):
    """只保留连续、无重复的尾部。报价可补足最后一分钟，13:00 不重复计入午休。"""
    slot = MINUTE_SLOT.get(hm)
    if slot is None or not series or series["date"] != day or not price or not math.isfinite(price) or price <= 0:
        return []
    by_slot = {}
    for stamp, close in series["prices"]:
        j = MINUTE_SLOT.get(stamp)
        if j is not None and slot-window <= j <= slot:
            by_slot[j] = close if j not in by_slot and close > 0 and math.isfinite(close) else None
    if slot in by_slot and by_slot[slot] is None:
        return []
    tail = [price]
    for j in range(slot-1, -1, -1):
        if not by_slot.get(j):
            break
        tail.append(by_slot[j])
    return tail[::-1] if len(tail) > 1 else []


def changes_from_tail(prices):
    return {f"chg_{n}m": round((prices[-1] / prices[-1 - n] - 1) * 100, 2) if len(prices) > n else None
            for n in MINUTE_WINDOWS}


def minute_changes(series, price, day, hm):
    return changes_from_tail(minute_tail(series, price, day, hm))


# ── 未来5分钟/15分钟/至收盘的典型波动区间(新浪5分钟线) ────────────────

def sina_bars(code, count, scale=5):
    r = S.get("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData",
              params={"symbol": quote_symbol(code), "scale": scale, "ma": "no", "datalen": count},
              headers={"User-Agent": UA}, timeout=(3, 10))
    r.raise_for_status()
    rows = r.json()
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"{scale}分钟线不可用")
    return rows


def _five_minute_rows(code, count):
    return sina_bars(code, count)


def _fetch_range_table(key):
    code, day = key
    rows = _five_minute_rows(code, 1970)
    table = range_table(rows, day)
    if table is None:
        raise ValueError("5分钟线不足")
    prior = [(d, c) for d, c in _complete_sessions(rows).items() if d < day][-40:]
    replay = {}
    model, scale = train([c for d, c in prior], replay)
    return table, model, scale, replay, tuple(d for d, c in prior[-8:])


def _complete_sessions(rows):
    days = {}
    for r in rows:
        days.setdefault(r["day"][:10], []).append(r)
    return {d: [float(b["close"]) for b in bars] for d, bars in sorted(days.items())
            if tuple(b["day"][11:16] for b in bars) == FIVE_MIN_ENDS
            and all(math.isfinite(float(b["close"])) and float(b["close"]) > 0
                    and float(b.get("volume", 1)) > 0 for b in bars)}


def _quantile(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(q * len(values)))]


def range_table(rows, day):
    """day 之前最近 RANGE_DAYS 个完整交易日里, 每个时点(第 i 根5分钟K线收盘)之后的涨跌幅绝对值分位数(%)。
    table[i] = (未来5分钟, 未来15分钟, 至收盘)；样本不足返回 None。"""
    sessions = _complete_sessions(rows)
    prior = [closes for d, closes in sessions.items() if d < day][-RANGE_DAYS:]
    if len(prior) < RANGE_DAYS:
        return None
    table = []
    for i in range(DAY_BARS - 1):
        samples = ([], [], [])
        for closes in prior:
            for j in range(max(0, i - RANGE_SPAN), min(DAY_BARS - 1, i + RANGE_SPAN + 1)):
                for out, end in zip(samples, (j + 1, j + 3, DAY_BARS - 1)):
                    if end < DAY_BARS:
                        out.append(abs(closes[end] / closes[j] - 1) * 100)
        if i + 3 >= DAY_BARS:
            samples[1].clear()
        table.append(tuple(round(_quantile(s, RANGE_QUANTILE), 2) if s else None for s in samples))
    return table


_ranges = AsyncCache(_fetch_range_table, ttl=4 * 3600, retry=120, workers=3)


def bar_index(hm):
    """最近一根已完成的5分钟K线下标(09:35→0, 11:30→23, 13:05→24, 15:00→47); 09:35 前为 None。"""
    m = _clock_minutes(hm)
    if m < _clock_minutes("09:35"):
        return None
    if m < _clock_minutes("11:30"):
        return (m - _clock_minutes("09:35")) // 5
    if m < _clock_minutes("13:05"):
        return 23
    return min(DAY_BARS - 1, 24 + (m - _clock_minutes("13:05")) // 5)


def expected_ranges(code, day, hm):
    """{"h5","h15","hc"} 三个周期的80%波动区间(±%), 无数据返回 None; 15:00 后为空字典。"""
    i = bar_index(hm)
    if i is None:
        return None
    if i == DAY_BARS - 1:
        return {}
    table = _ranges.get((code, day))
    if not table:
        return None
    result = dict(zip(("h5", "h15", "hc"), table[0][i]))
    if i + 3 >= DAY_BARS:
        result.pop("h15")
    return result


def downside_context(code, day, hm, snap):
    i = bar_index(hm)
    if i is None or i == DAY_BARS - 1:
        return {}
    data = _ranges.get((code, day))
    if not data:
        return {}
    _, model, scale, replay, dates = data
    result = {"sigma": scale[i], "replay": replay, "dates": dates, "remaining": (DAY_BARS - 1 - i)*5}
    if snap and snap["end"] == day + " " + FIVE_MIN_ENDS[i]:
        probabilities = predict(model, i, snap.get("closes", []))
        if probabilities:
            result.update(asof=FIVE_MIN_ENDS[i], anchor=snap["closes"][-1], probabilities=probabilities)
    return result


FIVE_MIN_ENDS = tuple(f"{m // 60:02d}:{m % 60:02d}" for start in (570, 780)
                      for m in range(start + 5, start + 121, 5))


def peak_snapshot(rows, day, index):
    """同日相邻波峰各以左右两根完整K线确认，RSI(14)按 Wilder 平滑。"""
    end = day + " " + FIVE_MIN_ENDS[index]
    bars = {}
    for row in rows:
        stamp = row["day"][:16]
        if stamp > end or stamp[11:] not in FIVE_MIN_ENDS:
            continue
        high, close, vol = (float(row[k]) for k in ("high", "close", "volume"))
        valid = (stamp not in bars and math.isfinite(high) and math.isfinite(close)
                 and 0 < close <= high and math.isfinite(vol) and vol > 0)
        bars[stamp] = (high, close, vol) if valid else None
    if not bars.get(end):
        raise ValueError("最新完整5分钟线未到")
    # 从最后一段连续交易K线预热，跨午休不计空档，缺失/重复K线中断序列。
    segment = []
    previous_slot = None
    previous_day = None
    for stamp, bar in sorted(bars.items()):
        slot = FIVE_MIN_ENDS.index(stamp[11:])
        continuous = (previous_slot == slot - 1 if stamp[:10] == previous_day
                      else previous_slot == DAY_BARS - 1 and slot == 0)
        if not continuous or bar is None:
            segment.clear()
        if bar is not None:
            segment.append((stamp, *bar))
        previous_slot, previous_day = slot, stamp[:10]

    gain = loss = 0.0
    rsi = [None] * len(segment)
    for i in range(1, len(segment)):
        change = segment[i][2] - segment[i-1][2]
        up, down = max(change, 0), max(-change, 0)
        if i <= 14:
            gain += up / 14
            loss += down / 14
        else:
            gain = (13 * gain + up) / 14
            loss = (13 * loss + down) / 14
        if i >= 14 and gain + loss:
            rsi[i] = 100 * gain / (gain + loss)
    peaks = [i for i in range(2, len(segment)-2) if rsi[i] is not None
             and segment[i-2][0][:10] == day
             and all(segment[i][1] > segment[j][1] for j in (i-2, i-1, i+1, i+2))]
    signal = None
    if len(peaks) >= 2:
        a, b = peaks[-2:]
        if (segment[b][1] > segment[a][1] and rsi[b] < rsi[a]
                and len(segment) - 1 - (b+2) < 6
                and all(bar[1] <= segment[b][1] for bar in segment[b+3:])):
            signal = {"first": segment[a][0][11:], "second": segment[b][0][11:],
                      "first_high": segment[a][1], "second_high": segment[b][1],
                      "first_rsi": round(rsi[a], 2), "second_rsi": round(rsi[b], 2),
                      "confirmed": segment[b+2][0][11:]}
    # signal 保留为原版 RSI 研究对照。页面只接收过滤后的 confirmed / forming。
    fast = slow = segment[0][2]
    dif = []
    for _, _, close, _ in segment:
        fast += 2 / 13 * (close-fast)
        slow += 2 / 27 * (close-slow)
        dif.append(fast-slow)

    def divergence(a, b, confirmed):
        if segment[b][1] <= segment[a][1] or rsi[b] is None:
            return None
        if any(row[1] > segment[b][1] for row in segment[b+1:]):
            return None
        factors = []
        if rsi[a] - rsi[b] >= 3:
            factors.append("RSI")
        if a >= 34 and dif[a] - dif[b] >= segment[b][2] * .0005:
            factors.append("MACD")
        if sum(row[3] for row in segment[b-1:b+1]) <= .7 * sum(row[3] for row in segment[a-1:a+1]):
            factors.append("缩量")
        return dict(first=segment[a][0][11:], second=segment[b][0][11:],
                    first_high=segment[a][1], second_high=segment[b][1],
                    first_rsi=round(rsi[a], 2), second_rsi=round(rsi[b], 2),
                    confirmed=segment[b+2][0][11:] if confirmed else None, factors=factors)

    confirmed = forming = None
    if len(peaks) >= 2 and len(segment) - peaks[-1] <= 8:
        confirmed = divergence(peaks[-2], peaks[-1], True)
    if peaks:
        for i in range(len(segment)-1, max(peaks[-1]+2, len(segment)-3), -1):
            if segment[i][1] > max(segment[i-1][1], segment[i-2][1]):
                forming = divergence(peaks[-1], i, False)
                if forming:
                    break
    today = [r for r in segment if r[0][:10] == day]
    return {"end": end, "signal": signal, "confirmed": confirmed, "forming": forming,
            "closes": [r[2] for r in today[-4:]],
            "volume_ratio": (round(today[-1][3] / (sum(r[3] for r in today[-6:-1])/5), 2)
                             if len(today) >= 6 else None)}


def _fetch_peak(code):
    now = market_now()
    index = bar_index(now.strftime("%H:%M"))
    if index is None:
        raise ValueError("尚无完整5分钟线")
    return peak_snapshot(_five_minute_rows(code, 160), now.date().isoformat(), index)


_peaks = AsyncCache(_fetch_peak, ttl=4 * 3600, retry=15, workers=3)


def top_divergence(code, day, hm):
    index = bar_index(hm)
    if index is None:
        return None
    snap = _peaks.get(code, token=(day, index))
    return snap if snap and snap["end"] == day + " " + FIVE_MIN_ENDS[index] else None


# ── 前两个交易日的主力净流入(东财日级资金流) ───────────────────────────
# 东财对高频请求会直接断连(整个 push2/push2his 一并被封, 影响页面既有的资金流刷新),
# 所以这里单线程慢速取数: 每只每天一次, 请求间隔 FLOW_GAP 秒, 一旦失败暂停 FLOW_COOLDOWN 秒。
FLOW_GAP = 0.6
FLOW_COOLDOWN = 600


def fetch_daily_flow(code, limit=6):
    """东财日级资金流(旧→新): 日期、涨跌幅%、主力净流入(亿)、主力净占比%。"""
    market = 1 if code.startswith(("6", "9", "5")) else 0
    r = S.get("https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get",
              params={"secid": f"{market}.{code}", "lmt": limit, "klt": 101, "fields1": "f1,f2,f3,f7",
                      "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63"},
              headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"}, timeout=(3, 6))
    r.raise_for_status()
    rows = []
    for line in r.json()["data"]["klines"]:
        p = line.split(",")
        rows.append({"date": p[0], "main_yi": round(float(p[1]) / 1e8, 2),
                     "main_pct": float(p[6]), "pct": float(p[12])})
    return rows


def fetch_daily_flow_sina(code, limit=6):
    """新浪资金流向日表(旧→新)。口径与东财不同(东财=超大单+大单, 新浪 r0=其"主力"档):
    实测同一只票符号一致约4/5、幅度有差, 只能作备选展示, 不能与东财数值混用或混入评分。"""
    symbol = ("sh" if code.startswith(("6", "9", "5")) else "sz") + code
    r = S.get("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/MoneyFlow.ssl_qsfx_zjlrqs",
              params={"page": 1, "num": limit, "sort": "opendate", "asc": 0, "daima": symbol},
              headers={"User-Agent": UA}, timeout=(3, 6))
    r.raise_for_status()
    rows = [{"date": row["opendate"], "main_yi": round(float(row["r0_net"]) / 1e8, 2),
             "main_pct": round(float(row["r0_ratio"]) * 100, 2), "pct": round(float(row["changeratio"]) * 100, 2)}
            for row in r.json()]
    if not rows:
        raise ValueError("无资金流")
    return rows[::-1]


_FLOW_SOURCES = (("东财", _throttled(fetch_daily_flow, FLOW_GAP, FLOW_COOLDOWN)),
                 ("新浪", _throttled(fetch_daily_flow_sina, 0.3, 300)))


def _flow_history(code):
    for source, fetch in _FLOW_SOURCES:
        try:
            rows = fetch(code)
            dates = [r["date"] for r in rows]
            if len(rows) < 2 or dates != sorted(set(dates)) or any(not math.isfinite(r["main_yi"]) for r in rows):
                continue
            return {"source": source, "rows": rows}
        except NETWORK_ERRORS:
            continue
    raise ValueError("资金流所有来源均不可用")


_prior = AsyncCache(_flow_history, ttl=1800, retry=180, workers=1)
_today_flow = AsyncCache(lambda code: fetch_daily_flow_sina(code, 1)[-1],
                         ttl=90, retry=60, workers=1, max_age=180)


def prior_flows(code, day, expected_dates=None):
    """day 之前最近两个交易日的主力净流入: {"main": [旧, 新](亿), "source": "东财"|"新浪"}；不足两天返回 None。"""
    cached = _prior.get(code, token=day)
    rows = [r for r in (cached or {}).get("rows", []) if r["date"] < day][-2:]
    if expected_dates is not None and [r["date"] for r in rows] != list(expected_dates):
        return None
    return {"main": [r["main_yi"] for r in rows], "source": cached["source"]} if len(rows) == 2 else None


def today_flow_backup(code, day):
    """东财当日资金流不可达时的新浪备选(新浪口径): {"main_yi","main_pct"}；非当日数据不给。"""
    row = _today_flow.get(code, token=day)
    return row if row and row["date"] == day and all(math.isfinite(row[k]) for k in ("main_yi", "main_pct")) else None
