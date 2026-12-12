"""盘中风险观察。时间下标均为当日交易分钟，涨跌幅用百分数，资金用亿元。"""
from statistics import median
from threading import Lock

from live_feeds import MINUTE_SLOT
from peer_divergence import PEER_GROUPS


def _pct(a, b):
    return (a/b - 1) * 100


def _signal(name, level, reason):
    return dict(name=name, level=level, reason=reason)


def _slope(prices, n):
    # 等间隔最小二乘斜率，换算为每分钟百分比。
    ys = prices[-n-1:]
    return 100 * sum((i-n/2)*(y-ys[0]) for i, y in enumerate(ys)) / (ys[0]*n*(n+1)*(n+2)/12)


def price_signals(prices, sigma=None, vwap=None, volume_ratio=None):
    """只使用当前时刻及之前的连续价格。sigma 是同股历史同时段的分钟波动估计。"""
    signals = []
    if len(prices) < 4:
        return signals
    px = prices[-1]
    steps = [_pct(y, x) for x, y in zip(prices, prices[1:])]
    a, b, c = steps[-3:]
    r3 = _pct(px, prices[-4])
    unit = max(.09, min(.55, sigma or .18))
    acceleration = c-b
    accelerating = (a > b > c and b < 0 and acceleration <= -.4*unit and c <= -1.5*unit
                    and r3 <= -max(.45, 2*unit))
    falling = _pct(px, max(prices[-16:]))
    detail = f"近3分钟 {r3:+.2f}% · 最近三段 {a:+.2f}% / {b:+.2f}% / {c:+.2f}%"
    slowing = min(a, b) < -max(.3, 1.5*unit) and a < b < c and c > -.5*unit
    rapid = not slowing and (r3 <= -max(.9, 3*unit) or c <= -max(.6, 2.5*unit))
    if not slowing and falling <= -2 and (rapid or r3 <= -.5) and px <= min(prices[-4:]):
        signals.append(_signal("暴跌确认", 3, f"近15分钟内高点回撤 {falling:.2f}% · {detail}"))
    elif rapid:
        signals.append(_signal("急跌异动", 3 if accelerating or r3 <= -1.5 else 2, detail))
    if accelerating:
        signals.append(_signal("下跌加速", 2, f"{detail} · 跌速增加 {-acceleration:.2f} 个百分点/分钟"))
    elif slowing:
        signals.append(_signal("跌速放缓", 0, detail))

    if len(prices) >= 9:
        recent = prices[-16:]
        ema = recent[0]
        for x in recent[1:]:
            ema += .4*(x-ema)
        prior = _slope(prices[:-3], min(12, len(prices)-4))
        short = _slope(prices, 3)
        long = _slope(prices, min(len(prices)-1, 15))
        why = f"此前斜率 {prior:+.2f}%/分 · 近3分钟 {short:+.2f}%/分 · 短期均线 {ema:.3f}"
        rise = _pct(max(recent[-5:]), min(recent[:-3]))
        if prior >= max(.045, .27*unit) and rise >= max(.8, 4*unit):
            if short < -.35*unit and px < ema and r3 <= -max(.2, unit):
                confirmed = (px < min(prices[-6:-1]) and b < 0 and c < 0
                             and r3 <= -max(.55, 2.5*unit))
                signals.append(_signal("下拐确认" if confirmed else "开始下拐", 2 if confirmed else 1, why))
            elif long > 0 and 0 <= short < prior/3 and c <= 0:
                signals.append(_signal("上涨减速", 1, why))

    if len(prices) >= 16:
        resistance = max(prices[-31:-5])
        top = max(prices[-5:-1])
        if (_pct(top, resistance) >= max(.25, unit) and _pct(px, resistance) <= -.15
                and px < prices[-2] and _pct(px, top) <= -.5):
            failed = prices[-2] < resistance and (prices[-2] > prices[-3] or (volume_ratio or 0) >= 1.5)
            note = f"前高 {resistance:.3f} · 突破至 {top:.3f} 后回落至 {px:.3f}"
            if volume_ratio:
                note += f" · 最近完整5分钟量为前5根均量的 {volume_ratio:.1f} 倍"
            signals.append(_signal("冲高失败" if failed else "假突破", 2, note))
        for n in (30, 15):
            if len(prices) <= n:
                continue
            changes = steps[-n:]
            count = sum(x < 0 for x in changes)
            total = _pct(px, prices[-1-n])
            window = prices[-n:]
            chunks = [window[i:i+n//3] for i in range(0, n, n//3)]
            descending = all(max(x) > max(y) and min(x) > min(y) for x, y in zip(chunks, chunks[1:]))
            cusum = 0.
            for move in changes:
                cusum = max(0., cusum - move / unit - .15)
            if (count >= .6*n and total <= -max(.75, .035*n) and min(changes) > -max(.6, 3*unit)
                    and cusum >= 3 and descending and (not vwap or px < vwap)
                    and r3 <= 0 and not rapid):
                signals.append(_signal("持续阴跌", 2, f"{n}分钟跌 {abs(total):.2f}% · {count}分钟下跌"
                                       f" · 高低点依次下移 · 负向 CUSUM {cusum:.1f}"))
                break
    return signals


def peer_moves(watchlist, observations):
    """同组同分钟，剔除自身和无成交标的。仅比较观察池中的可比同行。"""
    groups = {}
    for code, _, branch in watchlist:
        if branch in PEER_GROUPS:
            groups.setdefault(PEER_GROUPS[branch], []).append(code)
    result = {}
    for group, codes in groups.items():
        for code in codes:
            if code not in observations:
                continue
            hm, prices, _ = observations[code]
            peers = [observations[c] for c in codes if c != code and c in observations
                     and observations[c][0] == hm and len(observations[c][1]) >= 4]
            if len(peers) < 2 or 4*len(peers) < 3*(len(codes)-1):
                continue
            moves = [_pct(p[-1], p[-4]) for _, p, _ in peers]
            mid = median(moves)
            down = sum(x <= -.3 for x in moves)
            signals = []
            note = f"{group}同行近3分钟中位数 {mid:+.2f}% · 下跌≥0.3% 的同行 {down}/{len(peers)}"
            if mid <= -.4 and 3*down >= 2*len(peers):
                signals.append(_signal("板块跳水" if mid <= -.85 else "板块转弱", 2 if mid <= -.85 else 1, note))
            if len(prices) >= 4:
                own = _pct(prices[-1], prices[-4])
                if mid >= 0 and own <= -.45 and own-mid <= -.8:
                    signals.append(_signal("逆板块走弱", 2, f"本股 {own:+.2f}% · {note}"))
            pcts = [pct for _, _, pct in peers if pct is not None]
            result[code] = dict(signals=signals, median=median(pcts) if len(pcts) == len(peers) else None)
    return result


def _observed_signals(history, slot):
    now = history[slot]
    signals = []
    # 不用当前均价回填此前分钟。断采后必须重新积累。
    recent = []
    for j in range(slot, max(-1, slot-16), -1):
        if j not in history:
            break
        recent.insert(0, history[j])
    gaps = [r["gap"] for r in recent]
    if len(gaps) >= 2 and gaps[-1] is not None and gaps[-1] < 0:
        if gaps[-2] is not None and gaps[-2] >= 0:
            signals.append(_signal("跌破均价线", 1, f"现价低于分时均价 {abs(gaps[-1]):.2f}%"))
        elif len(gaps) >= 4 and all(g is not None and g < 0 for g in gaps[-4:]):
            name = "均价线失守"
            for i in range(len(gaps)-2, 0, -1):
                if (gaps[i] is not None and -.15 <= gaps[i] < 0 and gaps[-1] < -.35
                        and all(g is not None and g < 0 for g in gaps[i:])
                        and any(g is not None and g < -.4 for g in gaps[max(0, i-5):i])):
                    name = "破位走弱" if now["price"] < min(r["price"] for r in recent[:-1]) else "反抽失败"
                    break
            signals.append(_signal(name, 2 if name != "均价线失守" else 1,
                                   f"连续至少3分钟低于分时均价 · 当前偏离 {gaps[-1]:.2f}%"))
    lone = [r["price"] for r in recent if r["lone"]]
    if lone and _pct(now["price"], max(lone)) <= -.8:
        signals.append(_signal("独狼回落", 2, f"较近15分钟观察到的独狼高点回落 {_pct(now['price'], max(lone)):.2f}%"))
    if len(recent) >= 6:
        old = recent[-6]
        main = [r["main"] for r in recent[-6:]]
        if all(v is not None for v in main):
            diff = main[-1]-main[0]
            if diff <= -max(.1, abs(main[0])*.25):
                divergence = now["price"] > old["price"] and sum(x > y for x, y in zip(main, main[1:])) >= 3
                signals.append(_signal("价涨资金退" if divergence else "资金衰减", 2 if divergence else 1,
                                       f"5分钟主力累计净额 {main[0]:+.2f} → {main[-1]:+.2f} 亿"))
        if (old["super"] is not None and now["super"] is not None
                and old["super"] > 0 > now["super"] and now["super"]-old["super"] <= -.1):
            signals.append(_signal("特大单转负", 2, f"5分钟累计 {old['super']:+.2f} → {now['super']:+.2f} 亿"))
    return signals


def _peak_warning(snapshot, history, price):
    for stage in ("confirmed", "forming"):
        peak = (snapshot or {}).get(stage)
        if not peak or price > peak["second_high"]:
            continue
        factors = peak["factors"].copy()
        a, b = (history.get(MINUTE_SLOT[peak[k]]) for k in ("first", "second"))
        if a and b:
            if a["main"] is not None and b["main"] is not None and b["main"] <= a["main"]-.1:
                factors.append("资金")
            if a["peer"] is not None and b["peer"] is not None and b["peer"] <= a["peer"]-.5:
                factors.append("同行")
        if "RSI" in factors or len(factors) >= 2:
            return dict(peak, factors=factors)


class DownsideMonitor:
    """每分钟只存一份观测，同分钟刷新覆盖，迟到请求不能回写较新的状态。"""
    def __init__(self):
        self.lock = Lock()
        self.state = {}

    def assess(self, code, day, stamp, prices, vwap, flow, lone, peers, snap, context):
        slot = MINUTE_SLOT.get(stamp.strftime("%H:%M"))
        if slot is None or not prices:
            return None
        px = prices[-1]
        signals = price_signals(prices, context.get("sigma"), vwap, (snap or {}).get("volume_ratio"))
        signals.extend(peers.get("signals", []))
        with self.lock:
            last, history = self.state.get(code, (None, {}))
            if last and stamp < last:
                return None
            if not last or last.date().isoformat() != day:
                history = {}
            self.state[code] = stamp, history
            history[slot] = dict(price=px, gap=_pct(px, vwap) if vwap else None, lone=bool(lone),
                                 main=flow.get("main_net_yi"), super=flow.get("super_net_yi"),
                                 peer=peers.get("median"))
            signals.extend(_observed_signals(history, slot))
            peak = _peak_warning(snap, history, px)
            if peak:
                confirmed = peak["confirmed"]
                signals.append(_signal("顶背离" if confirmed else "顶背离形成中",
                                       2 if confirmed else 1, "、".join(peak["factors"]) +
                                       f" · 波峰 {peak['first']} → {peak['second']}"))
            severity = max((s["level"] for s in signals), default=0)
            if lone:
                severity = max(1, severity)
            names = {s["name"] for s in signals if s["level"] >= 2}
            if names & {"下拐确认", "急跌异动", "破位走弱", "下跌加速", "冲高失败", "持续阴跌"} and names & {
                    "顶背离", "板块跳水", "价涨资金退", "独狼回落", "特大单转负"}:
                severity = 3
            coverage = (bool(snap), bool(flow), bool(peers), len(prices) >= 16)
            prev = history.get(slot-1, {})
            previous = prev.get("severity") if prev.get("coverage") == coverage else None
            history[slot].update(severity=severity, coverage=coverage)
            change = None if previous is None else (severity > previous) - (severity < previous)
            return dict(level=severity, change=change, signals=sorted(signals, key=lambda s: -s["level"]),
                        peak=peak, minutes=len(prices)-1, asof=stamp.strftime("%H:%M:%S"),
                        sigma=context.get("sigma"))
