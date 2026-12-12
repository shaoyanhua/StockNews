# -*- coding: utf-8 -*-
"""短周期走势(未来5分钟/15分钟/至收盘)可预测性研究: 观察池49只 × 近37个交易日5分钟线。

问题: 只用截时之前的分钟线, 有哪些特征对后续方向有样本外预测力? 没有就诚实显示"横盘/无倾向"。
方法: 逐日向前(walk-forward)。每个测试日只用更早的交易日拟合, 特征与目标都按该股前序波动率标准化。
输出: 各周期 IC(相关系数)、方向命中率(含Wilson下界)与"随机/沿用"基线对照。

用法: python research_short_horizon.py            (首次联网下载并缓存到 cache_predict/)
"""
import json
import math
import os
import sys
from collections import defaultdict
from time import time
from live_feeds import FIVE_MIN_ENDS

from predict_updown import S, UA, quote_symbol
from webapp import WATCHLIST

CACHE = "cache_predict/bars5_{}.json"
DEFENSIVE_SKIP = set()


def fetch(code, n=1800):
    path = CACHE.format(code)
    if os.path.exists(path) and os.path.getmtime(path) > time() - 6 * 3600:
        return json.load(open(path, encoding="utf-8"))
    r = S.get("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData",
              params={"symbol": quote_symbol(code), "scale": 5, "ma": "no", "datalen": n},
              headers={"User-Agent": UA}, timeout=(3, 15))
    rows = r.json()
    os.makedirs("cache_predict", exist_ok=True)
    json.dump(rows, open(path, "w", encoding="utf-8"))
    return rows


def sessions_of(rows):
    out = defaultdict(list)
    for r in rows:
        day, hm = r["day"][:10], r["day"][11:16]
        out[day].append((hm, float(r["open"]), float(r["high"]), float(r["low"]),
                         float(r["close"]), float(r["volume"]), float(r["amount"])))
    # 只保留完整的48根交易日
    return {d: bars for d, bars in out.items() if tuple(b[0] for b in bars) == FIVE_MIN_ENDS
            and all(all(math.isfinite(x) and x > 0 for x in b[1:])
                    and b[3] <= min(b[1], b[4]) <= max(b[1], b[4]) <= b[2] for b in bars)}


def build_samples(code, sess):
    days = sorted(sess)
    samples = []
    for di in range(5, len(days)):
        prior = days[max(0, di - 20):di]
        rets = [sess[d][i][4] / sess[d][i - 1][4] - 1 for d in prior for i in range(1, 48)]
        sigma = math.sqrt(sum(x * x for x in rets) / len(rets)) or None
        if not sigma:
            continue
        day = days[di]
        bars = sess[day]
        opening = bars[0][1]
        for i in range(6, 47):                      # i = 截时K线下标; 09:30+5*(i+1)
            close = bars[i][4]
            vol = sum(b[5] for b in bars[:i + 1])
            vwap = sum(b[6] for b in bars[:i + 1]) / vol
            hi = max(b[2] for b in bars[:i + 1]); lo = min(b[3] for b in bars[:i + 1])
            f = {
                "r1": (close / bars[i - 1][4] - 1) / sigma,
                "r3": (close / bars[i - 3][4] - 1) / sigma,
                "r6": (close / bars[i - 6][4] - 1) / sigma,
                "vwap": (close / vwap - 1) / sigma,
                "open": (close / opening - 1) / sigma,
                "rpos": ((close - lo) / (hi - lo) - 0.5) if hi > lo else 0.0,
                "vr": math.log(max(bars[i][5], 1) / max(sum(b[5] for b in bars[max(0, i - 6):i]) / min(6, i), 1)),
            }
            y5 = (bars[i + 1][4] / close - 1) / sigma
            y15 = (bars[min(i + 3, 47)][4] / close - 1) / sigma if i + 3 <= 47 else None
            yc = (bars[47][4] / close - 1) / sigma / math.sqrt(47 - i)
            samples.append({"code": code, "day": day, "i": i, "f": f, "y5": y5, "y15": y15, "yc": yc,
                            "raw5": bars[i + 1][4] / close - 1,
                            "raw15": (bars[i + 3][4] / close - 1) if i + 3 <= 47 else None,
                            "rawc": bars[47][4] / close - 1})
    return samples


def wilson_lower(h, n, z=1.96):
    if not n:
        return 0.0
    p = h / n
    return (p + z * z / (2 * n) - z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)) / (1 + z * z / n)


def main():
    import numpy as np
    all_samples = []
    for code, name, _ in WATCHLIST:
        try:
            sess = sessions_of(fetch(code))
        except Exception as e:
            print("skip", code, name, e)
            continue
        all_samples += build_samples(code, sess)
    days = sorted({s["day"] for s in all_samples})
    print("样本", len(all_samples), "交易日", len(days), days[0], days[-1])
    names = ["r1", "r3", "r6", "vwap", "open", "rpos", "vr"]
    X = np.array([[s["f"][k] for k in names] for s in all_samples])
    X = np.clip(X, -6, 6)
    d_arr = np.array([s["day"] for s in all_samples])
    for tag, key in (("5分钟", "y5"), ("15分钟", "y15"), ("至收盘", "yc")):
        y = np.array([np.nan if s[key] is None else s[key] for s in all_samples])
        y = np.clip(y, -6, 6)
        ok = ~np.isnan(y)
        # 单特征IC(全样本, 仅描述)
        ics = {n: np.corrcoef(X[ok, j], y[ok])[0, 1] for j, n in enumerate(names)}
        print(f"\n== {tag} ==  单特征IC:", {k: round(v, 3) for k, v in ics.items()})
        # walk-forward 岭回归
        test_days = days[len(days) // 2:]
        preds, actual, rows_idx = [], [], []
        for td in test_days:
            tr = ok & (d_arr < td); te = ok & (d_arr == td)
            if tr.sum() < 2000 or te.sum() == 0:
                continue
            A = np.c_[X[tr], np.ones(tr.sum())]
            w = np.linalg.solve(A.T @ A + 50 * np.eye(A.shape[1]), A.T @ y[tr])
            p = np.c_[X[te], np.ones(te.sum())] @ w
            preds += list(p); actual += list(y[te]); rows_idx += list(np.where(te)[0])
        preds, actual = np.array(preds), np.array(actual)
        print(f"walk-forward 测试样本 {len(preds)}  IC={np.corrcoef(preds, actual)[0, 1]:.3f}")
        # 方向表态: 只在 |pred| 位于前 q 分位时表态
        for q in (0.5, 0.2, 0.05):
            thr = np.quantile(np.abs(preds), 1 - q)
            m = np.abs(preds) >= thr
            hit = int((np.sign(preds[m]) == np.sign(actual[m])).sum()); n = int(m.sum())
            base_up = (actual[m] > 0).mean()
            print(f"  表态占比{q:.0%}: n={n} 命中 {hit/n:.1%} (Wilson下界 {wilson_lower(hit, n):.1%}); 该组实际上涨占比 {base_up:.1%}")
        # 沿用基线: 方向 = 近15分钟方向
        r3 = np.array([X[i, 1] for i in rows_idx])
        m = r3 != 0
        print(f"  基线(沿用近15分钟方向) 命中 {(np.sign(r3[m]) == np.sign(actual[m])).mean():.1%}")
        w_all = None
    # 系数
    y = np.clip(np.array([s["y5"] for s in all_samples]), -6, 6)
    A = np.c_[X, np.ones(len(X))]
    print("\n全样本5分钟岭回归系数:", dict(zip(names + ["c"], np.round(np.linalg.solve(A.T @ A + 50 * np.eye(8), A.T @ y), 3))))


def coverage():
    """线上波动区间(live_feeds.range_table)的样本外覆盖率: 每个测试日只用更早20个交易日建表,
    统计实际|涨跌幅|落在区间内的比例, 应接近 RANGE_QUANTILE。"""
    import live_feeds
    hit = defaultdict(lambda: [0, 0, 0, 0])
    for code, name, _ in WATCHLIST:
        rows = fetch(code)
        sess = sessions_of(rows)
        days = sorted(sess)
        for day in days[RANGE_TEST_FROM:]:
            table = live_feeds.range_table(rows, day)
            if table is None:
                continue
            closes = [b[4] for b in sess[day]]
            for i in range(47):
                band = table[i]
                actual = (abs(closes[i + 1] / closes[i] - 1) * 100,
                          abs(closes[i + 3] / closes[i] - 1) * 100 if i+3 < 48 else None,
                          abs(closes[47] / closes[i] - 1) * 100)
                for k in range(3):
                    if actual[k] is None or band[k] is None:
                        continue
                    hit[k][0] += actual[k] <= band[k]
                    hit[k][1] += 1
    for k, tag in enumerate(("5分钟", "15分钟", "至收盘")):
        h, n = hit[k][:2]
        print(f"{tag}: 区间覆盖 {h / n:.1%}  (n={n})")


RANGE_TEST_FROM = 20

if __name__ == "__main__":
    coverage() if "--coverage" in sys.argv else main()
