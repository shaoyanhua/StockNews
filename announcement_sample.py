"""东方财富 A 股公告标题初筛、业绩预告公告日和定期报告预约日。"""
import re
import threading
import time
from datetime import date, datetime, timedelta

import requests

from predict_updown import MARKET_TZ, S, UA, market_now


_POSITIVE = re.compile("业绩预增|扭亏为盈|首次回购公司股份|中标通知书|签订重大合同")
_NEGATIVE = re.compile("业绩预亏|业绩预减|业绩预降|被立案调查|收到.{0,8}行政处罚决定书|债务逾期")
_AMBIGUOUS = re.compile("取消|撤销|更正|澄清|解除|尚未|未能|未收到|未签订|未被|可能|不构成")
_lock = threading.Lock()
_cache = None


def earnings_dates(codes, today, kind):
    """按股票批量查询。预告取公告日，定期报告取最新预约日。"""
    forecast = kind == "forecast"
    report = "RPT_PUBLIC_OP_NEWPREDICT" if forecast else "RPT_PUBLIC_BS_APPOIN"
    field = "NOTICE_DATE" if forecast else "APPOINT_PUBLISH_DATE"
    columns = f"SECURITY_CODE,REPORT_DATE,{field}"
    if not forecast:
        columns += ",ACTUAL_PUBLISH_DATE"
    start = today - timedelta(days=730) if forecast else today
    query = '(SECURITY_CODE in ("' + '","'.join(codes) + '"))'
    query += f"({field}>='{start}')"
    if forecast:
        query += f"({field}<='{today}')"
    dates = {}
    for page in range(1, 11):
        response = S.get("https://datacenter-web.eastmoney.com/api/data/v1/get",
                         params=dict(reportName=report, columns=columns, filter=query,
                                     sortColumns=field + ",SECURITY_CODE", sortTypes="-1,1",
                                     pageSize=500, pageNumber=page, source="WEB", client="WEB"),
                         headers={"User-Agent": UA}, timeout=(2, 6))
        response.raise_for_status()
        payload = response.json()
        if not payload["success"]:
            if payload.get("code") == 9201 and payload.get("message") == "返回数据为空":
                return {}
            raise ValueError("披露日期查询失败")
        result = payload["result"]
        for row in result["data"]:
            code = row["SECURITY_CODE"]
            if code not in codes or not row.get(field):
                continue
            day = date.fromisoformat(row[field][:10])
            if day < start or (forecast and day > today) or (not forecast and row.get("ACTUAL_PUBLISH_DATE")):
                continue
            period = date.fromisoformat(row["REPORT_DATE"][:10])
            entry = (day.isoformat(), period.isoformat())
            choose = max if forecast else min
            dates[code] = choose(entry, dates.get(code, entry))
        if page >= result["pages"]:
            return dates
    raise ValueError("披露日期分页不完整")


def count_notices(rows, now):
    day = now.date().isoformat()
    seen, hits = set(), []
    today_n = 0
    for row in rows:
        article = row.get("art_code")
        title = row.get("title")
        if not article or article in seen or not title:
            continue
        try:
            stamp = datetime.strptime(row["display_time"][:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=MARKET_TZ)
        except (ValueError, KeyError, TypeError):
            continue
        seen.add(article)
        if stamp.date() != now.date() or stamp > now:
            continue
        today_n += 1
        pos, neg = bool(_POSITIVE.search(title)), bool(_NEGATIVE.search(title))
        if pos == neg or _AMBIGUOUS.search(title):
            continue
        code = next((str(c.get("stock_code", "")) for c in row.get("codes") or []
                     if re.fullmatch(r"[0-9]{6}", str(c.get("stock_code", "")))), "")
        url = (f"https://data.eastmoney.com/notices/detail/{code}/{article}.html"
               if code and re.fullmatch(r"AN[0-9]+", article) else None)
        hits.append({"side": "利好" if pos else "利空", "time": stamp.strftime("%H:%M"),
                     "title": title, "url": url})
    if not seen:
        raise ValueError("公告样本缺失")
    positive = sum(hit["side"] == "利好" for hit in hits)
    return {"date": day, "asof": now.strftime("%H:%M"), "available": True,
            "sample_n": len(seen), "today_n": today_n, "positive": positive,
            "negative": len(hits) - positive, "hits": hits}


def notice_snapshot():
    global _cache
    with _lock:
        now = market_now()
        day = now.date().isoformat()
        if _cache and _cache[0] > time.monotonic() and _cache[1]["date"] == day:
            return _cache[1]
        try:
            r = S.get("https://np-anotice-stock.eastmoney.com/api/security/ann",
                      params={"sr": -1, "page_size": 100, "page_index": 1, "ann_type": "A",
                              "client_source": "web", "f_node": 0, "s_node": 0},
                      headers={"User-Agent": UA}, timeout=(2, 5))
            r.raise_for_status()
            result = count_notices(r.json()["data"]["list"], now)
            ttl = 300
        except (requests.RequestException, KeyError, ValueError, TypeError, AttributeError):
            result = {"date": day, "available": False}
            ttl = 30
        _cache = (time.monotonic() + ttl, result)
        return result
