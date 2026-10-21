# -*- coding: utf-8 -*-
"""行情抓取层：多数据源（腾讯/中证官网/新浪港股/日经官网/Yahoo兜底），只取最新收盘价。
已验证口径：腾讯/中证/新浪/日经的点位与用户表格一致。"""
import csv
import io
import json
import os
import re
import time
from pathlib import Path

import datetime
from datetime import date as dt_date

import requests

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"}
DATA_DIR = Path(__file__).parent / "data"
DATA_DIR.mkdir(exist_ok=True)


class Quote:
    __slots__ = ("code", "name", "close", "date", "ok", "err")

    def __init__(self, code, name="", close=None, date="", ok=True, err=""):
        self.code, self.name, self.close, self.date = code, name, close, date
        self.ok, self.err = ok, err


def _tencent_batch(codes):
    """腾讯实时行情，返回 {code: Quote}。f[3]=现价 f[4]=昨收，收盘后用 f[3]。"""
    out = {}
    for chunk_start in range(0, len(codes), 40):
        chunk = codes[chunk_start:chunk_start + 40]
        try:
            r = requests.get("https://qt.gtimg.cn/q=" + ",".join(chunk),
                             headers={**UA, "Referer": "https://gu.qq.com/"}, timeout=15)
            r.encoding = "gbk"
            for line in r.text.strip().split(";"):
                line = line.strip()
                if "v_" not in line or "~" not in line:
                    continue
                code = line.split("=", 1)[0].strip()[2:]
                f = line.split("~")
                cur = _to_f(f[3]) if len(f) > 3 else 0
                prev = _to_f(f[4]) if len(f) > 4 else 0
                close = cur if cur > 0 else prev
                date = f[30][:8] if len(f) > 30 and f[30] else ""
                date = f"{date[:4]}-{date[4:6]}-{date[6:]}" if len(date) == 8 else ""
                out[code] = Quote(code, f[1], close, date, ok=close > 0,
                                  err="" if close > 0 else "无有效价格")
        except Exception as e:
            for c in chunk:
                out[c] = Quote(c, ok=False, err=str(e)[:60])
        time.sleep(0.3)
    return out


def _csindex_kline_peak(code):
    """中证官网历史K线取区间最高价（用于自动顶点）。"""
    try:
        u = (f"https://www.csindex.com.cn/csindex-home/perf/index-perf"
             f"?indexCode={code}&startDate=20150101&endDate=20261231")
        d = requests.get(u, headers={**UA, "Referer": "https://www.csindex.com.cn/"},
                         timeout=15).json().get("data") or []
        return max((float(row["close"]) for row in d if row.get("close")), default=None)
    except Exception:
        return None


def resolve_auto_peaks(episodes, quotes, state):
    """peak=null 的进行中顶点：优先用中证官网历史最高价，结果缓存到 state。
    注意: 若接口不可用, 需在 config 中手工填写 peak。"""
    updated = False
    for ep in episodes:
        if ep.get("peak") is not None:
            continue
        key = _ep_id(ep)
        if state.get("auto_peaks", {}).get(key):
            continue
        peak = _csindex_kline_peak(ep["code"])
        if peak:
            state.setdefault("auto_peaks", {})[key] = peak
            updated = True
    return updated


def _to_f(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return 0.0


def _csindex_batch(codes):
    """中证/国证官网（含 H 开头海外指数），返回 {code: Quote}。"""
    out = {}
    h = {**UA, "Referer": "https://www.csindex.com.cn/"}
    for code in codes:
        got = None
        for attempt in range(2):  # 官网偶发限流, 重试一次
            try:
                u = (f"https://www.csindex.com.cn/csindex-home/perf/index-perf"
                     f"?indexCode={code}&startDate=20251001&endDate=20261231")
                d = requests.get(u, headers=h, timeout=15).json().get("data") or []
                if d:
                    last = d[-1]
                    got = Quote(code, last.get("indexNameCn", ""), last["close"],
                                last["tradeDate"])
                    break
                got = got or Quote(code, ok=False, err="官网无数据")
            except Exception as e:
                got = Quote(code, ok=False, err=str(e)[:60])
            time.sleep(1.5)
        out[code] = got
        time.sleep(0.3)
    return out


def _sina_hk_batch(codes):
    """新浪港股指数（rt_hkXXXX），返回 {code: Quote}。"""
    out = {}
    h = {**UA, "Referer": "https://finance.sina.com.cn"}
    try:
        r = requests.get("https://hq.sinajs.cn/list=" + ",".join(codes), headers=h, timeout=15)
        r.encoding = "gbk"
        for line in r.text.strip().splitlines():
            m = re.match(r'var hq_str_(\w+)="([^"]*)"', line.strip())
            if not m:
                continue
            code, body = m.group(1), m.group(2).split(",")
            if len(body) > 6:
                close = _to_f(body[6]) or _to_f(body[3])
                out[code] = Quote(code, body[1], close, body[-3].replace("/", "-"),
                                  ok=close > 0, err="" if close > 0 else "无有效价格")
        for c in codes:
            out.setdefault(c, Quote(c, ok=False, err="新浪无返回"))
    except Exception as e:
        for c in codes:
            out[c] = Quote(c, ok=False, err=str(e)[:60])
    return out


def _nikkei_close(code):
    """日经官网CSV（Shift-JIS），取最新收盘。注意末行是版权声明需过滤。"""
    try:
        r = requests.get(
            "https://indexes.nikkei.co.jp/nkave/historical/nikkei_stock_average_daily_jp.csv",
            headers=UA, timeout=20)
        text = r.content.decode("shift_jis", errors="replace")
        last = None
        for row in csv.reader(io.StringIO(text)):
            if len(row) >= 2:
                try:
                    last = (row[0].strip().replace("/", "-"), float(row[1]))
                except ValueError:
                    continue
        if last:
            return Quote(code, "日经225", last[1], last[0])
        return Quote(code, ok=False, err="CSV无有效行")
    except Exception as e:
        return Quote(code, ok=False, err=str(e)[:60])


def _yahoo_close(code):
    """Yahoo 兜底（全球指数），query1/query2 轮换重试。"""
    last_err = ""
    for host in ("query1", "query2", "query1"):
        try:
            r = requests.get(
                f"https://{host}.finance.yahoo.com/v8/finance/chart/{code}?range=5d&interval=1d",
                headers=UA, timeout=8)
            if r.status_code == 429:
                last_err = "Yahoo限流(429)"
                time.sleep(2)
                continue
            meta = r.json()["chart"]["result"][0]["meta"]
            close = meta.get("regularMarketPrice")
            ts = meta.get("regularMarketTime")
            date = time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else ""
            return Quote(code, meta.get("shortName", ""), close, date)
        except Exception as e:
            last_err = str(e)[:60]
            time.sleep(1)
    return Quote(code, ok=False, err=last_err)


def fetch_quotes(episodes):
    """按数据源分组批量抓取，返回 {code: Quote}。"""
    groups = {}
    for ep in episodes:
        groups.setdefault(ep["src"], []).append(ep["code"])

    quotes = {}
    if "tencent" in groups:
        quotes.update(_tencent_batch(sorted(set(groups["tencent"]))))
    if "csindex" in groups:
        quotes.update(_csindex_batch(sorted(set(groups["csindex"]))))
    if "sina_hk" in groups:
        quotes.update(_sina_hk_batch(sorted(set(groups["sina_hk"]))))
    if "nikkei" in groups:
        quotes["N225"] = _nikkei_close("N225")
    if "yahoo" in groups:
        for code in sorted(set(groups["yahoo"])):
            quotes[code] = _yahoo_close(code)
            time.sleep(0.5)
    return quotes


TENCENT_KLINE_HOST = "https://ifzq.gtimg.cn/appstock/app/fqkline/get"
# 腾讯K线的代码映射(实时行情与K线接口符号不同)
TENCENT_KLINE_MAP = {"usDJI": "us.DJI", "usINX": "us.INX", "usIXIC": "us.IXIC",
                     "usKWEB": "usKWEB.AM", "ukUKX": "uk.UKX"}
YAHOO_CODE_MAP = {"rt_hkHSHCI": "^HSHCI", "ukUKX": "^FTSE"}


def _iso(d):
    d = str(d).strip()
    return f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 and d.isdigit() else d


def _after_high_low(rows, exclude_today=None):
    """rows: [(date, high, low)] 升序。返回 (最高点, 最高日期, 其后的最低, 最低日期)。
    口径与你原表一致: 顶点用盘中最高, 最低用其后(含当日)的盘中最低。
    exclude_today: 排除当日未收盘K线, 避免把盘中瞬时低点当成最低点。"""
    rows = [(_iso(r[0]), r[1], r[2]) for r in rows]
    if exclude_today:
        rows = [r for r in rows if r[0] < exclude_today]
    if not rows:
        return None
    best_i = max(range(len(rows)), key=lambda i: rows[i][1])
    peak, peak_date = rows[best_i][1], rows[best_i][0]
    low, low_date = rows[best_i][2], rows[best_i][0]
    for d, h, l in rows[best_i:]:
        if l < low:
            low, low_date = l, d
    return peak, peak_date, low, low_date


def _csindex_ytd(code, start, end):
    """中证官网区间日线(含盘中高低点)。官网偶发限流, 内置重试。"""
    s, e = start.replace("-", ""), end.replace("-", "")
    for attempt in range(3):
        try:
            u = (f"https://www.csindex.com.cn/csindex-home/perf/index-perf"
                 f"?indexCode={code}&startDate={s}&endDate={e}")
            d = requests.get(u, headers={**UA, "Referer": "https://www.csindex.com.cn/"},
                             timeout=15).json().get("data") or []
            rows = [(r["tradeDate"], float(r.get("high") or r["close"]),
                     float(r.get("low") or r["close"])) for r in d if r.get("tradeDate")]
            if rows:
                rows.sort()
                return rows
        except Exception:
            pass
        time.sleep(0.5)
    return None


def _tencent_ytd(code, start, end):
    """腾讯K线(ifzq.gtimg.cn): A股/港股/美股ETF/美股指数均可。"""
    try:
        sym = TENCENT_KLINE_MAP.get(code, code.replace("rt_hk", "hk"))
        r = requests.get(TENCENT_KLINE_HOST,
                         params={"param": f"{sym},day,{start},{end},320,qfq"},
                         headers={**UA, "Referer": "https://gu.qq.com/"}, timeout=15)
        d = r.json().get("data", {}).get(sym, {})
        rows = d.get("qfqday") or d.get("day") or []
        if rows:
            return sorted((x[0], float(x[3]), float(x[4])) for x in rows)
    except Exception:
        pass
    return None


def _tencent_ytd_retry(code, start, end):
    for attempt in range(2):
        hit = _tencent_ytd(code, start, end)
        if hit:
            return hit
        time.sleep(0.3)
    return None


def _nikkei_range(start, end, today=None):
    """日经官网CSV: 取 [start, end] 区间的盘中高低点(按日期字符串比较, 不限年份)。"""
    try:
        r = requests.get(
            "https://indexes.nikkei.co.jp/nkave/historical/nikkei_stock_average_daily_jp.csv",
            headers=UA, timeout=20)
        text = r.content.decode("shift_jis", errors="replace")
        rows = []
        for row in csv.reader(io.StringIO(text)):
            if len(row) >= 4:
                d = row[0].strip().replace("/", "-")
                if len(d) == 10 and start <= d <= end:
                    try:
                        rows.append((d, float(row[3]), float(row[4])))  # 高値, 安値
                    except ValueError:
                        continue
        if rows:
            rows.sort()
            return rows
    except Exception:
        pass
    return None


def _yahoo_ytd(code, start, end):
    """Yahoo 兜底: chart API 的 high/low 指标。"""
    for host in ("query1", "query2"):
        try:
            import time as _t
            p1 = _t.mktime(_t.strptime(start, "%Y-%m-%d"))
            p2 = _t.mktime(_t.strptime(end, "%Y-%m-%d"))
            r = requests.get(
                f"https://{host}.finance.yahoo.com/v8/finance/chart/{code}"
                f"?period1={int(p1)}&period2={int(p2)}&interval=1d",
                headers=UA, timeout=8)
            if r.status_code != 200:
                continue
            res = r.json()["chart"]["result"][0]
            ts = res["timestamp"]
            q = res["indicators"]["quote"][0]
            rows = [(__import__('time').strftime("%Y-%m-%d", __import__('time').localtime(t)),
                     h, l) for t, h, l in zip(ts, q["high"], q["low"]) if h and l]
            if rows:
                rows.sort()
                return rows
        except Exception:
            continue
    return None


EM_SECID = {"931151": "2.931151", "930633": "2.930633", "932000": "2.932000",
            "H00922": "2.H00922", "H30533": "2.H30533", "H30470": "2.H30470",
            "rt_hkHSHCI": "100.HSHCI", "^TWII": "100.TWII", "^KS11": "100.KS11",
            "^GDAXI": "100.GDAXI", "^FCHI": "100.FCHI", "^HSHCI": "100.HSHCI"}


def _eastmoney_ytd(code, start, end):
    """东方财富K线: 覆盖中证9xxxxx/Hxxxxx、港股指数、全球指数(部分网络限流)。"""
    secid = EM_SECID.get(code)
    if not secid:
        return None
    try:
        r = requests.get(
            "https://push2his.eastmoney.com/api/qt/stock/kline/get",
            params={"secid": secid, "fields1": "f1,f2,f3",
                    "fields2": "f51,f52,f53,f54,f55", "klt": 101, "fqt": 0,
                    "beg": start.replace("-", ""), "end": end.replace("-", "")},
            headers={**UA, "Referer": "https://quote.eastmoney.com/"}, timeout=10)
        kl = (r.json().get("data") or {}).get("klines") or []
        rows = [(x.split(",")[0], float(x.split(",")[3]), float(x.split(",")[4]))
                for x in kl if len(x.split(",")) >= 5]   # 日期, 最高, 最低
        if rows:
            rows.sort()
            return rows
    except Exception:
        pass
    return None


def monitor_window(code, src, start, end, today=None):
    """取 [start, end] 区间数据。返回 (hit, src, today_low)
    hit = (最高, 最高日期, 其后最低, 最低日期), 计算时排除今日未收盘K线;
    today_low = 今日那根K线的盘中最低(若已收盘则是确定的值), 用于"今日创新低"判定。
    数据链: 中证官网 → 腾讯K线 → 日经CSV → 东财 → Yahoo兜底。"""
    today = today or end
    if src == "nikkei":
        rows = _nikkei_range(start, end)
        if rows:
            return _pack(rows, end, today), "nikkei", _today_low(rows, today)
    if code[:2] in ("sh", "sz"):
        csi_code, tx_code = code[2:], code
    else:
        csi_code = code
        tx_code = ("sz" if code.startswith("39") else "sh") + code if code.isdigit() else code
    for fn, sname in ((lambda: _csindex_ytd(csi_code, start, end), "csindex"),
                      (lambda: _tencent_ytd_retry(tx_code, start, end), "tencent"),
                      (lambda: _eastmoney_ytd(code, start, end), "eastmoney"),
                      (lambda: _yahoo_ytd(YAHOO_CODE_MAP.get(code, code), start, end), "yahoo")):
        rows = fn()
        if rows:
            return _pack(rows, end, today), sname, _today_low(rows, today)
    return None, "", None


def _today_low(rows, today):
    vals = [l for d, h, l in rows if d == today]
    return min(vals) if vals else None


def _pack(rows, end, today):
    hit = _after_high_low([r for r in rows if r[0] < today], exclude_today=None)
    if hit is None:                       # 区间内全是今天: 直接用今天这根
        hit = _after_high_low(rows, exclude_today=None)
    return hit


def monitor_highs(episodes, state, today=None, rebuild=False,
                  starts=None, deadline_sec=150):
    """每个指数(按代码去重)的监控顶点及其后的最低点。

    - 监控起点 starts[code] 由调用方给出 = 该指数所有历史周期中最晚的 low_date
    - 结果缓存在 state["monitor"][code]: peak/peak_date/low/low_date/last_checked
      非 rebuild 时只抓 [last_checked, today] 的增量, 与缓存合并
    - 峰值只升不降、低点只降不升, 跨年不重置(没有年份概念)
    返回 {code: {"idx","high","high_date","low","low_date","since","src"}}
    """
    today = today or dt_date.today().isoformat()
    starts = starts or {}
    deadline = time.time() + deadline_sec
    cache = state.setdefault("monitor", {})
    out, seen = {}, set()
    for ep in episodes:
        code = ep["code"]
        if code in seen:
            continue
        seen.add(code)
        since = starts.get(code)
        if not since:
            continue
        c = cache.get(code) if not rebuild else None
        if c and c.get("since") != since:
            c = None      # 监控起点变了(收录/归档了周期), 旧缓存作废, 需按新起点全量重扫
        # 增量区间: 有缓存就从上次检查日抓, 否则从监控起点全量抓
        fetch_from = c["last_checked"] if (c and c.get("last_checked")) else since

        if time.time() > deadline and c:
            out[code] = c
            continue
        hit, src, tlow = monitor_window(code, ep.get("src"), fetch_from, today, today=today)
        if hit is None:
            if c:                       # 抓取失败: 沿用缓存并保留原 last_checked
                out[code] = c
            continue
        wh, whd, wl, wld = hit
        if c and not rebuild:
            if wh > c["high"]:          # 创新高: 顶点更新, 低点只算新高之后
                peak, peak_date, low, low_date = wh, whd, wl, wld
            else:                       # 顶点未变: 低点取更低者
                peak, peak_date = c["high"], c["high_date"]
                low, low_date = (wl, wld) if wl < c["low"] else (c["low"], c["low_date"])
        else:
            peak, peak_date, low, low_date = wh, whd, wl, wld
        rec = {"idx": ep["idx"], "high": peak, "high_date": peak_date,
               "low": low, "low_date": low_date, "since": since,
               "last_checked": today, "src": src, "today_low": tlow}
        cache[code] = rec
        out[code] = rec
        time.sleep(0.15)
    return out


def _ep_id(ep):
    return f"{ep['idx']}@{ep['peak_date']}"
