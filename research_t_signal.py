# -*- coding: utf-8 -*-
"""做T提醒: 能不能可靠地预测"未来1分钟"(及3/5分钟)的涨跌, 从而提示"做T买/做T卖"?

数据: 新浪1分钟K线(接口最多取约1000根≈4个交易日), 观察池51只。
特征(第t分钟收盘后可得): 1/3/5分钟涨跌、距当日分时均价线(VWAP)偏离、放量倍数、日内区间位置、上下影线。
目标: 信号后第 h 分钟的收盘价相对第t分钟收盘价的涨跌(h=1,3,5)。
成本: 做T一次完整买卖(已有底仓: 卖出+买回)约 10bp(印花税0.05%单边 + 佣金) + 滑点 2bp, 合计 COST_BP。
判定标准(必须同时满足才算"可靠"):
  ① 样本外(按交易日切分: 前一半日期拟合/选阈值, 后一半日期检验)方向命中率 > 55% 且 Wilson 下界 > 50%;
  ② 信号发出时的平均毛收益(同向) > 成本, 即扣成本后期望为正。
用法: python research_t_signal.py
"""
import json
import math
import os
import statistics
import time
from collections import defaultdict

import requests

from predict_updown import S, UA, quote_symbol
from webapp import WATCHLIST

CACHE = "cache_predict/min1_{}.json"
COST_BP = 12.0
HORIZONS = (1, 3, 5)


def fetch(code):
    path = CACHE.format(code)
    if os.path.exists(path):
        return json.load(open(path, encoding="utf-8"))
    time.sleep(0.2)
    r = S.get("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData",
              params={"symbol": quote_symbol(code), "scale": 1, "ma": "no", "datalen": 1000},
              headers={"User-Agent": UA}, timeout=(3, 15))
    rows = r.json()
    json.dump(rows, open(path, "w", encoding="utf-8"))
    return rows


def wilson_lower(h, n, z=1.96):
    if not n:
        return 0.0
    p = h / n
    return (p + z * z / (2 * n) - z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)) / (1 + z * z / n)


def samples_for(code, rows):
    days = defaultdict(list)
    for r in rows:
        days[r["day"][:10]].append(r)
    out = []
    for day, bars in sorted(days.items()):
        if len(bars) < 230:                       # 不完整的交易日(如最早一天被截断)不用
            continue
        c = [float(b["close"]) for b in bars]
        o = [float(b["open"]) for b in bars]
        h = [float(b["high"]) for b in bars]
        l = [float(b["low"]) for b in bars]
        v = [float(b["volume"]) for b in bars]
        a = [float(b["amount"]) for b in bars]
        cum_v = cum_a = 0.0
        for t in range(len(bars)):
            cum_v += v[t]
            cum_a += a[t]
            if t < 15 or t > len(bars) - 8 or cum_v <= 0:
                continue
            vwap = cum_a / cum_v
            hi, lo = max(h[:t + 1]), min(l[:t + 1])
            rng = h[t] - l[t]
            vol_ma = sum(v[t - 10:t]) / 10
            f = {"r1": (c[t] / c[t - 1] - 1) * 1e4, "r3": (c[t] / c[t - 3] - 1) * 1e4, "r5": (c[t] / c[t - 5] - 1) * 1e4,
                 "vwap": (c[t] / vwap - 1) * 1e4, "volx": (v[t] / vol_ma) if vol_ma > 0 else 1.0,
                 "pos": (c[t] - lo) / (hi - lo) if hi > lo else 0.5,
                 "upper": (h[t] - max(o[t], c[t])) / rng if rng > 0 else 0.0,
                 "lower": (min(o[t], c[t]) - l[t]) / rng if rng > 0 else 0.0}
            y = {k: (c[t + k] / c[t] - 1) * 1e4 for k in HORIZONS}
            out.append({"code": code, "day": day, "t": t, "f": f, "y": y})
    return out


def main():
    allx = []
    for code, name, _ in WATCHLIST:
        try:
            allx += samples_for(code, fetch(code))
        except (requests.RequestException, ValueError, KeyError, TypeError) as e:
            print("skip", code, name, e)
    days = sorted({s["day"] for s in allx})
    half = len(days) // 2
    train_days, test_days = set(days[:half]), set(days[half:])
    print(f"样本 {len(allx)}  交易日 {days}  拟合 {sorted(train_days)} / 检验 {sorted(test_days)}  成本 {COST_BP}bp")
    # 每只票的分钟波动(bp)作为信号标准化尺度, 只用拟合段估计
    scale = {}
    for code in {s["code"] for s in allx}:
        r1 = [s["f"]["r1"] for s in allx if s["code"] == code and s["day"] in train_days]
        scale[code] = math.sqrt(sum(x * x for x in r1) / len(r1)) if r1 else None
    print("个股分钟波动(bp)中位:", round(statistics.median(x for x in scale.values() if x), 1))

    # 候选规则: (名称, 取信号方向的函数, 返回 +1 做T买 / -1 做T卖 / 0 无)
    def z(s, key):
        sc = scale.get(s["code"])
        return s["f"][key] / sc if sc else 0.0
    rules = {
        "急跌低吸(1分钟跌>=2.5σ→买)": lambda s: 1 if z(s, "r1") <= -2.5 else (-1 if z(s, "r1") >= 2.5 else 0),
        "急跌追空反向(1分钟跌→卖, 动量)": lambda s: -1 if z(s, "r1") <= -2.5 else (1 if z(s, "r1") >= 2.5 else 0),
        "5分钟急跌低吸(>=3σ·√5)": lambda s: 1 if z(s, "r5") <= -3 * math.sqrt(5) else (-1 if z(s, "r5") >= 3 * math.sqrt(5) else 0),
        "偏离VWAP低吸高抛(±8σ)": lambda s: 1 if z(s, "vwap") <= -8 else (-1 if z(s, "vwap") >= 8 else 0),
        "放量急跌低吸(量≥3倍且1分钟跌≥2σ)": lambda s: 1 if (s["f"]["volx"] >= 3 and z(s, "r1") <= -2) else (-1 if (s["f"]["volx"] >= 3 and z(s, "r1") >= 2) else 0),
        "长下影低吸/长上影高抛(影线≥70%且量≥2倍)": lambda s: 1 if (s["f"]["lower"] >= 0.7 and s["f"]["volx"] >= 2) else (-1 if (s["f"]["upper"] >= 0.7 and s["f"]["volx"] >= 2) else 0),
        "日内低位低吸/高位高抛(位置≤5%/≥95%)": lambda s: 1 if s["f"]["pos"] <= 0.05 else (-1 if s["f"]["pos"] >= 0.95 else 0),
    }
    for name, rule in rules.items():
        print(f"\n== {name} ==")
        for h in HORIZONS:
            row = []
            for tag, dset in (("拟合段", train_days), ("检验段", test_days)):
                sig = [(rule(s), s["y"][h]) for s in allx if s["day"] in dset]
                sig = [(d, y) for d, y in sig if d]
                if not sig:
                    row.append(f"{tag}: 无信号")
                    continue
                gross = [d * y for d, y in sig]                    # 同向毛收益(bp): 做T买涨、做T卖跌
                hit = sum(g > 0 for g in gross)
                row.append(f"{tag}: n={len(sig)} 命中{hit / len(sig):.1%}(下界{wilson_lower(hit, len(sig)):.1%}) "
                           f"毛{statistics.fmean(gross):+.2f}bp 净{statistics.fmean(gross) - COST_BP:+.1f}bp")
            print(f"  未来{h}分钟 | " + " | ".join(row))
    # 无条件基线: 随机时点未来1分钟波动幅度
    abs1 = [abs(s["y"][1]) for s in allx]
    print(f"\n基线: 未来1分钟涨跌幅绝对值 中位{statistics.median(abs1):.1f}bp 均值{statistics.fmean(abs1):.1f}bp, 90分位 {sorted(abs1)[int(len(abs1) * .9)]:.1f}bp (成本 {COST_BP}bp)")


if __name__ == "__main__":
    main()
