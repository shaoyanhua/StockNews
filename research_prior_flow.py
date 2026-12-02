# -*- coding: utf-8 -*-
"""前两日主力资金流向, 对"今天是否轮动到"(当日涨跌)有没有预测力?

做法: 观察池每只票取东财日级资金流近120个交易日(含当日涨跌幅f63、主力净流入f52)。
按"前两日主力净流入天数(0/1/2)"分组, 比较当日涨幅(去掉当日全池均值=超额)与上涨占比。
同时检验"前两日涨幅合计"分组, 作对照 —— 看是资金还是单纯的价格动量/反转。

用法: python research_prior_flow.py
注意: 东财对高频请求会直接断连(同一IP的 push2/push2his 全部被封一段时间, 页面资金流也会受影响),
所以逐只慢速取数并缓存到 cache_predict/, 不要去掉间隔。
"""
import json
import os
import statistics
import time
import sys
from collections import defaultdict

from live_feeds import fetch_daily_flow
from webapp import WATCHLIST, DEFENSIVE


def main():
    data = {}
    for code, name, _ in WATCHLIST:
        if code in DEFENSIVE:
            continue
        try:
            path = f"cache_predict/flow_{code}.json"
            if not os.path.exists(path):
                time.sleep(1.5)
                json.dump(fetch_daily_flow(code, 130), open(path, "w", encoding="utf-8"))
            data[code] = json.load(open(path, encoding="utf-8"))
        except Exception as e:
            print("skip", code, name, e, file=sys.stderr)
    by_day = defaultdict(list)
    for rows in data.values():
        for r in rows:
            by_day[r["date"]].append(r["pct"])
    market = {d: statistics.fmean(v) for d, v in by_day.items() if len(v) >= 20}
    groups = defaultdict(list)      # 键 -> [(当日涨幅, 超额)]
    for code, rows in data.items():
        for i in range(2, len(rows)):
            r = rows[i]
            if r["date"] not in market:
                continue
            prev = rows[i - 2:i]
            inflow_days = sum(p["main_yi"] > 0 for p in prev)
            ret2 = sum(p["pct"] for p in prev)
            for key in (("资金流入天数", inflow_days),
                        ("前2日涨幅", "≥+6%" if ret2 >= 6 else "≤-6%" if ret2 <= -6 else "中间")):
                groups[key].append((r["pct"], r["pct"] - market[r["date"]]))
    print(f"股票 {len(data)} 只, 样本 {sum(len(v) for k, v in groups.items() if k[0] == '资金流入天数')}")
    for key in sorted(groups, key=str):
        v = groups[key]
        up = sum(x[0] > 0 for x in v) / len(v)
        se = statistics.pstdev([x[1] for x in v]) / len(v) ** 0.5
        print(f"{key[0]} {key[1]}: n={len(v)} 当日均涨 {statistics.fmean(x[0] for x in v):+.2f}% "
              f"超额 {statistics.fmean(x[1] for x in v):+.2f}% (±{1.96 * se:.2f}) 上涨占比 {up:.1%}")


if __name__ == "__main__":
    main()
