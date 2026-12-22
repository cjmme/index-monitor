# -*- coding: utf-8 -*-
"""ETF 份额追踪 - 数据抓取层（只依赖 requests，workflow 无需装 akshare）。

数据源（均为交易所官方"基金规模/清算后数据"）：
  - 上交所: query.sse.com.cn/commonQuery.do (sqlId=...ETFGM_SEARCH_L)
        TOT_VOL 单位为"万份"，×10000 = 份。支持按 STAT_DATE 查历史，稳定。
  - 深交所: fund.szse.cn/api/report/ShowReport (CATALOGID=1000_lf) 当前快照。
        深市历史逐日接口不稳定，本地/网络受限时失败即跳过，沿用已落盘历史。

落盘 data/shares/{code}.csv: date,shares 两列（份额单位：份，整数）。
每只 ETF 一个文件，每日只 append 新行，git diff 清晰、失败品种不动、原子写。

用法:
  python3 fetch.py                 # 增量抓到今天
  python3 fetch.py --days 240      # 指定保留最近 N 个交易日
  python3 fetch.py --rebuild       # 忽略已有, 全量重抓最近 N 个交易日
"""
import argparse
import csv
import datetime as dt
import json
import os
import re
import time
import urllib.request
from pathlib import Path

import requests

BASE = Path(__file__).parent
ROOT = BASE.parent
CONF = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
DATA_DIR = BASE / "data" / "shares"
HISTORY_DAYS = CONF.get("history_days", 240)

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/88.0"}
SSE_URL = "https://query.sse.com.cn/commonQuery.do"
SSE_SQLID = "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L"
SZSE_URL = "https://fund.szse.cn/api/report/ShowReport/data"


def all_codes():
    """所有需抓份额的 ETF 代码 = funds(展示用) ∪ universe(合计用)。

    universe 为板块的全量成分 ETF（用于合计线），funds 为前台展示的代表。
    两者去重合并后统一抓取，确保合计线数据完整。
    """
    out = {}
    for g in CONF["groups"]:
        for f in g["funds"]:
            out[f["code"]] = f["market"]
        for u in g.get("universe", []):
            out[u["code"]] = u["market"]
    return out


def load_shares():
    """读 data/shares/*.csv → {code: {date: 份额(份)}}。"""
    out = {}
    if not DATA_DIR.exists():
        return out
    for p in sorted(DATA_DIR.glob("*.csv")):
        code = p.stem
        m = {}
        try:
            with p.open(newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    d = row.get("date", "")
                    try:
                        m[d] = float(row["shares"])
                    except (ValueError, TypeError, KeyError):
                        continue
        except Exception:
            continue
        out[code] = m
    return out


def save_shares(obj):
    """每只 ETF 一个 CSV(date,shares)，原子写；份额取整消除浮点尾数。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for code, m in obj.items():
        p = DATA_DIR / (code + ".csv")
        tmp = p.with_suffix(".csv.tmp")
        with tmp.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["date", "shares"])
            for d in sorted(m):
                w.writerow([d, int(round(m[d]))])
        os.replace(tmp, p)


def recent_trade_dates(n, today=None):
    """最近 n 个自然日里的周一~周五(交易日近似)。真实休市日接口返回空会自动跳过。"""
    today = today or dt.date.today()
    days = []
    d = today
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d -= dt.timedelta(days=1)
    return list(reversed(days))


def fetch_sse_day(date_iso, want_codes, retries=2):
    """抓上交所某日份额。date_iso='YYYY-MM-DD'。返回 {code: 份额(份)}。"""
    params = {
        "isPagination": "true", "pageHelp.pageSize": "10000",
        "pageHelp.pageNo": "1", "pageHelp.beginPage": "1",
        "pageHelp.cacheSize": "1", "pageHelp.endPage": "1",
        "sqlId": SSE_SQLID, "STAT_DATE": date_iso,
    }
    h = {**UA, "Referer": "https://www.sse.com.cn/"}
    for attempt in range(retries):
        try:
            r = requests.get(SSE_URL, params=params, headers=h, timeout=25)
            rows = r.json().get("result") or []
            if not rows:
                return {}  # 非交易日 / 无数据
            out = {}
            for row in rows:
                code = str(row.get("SEC_CODE", "")).zfill(6)
                if code in want_codes and row.get("TOT_VOL") not in (None, ""):
                    out[code] = int(round(float(row["TOT_VOL"]) * 10000))  # 万份 -> 份(整数)
            return out
        except Exception:
            if attempt + 1 < retries:
                time.sleep(1.5)
    return {}


def fetch_szse_snapshot(retries=2):
    """抓深交所当前份额快照。返回 ({code: 份额(份)}, 统计日期)。失败返回 ({}, None)。"""
    # 先取基金列表(分页), 找到目标代码的 dqgm 链接参数
    h = {**UA, "Referer": "https://fund.szse.cn/marketdata/fundslist/index.html"}
    params = {"SHOWTYPE": "JSON", "CATALOGID": "1000_lf", "TABKEY": "tab1",
              "random": "0.5", "PAGENO": "1", "PAGESIZE": "2000"}
    for attempt in range(retries):
        try:
            r = requests.get(SZSE_URL, params=params, headers=h, timeout=25)
            blocks = r.json()
            data = []
            subname = ""
            for blk in blocks:
                data.extend(blk.get("data") or [])
                subname = blk.get("metadata", {}).get("subname") or subname
            out = {}
            for row in data:
                m = re.search(r"a-param='([^']+)'", str(row.get("dqgm", "")))
                code_m = re.search(r"(\d{6})", str(row.get("sys_key", "")))
                if not m or not code_m:
                    continue
                code = code_m.group(1)
                # dqgm 的 a-param 是相对路径, 二次取数
                try:
                    q = requests.get("https://fund.szse.cn/api/report/" + m.group(1).lstrip("/"),
                                     headers=h, timeout=15).json()
                    val = None
                    for blk in q:
                        dd = blk.get("data") or []
                        if dd:
                            for k, v in dd[0].items():
                                if "规模" in k or "份额" in k:
                                    try:
                                        val = float(str(v).replace(",", ""))
                                        break
                                    except (ValueError, TypeError):
                                        pass
                        if val is not None:
                            break
                    if val is not None:
                        out[code] = val
                except Exception:
                    continue
            return out, subname
        except Exception:
            if attempt + 1 < retries:
                time.sleep(1.5)
    return {}, None


def fetch_szse_history(code, start=None, end=None, retries=4):
    """深交所基金规模历史(官方): CATALOGID=fund_jjgm, txtDm=6位代码。

    关键1: 必须传 txtStart/txtEnd 才能取到长历史（不传默认只返回最近约11个交易日）。
    关键2: 接口分页——每页约20条, metadata.pagecount 为总页数; 必须逐页翻完
           才能拿到整段日期的每一天(只取第1页会导致每季度只留季末约20天, 中间空档)。
    接口对单次跨度有限制（>6个月实测返回0），因此按自然季度分段由调用方循环。
    返回 {date: 份额(份)}，单位万份 → ×10000。失败返回 {}。
    """
    h = {**UA, "Referer": "https://fund.szse.cn/marketdata/fundslist/index.html"}

    def get_page(page):
        params = {"SHOWTYPE": "JSON", "CATALOGID": "fund_jjgm", "TABKEY": "tab1",
                  "loading": "first", "txtDm": code, "random": str(page * 0.1 + 0.1),
                  "PAGENO": str(page), "PAGESIZE": "20"}
        if start:
            params["txtStart"] = start
        if end:
            params["txtEnd"] = end
        for attempt in range(retries):
            try:
                r = requests.get(SZSE_URL, params=params, headers=h, timeout=25)
                blocks = r.json()
                rows, meta = [], {}
                for blk in blocks:
                    rows.extend(blk.get("data") or [])
                    if blk.get("metadata"):
                        meta = blk["metadata"]
                # 接口偶发正常返回空列表(抖动), 尤其首页空会让整段历史被跳过;
                # 首页空时重试, 后续页空视为翻页结束。
                if rows or page > 1:
                    return rows, meta
            except Exception:
                pass
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
        return [], {}

    out = {}
    page = 1
    max_page = 1
    while page <= max_page and page <= 20:  # 安全上限20页, 防接口异常
        rows, meta = get_page(page)
        if not rows:
            break
        try:
            max_page = int(meta.get("pagecount") or 1)
        except (ValueError, TypeError):
            max_page = 1
        for row in rows:
            d = (row.get("size_date") or "")[:10]
            raw = row.get("current_size")
            if not d or raw in (None, ""):
                continue
            try:
                out[d] = int(round(float(str(raw).replace(",", "")) * 10000))  # 万份→份
            except (ValueError, TypeError):
                continue
        page += 1
    return out


def quarter_ranges(start_year=2023, start_month=11):
    """生成从 start_year-start_month 到本季度的自然季度 (qs, qe) 列表。"""
    import calendar
    ranges = []
    y, m = start_year, start_month
    today = dt.date.today()
    while (y, m) <= (today.year, today.month):
        qm = ((m - 1) // 3) * 3 + 1
        qs = f"{y}-{qm:02d}-01"
        em = qm + 2
        ey = y
        if em > 12:
            em -= 12
            ey += 1
        qe = f"{ey}-{em:02d}-{calendar.monthrange(ey, em)[1]:02d}"
        ranges.append((qs, qe))
        m += 3
        if m > 12:
            m -= 12
            y += 1
    return ranges


def fetch_tencent_shares(codes, retries=2):
    """腾讯行情字段[72]=基金份额(份), 作为深市当日快照兜底。返回 {code: 份额(份)}。"""
    if not codes:
        return {}
    syms = [("sh" if c.startswith(("5", "6")) else "sz") + c for c in codes]
    url = "https://qt.gtimg.cn/q=" + ",".join(syms)
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            raw = urllib.request.urlopen(req, timeout=15).read().decode("gbk", "ignore")
            out = {}
            for line in raw.split(";"):
                m = re.search(r'v_\w+="([^"]*)"', line)
                if not m:
                    continue
                f = m.group(1).split("~")
                if len(f) > 72:
                    try:
                        v = float(f[72])
                        if v > 1e7:  # 份额量级过滤
                            out[f[2]] = v
                    except ValueError:
                        pass
            return out
        except Exception:
            if attempt + 1 < retries:
                time.sleep(1)
    return {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=HISTORY_DAYS)
    ap.add_argument("--rebuild", action="store_true")
    args = ap.parse_args()

    codes = all_codes()
    sh_codes = {c for c, m in codes.items() if m == "sh"}
    sz_codes = {c for c, m in codes.items() if m == "sz"}
    shares = load_shares()
    for c in codes:
        shares.setdefault(c, {})

    # 增量: 日常只抓最近 LOOKBACK 个自然日(覆盖补数据/跨天/周末), 历史靠落盘累积。
    # rebuild 时从头抓 args.days 个自然日。这样 workflow 每天仅抓数秒, 不会全量重扫。
    if args.rebuild:
        dates = recent_trade_dates(args.days)
    else:
        dates = recent_trade_dates(10)  # 最近10个自然日 ≈ 7个交易日
        # 已有完整数据的日期跳过(若多数 code 已有该日则跳过)
        dates = [d for d in dates
                 if sum(1 for c in sh_codes if d in shares.get(c, {})) < len(sh_codes) * 0.8]

    t0 = time.time()
    got_days = 0
    for d in dates:
        row = fetch_sse_day(d, sh_codes)
        if not row:
            continue
        for c, v in row.items():
            shares[c][d] = v
        got_days += 1
    # 永久累积: 落盘历史全部保留, 不再按"最近 N 个交易日"滑动裁剪。
    # 旧逻辑每天裁掉头部最早几天, 起点会随日期不断前移
    # (2023-12-25 → 2024-01-02), 属于设计缺陷, 已废弃。
    # --days 现在只用于 --rebuild 时决定抓取范围, 不再裁剪已有数据。

    # 深市: 深交所 fund_jjgm 历史(官方, 按季度分段 txtStart/txtEnd 取长历史)。
    # 必须传日期范围才能拿到全历史; 不传只有最近约11个交易日。
    # 增量模式默认只抓本季度(补最新), rebuild 抓全部季度。
    # 断档自愈: 若某只 ETF 本地终点落后全市场基准超过 LAG_DAYS 天(例如上季度
    # 抓取抖动失败、跨季未回补), 则从该终点所在季度起回补到本季度, 避免静默断更。
    if sz_codes:
        sse_dates = sorted({d for c in sh_codes for d in shares.get(c, {})})
        key_today = sse_dates[-1] if sse_dates else dt.date.today().isoformat()
        all_ranges = quarter_ranges()
        cur_range = all_ranges[-1:]
        LAG_DAYS = 10     # 超过10个自然日视为断档
        MAX_LAG = 400     # 上限, 避免已清盘/退市基金反复扫历史
        hist_ok = 0
        repaired = []
        for c in sz_codes:
            if args.rebuild:
                ranges = all_ranges
            else:
                m = shares.get(c) or {}
                last = max(m) if m else None
                lag = None
                if last:
                    try:
                        lag = (dt.date.fromisoformat(key_today) - dt.date.fromisoformat(last)).days
                    except ValueError:
                        lag = None
                if last is None:
                    ranges = all_ranges[-2:]  # 新纳入 ETF: 最近2个季度
                elif lag is not None and LAG_DAYS < lag <= MAX_LAG:
                    idx = next((i for i, r in enumerate(all_ranges) if r[1] >= last),
                               len(all_ranges) - 1)
                    ranges = all_ranges[idx:]
                    repaired.append(f"{c}({last}落后{lag}天)")
                else:
                    ranges = cur_range
            got = {}
            for qs, qe in ranges:
                seg = fetch_szse_history(c, qs, qe)
                for d, v in seg.items():
                    got[d] = v
            if got:
                shares.setdefault(c, {}).update(got)  # 增量 merge, 旧数据不动
                hist_ok += 1
        if repaired:
            print(f"深市断档自动回补: {len(repaired)} 只 -> {', '.join(repaired)}")
        if hist_ok:
            print(f"深市历史(深交所fund_jjgm): {hist_ok}/{len(sz_codes)} 只")
        else:
            snap, sdate = fetch_szse_snapshot()
            if snap:
                key = sdate if (sdate and re.match(r"\d{4}-\d{2}-\d{2}", sdate)) else key_today
                for c, v in snap.items():
                    if c in sz_codes:
                        shares[c][key] = int(round(v))
                print(f"深市快照(深交所): {len([c for c in snap if c in sz_codes])} 只 @ {key}")
            else:
                tx = fetch_tencent_shares(sz_codes)
                if tx:
                    for c, v in tx.items():
                        old = {d for d in shares.get(c, {}) if len(shares[c]) == 1}
                        for d in old:
                            shares[c].pop(d, None)
                        shares[c][key_today] = int(round(v))
                    print(f"深市快照(腾讯兜底): {len(tx)} 只 @ {key_today}")
                else:
                    print("深市快照抓取失败, 沿用已落盘历史")

    save_shares(shares)
    n_dates = len({d for c in shares for d in shares[c]})
    total = sum(len(v) for v in shares.values())
    print(f"抓取完成: 上交所新增 {got_days} 个交易日, 共 {total} 条份额记录, "
          f"覆盖 {n_dates} 个日期, 耗时 {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()
