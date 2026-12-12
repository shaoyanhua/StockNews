"""Fetch timestamped US and Korean quotes for a StockNews market read."""

import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests


BEIJING = timezone(timedelta(hours=8))
HEADERS = {"User-Agent": "Mozilla/5.0 (StockNews market snapshot)"}
US = ("NQ=F", "ES=F", "^IXIC", "^SOX", "SOXX", "LITE", "COHR", "MRVL", "AVGO", "NVDA")
KOREA = {"KOSPI": "index", "KOSDAQ": "index", "005930": "stock", "000660": "stock"}
QUOTE_ERRORS = (requests.RequestException, ValueError, KeyError, IndexError, TypeError, OverflowError, AttributeError)


def request_quote(url, **kwargs):
    """Retry one transient read failure. Leave rate limits and invalid data visible."""
    for attempt in range(2):
        try:
            response = requests.get(url, timeout=(3, 5), **kwargs)
            response.raise_for_status()
            return response
        except requests.HTTPError as exc:
            if attempt or exc.response is None or exc.response.status_code not in (502, 503, 504):
                raise
        except (requests.ConnectionError, requests.Timeout):
            if attempt:
                raise
        time.sleep(.4)


def get_json(url, **params):
    response = request_quote(url, params=params, headers=HEADERS)
    return response.json()


def price(value):
    number = float(str(value).replace(",", ""))
    if not math.isfinite(number) or number <= 0:
        raise ValueError("missing or invalid positive price")
    return number


def quote_row(session, value, timestamp):
    if timestamp.utcoffset() is None:
        raise ValueError("missing time zone")
    age = (datetime.now(timezone.utc) - timestamp).total_seconds()
    if age < -60:
        raise ValueError("quote timestamp is in the future")
    return {"session": session, "price": price(value),
            "quote_time_bjt": timestamp.astimezone(BEIJING).isoformat(timespec="seconds"),
            "age_minutes": round(age / 60, 1)}


def from_epoch(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc)


def extended_session(meta, timestamp):
    # Require a provider-defined interval for this exact bar (DST/holiday aware).
    # The response can describe today's sessions alongside yesterday's bars.
    periods = meta.get("tradingPeriods")
    for name in ("pre", "post", "overnight"):
        current = meta.get("currentTradingPeriod", {}).get(name)
        ranges = [current] if current else []
        if isinstance(periods, dict):
            for group in periods.get(name, []):
                ranges.extend(group if isinstance(group, list) else [group])
        if any(isinstance(r, dict) and isinstance(r.get("start"), (int, float))
               and isinstance(r.get("end"), (int, float)) and r["start"] <= timestamp < r["end"]
               for r in ranges):
            return name
    return None


def us_quote(symbol):
    url = "https://query1.finance.yahoo.com/v8/finance/chart/" + quote(symbol, safe="")
    chart = get_json(url, interval="1m", range="1d", includePrePost="true")["chart"]["result"][0]
    meta = chart["meta"]
    if meta["symbol"] != symbol:
        raise ValueError("unexpected symbol")
    future = symbol.endswith("=F")
    session = "futures" if future else "regular"
    stamp = meta["regularMarketTime"]
    row = quote_row(session, meta["regularMarketPrice"], from_epoch(stamp))
    # Use the provider's daily reference, never the first bar of the chart.
    reference = meta.get("previousClose")
    if reference is not None:
        row["previous_close_provider"] = price(reference)
        row["change_pct"] = round(100 * (row["price"] / price(reference) - 1), 2)
    rows = [row]
    if not future and not symbol.startswith("^"):
        bars = chart["indicators"]["quote"][0]
        for when, close, volume in reversed(list(zip(chart.get("timestamp", []),
                                                     bars.get("close", []), bars.get("volume", [])))):
            if when <= stamp:
                break
            if close is None:
                continue
            name = extended_session(meta, when)
            if name:
                ext = quote_row(name + "_1m_bar", close, from_epoch(when))
                ext["vs_regular_pct"] = round(100 * (ext["price"] / row["price"] - 1), 2)
                ext["bar_volume_provider"] = volume
                ext["positive_volume_reported"] = volume is not None and volume > 0
                rows.append(ext)
            break
    return {"symbol": symbol, "instrument": meta.get("shortName"), "source": url,
            "provider_delay_minutes": meta.get("exchangeDataDelayedBy"), "quotes": rows}


def korea_quote(symbol):
    url = f"https://m.stock.naver.com/api/{KOREA[symbol]}/{symbol}/basic"
    data = get_json(url)
    if data["itemCode"] != symbol:
        raise ValueError("unexpected symbol")
    row = quote_row(data.get("marketSessionType") or data["marketStatus"],
                    data["closePrice"], datetime.fromisoformat(data["localTradedAt"]))
    row["change_pct"] = float(data["fluctuationsRatio"])
    return {"symbol": symbol, "instrument": data.get("stockName"), "source": url,
            "provider_delay_minutes": data.get("delayTime"), "market_status": data["marketStatus"],
            "quotes": [row]}


def snapshot(symbol):
    try:
        return korea_quote(symbol) if symbol in KOREA else us_quote(symbol)
    except QUOTE_ERRORS as error:
        return {"symbol": symbol, "unavailable": str(error)}


def futures_cross_check():
    url = "https://hq.sinajs.cn/list=hf_NQ,hf_ES"
    headers = {**HEADERS, "Referer": "https://finance.sina.com.cn/"}
    symbols = {"hf_NQ": "NQ=F", "hf_ES": "ES=F"}
    try:
        response = request_quote(url, headers=headers)
        lines = response.content.decode("gb18030").splitlines()
    except QUOTE_ERRORS as error:
        return [{"symbol": sym, "source": url, "unavailable": str(error)} for sym in symbols.values()]
    records = {}
    for line in lines:
        code, _, payload = line.strip().partition("=")
        records[code.removeprefix("var hq_str_")] = payload.strip('";').split(",")
    results = []
    for code, symbol in symbols.items():
        result = {"symbol": symbol, "source": url, "contract_month": None}
        try:
            fields = records[code]
            stamp = datetime.fromisoformat(f"{fields[12]}T{fields[6]}").replace(tzinfo=BEIJING)
            row = quote_row("futures", fields[0], stamp)
            row["previous_close_provider"] = price(fields[7])
            row["change_pct"] = round(100 * (row["price"] / row["previous_close_provider"] - 1), 2)
            result["quotes"] = [row]
        except QUOTE_ERRORS as error:
            result["unavailable"] = str(error)
        results.append(result)
    return results


if __name__ == "__main__":
    with ThreadPoolExecutor(max_workers=6) as pool:
        second_source = pool.submit(futures_cross_check)
        instruments = list(pool.map(snapshot, (*US, *KOREA)))
        cross_checks = second_source.result()
    print(json.dumps({"fetched_at_bjt": datetime.now(BEIJING).isoformat(timespec="seconds"),
                      "instruments": instruments, "futures_cross_check": cross_checks},
                     ensure_ascii=True, indent=2))
    raise SystemExit(int(all("unavailable" in item for item in instruments + cross_checks)))
