#!/usr/bin/env python3
"""全收益指数日线抓取。

源:
  - csindex  中证官网 perf/index-perf 接口, 支持从基日(2004-12-31=1000点)抓全历史
  - cnindex  国证指数网 getIndexDailyDataWithDataFormat, 用于深市 399606 创业板全收益
增量: 本地已有则从最后一天之后抓, 否则从 base 全量抓; 落盘 data/{code}.csv (date,close)。
用法:
  python3 fetch.py            # 增量
  python3 fetch.py --rebuild  # 全量重抓
"""
import json
import time
import datetime as dt
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
CONF = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
IDX = CONF["indices"]
DATA = BASE / "data"
UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.csindex.com.cn/"}
TODAY = dt.date.today().isoformat().replace("-", "")


def iso(d):
    """20261215 -> 2026-12-15; 已是 YYYY-MM-DD 则原样。"""
    s = str(d)
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return s


def load(code):
    p = DATA / f"{code}.csv"
    out = {}
    if p.exists():
        for line in p.read_text(encoding="utf-8").strip().split("\n"):
            if not line or line.startswith("date"):
                continue
            try:
                d, c = line.split(",")[:2]
                out[d] = float(c)
            except (ValueError, IndexError):
                continue
    return out


def save(code, series):
    p = DATA / f"{code}.csv"
    lines = ["date,close"]
    for d in sorted(series):
        lines.append(f"{d},{series[d]:.4f}")
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")


def fetch_csindex(code, start, end, retries=4):
    """中证官网全收益指数历史。返回 {date: close}。"""
    u = ("https://www.csindex.com.cn/csindex-home/perf/index-perf"
         f"?indexCode={code}&startDate={start}&endDate={end}")
    last = None
    for i in range(retries):
        try:
            r = requests.get(u, headers=UA, timeout=25)
            d = r.json().get("data") or []
            out = {}
            for row in d:
                raw = str(row.get("tradeDate", ""))
                if len(raw) != 8:
                    continue
                try:
                    out[f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"] = float(row["close"])
                except (ValueError, TypeError, KeyError):
                    continue
            if out:
                return out
            last = "空数据"
        except Exception as e:
            last = f"{type(e).__name__}: {str(e)[:50]}"
        time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"csindex {code} 失败 {retries} 次: {last}")


def fetch_cnindex(code, start, end, retries=3):
    """国证指数网历史(深市 399606)。返回 {date: close}。"""
    u = "http://hq.cnindex.com.cn/market/market/getIndexDailyDataWithDataFormat"
    s = start.replace("-", "")
    e = end.replace("-", "")
    params = {"indexCode": code,
              "startDate": f"{s[:4]}-{s[4:6]}-{s[6:]}",
              "endDate": f"{e[:4]}-{e[4:6]}-{e[6:]}",
              "frequency": "day"}
    last = None
    for i in range(retries):
        try:
            r = requests.get(u, params=params,
                             headers={"User-Agent": UA["User-Agent"], "Accept": "application/json"},
                             timeout=60)
            payload = r.json()
            data = payload.get("data") or {}
            items = data.get("item") or []
            if not data.get("data") or "timestamp" not in items or "close" not in items:
                last = "接口空数据"
                time.sleep(2 * (i + 1))
                continue
            i_d, i_c = items.index("timestamp"), items.index("close")
            out = {}
            for row in data["data"]:
                d = str(row[i_d])[:10]
                try:
                    out[d] = float(row[i_c])
                except (ValueError, TypeError):
                    continue
            if out:
                return out
            last = "过滤后无数据"
        except Exception as e:
            last = f"{type(e).__name__}: {str(e)[:50]}"
        time.sleep(2 * (i + 1))
    raise RuntimeError(f"cnindex {code} 失败 {retries} 次: {last}")


def main():
    rebuild = "--rebuild" in __import__("sys").argv
    DATA.mkdir(parents=True, exist_ok=True)
    for spec in IDX:
        code, name = spec["code"], spec["name"]
        base = spec["base"]
        src = spec.get("source", "csindex")
        old = load(code)
        if rebuild or not old:
            start = base.replace("-", "")
        else:
            # 从最后一天的前一天抓, 覆盖补当日
            last_d = dt.date.fromisoformat(max(old))
            start = (last_d - dt.timedelta(days=1)).isoformat().replace("-", "")
        try:
            fresh = (fetch_cnindex if src == "cnindex" else fetch_csindex)(
                code, start, TODAY)
            merged = {**old, **fresh}
            # 永久累积: 不裁剪历史
            save(code, merged)
            added = len(set(fresh) - set(old))
            lo, hi = min(merged), max(merged)
            print(f"[OK] {name}({code}): +{added} 日, 共 {len(merged)} 行, {lo}~{hi}")
        except Exception as e:
            print(f"[STALE] {name}({code}): 抓取失败, 沿用历史 {len(old)} 行: {e}")
        time.sleep(0.5)


if __name__ == "__main__":
    main()
