# -*- coding: utf-8 -*-
"""止盈止损阈值要不要区分牛熊? —— 用什么信号区分、区分后在牛/熊段各赚亏多少。

在 research_random_portfolio 的蒙特卡洛组合上, 把线上规则换成"按状态切换档位":
  正常档  X=clamp(3×ATR14, 5%, 15%), 第二批 2X      (现用)
  收紧档  X=clamp(2×ATR14, 5%, 10%), 第二批 2X      (A)   |  X=clamp(1.5×ATR14, 5%, 8%) (B)
状态(取信号日收盘后可得的信息, 次日开盘执行):
  个股MA60   个股收盘 < 自身60日均线
  个股MA20   个股收盘 < 自身20日均线
  沪深300年线  沪深300 250日涨幅 ≤ 0      (研究 research_regime.py 里唯一有区分力的大盘规则)
  沪深300 MA60 沪深300 < 60日均线
  创业板MA60   创业板指 < 60日均线
  池内广度     池内股票有 ≥50% 跌破自身20日均线
注意: 只有一轮牛熊(2025-10 ~ 2026-10), 状态切换的参数是在这段数据上看的, 一定有过拟合成分;
      所以只看"方向是否一致、代价是否可接受", 不追求最优。

用法: python research_stop_regime.py [--runs 60]
"""
import argparse
import random
import statistics

import research_random_portfolio as R
import research_regime as G
import webapp

NORMAL = (3.0, 5.0, 15.0, 2.0)
TIGHT_A = (2.0, 5.0, 10.0, 2.0)
TIGHT_B = (1.5, 5.0, 8.0, 2.0)


def index_state(symbol, rule):
    days, closes = G.load(symbol)
    pos = {d: i for i, d in enumerate(days)}

    def state(date):
        i = pos.get(date)
        if i is None or i < 250:
            return False
        if rule == "year":
            return closes[i] <= closes[i - 250]
        return closes[i] < G.ma(closes, i, 60)
    return state


def make_signal(kind, tight, data):
    mkt = {"沪深300年线": index_state("sh000300", "year"), "沪深300 MA60": index_state("sh000300", "ma60"),
           "创业板MA60": index_state("sz399006", "ma60")}.get(kind)
    series = {c: sorted(m.values(), key=lambda b: b["date"]) for c, m in data.items()}
    below20 = {}                                    # date -> 池内跌破20日线的比例
    if kind == "池内广度":
        for c, s in series.items():
            for j in range(20, len(s)):
                ma = sum(b["close"] for b in s[j - 19:j + 1]) / 20
                below20.setdefault(s[j]["date"], []).append(s[j]["close"] < ma)

    def signal(hist, bar):
        closes = [b["close"] for b in hist] + [bar["close"]]
        if kind == "不切换(现用)":
            tight_now = False
        elif kind == "一直收紧":
            tight_now = True
        elif kind == "个股MA60":
            tight_now = len(closes) >= 60 and closes[-1] < sum(closes[-60:]) / 60
        elif kind == "个股MA20":
            tight_now = len(closes) >= 20 and closes[-1] < sum(closes[-20:]) / 20
        elif kind == "池内广度":
            v = below20.get(bar["date"], [])
            tight_now = bool(v) and sum(v) / len(v) >= 0.5
        else:
            tight_now = mkt(bar["date"])
        highs, lows = [b["high"] for b in hist], [b["low"] for b in hist]
        s = webapp._trail_stop(highs, lows, [b["close"] for b in hist], bar["high"], bar["close"],
                               params=tight if tight_now else NORMAL)
        return s["level"] if s else ""
    return signal


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=60)
    runs = ap.parse_args().runs
    data, dates = R.load()
    first = dates[20]
    periods = (("牛市段", first, R.PEAK_DAY), ("含下跌段", first, dates[-1]), ("仅下跌段", "2026-06-26", dates[-1]))
    kinds = ("不切换(现用)", "一直收紧", "个股MA60", "个股MA20", "池内广度", "沪深300年线", "沪深300 MA60", "创业板MA60")
    for tname, tight in (("收紧档A(2×ATR,5~10%)", TIGHT_A), ("收紧档B(1.5×ATR,5~8%)", TIGHT_B)):
        print(f"\n######## {tname} ########")
        sigs = {k: make_signal(k, tight, data) for k in kinds}
        for pname, lo, hi in periods:
            print(f"--- {pname} {lo}~{hi} ---")
            hold = [R.simulate(data, dates, lo, hi, "hold", random.Random(s))[0] for s in range(runs)]
            print(f"{'不止损':14} 均值{statistics.fmean(hold):+7.1%}")
            for k in kinds:
                rets, dds = [], []
                for s in range(runs):
                    r, dd = R.simulate(data, dates, lo, hi, "stop", random.Random(s), signal=sigs[k])
                    rets.append(r)
                    dds.append(dd)
                print(f"{k:14} 均值{statistics.fmean(rets):+7.1%} 中位{statistics.median(rets):+7.1%} "
                      f"最差{min(rets):+7.1%} 平均最大回撤{statistics.fmean(dds):+6.1%}")


if __name__ == "__main__":
    main()
