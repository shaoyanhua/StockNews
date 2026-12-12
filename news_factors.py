"""看消息时同步重点标的与科技链观察池。只向项目本机接口读行情，事件由核实消息的调用者提供。"""
import argparse
import json
import math
import re
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from statistics import median
from urllib.parse import urlparse

from live_feeds import MINUTE_SLOT, MINUTE_ENDS
from peer_divergence import PEER_GROUPS
from predict_updown import CACHE, MARKET_TZ, atomic_cache, market_now

EVENT_FILE = Path(CACHE) / "news_events.json"
SNAPSHOTS = Path(CACHE) / "news_factors"


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with atomic_cache(path, encoding="utf-8") as out:
        json.dump(data, out, ensure_ascii=False, allow_nan=False)


def read_events():
    if not EVENT_FILE.exists():
        return {}
    events = json.loads(EVENT_FILE.read_text(encoding="utf-8"))
    if not isinstance(events, dict):
        raise ValueError("消息记录格式错误")
    return events


def event_record(fields, watchlist, now):
    key, published, status, impact, scope, url, title = fields
    stamp = datetime.fromisoformat(published)
    if not stamp.tzinfo:
        stamp = stamp.replace(tzinfo=MARKET_TZ)
    stamp = stamp.astimezone(MARKET_TZ)
    valid = {"科技链", *PEER_GROUPS.values(), *(code for code, _, _ in watchlist)}
    targets = sorted(set(scope.split(",")))
    if not re.fullmatch(r"[\w-]{1,64}", key) or not set(targets) <= valid:
        raise ValueError("消息编号或影响范围无效")
    if status not in ("已核实", "待核实") or impact not in ("利好", "利空", "混合"):
        raise ValueError("请注明核实状态和影响方向")
    if stamp > now or not title.strip() or len(title) > 180:
        raise ValueError("消息时间不可晚于当前时间，标题限1至180字")
    if urlparse(url).scheme not in ("http", "https") or not urlparse(url).hostname:
        raise ValueError("需要原文链接")
    return dict(id=key, published=stamp.isoformat(timespec="seconds"), status=status,
                impact=impact, targets=targets, url=url, title=title)


def _pct(price, base):
    return round((price / base - 1) * 100, 2) if price and base else None


def cycle(snap, calendar):
    """按交易日对齐，找最近一次连续上涨至少两日后的第几个交易日。"""
    bars = dict(zip(snap.get("dates", []), snap.get("closes", [])))
    closes = []
    for day in reversed(calendar[-12:]):
        if not bars.get(day):
            break
        closes.insert(0, bars[day])
    if len(closes) < 3:
        return None
    result = dict(streak=0, prior2=_pct(closes[-1], closes[-3]), since=None, pullback=None)
    for offset in range(min(4, len(closes)-2)):
        end = len(closes)-1-offset
        n = 0
        while end > n and closes[end-n] > closes[end-n-1]:
            n += 1
        if not offset:
            result["streak"] = n
        if n >= 2:
            result.update(since=offset+1, pullback=_pct(closes[-1], closes[end]))
            break
    return result


def _med(values):
    values = [x for x in values if x is not None and math.isfinite(x)]
    return round(median(values), 2) if values else None


def breadth(rows):
    valid = [r for r in rows if r["current"]]
    moves = [r["m5"] for r in valid if r["m5"] is not None]
    gaps = [r["vwap_gap"] for r in valid if r["vwap_gap"] is not None]
    flow = [r["main_pct"] for r in valid if r["main_pct"] is not None]
    m5 = _med(moves)
    up = sum(r["pct"] > 0 for r in valid)
    losers = sum(r["pct"] < 0 for r in valid)
    down = sum(x < 0 for x in moves)
    below = sum(x < 0 for x in gaps)
    enough = max(2, math.ceil(.75*len(rows)))
    mood = "覆盖不足"
    if len(valid) >= enough:
        mood = "普跌" if losers >= .75*len(valid) else "普涨" if up >= .75*len(valid) else (
            "偏弱" if losers >= .6*len(valid) else "偏强" if up >= .6*len(valid) else "涨跌分化")
    phase = "覆盖不足"
    if min(len(moves), len(gaps)) >= enough:
        phase = "分化"
        if m5 <= -.35 and down >= len(moves)*.7 and below >= len(gaps)*.6:
            phase = "同步急跌" if m5 <= -.85 else "同步转弱"
        elif m5 >= .35 and sum(x > 0 for x in moves) >= .7*len(moves) and sum(x > 0 for x in gaps) >= .6*len(gaps):
            phase = "同步走强"
        elif below >= .7*len(gaps):
            phase = "低位回升" if m5 >= .2 else "弱势震荡"
        elif sum(x > 0 for x in gaps) >= .7*len(gaps):
            phase = "高位回落" if m5 <= -.2 else "强势震荡"
    outlook = {
        "同步急跌": "下行风险高，观察跌速是否放缓、下跌面是否收窄",
        "同步转弱": "短线承压，若多数收复均价线且5分钟中位数转正则重估",
        "同步走强": "短线偏强，若多数失守均价线且5分钟中位数转负则重估",
        "弱势震荡": "反弹仍需更多股票收复均价线，留意再度同步走弱",
        "低位回升": "已有反弹，观察能否收复均价线",
        "高位回落": "防范回落扩大，关注跌破均价线的家数",
        "强势震荡": "关注涨势能否扩散及均价线支撑",
        "分化": "方向不明，观察分组能否形成一致走势",
        "覆盖不足": "可比数据不足，暂停方向判断",
    }[phase]
    return dict(total=len(rows), covered=len(valid), up=up, losers=losers, mood=mood, outlook=outlook,
                pct=_med(r["pct"] for r in valid),
                quote_start=min((r["quote_time"] for r in valid), default=None),
                quote_end=max((r["quote_time"] for r in valid), default=None),
                rhythm_n=sum(bool(r["cycle"]) for r in valid),
                after_rally=sum(bool(r["cycle"] and r["cycle"]["since"] in (1,2,3)) for r in valid),
                vol_ratio=_med(r["vol_ratio"] for r in valid), high_risk=sum(r["risk"] == 3 for r in valid),
                m5=m5, m5_n=len(moves), down=down, m15=_med(r["m15"] for r in valid),
                below=below, vwap_n=len(gaps), inflow=sum(x > 0 for x in flow), flow_n=len(flow),
                main_pct=_med(flow), phase=phase)


def _response(event, hm, prices):
    """事件前最后一分钟为基准，取完整的交易分钟。午休不计时，不用当前报价补历史。"""
    published = event["published"][11:16]
    if not prices or hm not in MINUTE_SLOT or published < "09:30" or published >= "15:00":
        return {}
    time_slot = MINUTE_SLOT.get(published, 120)
    anchor = time_slot
    if published in MINUTE_SLOT and event["published"][17:19] == "00":
        anchor -= 1
    end = MINUTE_SLOT[hm]
    start = end-len(prices)+1
    if not start <= anchor < end:
        return {}
    base = prices[anchor-start]
    result = dict(base=MINUTE_ENDS[anchor], elapsed=end-time_slot, now=_pct(prices[-1], base))
    if anchor-start >= 15:
        result["pre15"] = _pct(base, prices[anchor-start-15])
    for n in (5, 15, 30):
        if time_slot+n < end or time_slot+n == end == 240:
            result[str(n)] = _pct(prices[time_slot+n-start], base)
    return result


def _factor(it, obs, snap, calendar, events, now):
    group = PEER_GROUPS.get(it["branch"])
    code = it["code"]
    hm, prices, _ = obs or (None, [], None)
    current = bool(obs and it["quote_current"] and it["pct"] is not None)
    row = dict(code=code, name=it["name"], group=group, current=current, quote_time=it["quote_time"],
               cycle=cycle(snap, calendar), events=[], outlook="数据不足", alert=False,
               pct=None, m1=None, m5=None, m15=None, main_pct=None, vwap_gap=None)
    if current:
        row.update(pct=it["pct"], m1=it["chg_1m"], m5=it["chg_5m"], m15=it["chg_15m"],
                   vwap_gap=_pct(it["price"], it["vwap"]), vol_ratio=it["vol_ratio"],
                   drawdown=_pct(it["price"], it["high"]), rotation=it["rotation"],
                   source=it["quote_source"], minute_source=it["minute_source"],
                   main_pct=it.get("main_pct"), main_yi=it.get("main_net_yi"),
                   prior_flow_source=it.get("prior_flow_source"),
                   prior_main_yi=[p.get("main_yi") for p in (it.get("prior") or [])],
                   flow_time=it.get("flow_time"), risk=(it["risk"] or {}).get("level"),
                   signs=[s["name"] for s in (it["risk"] or {}).get("signals", [])])
    for event in events:
        targets = event["targets"]
        if code not in targets and not (group and (group in targets or "科技链" in targets)):
            continue
        reaction = {}
        published_day = event["published"][:10]
        if current and published_day == now.date().isoformat() and event["published"][:19].replace("T"," ") <= it["quote_time"]:
            reaction = _response(event, hm, prices)
        elif current and published_day in calendar[-2:]:
            closes = dict(zip(snap.get("dates", []), snap.get("closes", [])))
            if closes.get(published_day) and closes.get(calendar[-1]):
                live = closes[calendar[-1]] * (1+row["pct"]/100)
                reaction = dict(day=len(calendar)-calendar.index(published_day),
                                since_close=_pct(live, closes[published_day]))
        row["events"].append(dict(id=event["id"], reaction=reaction))
    return row


def _outlook(r, sector, events):
    if r["m5"] is None or r["vwap_gap"] is None:
        return
    falling = r["m5"] <= -.35 and r["vwap_gap"] < 0
    rising = r["m5"] >= .35 and r["vwap_gap"] > 0
    negative = positive = False
    for entry in r["events"]:
        event = events[entry["id"]]
        if event["status"] != "已核实":
            continue
        reaction = entry["reaction"]
        if event["impact"] == "利空" and reaction.get("now", 0) <= -.5:
            negative = True
        if event["impact"] == "利好" and reaction.get("now", 0) >= .5:
            positive = True
    corroboration = (sector in ("同步转弱", "同步急跌") or (r["main_pct"] or 0) <= -1
                     or (r["risk"] or 0) >= 2 or negative)
    r["outlook"] = "震荡观察"
    if falling:
        r["outlook"] = "短线承压" if corroboration else "转弱待确认"
    elif rising:
        r["outlook"] = "短线偏强" if sector == "同步走强" or (r["main_pct"] or 0) >= 1 else "回升待确认"
    r["alert"] = falling and corroboration
    if negative and falling:
        r["outlook"] = "利空后走弱"
    elif positive and rising:
        r["outlook"] = "利好后走强"
    if r["cycle"] and r["cycle"]["since"] in (1, 2, 3):
        if falling:
            r["rhythm"] = "连涨后转弱"
        elif abs(r["pct"]) <= 1 and (r["vol_ratio"] is not None and 0 < r["vol_ratio"] < .8):
            r["rhythm"] = "连涨后缩量整理"
        else:
            r["rhythm"] = "连涨后观察"


def build_panel(items, observations, snaps, calendar, now, records=None):
    today = now.date().isoformat()
    cutoff = now.isoformat(timespec="seconds")
    earliest = calendar[-2] if len(calendar) >= 2 else today
    error = None
    try:
        records = read_events() if records is None else records
        active = {k: e for k, e in records.items() if earliest <= e["published"][:10] and e["published"] <= cutoff}
        for k, e in active.items():
            if e["id"] != k or not isinstance(e["targets"], list):
                raise ValueError("消息记录格式错误")
            for field in ("title", "status", "impact", "url"):
                if not isinstance(e[field], str):
                    raise ValueError("消息字段无效")
        events = sorted(active.values(), key=lambda e: e["published"], reverse=True)
    except (OSError, ValueError, KeyError, TypeError):
        events, active, error = [], {}, "消息记录读取失败"
    groups = defaultdict(list)
    tech, focus = [], []
    for it in items:
        if not it["is_focus"] and it["branch"] not in PEER_GROUPS:
            continue
        code = it["code"]
        row = _factor(it, observations.get(code), snaps.get(code, {}), calendar, events, now)
        if row["group"]:
            tech.append(row)
            groups[row["group"]].append(row)
        if it["is_focus"]:
            focus.append(row)
    chain = breadth(tech)
    sectors = {group: breadth(rows) for group, rows in groups.items()}
    for r in focus:
        sector = sectors.get(r["group"], {}).get("phase")
        r["sector"] = sector
        _outlook(r, sector, active)
    events = [e.copy() for e in events]
    for event in events:
        responses = [e["reaction"] for row in tech for e in row["events"] if e["id"] == event["id"]]
        event["tech_reaction"] = {k: dict(median=_med(x.get(k) for x in responses),
                                          n=sum(k in x for x in responses))
                                  for k in ("pre15", "5", "15", "30", "now", "since_close")}
    return dict(asof=cutoff, chain=chain, groups=sectors, focus=focus, events=events, error=error,
                alerts=[r["code"] for r in focus if r["alert"]])


def delta(panel, previous):
    """同日两次查询之间的变化。跨日及没有有效行情时不作比较。"""
    if not previous or previous["asof"][:10] != panel["asof"][:10] or previous["asof"] >= panel["asof"]:
        return None
    old = {r["code"]: r for r in previous["focus"] if r["current"]}
    changes = {}
    for r in panel["focus"]:
        last = old.get(r["code"])
        if not r["current"] or not last or r["quote_time"] <= last["quote_time"]:
            continue
        changes[r["code"]] = dict(pct_change_pp=round(r["pct"]-last["pct"], 2),
                                  previous=last["outlook"], current=r["outlook"],
                                  main_change_yi=(round(r["main_yi"]-last["main_yi"], 3)
                                                  if r.get("main_yi") is not None and last.get("main_yi") is not None
                                                  and r["flow_time"] > last["flow_time"] else None))
    if changes:
        return dict(since=previous["asof"], previous_chain=previous["chain"]["phase"], changes=changes)


def snapshot(port, wait):
    import requests
    deadline = time.monotonic() + wait
    with requests.Session() as session:
        session.trust_env = False
        while True:
            resp = session.get(f"http://127.0.0.1:{port}/api/watchlist", timeout=(3, 30))
            resp.raise_for_status()
            payload = resp.json()
            if "news_factors" not in payload:
                raise RuntimeError("本机旧版服务未加载因子模块，请重启 StockNews")
            panel = payload["news_factors"]
            if (not payload["current_n"] or time.monotonic() >= deadline
                    or (panel["chain"]["phase"] != "覆盖不足" and all(
                        r["cycle"] and r["m15"] is not None for r in panel["focus"] if r["current"]))):
                break
            time.sleep(3)
    previous = SNAPSHOTS / "latest.json"
    if previous.exists():
        panel["delta"] = delta(panel, json.loads(previous.read_text(encoding="utf-8")))
    stamp = datetime.fromisoformat(panel["asof"]).strftime("%Y%m%d_%H%M%S")
    save(SNAPSHOTS / f"{stamp}.json", panel)
    if any(r["current"] for r in panel["focus"]):
        save(previous, panel)
    return panel


def main():
    from webapp import PORT, WATCHLIST
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", action="append", nargs=7, default=[],
                        metavar=("编号", "发布时间", "核实状态", "方向", "范围", "原文URL", "标题"))
    parser.add_argument("--remove", action="append", default=[], help="移除被撤回的事件编号")
    parser.add_argument("--wait", type=int, default=24, help="等待冷启动数据的秒数")
    args = parser.parse_args()
    if args.event or args.remove:
        records = read_events()
        for key in args.remove:
            records.pop(key, None)
        for fields in args.event:
            event = event_record(fields, WATCHLIST, market_now())
            records[event["id"]] = event
        save(EVENT_FILE, records)
    panel = snapshot(PORT, args.wait)
    print(json.dumps(panel, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
