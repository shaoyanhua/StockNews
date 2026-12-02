# -*- coding: utf-8 -*-
"""移动止盈止损回测: "持仓从最高点回落超过5%就分批卖出" 这条老规则有没有用?

数据: cache_predict/research_early_signal.json —— 观察池39只、前复权日K、2025-09 ~ 2026-10(约250日,
含上涨段和之后的下跌段, 不含新股盛合晶微等)。
口径:
  每个交易日收盘买入, 持有至多 HOLD 日(默认40日); 买入后记录持仓期间最高收盘价,
  某日收盘价较最高收盘价回落 ≥X% 即触发, 次日开盘价卖出(不假装能卖在触发价), 卖出后空仓不再买回。
  规则: 一次清仓 / 分批(触发X%卖一半, 回落≥2X%卖剩下一半) / 不止损(持满HOLD日)。
  X: 固定 3/5/8/10/15/20%, 以及按波动率定的 "3倍ATR"(X=3×近14日平均真实波幅/收盘)。
对比: 平均收益/中位收益/最差单笔/胜率/触发率; 止损后20日内是否又涨回卖价上方(割在地板的比例);
      按买入时点分上涨段(买入日 ≤ 全池等权指数的高点日)与下跌段; 按个股波动大小分三档。
局限: 样本只有一轮牛熊; 不含手续费; 逐日重叠建仓的样本不独立, 看方向别看小数点。

用法: python research_trailing_stop.py [--hold 40]
"""
import argparse
import json
import statistics

CACHE = "cache_predict/research_early_signal.json"
FIXED = (3, 5, 8, 10, 15, 20)


def atr_pct(bars, i, n=14):
    trs = []
    for k in range(max(1, i - n + 1), i + 1):
        b, p = bars[k], bars[k - 1]["close"]
        trs.append(max(b["high"], p) - min(b["low"], p))
    return statistics.fmean(trs) / bars[i]["close"] * 100


def run(bars, i, hold, x_pct, tranches):
    """从第 i 日收盘买入。返回 (收益%, 是否触发, 触发后20日内是否涨回卖价上方 or None)。"""
    entry = bars[i]["close"]
    peak, sold, cash = entry, 0.0, 0.0           # sold: 已卖出仓位比例
    first_exit = None
    for k in range(i + 1, min(i + hold, len(bars) - 2) + 1):
        peak = max(peak, bars[k]["close"])
        dd = (peak - bars[k]["close"]) / peak * 100
        levels = [x_pct * (j + 1) for j in range(tranches)]
        for j, lv in enumerate(levels):
            target = (j + 1) / tranches
            if dd >= lv and sold < target - 1e-9:
                px = bars[k + 1]["open"]
                cash += (target - sold) * px / entry
                if first_exit is None:
                    first_exit = (k + 1, px)
                sold = target
        if sold >= 1 - 1e-9:
            break
    end = min(i + hold, len(bars) - 1)
    ret = cash + (1 - sold) * bars[end]["close"] / entry - 1
    rebound = None
    if first_exit:
        k0, px = first_exit
        window = bars[k0 + 1:k0 + 21]
        rebound = any(b["close"] > px for b in window) if len(window) >= 5 else None
    return ret * 100, first_exit is not None, rebound


def summarize(rows):
    r = [x[0] for x in rows]
    hit = [x for x in rows if x[1]]
    reb = [x[2] for x in hit if x[2] is not None]
    return (f"均值{statistics.fmean(r):+6.2f}% 中位{statistics.median(r):+6.2f}% 最差{min(r):+7.2f}% "
            f"胜率{sum(v > 0 for v in r) / len(r):4.0%} 触发{len(hit) / len(rows):4.0%}"
            + (f" 止损后20日涨回{sum(reb) / len(reb):4.0%}" if reb else ""))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hold", type=int, default=40)
    hold = ap.parse_args().hold
    data = {c: v for c, v in json.load(open(CACHE, encoding="utf-8")).items() if v and len(v) >= 240}
    dates = sorted({b["date"] for v in data.values() for b in v})
    # 全池等权指数, 取高点日分上涨段/下跌段
    closes = {c: {b["date"]: b["close"] for b in v} for c, v in data.items()}
    idx, level = [], 1.0
    for prev, d in zip([None] + dates, dates):
        if prev:
            rs = [m[d] / m[prev] - 1 for m in closes.values() if d in m and prev in m]
            level *= 1 + (statistics.fmean(rs) if rs else 0)
        idx.append(level)
    peak_day = dates[max(range(len(idx)), key=idx.__getitem__)]
    print(f"{len(data)}只, {dates[0]}~{dates[-1]}, 持有上限{hold}日, 全池等权指数高点 {peak_day} "
          f"(买入日≤高点算上涨段, 之后算下跌段)")
    # 各只波动(日收益标准差%)三分档
    vol = {c: statistics.pstdev([v[k]["close"] / v[k - 1]["close"] - 1 for k in range(1, len(v))]) * 100 for c, v in data.items()}
    order = sorted(vol, key=vol.get)
    tiers = {"低波动": set(order[:len(order) // 3]), "中波动": set(order[len(order) // 3:2 * len(order) // 3]),
             "高波动": set(order[2 * len(order) // 3:])}
    print("日波动: 低%.1f%% 中%.1f%% 高%.1f%% (代表: 低=%s 高=%s)" % (
        statistics.fmean(vol[c] for c in tiers["低波动"]), statistics.fmean(vol[c] for c in tiers["中波动"]),
        statistics.fmean(vol[c] for c in tiers["高波动"]), sorted(tiers["低波动"])[:3], sorted(tiers["高波动"])[:3]))

    def samples(codes, phase):
        out = []
        for c in codes:
            bars = data[c]
            for i in range(20, len(bars) - hold - 2):
                up = bars[i]["date"] <= peak_day
                if phase == "all" or (phase == "up") == up:
                    out.append((c, bars, i))
        return out

    variants = [("不止损", None, 1)]
    for x in FIXED:
        variants += [(f"{x}%一次清", x, 1), (f"{x}%分两批", x, 2)]
    variants += [("3ATR一次清", "atr", 1), ("3ATR分两批", "atr", 2)]

    def table(title, codes, phase):
        sm = samples(codes, phase)
        print(f"\n--- {title} (样本{len(sm)}) ---")
        for name, x, tr in variants:
            rows = []
            for c, bars, i in sm:
                if x is None:
                    rows.append(((bars[min(i + hold, len(bars) - 1)]["close"] / bars[i]["close"] - 1) * 100, False, None))
                else:
                    xp = 3 * atr_pct(bars, i) if x == "atr" else x
                    rows.append(run(bars, i, hold, xp, tr))
            print(f"{name:10}", summarize(rows))

    table("全部个股·全时段", list(data), "all")
    table("上涨段买入", list(data), "up")
    table("下跌段买入", list(data), "down")
    for t, codes in tiers.items():
        table(f"{t}·全时段", codes, "all")


if __name__ == "__main__":
    main()
