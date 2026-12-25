# -*- coding: utf-8 -*-
"""ETF 份额追踪 - 数据抓取层（只依赖 requests，workflow 无需装 akshare）。

数据源（均为交易所官方"基金规模/清算后数据"）：
  - 上交所: query.sse.com.cn/commonQuery.do (sqlId=...ETFGM_SEARCH_L)
        TOT_VOL 单位为"万份"，×10000 = 份。支持按 STAT_DATE 查历史，稳定。
  - 深交所: fund.szse.cn/api/report/ShowReport (CATALOGID=fund_jjgm)
        按缺日起止区间抓历史份额(支持单日/短区间, 单次跨度上限约6个月);
        Actions 窗口常返回空, 最新交易日以腾讯行情字段[72]兜底;
        仍失败则留空不插值, 由页面顶部告警条如实展示缺失。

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
import events as _ev
EXITS = _ev.exit_map(_ev.load_events())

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
    orig_keys = {c: set(m) for c, m in shares.items()}  # 已有历史不删, 只阻止新增退出日后数据
    for c in codes:
        shares.setdefault(c, {})

    # 统一按天增量: 两市共用一条「真实交易日轴」, 逐 ETF 检查缺哪天就补哪天。
    # 沪市按 STAT_DATE 逐日抓; 深市按缺日起止区间抓 fund_jjgm 历史(支持单日/短区间)。
    # 抓取失败不编造、不插值, 留空由 build.py 顶部告警条如实展示。
    # 永久累积: 落盘历史全部保留, 不按滑动窗口裁剪。
    # --rebuild 时沪市重抓 args.days 个自然日, 深市按自然季度全量重抓长历史
    # (fund_jjgm 单次跨度 >6 个月返回 0, 故长历史仍需季度分段)。
    LOOKBACK = 10  # 日常回看最近10个自然日(约7个交易日), 覆盖周末与补漏
    t0 = time.time()

    def live_on(c, d):
        """已登记退出的 ETF 自 exit_date 起不再抓取/补缺（历史 CSV 保留）。"""
        cut = EXITS.get(c, {}).get("exit_date")
        return not (cut and d >= cut)

    def coverage(d):
        live = [c for c in sh_codes if live_on(c, d)]
        if not live:
            return 1.0
        return sum(1 for c in live if d in shares.get(c, {})) / len(live)

    # 1) 沪市按天抓最近 LOOKBACK 日, 同时探测真实交易日(接口返回空=非交易日)
    cand = recent_trade_dates(args.days if args.rebuild else LOOKBACK)
    trade_dates = []
    got_days = 0
    for d in cand:
        if coverage(d) >= 0.8 and not args.rebuild:
            trade_dates.append(d)
            continue
        row = fetch_sse_day(d, sh_codes)
        if row:
            trade_dates.append(d)
            for c, v in row.items():
                if live_on(c, d):
                    shares[c][d] = v
            got_days += 1
    # 覆盖偏低的交易日重试, 救回接口漏行
    if not args.rebuild:
        for d in trade_dates:
            if coverage(d) >= 0.8:
                continue
            for _ in range(2):
                row = fetch_sse_day(d, sh_codes)
                if not row:
                    break
                for c, v in row.items():
                    if live_on(c, d):
                        shares[c][d] = v
                if coverage(d) >= 0.8:
                    break

    # 2) 统一交易日轴 = 全部已落盘日期 ∪ 沪市探测到的交易日(含全市场漏抓的日子)
    axis = sorted({d for c in shares for d in shares[c]} | set(trade_dates))
    base_date = axis[-1] if axis else None

    # 3) 逐 ETF 补缺: 任意长度的末尾断档或中段缺口都能自愈, 不依赖季度
    sh_repaired = sz_repaired = 0
    if args.rebuild:
        # 全量重抓: 沪市按 args.days 自然日, 深市按自然季度(接口6个月上限)
        dates = recent_trade_dates(args.days)
        for d in dates:
            row = fetch_sse_day(d, sh_codes)
            for c, v in row.items():
                if live_on(c, d):
                    shares[c][d] = v
        for c in sz_codes:
            got = {}
            for qs, qe in quarter_ranges():
                seg = fetch_szse_history(c, qs, qe)
                got.update({d: v for d, v in seg.items() if live_on(c, d)})
            if got:
                shares.setdefault(c, {}).update(got)
                sz_repaired += 1
    elif base_date:
        # 沪市: 把缺日按日期分组, 一次请求补当日所有缺行
        sh_miss = {}
        for c in sh_codes:
            m = shares.setdefault(c, {})
            first = min(m) if m else base_date
            for d in axis:
                if first <= d <= base_date and live_on(c, d) and d not in m:
                    sh_miss.setdefault(d, []).append(c)
        for d, cs in sorted(sh_miss.items()):
            row = fetch_sse_day(d, set(cs))
            for c, v in row.items():
                if live_on(c, d):
                    shares[c][d] = v
            if row:
                sh_repaired += 1

        # 深市: 每只 ETF 按缺日区间抓; 跨度 >150 天分段(接口6个月上限)
        for c in sz_codes:
            m = shares.setdefault(c, {})
            if not m:
                # 新纳入 ETF: 先抓最近2个季度建立历史, 之后日常按天维护
                got = {}
                for qs, qe in quarter_ranges()[-2:]:
                    seg = fetch_szse_history(c, qs, qe)
                    got.update({d: v for d, v in seg.items() if live_on(c, d)})
                if got:
                    m.update(got)
                    sz_repaired += 1
                continue
            first = min(m)
            miss = [d for d in axis if first <= d <= base_date
                    and live_on(c, d) and d not in m]
            if not miss:
                continue
            lo = hi = miss[0]
            for d in miss[1:]:
                if (dt.date.fromisoformat(d) - dt.date.fromisoformat(lo)).days > 150:
                    seg = fetch_szse_history(c, lo, hi)
                    for k, v in seg.items():
                        m[k] = v
                    lo = d
                hi = d
            seg = fetch_szse_history(c, lo, hi)
            for k, v in seg.items():
                m[k] = v
            if any(d in m for d in miss):
                sz_repaired += 1
        # 深市兜底: GitHub Actions 运行窗口下 fund_jjgm 历史接口常返回空,
        # 恢复旧版有效的腾讯行情字段[72]快照, 补最新交易日份额。
        # 腾讯只提供最新一日快照, 中段历史缺口仍由 fund_jjgm 按缺日区间补齐。
        if base_date:
            need = [c for c in sz_codes
                    if live_on(c, base_date) and base_date not in shares.get(c, {})]
            if need:
                snap = fetch_tencent_shares(need)
                got = 0
                for c, v in snap.items():
                    if c in need and live_on(c, base_date):
                        shares[c][base_date] = int(round(v))
                        got += 1
                if got:
                    print(f"深市快照(腾讯兜底): {got} 只 @ {base_date}")

    # 已退出 ETF: 不新增 exit_date 之后的数据, 但原有历史行一律保留
    for c, ex in EXITS.items():
        cut = ex.get("exit_date")
        if cut and c in shares:
            for d in list(shares[c]):
                if d >= cut and d not in orig_keys.get(c, set()):
                    del shares[c][d]
    save_shares(shares)
    n_dates = len({d for c in shares for d in shares[c]})
    total = sum(len(v) for v in shares.values())
    print(f"抓取完成: 按天轴 {len(axis)} 日(末 {base_date}), 沪市新抓 {got_days} 日 + 补缺 {sh_repaired} 日, "
          f"深市补缺 {sz_repaired} 只, 共 {total} 条份额记录, 耗时 {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()
