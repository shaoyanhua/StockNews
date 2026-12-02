# -*- coding: utf-8 -*-
"""牛市里"随便买好股票 + 移动止盈止损"总账能不能赚钱?  —— 蒙特卡洛组合模拟

数据: cache_predict/research_early_signal.json (观察池39只, 前复权日K, 2025-09 ~ 2026-10-16, 约250日)。
注意: 这39只是人工挑的强势科技股, 对"随便买好股票"本身就是幸存者/挑选偏差样本。

模拟(每次抽样一个随机种子, 重复 RUNS 次):
  10个等额仓位, 起始日每个仓位随机买入一只池内股票(收盘价)。
  不止损     : 一直拿到区间末, 不换股。
  止盈止损   : 线上同一套规则 —— 自近20日最高价(含当日盘中高点)回撤≥X 卖一半, ≥2X 卖剩余(次日开盘价),
              X=3×ATR14(5%~15%) [或固定5%]。清仓的仓位次日收盘随机再买一只(继续"乱买")。
  费用       : 每边 0.15%(佣金+印花税的粗估)。
区间: 牛市段(起始 ~ 全池等权指数高点日 2026-06-25)、完整含下跌段(~10-16)、仅下跌段(06-26 ~ 10-16)。
输出: 组合收益的均值/中位数/盈利占比/最差一次, 以及等权持有全池(基准)。

用法: python research_random_portfolio.py [--runs 400]
"""
import argparse
import json
import random
import statistics

import webapp

CACHE = "cache_predict/research_early_signal.json"
SLOTS = 10
FEE = 0.0015
PEAK_DAY = "2026-06-25"


def load():
    data = json.load(open(CACHE, encoding="utf-8"))
    out = {}
    for code, bars in data.items():
        if bars and len(bars) >= 240:
            out[code] = {b["date"]: b for b in bars}
    dates = sorted({d for m in out.values() for d in m})
    return out, dates


def stop_signal(hist, bar, fixed):
    """hist: 该股此前的日K(不含当日); bar: 当日K。返回 'warn'|'danger'|''。"""
    if len(hist) < 15:
        return ""
    highs, lows, closes = ([b[k] for b in hist] for k in ("high", "low", "close"))
    if fixed:
        peak = max(highs[-19:] + [bar["high"], bar["close"]])
        dd = (bar["close"] / peak - 1) * 100
        return "danger" if dd <= -2 * fixed else "warn" if dd <= -fixed else ""
    s = webapp._trail_stop(highs, lows, closes, bar["high"], bar["close"])
    return s["level"] if s else ""


def simulate(data, dates, start, end, rule, rng, fixed=None, signal=None):
    """返回组合收益率(含费用)。rule: 'hold' | 'stop'。"""
    codes = list(data)
    days = [d for d in dates if start <= d <= end]
    series = {c: [data[c][d] for d in dates if d in data[c]] for c in codes}
    where = {c: {b["date"]: i for i, b in enumerate(series[c])} for c in codes}

    def buy(c, d):                      # 收盘买入, 付费用
        return {"code": c, "qty": (1 - FEE) / data[c][d]["close"], "sold_half": False}

    slots = [buy(rng.choice([c for c in codes if days[0] in data[c]]), days[0]) for _ in range(SLOTS)]
    cash = [0.0] * SLOTS                # 待再投资的现金(已扣卖出费用)
    value_hist = []
    for k, d in enumerate(days):
        for i in range(SLOTS):
            pos = slots[i]
            if pos is None:
                if cash[i] > 0 and k > 0:                       # 清仓后次日收盘再买
                    c = rng.choice([c for c in codes if d in data[c]])
                    slots[i] = {"code": c, "qty": cash[i] * (1 - FEE) / data[c][d]["close"], "sold_half": False}
                    cash[i] = 0.0
                continue
            if rule == "hold" or k == 0:
                continue
            c = pos["code"]
            if d not in where[c]:
                continue
            j = where[c][d]
            # 前一交易日收盘触发 -> 今日开盘成交
            if j == 0:
                continue
            prev = series[c][j - 1]
            level = (signal(series[c][:j - 1], prev) if signal
                     else stop_signal(series[c][:j - 1], prev, fixed))
            if not level:
                continue
            open_px = data[c][d]["open"]
            if level == "danger":
                cash[i] += pos["qty"] * open_px * (1 - FEE)
                slots[i] = None
            elif not pos["sold_half"]:
                half = pos["qty"] / 2
                cash[i] += half * open_px * (1 - FEE)
                pos["qty"] -= half
                pos["sold_half"] = True
        total = sum(cash)
        for pos in slots:
            if pos:
                known = [x for x in series[pos["code"]] if x["date"] <= d]
                total += pos["qty"] * known[-1]["close"]
        value_hist.append(total / SLOTS)
    peak, dd = 0.0, 0.0
    for v in value_hist:
        peak = max(peak, v)
        dd = min(dd, v / peak - 1)
    return value_hist[-1] - 1, dd


def benchmark(data, dates, start, end):
    """等权买入持有全池(一次性, 不再平衡)。"""
    days = [d for d in dates if start <= d <= end]
    rs = [data[c][days[-1]]["close"] / data[c][days[0]]["close"] - 1 for c in data if days[0] in data[c] and days[-1] in data[c]]
    return statistics.fmean(rs)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=400)
    runs = ap.parse_args().runs
    data, dates = load()
    first = dates[20]
    periods = (("牛市段", first, PEAK_DAY), ("含下跌段(到10-16)", first, dates[-1]), ("仅下跌段", "2026-06-26", dates[-1]))
    variants = (("不止损(一直拿)", "hold", None), ("5%固定线", "stop", 5.0), ("3ATR线(现用)", "stop", None))
    print(f"池内{len(data)}只, {SLOTS}个仓位, 每边费用{FEE:.2%}, 蒙特卡洛{runs}次; 日期 {first} ~ {dates[-1]}")
    for name, lo, hi in periods:
        print(f"\n=== {name} {lo}~{hi}  基准(等权买入持有全池) {benchmark(data, dates, lo, hi):+.1%} ===")
        for vname, rule, fixed in variants:
            rets, dds = [], []
            for seed in range(runs):
                r, dd = simulate(data, dates, lo, hi, rule, random.Random(seed), fixed)
                rets.append(r)
                dds.append(dd)
            print(f"{vname:14} 均值{statistics.fmean(rets):+7.1%} 中位{statistics.median(rets):+7.1%} "
                  f"盈利占比{sum(x > 0 for x in rets) / runs:4.0%} 最差{min(rets):+7.1%} 最好{max(rets):+7.1%} 平均最大回撤{statistics.fmean(dds):+6.1%}")


if __name__ == "__main__":
    main()
