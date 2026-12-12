"""同一只股票每天只在 10:30 取一个样本。用法：python research_lone_strength.py 2026-12-11"""
import json
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from math import sqrt
from pathlib import Path
from statistics import median

from peer_divergence import PEER_GROUPS, peer_pattern
from predict_updown import S, UA, RemoteDataError, _tencent_kline_bars, quote_symbol
from webapp import WATCHLIST


def read_stock(code, asof):
    path = Path("cache_predict") / f"peer_hour_{code}_{asof}.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    response = S.get("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData",
                     params={"symbol": quote_symbol(code), "scale": 60, "ma": "no", "datalen": 1970},
                     headers={"User-Agent": UA}, timeout=(4, 18))
    response.raise_for_status()
    hourly = response.json()
    if not hourly:
        raise ValueError(f"{code} 缺小时线")
    bars = defaultdict(dict)
    for row in hourly:
        day, stamp = row["day"].split()
        if day <= asof and float(row["volume"]) > 0:
            if stamp[:5] in bars[day]:
                raise ValueError(f"{code} 小时线重复 {day} {stamp}")
            bars[day][stamp[:5]] = [float(row[k]) for k in ("open", "close", "high")]
    for count in (640, 320, 70):
        try:
            daily_rows = _tencent_kline_bars(code, count, "qfq")
            break
        except RemoteDataError:
            if count == 70:
                raise
    daily = {r[0]: [float(r[1]), float(r[2])] for r in daily_rows if r[0] <= asof}
    result = {"hours": bars, "daily": daily}
    if asof in bars and "15:00" in bars[asof] and asof in daily:
        path.write_text(json.dumps(result), encoding="utf-8")
    return result


def observation(stock, prev, day, nxt):
    bars = stock["hours"].get(day, {})
    d = stock["daily"]
    if "10:30" not in bars or day not in d or prev not in d:
        return None
    opening, signal, _ = bars["10:30"]
    # 用当日已知的开盘价将前复权昨收换到分时价格尺度，避免除权假跌。
    ref = d[prev][1] * opening / d[day][0]
    pct = round((signal / ref - 1) * 100, 2)
    close_move = giveback = None
    if all(t in bars for t in ("11:30", "14:00", "15:00")):
        close = bars["15:00"][1]
        high = max(signal, *(bars[t][2] for t in ("11:30", "14:00", "15:00")))
        if abs(close / opening - d[day][1] / d[day][0]) < .001:
            close_move = (close / signal - 1) * 100
            giveback = (close / high - 1) * 100
    next_move = (d[nxt][1] / d[day][1] - 1) * 100 if nxt in d else None
    return {"pct": pct, "close_move": close_move, "giveback": giveback, "next_move": next_move}


def summary(events):
    out = {}
    for key, threshold in (("close_move", -3), ("giveback", -3), ("next_move", -5)):
        values = [r[key] for r in events if r[key] is not None]
        if values:
            out[key] = {"hits": sum(v <= threshold for v in values), "n": len(values),
                        "median": round(median(values), 2)}
    return out


def clustered_gap(events, key, threshold):
    """同一交易日内的股票可相关，按日聚类估计两组发生率差的近似95%区间。"""
    totals = {}
    scores = defaultdict(float)
    for kind, sign in (("lone", 1), ("together", -1)):
        rows = [e for e in events if e["kind"] == kind and e[key] is not None]
        rate = sum(e[key] <= threshold for e in rows) / len(rows)
        totals[kind] = rate
        for e in rows:
            scores[e["day"]] += sign * ((e[key] <= threshold) - rate) / len(rows)
    gap = totals["lone"] - totals["together"]
    radius = 1.96 * sqrt(len(scores) / (len(scores) - 1) * sum(s*s for s in scores.values()))
    return [round(100*x, 2) for x in (gap, gap-radius, gap+radius)]


def run(asof):
    groups = defaultdict(list)
    for code, _, branch in WATCHLIST:
        if branch in PEER_GROUPS:
            groups[PEER_GROUPS[branch]].append(code)
    codes = [c for members in groups.values() for c in members]
    with ThreadPoolExecutor(max_workers=4) as pool:
        stocks = dict(zip(codes, pool.map(lambda c: read_stock(c, asof), codes)))
    dates = sorted(r[0] for r in _tencent_kline_bars("399006", 640, "") if r[0] <= asof)
    if dates[-1] != asof:
        raise ValueError(f"交易日历止于 {dates[-1]}，未覆盖 {asof}")
    events, example = [], {}
    for i in range(1, len(dates)):
        day = dates[i]
        nxt = dates[i + 1] if i + 1 < len(dates) else None
        observations = {c: observation(stock, dates[i-1], day, nxt) for c, stock in stocks.items()}
        for group, members in groups.items():
            moves = {c: observations[c]["pct"] if observations[c] else None for c in members}
            for code in members:
                pattern = peer_pattern(moves[code], [p for c, p in moves.items() if c != code])
                if code == "300475" and day == dates[-2]:
                    example = {"day": day, "moves": moves, "pattern": pattern, "outcome": observations[code]}
                if pattern and pattern["kind"] != "mixed":
                    events.append(dict(day=day, code=code, group=group, kind=pattern["kind"], **observations[code]))
    split = sorted({e["day"] for e in events})
    cut = split[len(split)//2]
    print("股票数", len(codes), "信号日期", split[0], split[-1], "分段日期", cut)
    for label, subset in (("全部", events), ("前半", [e for e in events if e["day"] < cut]),
                          ("后半", [e for e in events if e["day"] >= cut]),
                          ("涨5%至8%", [e for e in events if e["pct"] < 8]),
                          ("涨8%及以上", [e for e in events if e["pct"] >= 8])):
        for kind in ("lone", "together"):
            rows = [e for e in subset if e["kind"] == kind]
            print(label, kind, json.dumps(summary(rows)))
    print("昨日案例", json.dumps(example, ensure_ascii=False))
    for key, threshold in (("close_move", -3), ("giveback", -3), ("next_move", -5)):
        print(key, "独涨减共涨，差值及按日聚类95%区间(百分点)", clustered_gap(events, key, threshold))


if __name__ == "__main__":
    run(date.fromisoformat(sys.argv[1]).isoformat())
