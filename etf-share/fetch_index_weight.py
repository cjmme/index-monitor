#!/usr/bin/env python3
"""抓取各板块基准指数的官方前十大成分权重（每日收盘更新）。

数据源：
  中证指数: https://www.csindex.com.cn/csindex-home/index/weight/top10new/{code}
  国证指数: https://www.cnindex.com.cn/sample-detail/detail?indexcode={code}&pageNum=1&rows=10

输出 data/index_weight/{index_code}.csv，字段：
  date,index_code,rank,stock_code,stock_name,weight_pct,industry

每日流程调用时先在内存比对最新权重日期，仅当出现新日期才写盘，
避免无变化产生冗余提交；文件内保留最近 KEEP_DATES 个日期以便追溯。
"""
import csv
import json
import sys
import time
import urllib.parse
import urllib.request
import urllib.error
import concurrent.futures as cf
from pathlib import Path

BASE = Path(__file__).parent
OUT_DIR = BASE / "data" / "index_weight"
CONF = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
KEEP_DATES = 8
TIMEOUT = 20
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
FIELDS = ["date", "index_code", "rank", "stock_code", "stock_name", "weight_pct", "industry"]


def http_json(url, headers, retries=3):
    last = None
    for a in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last = e
            if a + 1 < retries:
                time.sleep(1.2 * (a + 1))
    raise last


def fetch_csindex(code):
    url = f"https://www.csindex.com.cn/csindex-home/index/weight/top10new/{code}"
    h = {"User-Agent": UA, "Referer": "https://www.csindex.com.cn/",
         "Accept": "application/json"}
    j = http_json(url, h)
    d = j.get("data") or {}
    wl = d.get("weightList") or []
    if not wl:
        raise RuntimeError(f"空权重列表 {code}: {str(j)[:160]}")
    date = (d.get("updateDate") or wl[0].get("tradeDate") or "").strip()
    if len(date) == 8 and date.isdigit():
        date = f"{date[:4]}-{date[4:6]}-{date[6:]}"
    rows = []
    for i, r in enumerate(sorted(wl, key=lambda x: int(x.get("rowNum") or 0) or 999), 1):
        w = r.get("weight")
        if w is None or w == "":
            continue
        rows.append({
            "date": date,
            "index_code": code,
            "rank": str(i),
            "stock_code": str(r.get("securityCode") or "").zfill(6),
            "stock_name": str(r.get("securityName") or "").strip(),
            "weight_pct": f"{float(w):.4f}",
            "industry": str(r.get("csiTypeL1") or "").strip(),
        })
    return date, rows[:10]


def fetch_cnindex(code):
    q = urllib.parse.urlencode({"indexcode": code, "pageNum": 1, "rows": 10})
    url = f"https://www.cnindex.com.cn/sample-detail/detail?{q}"
    h = {"User-Agent": UA,
         "Referer": f"https://www.cnindex.com.cn/module/index-detail.html?act_menu=1&indexCode={code}",
         "Accept": "application/json"}
    j = http_json(url, h)
    d = j.get("data") or {}
    wl = d.get("rows") or []
    if not wl:
        raise RuntimeError(f"空权重列表 {code}: {str(j)[:160]}")
    date = (wl[0].get("dateStr") or "").strip()
    rows = []
    for i, r in enumerate(sorted(wl, key=lambda x: float(x.get("weight") or 0), reverse=True), 1):
        w = r.get("weight")
        if w is None or w == "":
            continue
        rows.append({
            "date": date,
            "index_code": code,
            "rank": str(i),
            "stock_code": str(r.get("seccode") or "").zfill(6),
            "stock_name": str(r.get("secname") or "").strip(),
            "weight_pct": f"{float(w):.4f}",
            "industry": str(r.get("trade") or "").strip(),
        })
    return date, rows[:10]


def load_existing(path):
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def save(path, rows):
    tmp = path.with_suffix(".csv.tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    tmp.replace(path)


def target_indices():
    """返回 [(code, source, name)]，按 config 中所有板块的 indices 去重。"""
    seen = {}
    for g in CONF["groups"]:
        for sp in g.get("indices", []):
            c, src = sp["code"], sp.get("source", "csindex")
            if src == "southern_sp":
                continue  # 标普官方权重暂不可得，忽略
            if c not in seen:
                seen[c] = (c, src, sp.get("name", c))
    return list(seen.values())


def work(item, rebuild=False):
    code, src, name = item
    path = OUT_DIR / f"{code}.csv"
    fn = fetch_cnindex if src == "cnindex" else fetch_csindex
    date, rows = fn(code)
    if not date or not rows:
        raise RuntimeError(f"无效结果 {code} date={date} rows={len(rows)}")
    existing = [] if rebuild else load_existing(path)
    have = {r["date"] for r in existing}
    if date in have and not rebuild:
        return code, name, date, "unchanged", len(rows)
    merged = [r for r in existing if r["date"] != date] + rows
    merged.sort(key=lambda r: (r["date"], int(r["rank"] or 0)))
    dates = sorted({r["date"] for r in merged})[-KEEP_DATES:]
    merged = [r for r in merged if r["date"] in dates]
    save(path, merged)
    return code, name, date, "updated", len(rows)


def main():
    args = sys.argv[1:]
    rebuild = "--rebuild" in args
    codes = [a for a in args if not a.startswith("--")]
    targets = [t for t in target_indices() if not codes or t[0] in codes]
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print(f"待抓指数权重 {len(targets)} 个 (rebuild={rebuild})", flush=True)
    ok = 0
    with cf.ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(work, t, rebuild): t for t in targets}
        for fut in cf.as_completed(futs):
            t = futs[fut]
            try:
                code, name, date, act, n = fut.result()
                ok += 1
                print(f"  {act:9s} {code:8s} {name:14s} {date} {n}只", flush=True)
            except Exception as e:
                print(f"  FAIL      {t[0]:8s} {t[2]:14s} {type(e).__name__}: {str(e)[:120]}", flush=True)
    print(f"完成 {ok}/{len(targets)}", flush=True)
    return 0 if ok == len(targets) else 1


if __name__ == "__main__":
    sys.exit(main())
