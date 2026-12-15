# -*- coding: utf-8 -*-
"""
当日涨跌可能性估计器
====================
依据: 个股涨跌幅 与 [板块涨跌幅]、[特大单净流入]、[主力净流入] 的高度相关性。
在指定时点(默认10:30)采集当日盘面特征, 用过去N个交易日训练逻辑回归, 输出收涨概率。

数据源(全部免费, 无东财依赖):
  - 涨跌幅/K线      : 腾讯财经 (不封IP)
  - 行业归属/板块代理: 通达信 tdxhy.cfg + 同行业成交额Top3代表股
  - 资金流(特大/主力): 通达信历史分笔重构 (特大单>=100万, 大单20-100万, 主力=特大+大)

用法:
  python predict_updown.py 688256                     # 实时(盘中)估计今天
  python predict_updown.py 688256 --date 2026-07-17   # 回看某天(用当天10:30数据)
  python predict_updown.py 688256 --cutoff 11:30 --train 40

口径说明: 分笔重构无法还原订单级拆单, 资金流绝对值与东财APP不可直接对照,
但训练与预测同一口径, 模型内部自洽。
"""
import argparse
import csv
import json
import logging
import math
import os
import socket
import sys
import time
import tempfile
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import requests

try:
    from pytdx.hq import TdxHq_API
except ImportError:
    sys.exit("需要 pytdx: pip install pytdx")

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
TDX_SERVERS = [("115.238.56.198", 7709), ("115.238.90.165", 7709),
               ("180.153.18.170", 7709), ("60.191.117.167", 7709),
               ("119.97.185.59", 7709), ("124.70.133.119", 7709),
               ("116.205.183.150", 7709), ("123.60.73.44", 7709),
               ("116.205.163.254", 7709), ("121.36.225.169", 7709)]
CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache_predict")
os.makedirs(CACHE, exist_ok=True)
INDUSTRY_HISTORY = Path(__file__).resolve().parent / "references" / "tdx-industry"

S = requests.Session()
S.trust_env = False  # 绕过系统代理


class RemoteDataError(RuntimeError):
    """远端行情不可用，且没有可用的本地缓存。"""


MARKET_TZ = timezone(timedelta(hours=8))


def market_now():
    return datetime.now(MARKET_TZ)


def quote_stamp(raw):
    try:
        return datetime.strptime(raw, "%Y%m%d%H%M%S").replace(tzinfo=MARKET_TZ)
    except (ValueError, TypeError):
        return None


def quote_current(stamp, now):
    if not stamp or stamp.date() != now.date() or stamp > now + timedelta(minutes=1):
        return False
    hm = now.strftime("%H:%M")
    end = "11:30" if "11:30" < hm < "13:00" else min(hm, "15:00")
    hour, minute = map(int, end.split(":"))
    return stamp >= now.replace(hour=hour, minute=minute, second=0, microsecond=0) - timedelta(minutes=3)


def monitor_current(stamp, now):
    """收盘需要最终快照；日内信号只接受同日、90 秒内且不超前的行情。"""
    if not stamp or stamp.date() != now.date() or stamp > now:
        return False
    wall, hm = now.strftime("%H:%M"), stamp.strftime("%H:%M")
    if hm < "09:30":
        return False
    if wall >= "15:00":
        return hm >= "15:00"
    if "11:30" <= wall < "13:00":
        return hm >= "11:30"
    if wall >= "13:00" and hm < "13:00":
        return False
    return (now - stamp).total_seconds() <= 90


def live_trade_date(q):
    now = market_now()
    if not q or not quote_current(quote_stamp(q.get("stamp")), now):
        raise RemoteDataError(f"缺少当日有效行情，行情时间 {(q or {}).get('stamp') or '未知'}")
    return now.date().isoformat()


@lru_cache(maxsize=32)
def previous_session(asof):
    # 指数交易日涵盖周末、节假日及个股停牌；只请求目标日期之前的已完成日线。
    end = (datetime.fromisoformat(asof) - timedelta(days=1)).date().isoformat()
    try:
        bars = dated_bars("sh000001", end)
        return bars[-1][0]
    except (requests.RequestException, KeyError, IndexError, TypeError, ValueError) as exc:
        raise RemoteDataError("无法核实上一交易日") from exc


def sina_daily(symbol, n, fq=""):
    r = S.get("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData",
              params={"symbol": symbol, "scale": 240, "ma": "no", "datalen": n},
              headers={"User-Agent": UA}, timeout=(3, 8))
    r.raise_for_status()
    rows = r.json()
    factors, effective = [], []
    if fq:
        r = S.get(f"https://finance.sina.com.cn/realstock/company/{symbol}/qfq.js",
                  headers={"User-Agent": UA}, timeout=(3, 6))
        r.raise_for_status()
        prefix_text = f"var {symbol}qfq="
        if not r.text.lstrip().startswith(prefix_text):
            raise ValueError("新浪复权因子标的不符")
        payload, _ = json.JSONDecoder().raw_decode(r.text.lstrip()[len(prefix_text):])
        factors = sorted((f["d"], float(f["f"])) for f in payload["data"])
        if not factors or factors[-1][1] != 1 or any(not math.isfinite(f) or f <= 0 for _, f in factors):
            raise ValueError("新浪复权因子异常")
        effective = [d for d, _ in factors]
    bars = []
    for row in rows:
        day = row["day"]
        factor = 1.0
        if factors:
            i = bisect_right(effective, day) - 1
            if i < 0:
                raise ValueError("新浪复权因子未覆盖历史日期")
            factor = factors[i][1]
        prices = [float(row[k]) / factor for k in ("open", "close", "high", "low")]
        volume = float(row["volume"]) / (1 if symbol.startswith("sh688") else 100)
        bars.append([day, *prices, volume])
    return bars


def em_daily(symbol, n, fq, end):
    market = int(symbol.startswith("sh"))
    r = S.get("https://push2his.eastmoney.com/api/qt/stock/kline/get",
              params={"secid": f"{market}.{symbol[2:]}", "klt": 101, "fqt": int(fq == "qfq"),
                      "end": end.replace("-", ""), "lmt": n, "fields1": "f1,f2,f3,f4,f5,f6",
                      "fields2": "f51,f52,f53,f54,f55,f56,f57"},
              headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"}, timeout=(3, 8))
    r.raise_for_status()
    payload = r.json()
    data = payload["data"]
    if payload.get("rc") != 0 or not data or data.get("code") != symbol[2:] or data.get("market") != market:
        raise ValueError("东财日线缺失或标的不符")
    bars = [row.split(",") for row in data.get("klines", [])]
    if symbol.startswith("sh688"):
        for bar in bars:
            bar[5] = str(float(bar[5]) * 100)  # 维持现有科创板日线接口的股数口径
    return bars


def validate_bars(bars):
    dates = []
    for row in bars:
        if len(row) < 6:
            raise ValueError("日线字段缺失")
        dates.append(datetime.strptime(row[0], "%Y-%m-%d").date())
        op, close, high, low, vol = map(float, row[1:6])
        if (not all(map(math.isfinite, (op, close, high, low, vol)))
                or not (0 < low <= min(op, close) <= max(op, close) <= high) or vol < 0):
            raise ValueError("日线价格或成交量异常")
    if dates != sorted(set(dates)):
        raise ValueError("日线乱序或日期重复")
    return bars


@lru_cache(maxsize=4096)
def dated_bars(symbol, end):
    # 限定结束日后取数，供交易日核验及回测代理股选择；复用相同的历史请求。
    try:
        bars = em_daily(symbol, 5, "", end)
    except (requests.RequestException, KeyError, IndexError, TypeError, ValueError):
        age = (market_now().date() - datetime.fromisoformat(end).date()).days
        raw = sina_daily(symbol, min(1023, max(12, age + 12)))
        bars = [row for row in raw if row[0] <= end][-5:]
    if bars and bars[-1][0] > end:
        raise ValueError("历史日线日期异常")
    return validate_bars(bars)


def require_history(dates, asof):
    prev = previous_session(asof)
    if prev not in dates:
        raise RemoteDataError(f"日线未覆盖上一交易日 {prev}（数据截至 {max(dates, default='未知')}）")


@contextmanager
def atomic_cache(path, mode="w", **kwargs):
    fd, tmp = tempfile.mkstemp(dir=CACHE)
    try:
        with os.fdopen(fd, mode, **kwargs) as f:
            yield f
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def quote_symbol(code):
    """指数可传带交易所的代码，避免 sh000300 与深市个股混淆。"""
    return code if code.startswith(("sh", "sz", "bj")) else prefix(code) + code


def _kline_cache_path(code, n, fq):
    suffix = fq or "raw"
    return os.path.join(CACHE, f"tencent_kline_{quote_symbol(code)}_{suffix}_{n}.json")


def _tencent_kline_bars(code, n=90, fq="qfq"):
    """日线按腾讯、东财、新浪及通过校验的本地缓存依次读取。"""
    symbol = quote_symbol(code)
    url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={symbol},day,,,{n},{fq}"
    cache_path = _kline_cache_path(code, n, fq)
    last_error = None
    for source in ("腾讯", "东财", "新浪"):
        try:
            if source == "腾讯":
                response = S.get(url, headers={"User-Agent": UA}, timeout=(3, 8))
                response.raise_for_status()
                stock = response.json()["data"][symbol]
                bars = (stock.get(f"{fq}day") if fq else None) or stock.get("day")
            elif source == "新浪":
                bars = sina_daily(symbol, n, fq)
            else:
                bars = em_daily(symbol, n, fq, market_now().date().isoformat())
            if not bars:
                raise ValueError("返回中没有日K数据")
            validate_bars(bars)
            with atomic_cache(cache_path, encoding="utf-8") as f:
                json.dump(bars, f, ensure_ascii=False)
            return bars
        except (requests.RequestException, KeyError, IndexError, TypeError, ValueError) as exc:
            last_error = exc

    try:
        with open(cache_path, encoding="utf-8") as f:
            bars = validate_bars(json.load(f))
        fetched = datetime.fromtimestamp(os.path.getmtime(cache_path), MARKET_TZ)
        if bars and bars[-1][0] == fetched.date().isoformat() and fetched.hour < 15:
            bars = bars[:-1]  # 网络中断时不能用盘中缓存的半根日线充当收盘数据
        if bars:
            return bars
    except (OSError, ValueError, IndexError, TypeError):
        pass
    raise RemoteDataError(
        f"腾讯日K接口暂不可用，备用源与日线缓存也不可用（{code}）：{type(last_error).__name__}: {last_error}"
    ) from last_error


# ───────────────────────── 基础工具 ─────────────────────────

def prefix(code):
    """交易所前缀。
    6xx/9xx = 沪市股票/B股; 5xx = 沪市ETF/LOF(510880等, 旧版误判为深市导致取不到数据);
    8xx/4xx = 北交所; 其余(0xx/3xx/1xx) = 深市。"""
    if code.startswith(("6", "9", "5")):
        return "sh"
    if code.startswith(("8", "4")):
        return "bj"
    return "sz"

def tdx_market(code):
    return 1 if prefix(code) == "sh" else 0

def tdx_connect():
    api = TdxHq_API()
    for ip, port in TDX_SERVERS:
        try:
            with socket.create_connection((ip, port), timeout=2):
                pass
            if api.connect(ip, port):
                return api
        except Exception:
            continue
    raise RuntimeError("通达信服务器均不可达")


# ───────────────────────── 数据采集 ─────────────────────────

def tencent_kline(code, n=90, fq="qfq"):
    """日K: [(date, close)]. fq="qfq"前复权(算涨跌幅), fq=""不复权(与分笔原始价同口径)"""
    bars = _tencent_kline_bars(code, n, fq)
    return [(b[0], float(b[2])) for b in bars]

def tencent_realtime(codes, attempts=3, timeout=15):
    """实时Level-1行情；五档盘口为腾讯公开快照，可能有秒级延迟。"""
    import time as _time
    out = {}
    for i in range(0, len(codes), 50):
        batch = {quote_symbol(c): c for c in codes[i:i + 50]}
        r = None
        for attempt in range(attempts):
            try:
                r = S.get("https://qt.gtimg.cn/q=" + ",".join(batch),
                          headers={"User-Agent": UA}, timeout=timeout)
                r.raise_for_status()
                break
            except requests.RequestException:
                if attempt + 1 == attempts:
                    raise
                _time.sleep(2)
        for line in r.content.decode("gbk", "ignore").strip().split(";"):
            if '"' not in line:
                continue
            key = line.split("=")[0].split("_")[-1]
            v = line.split('"')[1].split("~")
            if len(v) < 40:
                continue
            stamp = quote_stamp(v[30])
            if not stamp or key not in batch or v[2] != key[2:]:
                continue
            def num(i, missing=0.0, fields=v):
                try:
                    value = float(fields[i])
                    return value if math.isfinite(value) else missing
                except (ValueError, IndexError):
                    return missing

            try:
                required = [float(v[i]) for i in (3, 4, 32)]
                if min(required[:2]) <= 0 or not all(map(math.isfinite, required)):
                    continue
            except ValueError:
                continue
            bids = [{"price": num(9 + i * 2), "volume": num(10 + i * 2)}
                    for i in range(5)]
            asks = [{"price": num(19 + i * 2), "volume": num(20 + i * 2)}
                    for i in range(5)]
            bid_vol, ask_vol = sum(x["volume"] for x in bids), sum(x["volume"] for x in asks)
            depth_imbalance = ((bid_vol - ask_vol) / (bid_vol + ask_vol) * 100
                               if bid_vol + ask_vol else None)
            # 分时均价线 = 累计成交额 / 累计成交量。
            # 坑: v[6]的单位不统一 —— 主板/创业板是「手」, 科创板(688)是「股」,
            # 直接按手算会让科创板VWAP差100倍。这里不按板块硬编码(规则可能变),
            # 而是两种单位都算, 取落在当日[最低,最高]区间内的那个, 自校正。
            vol_raw = num(6)
            amount_wan = num(37)
            amount_yuan = amount_wan * 10000
            lo_p, hi_p = num(34), num(33)
            vwap = None
            if lo_p and hi_p and not lo_p <= required[0] <= hi_p:
                continue
            if vol_raw > 0 and amount_yuan > 0 and key != "sh000300":
                cand_shou = amount_yuan / (vol_raw * 100)   # 按「手」
                cand_gu = amount_yuan / vol_raw             # 按「股」
                if lo_p and hi_p and lo_p <= hi_p:
                    pad = (hi_p - lo_p) * 0.05 + 1e-9
                    for c in (cand_shou, cand_gu):
                        if lo_p - pad <= c <= hi_p + pad:
                            vwap = c
                            break
                # 区间不符或单位无法确认时，暂停均价相关信号。
            turnover = num(38, None)
            out[batch[key]] = {
                "stamp": v[30], "qdate": stamp.date().isoformat(), "source": "腾讯",
                "name": v[1], "price": num(3), "last_close": num(4), "open": num(5),
                "pct": num(32), "high": num(33), "low": num(34),
                "vol": vol_raw, "amount_wan": amount_wan, "vwap": vwap,
                "turnover": turnover if turnover is not None and turnover >= 0 else None,
                "bids": bids, "asks": asks, "depth_imbalance": depth_imbalance,
            }
    return out

def sina_quotes(codes):
    symbols = {quote_symbol(c): c for c in codes}
    r = S.get("https://hq.sinajs.cn/list=" + ",".join(symbols),
              headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"}, timeout=(2, 4))
    r.raise_for_status()
    quotes = {}
    for line in r.content.decode("gbk", "replace").splitlines():
        key, sep, payload = line.partition('="')
        code = symbols.get(key.strip().removeprefix("var hq_str_"))
        if not sep or not code:
            continue
        v = payload.split('"')[0].split(",")
        try:
            op, prev, px, high, low = map(float, v[1:6])
            shares, yuan = map(float, v[8:10])
            stamp = datetime.strptime(v[30] + v[31], "%Y-%m-%d%H:%M:%S")
            if (not all(map(math.isfinite, (op, prev, px, high, low, shares, yuan)))
                    or min(op, prev, px, low) <= 0 or not low <= px <= high or min(shares, yuan) < 0):
                continue
            # 新浪五档挂单量为股；统一为手后再交给页面。
            def book(start, fields=v):
                return [{"price": float(fields[i + 1]), "volume": float(fields[i]) / 100}
                        for i in range(start, start + 10, 2)]
            bids, asks = book(10), book(20)
            if any(not math.isfinite(x) or x < 0 for level in bids + asks for x in level.values()):
                continue
        except (TypeError, IndexError, ValueError):
            continue
        bid_vol = sum(level["volume"] for level in bids)
        ask_vol = sum(level["volume"] for level in asks)
        total = bid_vol + ask_vol
        # 新浪沪深300实时量已经是手，与腾讯和归一化日线一致。指数点位不适用个股 VWAP。
        index = code == "sh000300"
        vwap = yuan / shares if shares and not index else None
        if vwap is not None and not low*.999 <= vwap <= high*1.001:
            vwap = None
        quotes[code] = {
            "source": "新浪", "stamp": stamp.strftime("%Y%m%d%H%M%S"), "qdate": v[30],
            "name": v[0], "price": px, "last_close": prev, "open": op,
            "pct": round((px / prev - 1) * 100, 2), "high": high, "low": low,
            "vol": shares if index or code.startswith("688") else shares / 100,
            "amount_wan": yuan / 10000, "vwap": vwap,
            "turnover": None, "bids": bids, "asks": asks,
            "depth_imbalance": (bid_vol - ask_vol) / total * 100 if total else None,
        }
    return quotes


def _quote_batch(batch):
    failures = []
    try:
        primary = tencent_realtime(batch, attempts=1, timeout=(2, 3))
    except requests.RequestException as exc:
        failures.append(f"Tencent: {type(exc).__name__} {exc}")
        primary = {}
    now = market_now()
    latest = now.strftime("%Y%m%d%H%M%S")
    quotes = {c: q for c, q in primary.items() if q["stamp"] <= latest}
    missing = [c for c in batch if not monitor_current(quote_stamp(quotes.get(c, {}).get("stamp")), now)
               or quotes[c].get("vol") == 0]
    if missing:
        try:
            backup = sina_quotes(missing)
            latest = market_now().strftime("%Y%m%d%H%M%S")
            for c, q in backup.items():
                old = quotes.get(c, {})
                if q["stamp"] > latest:
                    continue
                if (old.get("stamp", "") < q["stamp"] or
                        (old.get("vol") == 0 and q.get("vol") and monitor_current(quote_stamp(q["stamp"]), now))):
                    quotes[c] = q
        except requests.RequestException as exc:
            failures.append(f"Sina: {type(exc).__name__} {exc}")
    if not quotes and failures:
        logging.getLogger(__name__).warning("No quotes: %s", " | ".join(failures))
    return quotes


def realtime_quotes(codes):
    """分批并发，避免后批超时拖累前批。只对缺失或不可用行换源。"""
    if len(codes) <= 50:
        return _quote_batch(codes) if codes else {}
    batches = [codes[i:i+50] for i in range(0, len(codes), 50)]
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="live-quotes") as pool:
        return {c: q for part in pool.map(_quote_batch, batches) for c, q in part.items()}


def tencent_kline_vol(code, n=90):
    """日K成交量(手, 不复权): {date: vol} — 用于校验分笔完整性 / 算量比均值

    坑: 腾讯对科创板(688)返回的成交量单位是「股」不是「手」, 实时v[6]与日K量两个接口一致。
    已用通达信分笔总量交叉验证(2026-10-08): 688256 分笔91,962手 vs 日K 9,195,331 恰为100倍;
    300308 / 600519 比值均为1.000。日K只有6个字段(无成交额)无法自校正, 故按板块换算,
    兑现本函数承诺的「手」口径 —— 否则分笔完整性校验对科创板恒报"缺漏"(vol_ratio=0.010)。"""
    bars = _tencent_kline_bars(code, n, "")
    k = 100.0 if code.startswith("688") else 1.0
    return {b[0]: float(b[5]) / k for b in bars if len(b) > 5}

def em_flow_check(code, date=None, cutoff="15:00"):
    """东财官方资金流对照通道(可达时). 返回 {main, super, scope} 或 None(被封/超时)"""
    mkt = 1 if prefix(code) == "sh" else 0
    headers = {"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"}
    try:
        if date:  # 历史日: 官方日级值
            r = S.get("https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get",
                      params={"secid": f"{mkt}.{code}", "lmt": "120",
                              "fields1": "f1,f2,f3,f7",
                              "fields2": "f51,f52,f53,f54,f55,f56"},
                      headers=headers, timeout=4)
            for line in r.json()["data"]["klines"]:
                p = line.split(",")
                if p[0] == date:
                    return {"main": round(float(p[1]) / 1e8, 2),
                            "super": round(float(p[5]) / 1e8, 2), "scope": "官方全天"}
        else:     # 实时: 官方分钟级累计
            r = S.get("https://push2.eastmoney.com/api/qt/stock/fflow/kline/get",
                      params={"secid": f"{mkt}.{code}", "klt": "1", "lmt": "0",
                              "fields1": "f1,f2,f3,f7",
                              "fields2": "f51,f52,f53,f54,f55,f56"},
                      headers=headers, timeout=4)
            day = market_now().date().isoformat()
            rows = [row.split(",") for row in r.json()["data"]["klines"]]
            eligible = [row for row in rows if row[0][:10] == day and row[0][11:16] <= cutoff]
            last = eligible[-1]
            return {"main": round(float(last[1]) / 1e8, 2),
                    "super": round(float(last[5]) / 1e8, 2),
                    "scope": f"官方截至{last[0][-5:]}"}
    except Exception:
        return None
    return None

def _current_industry(api):
    """刷新行业表，并保留实际观察日的副本供后续回测使用。"""
    fn = os.path.join(CACHE, "tdxhy.cfg")
    if os.path.exists(fn) and os.path.getsize(fn) and time.time() - os.path.getmtime(fn) < 86400:
        with open(fn, "rb") as f:
            raw = f.read()
    else:
        raw, offset = bytearray(), 0
        while True:
            d = api.get_report_file("tdxhy.cfg", offset)
            if d is None:
                raise RemoteDataError("通达信行业表下载中断")
            chunk = d.get("chunkdata")
            if not chunk:
                break
            raw.extend(chunk)
            offset += len(chunk)
        if not any(len(line.split(b"|")) >= 3 for line in raw.splitlines()):
            raise RemoteDataError("通达信未返回行业表")
        with atomic_cache(fn, "wb") as f:
            f.write(raw)
    observed = market_now().date().isoformat()
    archive = Path(CACHE) / "industry"
    archive.mkdir(exist_ok=True)
    path = archive / f"{observed}.cfg"
    if not path.exists():
        with atomic_cache(path, "wb") as f:
            f.write(raw)
    return raw


def _industry_peers(raw, code):
    tcode, peers = None, []
    rows = []
    for ln in raw.decode("gbk", "ignore").splitlines():
        p = ln.split("|")
        if len(p) >= 3 and p[2]:
            rows.append((p[0], p[1], p[2]))
            if p[1] == code:
                tcode = p[2][:5]  # 二级行业前缀 如 T1203
    if not tcode:
        return None, []
    for mkt, c, t in rows:
        if t.startswith(tcode) and c != code and c[0] in "036":
            peers.append(c)
    return tcode, peers

def tdx_industry_peers(api, code):
    return _industry_peers(_current_industry(api), code)


def industry_for_window(api, code, anchor, live):
    """选择训练窗开始前已记录的最近快照，缺少早期快照时明确标为探索性回看。"""
    if live:
        try:
            _current_industry(api)
        except (OSError, RemoteDataError):
            pass  # 当前下载中断时仍可使用已归档的历史原件。
    snapshots = {}
    for folder in (INDUSTRY_HISTORY, Path(CACHE) / "industry"):
        for path in folder.glob("????-??-??.cfg"):
            snapshots.setdefault(path.stem, path)
    if not snapshots:
        _current_industry(api)
        snapshots = {p.stem: p for p in (Path(CACHE) / "industry").glob("????-??-??.cfg")}
    before = [d for d in snapshots if d <= anchor]
    observed = max(before) if before else min(snapshots)
    tcode, peers = _industry_peers(snapshots[observed].read_bytes(), code)
    return tcode, peers, {"snapshot": observed, "anchor": anchor, "point_in_time": bool(before)}


def historical_proxies(peers, end, k=3):
    """按训练窗开始前5日的收盘价×成交量估算成交额，固定整个窗口的代理股。"""
    def turnover(code):
        bars = dated_bars(prefix(code) + code, end)
        if not bars or bars[-1][0] != end:
            return 0
        shares = 1 if code.startswith("688") else 100
        return sum(float(b[2]) * float(b[5]) * shares for b in bars) / len(bars)

    # 固定等距抽取最多12只同业，仅用训练窗之前的成交数据在样本中排名。
    # 这样实时及回测用相同候选池，也避免单次预测请求上百次远端历史接口。
    universe = sorted(set(peers))
    pool = universe if len(universe) <= 12 else [universe[i * (len(universe) - 1) // 11] for i in range(12)]
    try:
        with ThreadPoolExecutor(max_workers=4) as executor:
            scores = sorted(zip(executor.map(turnover, pool), pool), reverse=True)
    except (requests.RequestException, KeyError, TypeError, IndexError, ValueError) as exc:
        raise RemoteDataError("同业历史日线未取全，无法可靠选择板块代理") from exc
    selected = [code for amount, code in scores if amount > 0][:k]
    if not selected:
        raise RemoteDataError("缺少训练窗之前的同业成交额，无法选择板块代理")
    return selected


def pick_board_proxies(code, peers, k=3, return_quotes=False):
    """同行业成交额Top-k作为板块代理股; return_quotes=True 时同时返回全体同业实时行情"""
    q = tencent_realtime(peers[:120])
    ranked = sorted(q.items(), key=lambda kv: -kv[1]["amount_wan"])
    proxies = [c for c, _ in ranked[:k]]
    return (proxies, q) if return_quotes else proxies

def day_ticks(api, code, date_int):
    """某日全天分笔(带缓存)

    注意: 空结果一律不落盘。盘前(或服务器尚未生成当日历史分笔时)调用会拿到空列表,
    若把它写成0字节缓存, 之后每次读缓存都直接返回空且永不重试 —— 该日数据就被
    永久"毒化"了, 且完全没有报错征兆。所以只有拿到非空数据才写缓存。"""
    fn = os.path.join(CACHE, f"ticks_{code}_{date_int}.csv")
    immutable = date_int < int(market_now().strftime("%Y%m%d"))
    if immutable and os.path.exists(fn) and os.path.getsize(fn) > 0:
        try:
            with open(fn, encoding="utf-8") as f:
                out = [{"time": r[0], "price": float(r[1]), "vol": int(r[2]),
                        "buyorsell": int(r[3])} for r in csv.reader(f)]
            out.sort(key=lambda t: t["time"])
            if out and out[0]["time"] <= "09:33" and out[-1]["time"] >= "14:57":
                return out
        except (ValueError, IndexError, csv.Error):
            pass  # 老版本可能写入盘中或不完整的缓存，重新取数。
    out, start = [], 0
    while True:
        chunk = api.get_history_transaction_data(tdx_market(code), code, start, 2000, date_int)
        if chunk is None:
            return []
        if not chunk:
            break
        out[0:0] = chunk
        if len(chunk) < 2000:
            break
        start += len(chunk)
    out.sort(key=lambda t: t["time"])  # 分页块顺序乱, 必须按时间排序
    if not out:
        return []                      # 不写缓存, 留待下次重试
    if not immutable:
        return out
    if out[0]["time"] > "09:33" or out[-1]["time"] < "14:57":
        return []
    with atomic_cache(fn, newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        for t in out:
            w.writerow([t["time"], t["price"], t["vol"], t["buyorsell"]])
    return out

def _today_ticks_from(api, code):
    out, start = [], 0
    while True:
        chunk = api.get_transaction_data(tdx_market(code), code, start, 2000)
        if chunk is None:
            return []
        if not chunk:
            break
        out = chunk + out
        if len(chunk) < 2000:
            break
        start += len(chunk)
    out.sort(key=lambda t: t["time"])
    return out

def today_ticks(api, code, accept=bool):
    """今日实时分笔(不缓存); 部分服务器不推当日分笔, 取不到时自动换备用服务器"""
    def read(node):
        out = _today_ticks_from(node, code)
        if not accept(out):
            out = day_ticks(node, code, int(market_now().strftime("%Y%m%d")))
        return out if accept(out) else []

    out = read(api)
    if out:
        return out
    for ip, port in TDX_SERVERS:
        try:
            with socket.create_connection((ip, port), timeout=2):
                pass
            alt = TdxHq_API()
            if not alt.connect(ip, port):
                continue
            try:
                out = read(alt)
            finally:
                alt.disconnect()
            if out:
                return out
        except Exception:
            continue
    return []

def live_ticks_at(api, code, quote, cutoff):
    asof = live_trade_date(quote)
    end = datetime.fromisoformat(f"{asof}T{cutoff}")
    earliest = (end - timedelta(minutes=3)).strftime("%H:%M")
    # 午后刚开盘时，上午收盘仍可能是最近成交。
    if "13:00" <= cutoff < "13:03":
        earliest = "11:30"

    def matches(ticks):
        seen = [t for t in ticks if "09:25" <= t["time"] <= cutoff and t["vol"] > 0]
        return bool(seen and seen[-1]["time"] >= earliest
                    and abs(seen[0]["price"] - quote["open"]) <= 0.011)

    ticks = today_ticks(api, code, accept=matches)
    if not ticks:
        raise RemoteDataError(f"{code} 缺少与开盘价一致且覆盖 {asof} {cutoff} 的有效分笔")
    return ticks


def proxy_pct_at(api, code, q, cutoff):
    if not q or not q.get("last_close"):
        return None
    try:
        live_trade_date(q)
        stamp = quote_stamp(q["stamp"]).strftime("%H:%M")
        if cutoff <= stamp and (cutoff == stamp or cutoff == "15:00"):
            return q["pct"]
        ticks = live_ticks_at(api, code, q, cutoff)
        _, _, px = flow_at(ticks, cutoff)
        return (px / q["last_close"] - 1) * 100 if px else None
    except RemoteDataError:
        return None


def amount_at(ticks, cutoff):
    """截止cutoff的累计成交额(元)"""
    return sum(t["price"] * t["vol"] * 100 for t in ticks if t["time"] <= cutoff)

def flow_at(ticks, cutoff):
    """截止cutoff的 (特大单净, 主力净, 最后价) 单位亿"""
    sup = lg = 0.0
    last_price = None
    for t in ticks:
        if t["time"] > cutoff or t["vol"] <= 0 or t["time"] < "09:25":
            continue
        last_price = t["price"]
        b = t["buyorsell"]
        sign = 1 if b == 0 else (-1 if b == 1 else 0)
        if not sign:
            continue
        amt = t["price"] * t["vol"] * 100
        if amt >= 1_000_000:
            sup += sign * amt
        elif amt >= 200_000:
            lg += sign * amt
    return sup / 1e8, (sup + lg) / 1e8, last_price


# ───────────────────────── 逻辑回归(纯python) ─────────────────────────

def logistic_fit(X, y, iters=800, lr=0.3, l2=0.01, nonneg=True):
    """nonneg=True: 系数投影到>=0 (板块/资金流/自身与涨跌的关系原理上非负,
    防止共线性把资金流系数翻负学出"流出看多"的病态权重)"""
    n, m = len(X), len(X[0])
    mean = [sum(r[j] for r in X) / n for j in range(m)]
    std = [max(1e-9, math.sqrt(sum((r[j] - mean[j]) ** 2 for r in X) / n)) for j in range(m)]
    Z = [[(r[j] - mean[j]) / std[j] for j in range(m)] for r in X]
    w = [0.0] * m
    b = 0.0
    for _ in range(iters):
        gw, gb = [0.0] * m, 0.0
        for zi, yi in zip(Z, y):
            p = 1 / (1 + math.exp(-max(-30, min(30, sum(wj * zj for wj, zj in zip(w, zi)) + b))))
            e = p - yi
            for j in range(m):
                gw[j] += e * zi[j]
            gb += e
        for j in range(m):
            w[j] -= lr * (gw[j] / n + l2 * w[j])
            if nonneg and w[j] < 0:
                w[j] = 0.0
        b -= lr * gb / n
    return {"w": w, "b": b, "mean": mean, "std": std}

def _zclamp(x, model, lim=2.5):
    """标准化+截断到训练分布±lim个标差, 防止极端日外推失效"""
    return [max(-lim, min(lim, (x[j] - model["mean"][j]) / model["std"][j]))
            for j in range(len(x))]

def logistic_prob(model, x):
    z = _zclamp(x, model)
    s = sum(wj * zj for wj, zj in zip(model["w"], z)) + model["b"]
    return 1 / (1 + math.exp(-max(-30, min(30, s))))

def softmax_fit(X, labels, k=3, iters=800, lr=0.3, l2=0.01):
    """多分类softmax回归: labels in 0..k-1"""
    n, m = len(X), len(X[0])
    mean = [sum(r[j] for r in X) / n for j in range(m)]
    std = [max(1e-9, math.sqrt(sum((r[j] - mean[j]) ** 2 for r in X) / n)) for j in range(m)]
    Z = [[(r[j] - mean[j]) / std[j] for j in range(m)] for r in X]
    W = [[0.0] * m for _ in range(k)]
    B = [0.0] * k
    for _ in range(iters):
        gW = [[0.0] * m for _ in range(k)]
        gB = [0.0] * k
        for zi, yi in zip(Z, labels):
            ss = [sum(W[c][j] * zi[j] for j in range(m)) + B[c] for c in range(k)]
            mx = max(ss)
            ex = [math.exp(s - mx) for s in ss]
            tot = sum(ex)
            for c in range(k):
                e = ex[c] / tot - (1 if yi == c else 0)
                for j in range(m):
                    gW[c][j] += e * zi[j]
                gB[c] += e
        for c in range(k):
            for j in range(m):
                W[c][j] -= lr * (gW[c][j] / n + l2 * W[c][j])
            B[c] -= lr * gB[c] / n
    return {"W": W, "B": B, "mean": mean, "std": std, "k": k}

def softmax_prob(model, x):
    m = len(x)
    z = _zclamp(x, model)
    ss = [sum(model["W"][c][j] * z[j] for j in range(m)) + model["B"][c]
          for c in range(model["k"])]
    mx = max(ss)
    ex = [math.exp(s - mx) for s in ss]
    tot = sum(ex)
    return [e / tot for e in ex]

def ridge_fit(X, y, l2=0.5, nonneg=True, iters=2000, lr=0.1):
    """岭回归(投影梯度, nonneg=True时系数>=0) -> 预测连续涨跌幅"""
    n, m = len(X), len(X[0])
    mean = [sum(r[j] for r in X) / n for j in range(m)]
    std = [max(1e-9, math.sqrt(sum((r[j] - mean[j]) ** 2 for r in X) / n)) for j in range(m)]
    Z = [[(r[j] - mean[j]) / std[j] for j in range(m)] for r in X]
    my = sum(y) / n
    yc = [v - my for v in y]
    w = [0.0] * m
    for _ in range(iters):
        resid = [sum(w[j] * Z[i][j] for j in range(m)) - yc[i] for i in range(n)]
        for j in range(m):
            g = sum(resid[i] * Z[i][j] for i in range(n)) / n + l2 * w[j] / n
            w[j] -= lr * g
            if nonneg and w[j] < 0:
                w[j] = 0.0
    pred = [sum(w[j] * Z[i][j] for j in range(m)) + my for i in range(n)]
    ss_res = sum((p - yv) ** 2 for p, yv in zip(pred, y))
    ss_tot = sum((yv - my) ** 2 for yv in y) or 1e-9
    return {"w": w, "b": my, "mean": mean, "std": std,
            "resid_std": math.sqrt(ss_res / max(1, n - m - 1)),
            "r2": 1 - ss_res / ss_tot}

def ridge_pred(model, x):
    z = _zclamp(x, model)
    return sum(wj * zj for wj, zj in zip(model["w"], z)) + model["b"]

def _phi(x):
    """标准正态CDF"""
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))

def probs3_ensemble(model3, modelr, x, thr):
    """三分类概率 = softmax(截断) 与 回归正态近似 的均值集成.
    正态近似: 全天涨跌 ~ N(ridge预测, 残差σ), 极端日更稳健."""
    sm = softmax_prob(model3, x)
    mu, sd = ridge_pred(modelr, x), max(0.5, modelr["resid_std"])
    ps = _phi((-thr - mu) / sd)
    pb = 1 - _phi((thr - mu) / sd)
    ph = max(0.0, 1 - ps - pb)
    na = [ps, ph, pb]
    mix = [(a + b) / 2 for a, b in zip(sm, na)]
    tot = sum(mix)
    return [v / tot for v in mix]

def pearson(xs, ys):
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return 0.0 if sx * sy == 0 else sum((a - mx) * (b - my)
                                        for a, b in zip(xs, ys)) / (sx * sy)


# ───────────────────────── 主流程 ─────────────────────────

def direction_class(change, threshold):
    return 0 if change < -threshold else (2 if change > threshold else 1)


def adaptive_threshold(changes):
    ordered = sorted(abs(p) for p in changes)
    return round(ordered[len(ordered) // 2] / 2, 2)


def holdout_validation(X, y, rows, threshold):
    split = max(15, len(y) * 2 // 3)
    count = len(y) - split
    if count == 0:
        return None
    changes = [r[5] for r in rows[:split]]
    thr = adaptive_threshold(changes) if threshold is None else threshold
    binary = logistic_fit(X[:split], y[:split])
    model3 = softmax_fit(X[:split], [direction_class(p, thr) for p in changes])
    ridge = ridge_fit(X[:split], changes)
    hits = baseline_hits = hits3 = baseline3_hits = 0
    squared_error = 0.0
    for x, actual, row in zip(X[split:], y[split:], rows[split:]):
        p = logistic_prob(binary, x)
        hits += (p >= 0.5) == bool(actual)
        baseline_hits += (x[3] > 0) == bool(actual)
        squared_error += (p - actual) ** 2
        p3 = probs3_ensemble(model3, ridge, x, thr)
        label = direction_class(row[5], thr)
        hits3 += p3.index(max(p3)) == label
        baseline3_hits += direction_class(x[3], thr) == label
    return {"n": count, "from": rows[split][0], "to": rows[-1][0],
            "accuracy": round(hits / count, 3), "baseline": round(baseline_hits / count, 3),
            "brier": round(squared_error / count, 3), "accuracy3": round(hits3 / count, 3),
            "baseline3": round(baseline3_hits / count, 3), "threshold3": thr}


def run_prediction(code, date=None, cutoff="10:30", train=60, thr=None,
                   progress=lambda msg: None):
    """完整预测流程, 返回结构化dict(供CLI与网页共用). 失败抛ValueError."""
    progress(f"[1/5] 拉取 {code} 日K与行业归属...")
    kdepth = 350  # 足够覆盖 回看日期+训练窗
    kline = tencent_kline(code, n=kdepth)
    closes_raw = dict(tencent_kline(code, n=kdepth, fq=""))  # 不复权, 与分笔同口径
    closes = dict(kline)
    dates = [d for d, _ in kline]
    target_date = date or market_now().date().isoformat()
    if date and date not in dates:
        raise ValueError(f"{date} 不是交易日或超出K线范围")
    if not date:
        require_history(dates, target_date)
        require_history(closes_raw, target_date)
    history = [d for d in dates[1:] if d < target_date]
    train_dates = history[-train:]
    if len(train_dates) < 15:
        raise ValueError("目标日期之前的训练日不足")
    anchor = dates[dates.index(train_dates[0]) - 1]
    with closing(tdx_connect()) as api:
        tcode, peers, membership = industry_for_window(api, code, anchor, live=not date)
        if not peers:
            raise ValueError("未找到行业归属")
        proxies = historical_proxies(peers, anchor)
        pq = realtime_quotes(proxies + [code]) if not date else {}
        pnames = [pq.get(c, {}).get("name", c) for c in proxies]
        if not date:
            live_trade_date(pq.get(code))
        progress(f"      行业 {tcode}, 板块代理股: {'/'.join(pnames)}")

        proxy_kline = {p: dict(tencent_kline(p, n=kdepth, fq="")) for p in proxies}  # 不复权
        proxy_dates = {p: sorted(proxy_kline[p]) for p in proxies}

        def prev_close(series_dates, series, d):
            i = series_dates.index(d) if d in series_dates else -1
            return series.get(series_dates[i - 1]) if i > 0 else None

        progress(f"[2/5] 重构训练集 {len(train_dates)} 天 x (1股+{len(proxies)}代理) 分笔...")
        X, Y, rows = [], [], []
        for d in train_dates:
            di_int = int(d.replace("-", ""))
            ticks = day_ticks(api, code, di_int)
            if not ticks:
                continue
            s_c, m_c, px = flow_at(ticks, cutoff)
            pc = prev_close(dates, closes, d)              # 前复权: 算目标涨跌幅
            pc_raw = prev_close(dates, closes_raw, d)      # 不复权: 与分笔价对比
            if not (pc and pc_raw and px):
                continue
            self_c = (px / pc_raw - 1) * 100
            bps = []
            for p in proxies:
                pt = day_ticks(api, p, di_int)
                ppc = prev_close(proxy_dates[p], proxy_kline[p], d)
                if pt and ppc:
                    _, _, ppx = flow_at(pt, cutoff)
                    if ppx:
                        bps.append((ppx / ppc - 1) * 100)
            if not bps:
                continue
            board_c = sum(bps) / len(bps)
            day_pct = (closes[d] / pc - 1) * 100
            X.append([board_c, m_c, s_c, self_c])
            Y.append(1 if day_pct > 0 else 0)
            rows.append((d, board_c, m_c, s_c, self_c, day_pct))

        if len(X) < 15:
            raise ValueError(f"有效训练样本不足({len(X)})")

        pcts = [r[5] for r in rows]
        fnames = ["board", "main", "super", "self"]
        corrs = {nm: round(pearson([r[1 + j] for r in rows], pcts), 2)
                 for j, nm in enumerate(fnames)}
        progress(f"[3/5] 特征相关性: {corrs}")

        progress("[4/5] 训练模型...")
        model = logistic_fit(X, Y)
        hit = sum(1 for xv, yv in zip(X, Y) if (logistic_prob(model, xv) >= 0.5) == (yv == 1))
        coefs = {nm: round(w, 2) for nm, w in zip(fnames, model["w"])}

        # 三分类: 0=显著下跌 1=震荡 2=显著上涨, 阈值按个股波动自适应
        fixed_threshold = thr
        if thr is None:
            thr = adaptive_threshold(pcts)
        labels = [direction_class(p, thr) for p in pcts]
        model3 = softmax_fit(X, labels)
        modelr = ridge_fit(X, [r[5] for r in rows])

        # 目标日特征
        progress(f"[5/5] 目标日特征 (截止 {cutoff})...")
        if date:
            di_int = int(date.replace("-", ""))
            ticks = day_ticks(api, code, di_int)
            pc = prev_close(dates, closes, date)
            pc_raw = prev_close(dates, closes_raw, date)
            bps = []
            for p in proxies:
                pt = day_ticks(api, p, di_int)
                ppc = prev_close(proxy_dates[p], proxy_kline[p], date)
                if pt and ppc:
                    _, _, ppx = flow_at(pt, cutoff)
                    if ppx:
                        bps.append((ppx / ppc - 1) * 100)
        else:  # 今天实时
            ticks = live_ticks_at(api, code, pq[code], cutoff)
            pc = pc_raw = pq[code]["last_close"]
            bps = [pct for p in proxies if (pct := proxy_pct_at(api, p, pq.get(p), cutoff)) is not None]
    s_c, m_c, px = flow_at(ticks, cutoff)
    if not ticks:
        raise ValueError("未取到当日分笔(非交易日/未开盘/通达信服务器无实时数据?)")
    if not (pc and pc_raw):
        raise ValueError("昨收价获取失败(腾讯行情异常?)")
    if not px:
        raise ValueError(f"截止{cutoff}无成交(未开盘?)")
    if not bps:
        raise ValueError("板块代理股行情获取失败")
    self_c = (px / pc_raw - 1) * 100
    board_c = sum(bps) / len(bps)

    # ── 数据可靠性: 多通道交叉校验 ──
    quality = {"flow_channel": "通达信分笔重构(主通道)",
               "ticks": len(ticks),
               "coverage": f"{ticks[0]['time']}~{ticks[-1]['time']}"}
    # 校验1: 分笔总量 vs 腾讯日K成交量(独立通道) — 检测分笔缺漏
    try:
        tick_vol = sum(t["vol"] for t in ticks)
        if date:
            kv = tencent_kline_vol(code, kdepth).get(date)
        elif market_now().hour >= 15:
            kv = tencent_kline_vol(code, kdepth).get(target_date)
        else:
            kv = None
        if kv:
            quality["vol_ratio"] = round(tick_vol / kv, 3)
            quality["vol_ok"] = 0.95 <= quality["vol_ratio"] <= 1.05
    except Exception:
        pass
    # 校验2: 东财官方资金流(对照通道, 口径不同仅看方向/量级)
    em = em_flow_check(code, date, cutoff)
    quality["em_check"] = em if em else "东财不可达(备用对照源, 不影响主通道)"
    if em and (cutoff == "15:00" or not date and em["scope"].endswith(cutoff)):
        quality["em_direction_agree"] = (em["main"] > 0) == (m_c > 0)
    quality["board_channel"] = f"训练窗前同业抽样估算成交额Top3代理(n={len(bps)})"
    if not date:
        try:
            peer_quotes = realtime_quotes(peers[:120])
            pcts_now = [v["pct"] for v in peer_quotes.values() if v["qdate"] == target_date
                        and (v["stamp"][8:12] == cutoff.replace(":", "")
                             or cutoff == "15:00" and v["stamp"][8:12] >= "1500")]
            if len(pcts_now) >= 10:
                avg = sum(pcts_now) / len(pcts_now)
                quality.update(board_peers_avg=round(avg, 2), board_agree=abs(avg - board_c) <= 1.5)
        except requests.RequestException:
            pass
    x = [board_c, m_c, s_c, self_c]
    prob = logistic_prob(model, x)
    p3 = probs3_ensemble(model3, modelr, x, thr)  # softmax+正态近似集成, 抗极端日
    pred_pct = ridge_pred(modelr, x)

    # 建议规则(回测校准): 最大概率>=60%才行动; 二分类极端时兜底
    tag = ["卖出/回避", "观望", "买入"]
    cls_pred = p3.index(max(p3))
    if max(p3) >= 0.6:
        advice = tag[cls_pred]
    elif prob <= 0.2:
        advice = "卖出/回避(二分类强信号)"
    elif prob >= 0.8:
        advice = "买入(二分类强信号)"
    else:
        advice = "观望(置信不足)"

    # 资金-价格背离守卫: 巨量资金与价格不配合是非线性信号(出货/买不动),
    # 线性模型学不到且概率会失真 —— 用训练窗分位数触发(z分数对巨量股失灵),
    # 显式警示并禁止买入类建议
    train_ms = sorted(r[2] for r in rows)
    k10 = max(1, len(train_ms) // 10)
    p10, p90 = train_ms[k10 - 1], train_ms[-k10]
    amt = amount_at(ticks, cutoff)
    strength = m_c * 1e8 / amt * 100 if amt else 0  # 主力净流入占成交额%
    warning = None
    if (m_c <= p10 or strength <= -8) and self_c > -1.5:
        warning = (f"主力流出{m_c:+.1f}亿(占成交额{strength:+.0f}%, 训练窗最差10%分位"
                   f"{p10:+.1f}亿)但价格未大跌 — 典型出货形态, "
                   "上方概率可能失真, 建议回避")
    elif (m_c >= p90 or strength >= 8) and self_c < 1.5:
        warning = (f"主力流入{m_c:+.1f}亿(占成交额{strength:+.0f}%, 训练窗最强10%分位"
                   f"{p90:+.1f}亿)但价格滞涨 — 买不动形态, "
                   "上方概率可能失真, 谨慎追买")
    if warning and advice.startswith("买"):
        advice = "观望(资金背离警示)"

    # 按时间留出末段，用同一验证窗口比较模型与“截止时涨跌方向保持至收盘”。
    validation = holdout_validation(X, Y, rows, fixed_threshold)
    guard = None
    if not membership["point_in_time"]:
        guard = "缺少训练窗前行业快照"
    elif not validation or validation["n"] < 10:
        guard = "时间留出样本不足"
    elif validation["accuracy"] <= validation["baseline"]:
        guard = "收涨模型未超过方向基线"
    elif validation["accuracy3"] <= validation["baseline3"]:
        guard = "三分类未超过截时基线"
    if len(bps) < len(proxies):
        guard = "板块代理行情不全"
    if cutoff == "15:00" and quality.get("vol_ok") is False:
        guard = "分笔成交量校验异常"
    quality.update(industry_membership=membership, model_guard=guard)
    if guard:
        advice = f"观望({guard})"
    if cutoff >= "15:00":
        advice = "已收盘 · 全天复盘"
    result = {
        "code": code, "name": pq.get(code, {}).get("name", code),
        "industry": tcode, "proxies": pnames,
        "mode": "backtest" if date else "live",
        "date": target_date, "cutoff": cutoff,
        "features": {"board": round(board_c, 2), "main": round(m_c, 2),
                     "super": round(s_c, 2), "self": round(self_c, 2)},
        "prob_up": round(prob, 3),
        "probs3": {"sell": round(p3[0], 3), "hold": round(p3[1], 3),
                   "buy": round(p3[2], 3)},
        "advice": advice, "thr": thr,
        "pred_pct": round(pred_pct, 2),
        "band": [round(pred_pct - modelr["resid_std"], 2),
                 round(pred_pct + modelr["resid_std"], 2)],
        "model": {"validation": validation, "n_train": len(X), "acc_insample": round(hit / len(X), 2),
                  "up_base": round(sum(Y) / len(Y), 2), "r2": round(modelr["r2"], 2),
                  "resid_std": round(modelr["resid_std"], 2),
                  "corrs": corrs, "coefs": coefs},
        "quality": quality,
        "warning": warning,
        "actual": None,
    }
    if date:
        actual = (closes[date] / pc - 1) * 100
        cls_actual = direction_class(actual, thr)
        result["actual"] = {"pct": round(actual, 2),
                            "cls": ["显著跌", "震荡", "显著涨"][cls_actual],
                            "hit3": cls_pred == cls_actual}
    return result


def main():
    ap = argparse.ArgumentParser(description="当日涨跌可能性估计")
    ap.add_argument("code", help="6位股票代码, 如 688256")
    ap.add_argument("--date", help="回看某交易日 YYYY-MM-DD (缺省=今天实时)")
    ap.add_argument("--cutoff", default="10:30", help="观察时点 HH:MM, 默认10:30")
    ap.add_argument("--train", type=int, default=60, help="训练窗口天数, 默认60")
    ap.add_argument("--thr", type=float, default=None,
                    help="显著涨跌阈值%%, 缺省=训练窗日均|涨跌|中位数的一半")
    args = ap.parse_args()
    try:
        r = run_prediction(args.code, args.date, args.cutoff, args.train, args.thr,
                           progress=print)
    except ValueError as e:
        sys.exit(str(e))
    f, m = r["features"], r["model"]
    print(f"      板块代理涨跌 {f['board']:+.2f}% | 主力净 {f['main']:+.2f}亿 | "
          f"特大单净 {f['super']:+.2f}亿 | 自身 {f['self']:+.2f}%")
    print("=" * 56)
    print(f"  {r['name']}({r['code']}) {r['date']} {r['cutoff']}时点")
    print(f"  预测全天涨跌幅: {r['pred_pct']:+.2f}%  "
          f"(±1σ区间 {r['band'][0]:+.2f}% ~ {r['band'][1]:+.2f}%)")
    print(f"  当日收涨概率(二分类): {r['prob_up']:.0%}")
    p3 = r["probs3"]
    print(f"  决策概率(三分类, 阈值±{r['thr']}%):")
    print(f"    买   (预期收盘涨幅 > +{r['thr']}%) : {p3['buy']:.0%}")
    print(f"    不动 (预期收盘在 ±{r['thr']}% 内)  : {p3['hold']:.0%}")
    print(f"    卖   (预期收盘跌幅 < -{r['thr']}%) : {p3['sell']:.0%}")
    print(f"  建议: {r['advice']}")
    if r["actual"]:
        a = r["actual"]
        print(f"  实际收盘: {a['pct']:+.2f}% [{a['cls']}] → 三分类"
              f"{'✓ 命中' if a['hit3'] else '✗ 未中'}")
    print("=" * 56)
    print(f"  模型: 训练{m['n_train']}天 样本内acc={m['acc_insample']:.0%} "
          f"R²={m['r2']:.2f} | 相关性 {m['corrs']} | 系数 {m['coefs']}")
    print("  注: 资金流为分笔重构口径; 板块为同业成交额Top3代理; 概率仅供研究, 非投资建议")


if __name__ == "__main__":
    main()
