# -*- coding: utf-8 -*-
"""走势判断(radar_forecast)盘中回放: 对观察池每只票、每个完成时点, 只用当时可得的分钟线
调用线上 assess(), 事后与真实收盘比较, 并与朴素基线对照。

关键点: 只有"超过朴素基线"才算有预测力。"收盘对今开"这类判断在14:45时, 截时价与今开的
关系已经基本决定了结果, 命中率高并不等于有预测力。

用法: python replay_radar_forecast.py [--days 40] [--workers 6]  -> 输出汇总, 明细写 cache_predict/
"""
import argparse
import json
import math
import os
import sys
from multiprocessing import Pool

import radar_forecast as rf
from webapp import WATCHLIST

OUT = "cache_predict/radar_forecast_replay.json"     # 逐条明细可重跑生成, 不入库


def _wilson(h, n, z=1.96):
    if not n:
        return (None, None)
    p = h / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    m = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)
    return ((c - m) / d, (c + m) / d)


def _replay_stock(args):
    code, days = args
    try:
        sessions = rf._fetch_sessions(code, 1600)
    except Exception as e:                      # 行情源失败: 如实上报, 不静默跳过
        return code, None, repr(e)
    full = [d for d in sorted(sessions) if all(sessions[d].get(h) for h in rf.SLOTS)]
    rows = []
    for day in full[-days:]:
        bars = sessions[day]
        for cutoff in rf.SLOTS[:-1]:
            # 当日只保留截时及之前的分钟线, 杜绝未来泄漏
            visible = {h: b for h, b in bars.items() if h <= cutoff}
            hist = {d: sessions[d] for d in sessions if d < day}
            res = rf.assess({**hist, day: visible}, day, cutoff, False)
            px, op, cl = bars[cutoff].close, bars[rf.SLOTS[0]].open, bars["15:00"].close
            # 最近15分钟方向(动量基线)
            i = rf.SLOTS.index(cutoff)
            prev = bars[rf.SLOTS[i - 1]].close if i else bars[cutoff].open
            rows.append({
                "code": code, "day": day, "cutoff": cutoff, "label": res["label"],
                "candle": (res.get("candle") or {}).get("label"),
                "fwd": rf._sign(cl - px), "open_side": rf._sign(px - op),
                "cand": rf._sign(cl - op), "mom": rf._sign(px - prev),
            })
    return code, rows, None


def summarize(rows):
    out = {}
    # ① 收盘对今开 vs 朴素"沿用截时阳阴"
    iss = [r for r in rows if r["candle"] in ("倾向收阳", "倾向收阴")]
    c_hits = sum((r["candle"] == "倾向收阳") == (r["cand"] > 0) and r["cand"] != 0 for r in iss)
    nz = [r for r in rows if r["open_side"] != 0]
    n_hits = sum(r["open_side"] == r["cand"] for r in nz)
    skip = [r for r in nz if r["candle"] not in ("倾向收阳", "倾向收阴")]
    s_hits = sum(r["open_side"] == r["cand"] for r in skip)
    out["candle"] = {
        "issued": len(iss), "hits": c_hits, "wilson": _wilson(c_hits, len(iss)),
        "naive_all_nonflat": [len(nz), n_hits, _wilson(n_hits, len(nz))],
        "naive_on_not_issued": [len(skip), s_hits, _wilson(s_hits, len(skip))],
    }
    # ② 截时至收盘 vs 最近15分钟动量
    f = [r for r in rows if r["label"] in ("倾向上行", "倾向下行")]
    f_hits = sum((r["label"] == "倾向上行") == (r["fwd"] > 0) and r["fwd"] != 0 for r in f)
    m_hits = sum(r["mom"] == r["fwd"] for r in f)
    up = sum(r["fwd"] > 0 for r in rows)
    flat = sum(r["fwd"] == 0 for r in rows)
    out["forward"] = {
        "tested": len(rows), "issued": len(f), "hits": f_hits, "wilson": _wilson(f_hits, len(f)),
        "momentum_hits_same_sample": m_hits, "base_up_rate": up / len(rows), "flat_rate": flat / len(rows),
    }
    # ③ 按时点分解"收盘对今开"
    by_slot = {}
    for s in rf.SLOTS[:-1]:
        sub = [r for r in rows if r["cutoff"] == s]
        nz_s = [r for r in sub if r["open_side"] != 0]
        iss_s = [r for r in sub if r["candle"] in ("倾向收阳", "倾向收阴")]
        by_slot[s] = {
            "issued": len(iss_s),
            "hits": sum((r["candle"] == "倾向收阳") == (r["cand"] > 0) and r["cand"] != 0 for r in iss_s),
            "naive_acc_nonflat": round(sum(r["open_side"] == r["cand"] for r in nz_s) / max(1, len(nz_s)), 3),
        }
    out["candle_by_slot"] = by_slot
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=40)
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()
    codes = [c for c, _, b in WATCHLIST]
    rows, failed = [], []
    with Pool(a.workers) as pool:
        for code, r, err in pool.imap_unordered(_replay_stock, [(c, a.days) for c in codes]):
            if r is None:
                failed.append((code, err))
            else:
                rows.extend(r)
            print(f"  {code} {'失败 ' + err if r is None else f'{len(r)}条'}", file=sys.stderr, flush=True)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump({"rows": rows, "failed": failed}, f, ensure_ascii=False)
    print(json.dumps(summarize(rows), ensure_ascii=False, indent=1))
    if failed:
        print("取数失败:", failed)
