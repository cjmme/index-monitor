#!/usr/bin/env python3
"""抓取全量 ETF 不复权日线行情 + 单位净值/折溢价率 → data/market/{code}.csv

口径（与净申购金额、放量倍数、折溢价分析对齐）：
  - close  : 不复权收盘价（腾讯 newfqkline/get 空复权参数，等价 fqt=0），
             可直接乘以 data/shares/{code}.csv 的真实份额算净申购金额（亿元）。
  - amount : 当日成交额（元，源为万元 ×10000），用于算相对近20日均值的放量倍数。
  - volume : 当日成交量（手，源口径，1手=100份）。
  - pct_chg: 涨跌幅（%），由相邻不复权 close 计算；份额折算日留空避免假跳变。
  - turnover: 换手率（%）。
  - nav    : 单位净值（东财 pingzhongdata Data_netWorthTrend，真实未复权口径）。
  - premium_rate: 折溢价率（%）= (close / nav - 1) × 100；份额折算日净值已折算而
             二级市场次日才除权，当日口径不一致，留空避免假折溢价。

覆盖范围：config.json 里所有 universe ∪ funds（当前 132 只，其中 6 个宽基
universe 共 122 只）。日期轴与 data/shares/ 对齐（起点 2023-11-24）。

用法:
  python3 fetch_market.py                 # 抓取/更新全部
  python3 fetch_market.py 510300 159919   # 只更新指定代码
"""
import argparse
import csv
import datetime
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

BASE = Path(__file__).parent
CONF = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
SHARES_DIR = BASE / "data" / "shares"
MARKET_DIR = BASE / "data" / "market"
API = "https://ifzq.gtimg.cn/appstock/app/newfqkline/get"
NAV_API = "https://fund.eastmoney.com/pingzhongdata/{code}.js"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0",
      "Referer": "https://gu.qq.com/"}
BJ_TZ = datetime.timezone(datetime.timedelta(hours=8))
FIELDS = ["date", "open", "high", "low", "close", "volume", "amount", "pct_chg",
          "turnover", "nav", "premium_rate"]


def sym_of(code):
    return ("sh" if code.startswith(("5", "6")) else "sz") + code


def all_codes():
    out = {}
    for g in CONF.get("groups", []):
        for u in (g.get("universe") or []) + (g.get("funds") or []):
            out[u["code"]] = u.get("market") or ("sh" if u["code"].startswith(("5", "6")) else "sz")
    return out


def shares_axis():
    """以份额 CSV 的交易日为统一轴（日期升序）。"""
    p = SHARES_DIR / "510300.csv"
    if not p.exists():
        raise SystemExit("缺少 data/shares/510300.csv，无法建立日期轴")
    return [r["date"] for r in csv.DictReader(open(p, encoding="utf-8"))]


def adj_list(code):
    return [a for a in CONF.get("adjustments", []) if a.get("code") == code]


def fetch_nav(code, retries=3):
    """返回 {date: 单位净值}；x 为北京时间 00:00 毫秒时间戳，y 为单位净值。"""
    for attempt in range(retries):
        try:
            r = requests.get(NAV_API.format(code=code),
                             headers={"User-Agent": UA["User-Agent"]}, timeout=25)
            m = re.search(r"var Data_netWorthTrend\s*=\s*(\[.*?\]);", r.text, re.S)
            if m:
                arr = json.loads(m.group(1))
                out = {}
                for x in arr:
                    try:
                        d = datetime.datetime.fromtimestamp(x["x"] / 1000, BJ_TZ).strftime("%Y-%m-%d")
                        out[d] = float(x["y"])
                    except (KeyError, TypeError, ValueError, OSError):
                        continue
                if out:
                    return out
        except Exception:
            pass
        time.sleep(0.4 * (attempt + 1))
    return {}


def fetch_one(code, axis, count, retries=3):
    """返回 {date: {...}}，仅保留 axis 内日期；不复权。"""
    sym = sym_of(code)
    params = {"param": f"{sym},day,,,{count},"}
    for attempt in range(retries):
        try:
            r = requests.get(API, params=params, headers=UA, timeout=20)
            d = (r.json().get("data") or {}).get(sym) or {}
            rows = d.get("day") or []
            if rows:
                break
        except Exception:
            rows = []
        time.sleep(0.4 * (attempt + 1))
    else:
        return {}

    navs = fetch_nav(code)
    axis_set = set(axis)
    adjs = adj_list(code)
    adj_dates = {a["date"] for a in adjs}
    raw = {}
    for x in rows:
        # [date, open, close, high, low, volume(手), {}, turnover(%), amount(万元), ...]
        if len(x) < 9:
            continue
        ds = str(x[0])[:10]
        if ds not in axis_set:
            continue
        try:
            raw[ds] = {
                "date": ds,
                "open": float(x[1]),
                "close": float(x[2]),
                "high": float(x[3]),
                "low": float(x[4]),
                "volume": float(x[5]),                 # 手
                "amount": round(float(x[8]) * 10000),  # 万元 -> 元
                "turnover": float(x[7]) if x[7] not in ("", None) else "",
            }
        except (ValueError, IndexError):
            continue

    out = {}
    prev_date = prev_close = None
    for d in axis:
        if d not in raw:
            continue
        row = raw[d]
        if prev_close is None or d in adj_dates:
            # 折算日当天不复权价跳变, 涨跌幅留空
            row["pct_chg"] = ""
        else:
            # 跨份额折算日: 按公告份额折算比例 r 还原前一日可比价格 (prev_close / r)
            base = prev_close
            for a in adjs:
                if prev_date <= a["date"] <= d and a.get("ratio"):
                    base = prev_close / float(a["ratio"])
                    break
            row["pct_chg"] = round((row["close"] / base - 1) * 100, 3)
        prev_date, prev_close = d, row["close"]
        nv = navs.get(d)
        row["nav"] = nv if nv is not None else ""
        # 份额折算日净值已折算、二级市场次日才除权，当日 close/nav 口径不一致，留空
        row["premium_rate"] = (round((row["close"] / nv - 1) * 100, 3)
                               if nv and d not in adj_dates else "")
        out[d] = row
    return out


def save(code, m):
    MARKET_DIR.mkdir(parents=True, exist_ok=True)
    p = MARKET_DIR / f"{code}.csv"
    tmp = p.with_suffix(".csv.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for d in sorted(m):
            row = m[d]
            w.writerow({k: ("" if row.get(k) in (None, "") else
                            (round(row[k], 4) if isinstance(row[k], float) else row[k]))
                        for k in FIELDS})
    tmp.replace(p)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("codes", nargs="*", help="仅更新指定代码，默认全部")
    args = ap.parse_args()
    codes_map = all_codes()
    codes = args.codes or sorted(codes_map)
    axis = shares_axis()
    count = min(len(axis) + 60, 850)
    print(f"轴 {axis[0]} ~ {axis[-1]} ({len(axis)} 交易日), 请求 {count} 根K线, 标的 {len(codes)} 只")

    t0 = time.time()
    def work(c):
        return c, fetch_one(c, axis, count)
    with ThreadPoolExecutor(max_workers=10) as ex:
        results = list(ex.map(work, codes))

    miss = []
    for c, m in results:
        if not m:
            miss.append((c, "empty"))
            continue
        save(c, m)
        if len(m) < len(axis) * 0.9:
            miss.append((c, f"{len(m)}/{len(axis)}"))
    print(f"完成 {len(results)-len(miss)}/{len(results)} 只, 耗时 {round(time.time()-t0,1)}s")
    if miss:
        print("需关注:", miss[:20])
    # 抽样校验
    for c in ("510300", "159919", "588000"):
        p = MARKET_DIR / f"{c}.csv"
        if p.exists():
            rs = list(csv.DictReader(open(p, encoding="utf-8")))
            if rs:
                print("  sample", c, len(rs), rs[0]["date"], rs[0]["close"], rs[0]["amount"],
                      "|", rs[-1]["date"], rs[-1]["close"], rs[-1]["amount"],
                      "nav", rs[-1]["nav"], "prem", rs[-1]["premium_rate"])


if __name__ == "__main__":
    main()
