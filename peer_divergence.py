"""观察池科技股同组比较。涨幅用百分数，差值用百分点。"""
from math import isfinite
from statistics import median


PEER_GROUPS = {
    "光模块": "光通信", "光纤光缆": "光通信", "特种光纤": "光通信", "光芯片": "光通信",
    "存储": "存储", "存储接口": "存储",
    "算力芯片": "算力芯片与服务器", "服务器/ODM": "算力芯片与服务器",
    "被动元件": "电子元件", "连接器": "电子元件", "精密制造": "电子元件",
    "PCB/CCL": "PCB/CCL", "半导体设备": "半导体设备",
    "封测": "封测", "半导体材料": "半导体材料",
}


def peer_pattern(pct, peers):
    """peers 只含同行，不含自身；缺报价的同行保留 None 计入覆盖分母。"""
    valid = [p for p in peers if p is not None and isfinite(p)]
    if pct is None or not isfinite(pct) or pct < 5 or len(valid) < 2 or len(valid) * 4 < len(peers) * 3:
        return None
    mid = median(valid)
    following = sum(p >= 2 for p in valid)
    if mid <= 1 and pct - mid >= 4 and 3 * following <= len(valid):
        kind = "lone"
    elif 2 * following >= len(valid):
        kind = "together"
    else:
        kind = "mixed"
    return {"kind": kind, "median": round(mid, 2), "lead": round(pct - mid, 2),
            "following": following, "covered": len(valid), "total": len(peers)}
