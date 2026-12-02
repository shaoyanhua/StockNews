# -*- coding: utf-8 -*-
"""牛/熊判断: 哪条简单规则对"当前状态"和"未来走向"有用?

数据: 新浪日K(不复权, 指数无除权问题)沪深300/上证/创业板指, 2019-01 ~ 今, 约1900个交易日。
规则全部是教科书式固定参数(不做任何调参), 逐日只用当日及之前的数据, 信号次日生效(防未来函数):
  MA200     收盘 > 200日均线
  MA120     收盘 > 120日均线
  MA60      收盘 > 60日均线
  MA20>60   20日均线 > 60日均线(现有线上规则的主体)
  RET60     60日涨幅 > 0
  RET250    250日涨幅 > 0
  DD20      距250日高点回撤 < 20% (反向定义: 回撤≥20%算熊)
  VOTE      MA200/MA60/RET60/MA20>60 四项里≥3项成立
评价:
  ① 牛态占比、每年翻转次数(越少越不"来回打脸")
  ② 牛/熊态下的未来20/60日平均收益、上涨占比、未来20日内最大回撤 —— 区分度越大越有用
  ③ 牛态持有、熊态空仓 vs 一直持有: 年化收益、最大回撤
  ④ 前半段/后半段分开看, 防止只在一段行情里有效

用法: python research_regime.py
"""
import statistics
import sys

from predict_updown import S, UA

INDEXES = (("沪深300", "sh000300"), ("上证指数", "sh000001"), ("创业板指", "sz399006"))
RULES = ("MA200", "MA120", "MA60", "MA20>60", "RET60", "RET250", "DD20", "VOTE")


def load(symbol):
    r = S.get("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData",
              params={"symbol": symbol, "scale": 240, "ma": "no", "datalen": 1900},
              headers={"User-Agent": UA}, timeout=(3, 15))
    rows = r.json()
    return [r_["day"] for r_ in rows], [float(r_["close"]) for r_ in rows]


def ma(c, i, n):
    return sum(c[i - n + 1:i + 1]) / n


def signals(c, i):
    """第 i 日收盘后可得的各规则状态(True=牛); 样本不足返回 None。"""
    if i < 250:
        return None
    s = {"MA200": c[i] > ma(c, i, 200), "MA120": c[i] > ma(c, i, 120), "MA60": c[i] > ma(c, i, 60),
         "MA20>60": ma(c, i, 20) > ma(c, i, 60), "RET60": c[i] > c[i - 60], "RET250": c[i] > c[i - 250],
         "DD20": c[i] / max(c[i - 249:i + 1]) - 1 > -0.20}
    s["VOTE"] = sum(s[k] for k in ("MA200", "MA60", "RET60", "MA20>60")) >= 3
    return s


def evaluate(name, days, c):
    sig = [signals(c, i) for i in range(len(c))]
    first = next(i for i, s in enumerate(sig) if s)
    last = len(c) - 61                              # 保证有未来60日
    mid = (first + last) // 2
    print(f"\n===== {name}  {days[first]} ~ {days[-1]}  (样本 {len(c) - first} 日, 前/后半段分界 {days[mid]}) =====")
    print(f"{'规则':8}{'牛态占比':>7}{'翻转/年':>8} | {'牛:20日':>8}{'熊:20日':>8}{'牛:60日':>8}{'熊:60日':>8}"
          f" | {'牛:20日涨占比':>11}{'熊:20日涨占比':>11} | {'牛20日回撤':>9}{'熊20日回撤':>9}")
    uncond20 = [c[i + 20] / c[i] - 1 for i in range(first, last)]
    uncond60 = [c[i + 60] / c[i] - 1 for i in range(first, last)]
    print(f"{'无条件':8}{'':>7}{'':>8} | {statistics.fmean(uncond20):>+8.2%}{'':>8}{statistics.fmean(uncond60):>+8.2%}{'':>8}"
          f" | {sum(x > 0 for x in uncond20) / len(uncond20):>11.0%}{'':>11} |")
    for rule in RULES:
        state = [sig[i][rule] for i in range(first, len(c))]
        flips = sum(a != b for a, b in zip(state, state[1:])) / ((len(c) - first) / 245)
        buckets = {True: [[], [], []], False: [[], [], []]}
        for i in range(first, last):
            b = buckets[sig[i][rule]]
            b[0].append(c[i + 20] / c[i] - 1)
            b[1].append(c[i + 60] / c[i] - 1)
            b[2].append(min(c[i + 1:i + 21]) / c[i] - 1)
        f = lambda xs: statistics.fmean(xs) if xs else float("nan")
        up = lambda xs: (sum(x > 0 for x in xs) / len(xs)) if xs else float("nan")
        bu, be = buckets[True], buckets[False]
        print(f"{rule:8}{sum(state) / len(state):>7.0%}{flips:>8.1f} | {f(bu[0]):>+8.2%}{f(be[0]):>+8.2%}"
              f"{f(bu[1]):>+8.2%}{f(be[1]):>+8.2%} | {up(bu[0]):>11.0%}{up(be[0]):>11.0%} |"
              f" {f(bu[2]):>+9.1%}{f(be[2]):>+9.1%}")
    print("-- 牛态持有/熊态空仓(信号次日生效, 不计费用)  vs 一直持有 --")
    years = (len(c) - first) / 245
    for label, lo, hi in (("全程", first, len(c) - 1), ("前半", first, mid), ("后半", mid, len(c) - 1)):
        yrs = (hi - lo) / 245
        hold = c[hi] / c[lo]
        peak, dd = 1.0, 0.0
        eq = 1.0
        for i in range(lo + 1, hi + 1):
            eq *= c[i] / c[i - 1]
            peak = max(peak, eq)
            dd = min(dd, eq / peak - 1)
        line = f"{label}: 一直持有 年化{hold ** (1 / yrs) - 1:+.1%} 最大回撤{dd:.0%} | "
        for rule in ("RET250", "MA200", "MA60", "VOTE"):
            eq, peak, dd = 1.0, 1.0, 0.0
            for i in range(lo + 1, hi + 1):
                if sig[i - 1][rule]:
                    eq *= c[i] / c[i - 1]
                peak = max(peak, eq)
                dd = min(dd, eq / peak - 1)
            line += f"{rule} 年化{eq ** (1 / yrs) - 1:+.1%}/回撤{dd:.0%}  "
        print(line)


def main():
    for name, symbol in INDEXES:
        days, close = load(symbol)
        evaluate(name, days, close)


if __name__ == "__main__":
    main()
