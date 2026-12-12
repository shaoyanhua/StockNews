"""同股分时下跌概率。训练、验证均以交易日为边界，只使用此前完整日。"""
from collections import defaultdict
from math import sqrt
from statistics import median

HORIZONS = (5, 15, 30)

def publish(probabilities, replay):
    """只向监视页发布同时通过个股和观察池检验的概率。保留否决原因供复查。"""
    result = {}
    for key, item in probabilities.items():
        n, err, baseline = replay.get(int(key), (0, None, None))
        row = item.copy()
        row.update(pool_n=n, pool_brier=err, pool_base=baseline)
        if n < 100 or err is None or err >= min(.25, baseline):
            row.pop("reference", None)
            row.update(prob=None, pool_reason="观察池验证样本不足" if n < 100 else "观察池验证未超过基准")
        result[key] = row
    return result


def apply_pool_validation(items, group_of):
    """只合并同组、同一组日期的历史回放。行情未到齐时不发布概率。"""
    sizes = defaultdict(int)
    buckets = defaultdict(list)
    for it in items:
        group = group_of(it["branch"])
        sizes[group] += 1
        ctx = it["downside"]
        if ctx.get("replay") is not None:
            buckets[group, ctx["dates"]].append(ctx["replay"])
    scores = {}
    for (group, dates), histories in buckets.items():
        if len(histories)*5 < sizes[group]*4:
            continue
        stats = {}
        for m in HORIZONS:
            n, err, ref = map(sum, zip(*(r[m] for r in histories)))
            if n:
                stats[m] = (n, round(err/n, 5), round(ref/n, 5))
        scores[group, dates] = stats
    for it in items:
        ctx = it["downside"]
        dates = ctx.pop("dates", None)
        ctx.pop("replay", None)
        if ctx.get("probabilities"):
            stats = scores.get((group_of(it["branch"]), dates), {})
            ctx["probabilities"] = publish(ctx["probabilities"], stats)


def _state(closes, i):
    # 前15分钟方向和相对短均线位置。平衡趋势与反转，不预设符号。
    delta = closes[i] / closes[i-3] - 1
    above = closes[i] > sum(closes[i-3:i]) / 3
    return 1 if delta >= .003 and above else -1 if delta <= -.003 and not above else 0


def _estimate(base, group):
    prior = (base[0] + 1) / (base[1] + 2)
    return prior, (group[0] + 12 * prior) / (group[1] + 12)


def _candidate(counts, scores, days, session, state):
    key = session, state
    rows = scores[key]
    n = len(rows)
    sample = counts[key][1]
    ref, p = _estimate(counts[session], counts[key])
    result = dict(n=sample, tests=n, days=days, prob=None)
    if sample < 60 or n < 30 or len({r[0] for r in rows}) < 12:
        result["reason"] = "同类样本或验证天数不足"
    else:
        err = sum(x for _, x, _ in rows) / n
        baseline = sum(x for _, _, x in rows) / n
        result.update(brier=round(err, 4), baseline=round(baseline, 4))
        if err >= baseline or any(sum(x-y for _, x, y in part) >= 0
                for part in (rows[:n//2], rows[n//2:])):
            result["reason"] = "分段验证未稳定优于同时间段基准"
        elif abs(p-ref) < .03:
            result["reason"] = "与基准差异小于3个百分点"
        else:
            result.update(prob=round(p, 3), reference=round(ref, 3), reason="通过分段验证")
    return result


def _recent(result, holdout):
    if result["prob"] is not None:
        n = len(holdout)
        result["recent_n"] = n
        if n < 30 or len({r[0] for r in holdout}) < 6:
            result.update(prob=None, reason="近8日可验证的独立窗口不足")
        else:
            err = sum(x for _, x, _ in holdout)/n
            ref = sum(y for _, _, y in holdout)/n
            result.update(recent_brier=round(err, 4), recent_base=round(ref, 4))
            if err >= min(ref, .25):
                result.update(prob=None, reason="近8日候选预测未通过基准检验")
            else:
                result["reason"] = "通过分段和最近8日逐日验证"
    return result


def train(days, replay=None):
    """按开盘半小时、其余上午、下午分层。验证时同一周期只计不重叠的收益窗口。"""
    model = {}
    for minutes in HORIZONS:
        step = minutes // 5
        counts = defaultdict(lambda: [0, 0])
        scores = defaultdict(list)
        holdout = []
        published = []
        for d, prices in enumerate(days):
            batch = []
            # 逐日冻结当时能发布的候选模型，再用当天结果检验筛选后的实际表现。
            candidates = {}
            prior = [row for row in holdout if row[0] >= d-8]
            for i in range(3, 48 - step):
                session = 0 if i < 6 else 1 if i < 24 else 2
                key = session, _state(prices, i)
                down = int(prices[i + step] < prices[i])
                if d >= len(days)-16:
                    if key not in candidates:
                        raw = _candidate(counts, scores, d, *key)
                        candidates[key] = raw, _recent(raw.copy(), prior)
                    candidate, passed = candidates[key]
                    if candidate["prob"] is not None:
                        loss = (d, (candidate["prob"]-down)**2, (candidate["reference"]-down)**2)
                        if i % step == d % step:
                            holdout.append(loss)
                            if d >= len(days)-8 and passed["prob"] is not None:
                                published.append(loss)
                batch.append((session, key, down, i))
            for session, key, down, i in batch:
                base, group = counts[session], counts[key]
                if d >= 15 and group[1] >= 20 and i % step == d % step:
                    ref, pred = _estimate(base, group)
                    scores[key].append((d, (pred-down)**2, (ref-down)**2))
            for session, key, down, _ in batch:
                for k in (session, key):
                    counts[k][0] += down
                    counts[k][1] += 1
        if replay is not None:
            replay[minutes] = (len(published), sum(x for _, x, _ in published), sum(y for _, _, y in published))
        held = [row for row in holdout if row[0] >= len(days)-8]
        for session in range(3):
            for state in (-1, 0, 1):
                result = _candidate(counts, scores, len(days), session, state)
                model[minutes, session, state] = _recent(result, held)
    # 仅供风险阈值使用，以过往同时间附近的绝对变动中位数估算每分钟波动尺度。
    scale = []
    for i in range(48):
        moves = [abs(c[j] / c[j-1] - 1) * 100 for c in days[-20:]
                 for j in range(max(1, i-1), min(48, i+2))]
        scale.append(round(max(.06, median(moves) * 1.4826 / sqrt(5)), 4) if moves else None)
    return model, scale


def predict(model, index, closes):
    if index < 3 or index >= 47 or len(closes) != 4:
        return {}
    session = 0 if index < 6 else 1 if index < 24 else 2
    return {str(m): model[m, session, _state(closes, 3)]
            for m in HORIZONS if index + m//5 < 48}
