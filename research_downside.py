"""科技观察池下行信号的离线研究。用 --refresh --date YYYYMMDD 缓存新浪最新数据。

只使用完整的 5 分钟线，按同股同日同规则在研究窗口内首次触发计数。
对照取样本内同股同刻其他日期（仅用于事后评价），不参与信号计算。
"""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
from statistics import mean, median, stdev

from live_feeds import FIVE_MIN_ENDS, MINUTE_ENDS, sina_bars, peak_snapshot, bar_index
from downside import price_signals
from downside_model import train, predict
from peer_divergence import PEER_GROUPS
from webapp import WATCHLIST


def cached_rows(code, date, refresh, scale):
    path = Path("cache_predict") / f"downside{scale}_{code}_{date}.json"
    if refresh:
        rows = sina_bars(code, 1970, scale)
        if rows[-1]["day"][:10].replace("-", "") != date:
            raise ValueError(f"{code} 数据末日不符合指定日期")
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(rows), encoding="utf8")
    return json.loads(path.read_text(encoding="utf8"))


def sessions(code, date, refresh=False):
    by_day = defaultdict(list)
    for row in cached_rows(code, date, refresh, 5):
        by_day[row["day"][:10]].append(row)
    result = {}
    for day, bars in sorted(by_day.items()):
        if tuple(b["day"][11:16] for b in bars) != FIVE_MIN_ENDS:
            continue
        for b in bars:
            o, h, l, c, v, a = (float(b[k]) for k in ("open", "high", "low", "close", "volume", "amount"))
            if not (all(map(math.isfinite, (o, h, l, c, v, a))) and 0 < l <= min(o, c)
                    and max(o, c) <= h and v > 0 and l * .999 <= a / v <= h * 1.001):
                raise ValueError((code, day, b))
        result[day] = bars
    return result


def changes(bars):
    c = [float(b["close"]) for b in bars]
    return [0.] + [100 * (y / x - 1) for x, y in zip(c, c[1:])]


def alarms(history, bars):
    """按交易时钟逐根读取，历史为前 10 个交易日。"""
    prior = [changes(day) for day in history]
    recent = sum(history[-4:], [])
    c, h, low = [], [], []
    amount = volume = cusum = 0.
    ret = changes(bars)
    for i, b in enumerate(bars[:45]):
        price = float(b["close"])
        c.append(price)
        h.append(float(b["high"]))
        low.append(float(b["low"]))
        volume += float(b["volume"])
        amount += float(b["amount"])
        if i < 1:
            continue
        # 同股历史同时段及相邻时间格，避免把早盘的正常波动误当午后异常。
        sigma = max(0.1, stdev(x for day in prior for x in day[max(1, i-1):i+2]))
        cusum = max(0., cusum - ret[i] / sigma - 0.25)
        if i < 6:
            continue
        under = price < amount / volume
        broken = price < min(low[-4:-1])
        fast = round(ret[i], 2) <= -1
        turn = c[-2] >= c[-5] * 1.005 and ret[i] <= -0.3 and price < min(c[-3:-1])
        drift = (under and price <= c[-7] * 0.99 and min(ret[i-5:i+1]) > -1
                 and sum(x < 0 for x in ret[i-5:i+1]) >= 4)
        vol_ratio = float(b["volume"]) / median(float(day[i]["volume"]) for day in history)
        peak = None
        if h[-3] > max(h[-5], h[-4], h[-2], h[-1]):
            peak = peak_snapshot((recent + bars[:i+1])[-160:], b["day"][:10], i)["signal"]
        yield i, {
            "顶背离": bool(peak and peak["confirmed"] == FIVE_MIN_ENDS[i]),
            "转头破位": turn,
            "5分急跌": fast,
            "放量异常急跌": fast and ret[i] <= -2 * sigma and vol_ratio >= 1.5 and broken,
            "30分阴跌": drift,
            "负向CUSUM": cusum >= 4 and under and not fast,
        }


def outcomes(bars, i):
    p = float(bars[i]["close"])
    prices = [p] + [float(b["close"]) for b in bars[i+1:i+4]]
    moves = [100 * (price / p - 1) for price in prices[1:]]
    delay = next((5*j for j, r in enumerate(moves, 1) if r <= -1 + 1e-9), 0)
    steps = [100 * (y/x - 1) for x, y in zip(prices, prices[1:])]
    gradual = sum(x < 0 for x in steps) >= 2 and min(steps) > -1 + 1e-9 and moves[-1] <= -.3 + 1e-9
    return delay, min(moves) <= -2 + 1e-9, moves[-1], max(moves) >= 1 - 1e-9, gradual


def replay(days, pool):
    result = {}
    for code, sessions_by_day in pool.items():
        dates = sorted(sessions_by_day)
        for d, day in enumerate(dates):
            if day not in days:
                continue
            bars = sessions_by_day[day]
            history = [sessions_by_day[k] for k in dates[d-10:d]]
            result[code, day] = dict(alarms(history, bars))
    return result


def report(days, pool, signals):
    samples = defaultdict(list)
    for (code, day), timeline in signals.items():
        if day not in days:
            continue
        first = {}
        for i, flags in timeline.items():
            for rule, active in flags.items():
                if active:
                    first.setdefault(rule, i)
        for rule, i in first.items():
            delay, severe, end, up, gradual = outcomes(pool[code][day], i)
            ref = [outcomes(pool[code][other], i) for other in days if other != day]
            base = mean(bool(r[0]) for r in ref)
            samples[rule].append((delay, severe, end, up, base, mean(r[2] < 0 for r in ref),
                                  gradual, mean(r[4] for r in ref)))
    print(min(days), max(days), len(days) * len(pool), "股日")
    print("规则 触发 命中 再跌1% 同股同刻 再跌2% 15分末均值 曾涨1% 命中耗时中位数 末价下跌 对照 阴跌 对照")
    for name, rows in samples.items():
        delays, severe, end, up, base, down, gradual, reference = zip(*rows)
        hits = list(filter(bool, delays))
        print(name, len(rows), len(hits), *(f"{x:.1%}" for x in
              (len(hits)/len(rows), mean(base), mean(severe))), f"{mean(end):+.3f}%",
              f"{mean(up):.1%}", median(hits) if hits else "-",
              f"{mean(x < 0 for x in end):.1%}", f"{mean(down):.1%}",
              f"{mean(gradual):.1%}", f"{mean(reference):.1%}")


def plunge_report(days, pool, signals):
    # 在 10:20 至 14:45 内，每股每日只取首次满足条件的时点。
    # 统计此前 15 个交易分钟内出现过的信号，不将达标当根计入提前提示。
    events = defaultdict(list)
    for (code, day), timeline in signals.items():
        prices = [float(b["close"]) for b in pool[code][day]]
        for i in range(9, 45):
            high = max(prices[i-3:i])
            if prices[i] > 0.98 * high + 1e-9:
                continue
            start = max(k for k in range(i-3, i) if prices[k] == high)
            for rule in timeline[i]:
                def first_hit(d, i=i, code=code, rule=rule):
                    return next((k for k in range(i-3, i) if signals[code, d][k][rule]), None)
                first = first_hit(day)
                ref = mean(first_hit(d) is not None for d in days if d != day)
                events[rule].append((5*(i-first) if first is not None else 0, ref,
                                     first is not None and first <= start, timeline[i][rule]))
            break
    print("规则 急跌事件 提前覆盖数 覆盖率 同刻对照 提前分钟中位数 最迟在起跌高点提示数 达标时满足数")
    for name, rows in events.items():
        leads, base, early, same = zip(*rows)
        hits = list(filter(bool, leads))
        print(name, len(rows), len(hits), f"{len(hits)/len(rows):.1%}", f"{mean(base):.1%}",
              median(hits) if hits else "-", sum(early), sum(same))


def replay_minutes(pool, date):
    """基于本地新浪1分钟缓存逐分钟回放。独立评估每个交易日首次出现的价格信号。"""
    samples = defaultdict(list)
    scores = defaultdict(list)
    count = 0
    for code, days in pool.items():
        path = Path("cache_predict") / f"downside1_{code}_{date}.json"
        if not path.exists():
            raise FileNotFoundError(f"缺少新浪1分钟缓存 {path}")
        grouped = defaultdict(list)
        for row in json.loads(path.read_text()):
            grouped[row["day"][:10]].append(row)
        for day, bars in grouped.items():
            stamps = tuple(b["day"][11:16] for b in bars)
            if day not in days or stamps not in (MINUTE_ENDS[1:], MINUTE_ENDS[1:-3] + ("15:00",)):
                continue
            if any(float(b["close"]) <= 0 or float(b["volume"]) < 0 for b in bars):
                continue
            history = [[float(b["close"]) for b in rows] for d, rows in days.items() if d < day]
            if len(history) < 20:
                continue
            model, scale = train(history)
            # 收盘集合竞价可能没有14:58、14:59成交。只回放至14:57，不插值。
            prices = [float(b["close"]) for b in bars[:237]]
            closes = [float(b["close"]) for b in days[day]]
            if prices[4::5] + [float(bars[-1]["close"])] != closes:
                continue
            count += 1
            amount = volume = 0
            seen = set()
            for i, b in enumerate(bars[:237]):
                amount += float(b["amount"])
                volume += float(b["volume"])
                if not volume or i < 14:
                    continue
                j = bar_index(b["day"][11:16])
                if i % 5 == 4:
                    for m, item in predict(model, j, closes[j-3:j+1]).items():
                        if item["prob"] is not None and j % (int(m)//5) == len(history) % (int(m)//5):
                            actual = int(closes[j+int(m)//5] < closes[j])
                            scores[m].append(((item["prob"]-actual)**2, (item["reference"]-actual)**2))
                if i+15 >= len(prices):
                    continue
                for s in price_signals(prices[max(i-60, 0):i+1], scale[j], amount/volume):
                    if s["name"] in seen:
                        continue
                    seen.add(s["name"])
                    samples[s["name"]].append((prices[i+15] < prices[i],
                                                min(prices[i+1:i+16]) <= .99*prices[i]))
    print(count, "个跨周期收盘价一致的完整股日 · 价格信号首次触发数 / 15分钟末下跌 / 期间再跌1%")
    for name, rows in sorted(samples.items()):
        print(name, len(rows), *(f"{mean(col):.1%}" for col in zip(*rows)))
    for m, pairs in scores.items():
        print(m, "分钟候选概率窗口数 / Brier / 基准", len(pairs),
              *(f"{mean(col):.4f}" for col in zip(*pairs)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", default="20261211", help="缓存的末日 YYYYMMDD")
    parser.add_argument("--refresh", action="store_true", help="下载最新数据并核对末日")
    parser.add_argument("--minutes", action="store_true", help="使用本地一分钟缓存回放新信号和概率")
    args = parser.parse_args()
    codes = [code for code, _, branch in WATCHLIST if branch in PEER_GROUPS]
    with ThreadPoolExecutor(4) as workers:
        pool = dict(zip(codes, workers.map(lambda code: sessions(code, args.date, args.refresh), codes)))
        if args.minutes and args.refresh:
            list(workers.map(lambda code: cached_rows(code, args.date, True, 1), codes))
    if args.minutes:
        replay_minutes(pool, args.date)
        raise SystemExit
    dates = sorted(set.intersection(*(set(s) for s in pool.values())))
    print(len(pool), "只", len(dates), "个共同完整日", dates[:10], "预热")
    test = dates[10:]
    signals = replay(test, pool)
    for period in (test, test[:len(test)//2], test[len(test)//2:]):
        report(period, pool, signals)
    plunge_report(test, pool, signals)
