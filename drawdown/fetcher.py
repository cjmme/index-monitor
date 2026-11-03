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


# ---------------------------------------------------------------- 数据源路由
# 唯一真相源: common/sources.json 的 routes = {规范code: 有序源链}
# code 统一「市场前缀+代码」(sh/sz/hk/us/uk); 各源用 SYMBOL[src] 适配器转成自己的符号,
# 返回 None 表示该源不支持此代码 -> 不发无效请求。
SOURCES_FILE = Path(__file__).parent.parent / "common" / "sources.json"


def _load_routes():
    try:
        return json.loads(SOURCES_FILE.read_text(encoding="utf-8"))["routes"]
    except Exception:
        return {}


ROUTES = _load_routes()


def src_chain(code):
    """该代码的源链(按序尝试)。未登记的代码按格式推断, 避免新加品种漏登记即取不到数。"""
    ch = ROUTES.get(code)
    if ch:
        return ch
    if code == "N225":
        return ["nikkei"]
    if code.startswith("^") or "=" in code:
        return ["yahoo"]
    if code[:2] in ("sh", "sz", "hk", "us", "uk"):
        return ["tencent", "csindex", "cnindex", "eastmoney", "yahoo"]
    return ["csindex", "eastmoney", "yahoo"]


# 深证/国证原生指数: 中证官网不收录(实测返回空)
CSI_NOT_LISTED = {"399006", "399106", "399393", "399395", "399606", "162411"}


def _sym_tencent(code):
    """腾讯: 认 sh/sz/hk/us/uk 前缀。"""
    return code if code[:2] in ("sh", "sz", "hk", "us", "uk") else None


def _sym_csindex(code):
    """中证官网: 去掉 sh/sz 前缀; 不收录深证/国证系列与境外品种。"""
    c = code[2:] if code[:2] in ("sh", "sz") else code
    if code[:2] in ("hk", "us", "uk") or code.startswith("^") or "=" in code:
        return None
    if c in CSI_NOT_LISTED:
        return None
    return c if (c.isdigit() or c[:1] == "H") else None


def _sym_cnindex(code):
    """国证指数网: 只覆盖深证/国证系列(399xxx)。"""
    c = code[2:] if code[:2] in ("sh", "sz") else code
    return c if c.startswith("399") else None


def _sym_eastmoney(code):
    return EM_SECID.get(code)


def _sym_yahoo(code):
    return YAHOO_CODE_MAP.get(code, code)


def _sym_nikkei(code):
    return "N225" if code == "N225" else None


def _sym_sina_hk(code):
    return "rt_hk" + code[2:] if code.startswith("hk") else None


SYMBOL = {"tencent": _sym_tencent, "csindex": _sym_csindex,
          "cnindex": _sym_cnindex, "eastmoney": _sym_eastmoney,
          "yahoo": _sym_yahoo, "nikkei": _sym_nikkei,
          "sina_hk": _sym_sina_hk}


def _tencent_date(raw):
    """腾讯 f[30] 日期格式混杂, 统一成 YYYY-MM-DD:
    A股 '20261103161200' / 港股 '2026/11/03 15:57:33' / 美股 '2026-11-02 16:50:59'。"""
    s = (raw or "").strip()
    if len(s) >= 8 and s[:8].isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    m = re.match(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return ""


class Quote:
    __slots__ = ("code", "name", "close", "date", "ok", "err")

    def __init__(self, code, name="", close=None, date="", ok=True, err=""):
        self.code, self.name, self.close, self.date = code, name, close, date
        self.ok, self.err = ok, err


def _tencent_batch(codes):
    """腾讯实时行情，返回 {code: Quote}。f[3]=现价 f[4]=昨收，收盘后用 f[3]。"""
    out, sym2code, use = {}, {}, []
    for c in codes:                       # 腾讯不认的代码: 不做无效请求
        sym = SYMBOL["tencent"](c)
        if sym is None:
            out[c] = Quote(c, ok=False, err="腾讯不支持该代码")
        else:
            sym2code[sym] = c
            use.append(sym)
    for chunk_start in range(0, len(use), 40):
        chunk = use[chunk_start:chunk_start + 40]
        try:
            r = requests.get("https://qt.gtimg.cn/q=" + ",".join(chunk),
                             headers={**UA, "Referer": "https://gu.qq.com/"}, timeout=15)
            r.encoding = "gbk"
            for line in r.text.strip().split(";"):
                line = line.strip()
                if "v_" not in line or "~" not in line:
                    continue
                sym = line.split("=", 1)[0].strip()[2:]
                code = sym2code.get(sym, sym)
                f = line.split("~")
                cur = _to_f(f[3]) if len(f) > 3 else 0
                prev = _to_f(f[4]) if len(f) > 4 else 0
                close = cur if cur > 0 else prev
                date = _tencent_date(f[30]) if len(f) > 30 else ""
                out[code] = Quote(code, f[1], close, date, ok=close > 0,
                                  err="" if close > 0 else "无有效价格")
        except Exception as e:
            for s in chunk:
                out[sym2code.get(s, s)] = Quote(sym2code.get(s, s), ok=False,
                                                err=str(e)[:60])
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
    end = dt_date.today().isoformat().replace("-", "")
    start = (dt_date.today() - datetime.timedelta(days=400)).isoformat().replace("-", "")
    for code in codes:
        csi = SYMBOL["csindex"](code)      # 中证官网只认去前缀的纯代码
        if csi is None:                    # 非中证收录: 不做无效请求
            out[code] = Quote(code, ok=False, err="非中证官网代码")
            continue
        got = None
        for attempt in range(2):  # 官网偶发限流, 重试一次
            try:
                u = (f"https://www.csindex.com.cn/csindex-home/perf/index-perf"
                     f"?indexCode={csi}&startDate={start}&endDate={end}")
                d = requests.get(u, headers=h, timeout=15).json().get("data") or []
                if d:
                    last = d[-1]
                    got = Quote(code, last.get("indexNameCn", ""), last["close"],
                                _iso(last["tradeDate"]))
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
    out, sym2code, use = {}, {}, []
    for c in codes:
        sym = SYMBOL["sina_hk"](c)
        if sym is None:
            out[c] = Quote(c, ok=False, err="新浪不支持该代码")
        else:
            sym2code[sym] = c
            use.append(sym)
    if not use:
        return out
    h = {**UA, "Referer": "https://finance.sina.com.cn"}
    try:
        r = requests.get("https://hq.sinajs.cn/list=" + ",".join(use), headers=h, timeout=15)
        r.encoding = "gbk"
        for line in r.text.strip().splitlines():
            m = re.match(r'var hq_str_(\w+)="([^"]*)"', line.strip())
            if not m:
                continue
            sym, body = m.group(1), m.group(2).split(",")
            if len(body) > 6:
                close = _to_f(body[6]) or _to_f(body[3])
                code = sym2code.get(sym, sym)
                out[code] = Quote(code, body[1], close, _tencent_date(body[-3]),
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


def _batch_by_src(src, codes):
    """按单个源批量取今日点位, 返回 {规范code: Quote}（输入输出的 key 都是规范 code）。"""
    if src == "tencent":
        return _tencent_batch(codes)
    if src == "csindex":
        return _csindex_batch(codes)
    if src == "sina_hk":
        return _sina_hk_batch(codes)
    out = {}
    for c in codes:
        sym = SYMBOL[src](c)
        if sym is None:                    # 该源不支持: 不发无效请求
            out[c] = Quote(c, ok=False, err=f"{src} 不支持该代码")
            continue
        if src == "nikkei":
            out[c] = _nikkei_close(c)
        elif src == "yahoo":
            out[c] = _yahoo_close(sym)
            time.sleep(0.5)
    return out


def fetch_quotes(episodes):
    """按 common/sources.json 的源链逐层取今日点位, 返回 {规范code: Quote}。
    先按主源批量取; 只有失败的才用下一级备用源补, 不再每个源都试一遍。"""
    codes = list(dict.fromkeys(ep["code"] for ep in episodes))
    quotes, pending = {}, list(codes)
    for depth in range(4):
        if not pending:
            break
        groups = {}
        for c in pending:
            ch = src_chain(c)
            if depth < len(ch):
                groups.setdefault(ch[depth], []).append(c)
        if not groups:
            break
        nxt = []
        for src, cs in groups.items():
            got = _batch_by_src(src, sorted(cs))
            for c in cs:
                q = got.get(c)
                if q and q.ok:
                    quotes[c] = q
                else:
                    nxt.append(c)
        pending = nxt
    for c in codes:
        quotes.setdefault(c, Quote(c, ok=False, err="无可用数据源"))
    return quotes


TENCENT_KLINE_HOST = "https://ifzq.gtimg.cn/appstock/app/fqkline/get"
# 腾讯K线的代码映射(实时行情与K线接口符号不同)
TENCENT_KLINE_MAP = {"usDJI": "us.DJI", "usINX": "us.INX", "usIXIC": "us.IXIC",
                     "usKWEB": "usKWEB.AM", "ukUKX": "uk.UKX"}
YAHOO_CODE_MAP = {"hkHSHCI": "^HSHCI", "ukUKX": "^FTSE"}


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
            rows = [(_iso(r["tradeDate"]), float(r.get("high") or r["close"]),
                     float(r.get("low") or r["close"])) for r in d if r.get("tradeDate")]
            if rows:
                rows.sort()
                return rows
        except Exception:
            pass
        time.sleep(0.5)
    return None


def _cnindex_ytd(code, start, end):
    """国证指数网(hq.cnindex.com.cn)区间日线: 覆盖深证/国证系列(399xxx, 全收益 R 后缀)。
    腾讯K线对部分深证全收益取不到时的兜底。返回 [(date, high, low)] 升序。"""
    for attempt in range(2):
        try:
            r = requests.get(
                "http://hq.cnindex.com.cn/market/market/getIndexDailyDataWithDataFormat",
                params={"indexCode": code, "startDate": start, "endDate": end,
                        "frequency": "day"},
                headers={**UA, "Accept": "application/json"}, timeout=30)
            d = r.json().get("data") or {}
            items, rows = d.get("item") or [], d.get("data") or []
            if not items or not rows:
                return None
            ix = {n: i for i, n in enumerate(items)}
            if "high" not in ix or "low" not in ix:
                return None
            out = []
            for x in rows:
                try:
                    out.append((str(x[ix["timestamp"]])[:10],
                                float(x[ix["high"]]), float(x[ix["low"]])))
                except (TypeError, ValueError, IndexError):
                    continue
            if out:
                out.sort()
                return out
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
            "hkHSHCI": "100.HSHCI", "^TWII": "100.TWII", "^KS11": "100.KS11",
            "^GDAXI": "100.GDAXI", "^FCHI": "100.FCHI", "^HSHCI": "100.HSHCI"}


def _eastmoney_ytd(secid, start, end):
    """东方财富K线: 覆盖中证9xxxxx/Hxxxxx、港股指数、全球指数(部分网络限流)。
    传入的 secid 由 EM_SECID 映射得到（SYMBOL['eastmoney'] 已完成适配）。"""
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


def _kline_for(sname, sym, start, end):
    """按源名取区间K线, 返回 [(date, high, low)] 升序; 取不到返回 None。
    传入的 sym 已是该源所需的符号（由 SYMBOL[sname] 适配）。"""
    if sname == "nikkei":
        return _nikkei_range(start, end)
    if sname == "tencent":
        return _tencent_ytd_retry(sym, start, end)
    if sname == "csindex":
        return _csindex_ytd(sym, start, end)
    if sname == "cnindex":
        return _cnindex_ytd(sym, start, end)
    if sname == "eastmoney":
        return _eastmoney_ytd(sym, start, end)
    if sname == "yahoo":
        return _yahoo_ytd(sym, start, end)
    return None


def monitor_window(code, start, end, today=None):
    """取 [start, end] 区间数据。返回 (hit, src, today_low)
    hit = (最高, 最高日期, 其后最低, 最低日期);
    today_low = 今日那根K线的盘中最低(若已收盘则是确定的值), 用于"今日创新低"判定。
    源链取自 common/sources.json: 按序尝试, 第一个取到数据的即采用;
    不支持该代码的源由 SYMBOL 适配器判定为 None, 直接跳过(不发无效请求)。"""
    today = today or end
    intraday = _is_intraday(today, code)      # 只有盘中运行才排除今日未收盘K线
    for sname in src_chain(code):
        sym = SYMBOL.get(sname, lambda c: None)(code)
        if sym is None:
            continue
        rows = _kline_for(sname, sym, start, end)
        if rows:
            return _pack(rows, end, today, intraday), sname, _today_low(rows, today)
    return None, "", None


def _today_low(rows, today):
    vals = [l for d, h, l in rows if _iso(d) == today]
    return min(vals) if vals else None


def _market_close_hour(code):
    """该市场在北京时间几点收盘(收盘后今日这根K线才算完整)。"""
    if code.startswith("hk"):                             # 港股 16:00
        return 16
    if code.startswith("us") or code.startswith("^"):     # 美股/欧洲: 北京白天跑时
        return 0                                          # 其"今日"K线是昨夜已收盘的
    return 15                                             # A股 / 日经 15:00


def _is_intraday(today, code, now=None):
    """今日K线是否可能尚未收盘。只有盘中运行才需要排除它。"""
    now = now or datetime.datetime.now()
    if now.date().isoformat() != today:
        return False          # 跨零点运行: 数据里根本没有"今日"这根, 排除无意义
    return now.hour < _market_close_hour(code)


def _pack(rows, end, today, intraday=False):
    """算区间最高及其后的最低。
    intraday=True(盘中未收盘): 排除今日那根未收盘K线, 避免盘中瞬时低点被写成历史最低;
    intraday=False(收盘后运行): 今日K线已完整, 正常参与计算。"""
    rows = [(_iso(r[0]), r[1], r[2]) for r in rows]   # 二次保险: 中证原为 20261027
    use = [r for r in rows if r[0] < today] if intraday else rows
    if not use:
        print(f"  ⚠️ _pack: 过滤后为空(共 {len(rows)} 行, intraday={intraday}), 回退用全量")
        use = rows
    return _after_high_low(use)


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
        hit, src, tlow = monitor_window(code, fetch_from, today, today=today)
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
