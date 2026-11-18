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


def _to_f(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return 0.0


def _tencent_realtime_bar(code, max_date):
    """腾讯实时行情补一根「最新交易日K线」: 返回 (date, high, low) 或 None。
    取实时接口给出的最新交易日(收盘后为确定值), 只要不晚于 max_date 且 high >= low > 0。
    用于日线源 T+1 更新(国证官网)导致缺当日/最新交易日的场景; 调用方再用
    bar[0] > 日线最后一天 过滤, 所以境外昨夜收盘、停牌旧数据都不会被误补。
    不要求 == max_date: 跨零点或非交易日运行时, 最新交易日仍是上一交易日。"""
    sym = _sym_tencent(code)
    # 美股/英国的实时行情是昨夜收盘, 补进去只会污染, 直接跳过
    if sym is None or code[:2] in ("us", "uk"):
        return None
    try:
        r = requests.get("https://qt.gtimg.cn/q=" + sym,
                         headers={**UA, "Referer": "https://gu.qq.com/"}, timeout=15)
        r.encoding = "gbk"
        for line in r.text.strip().split(";"):
            if "~" not in line:
                continue
            f = line.split("~")
            if len(f) < 35:
                continue
            d = _tencent_date(f[30])
            if not _is_date(d) or d > max_date:
                return None
            high, low = _to_f(f[33]), _to_f(f[34])
            if high >= low > 0:
                return (d, high, low)
    except Exception:
        pass
    return None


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


def _is_date(d):
    """合法 YYYY-MM-DD（数据源偶发 2026--1-0- / 20261027 这类脏值）。"""
    d = str(d or "")
    return (len(d) == 10 and d[4] == "-" and d[7] == "-" and d[:4].isdigit()
            and d[5:7].isdigit() and d[8:].isdigit())


def _next_day(d):
    """监控起点: 历史周期最晚低点的次日（低点当天属于上一轮周期）。"""
    try:
        return (dt_date.fromisoformat(str(d)[:10]) + datetime.timedelta(days=1)).isoformat()
    except ValueError:
        return str(d)[:10]


def _norm(rows):
    """统一成 [(YYYY-MM-DD, high, low)] 升序，过滤脏日期。"""
    out = []
    for r in rows:
        d = _iso(r[0])
        if _is_date(d):
            out.append((d, float(r[1]), float(r[2])))
    out.sort()
    return out


def scan_window(rows):
    """全量扫描: 最高 = 区间内盘中最高(并列取最早); 最低 = 该最高日之后(含当日)的盘中最低。
    天然保证 high_date <= low_date（回撤口径要求高点日期必旧于低点日期）。"""
    rows = _norm(rows)
    if not rows:
        return None
    i = max(range(len(rows)), key=lambda k: (rows[k][1], -k))   # 并列取最早
    peak, peak_date = rows[i][1], rows[i][0]
    tail = rows[i:]
    j = min(range(len(tail)), key=lambda k: (tail[k][2], k))    # 并列取最早
    return peak, peak_date, tail[j][2], tail[j][0]


def _low_after(rows, high_date, cur_low=None, cur_low_date=None):
    """取 high_date 之后(含当日)的最低, 并与 (cur_low, cur_low_date) 取更小者。
    元组比较: 先比点位, 点位相同取日期更早的那天。"""
    cand = [r for r in rows if r[0] >= high_date]
    if not cand:
        return cur_low, cur_low_date
    lr = min(cand, key=lambda r: (r[2], r[0]))
    if cur_low is None or (lr[2], lr[0]) < (cur_low, cur_low_date):
        return lr[2], lr[0]
    return cur_low, cur_low_date


def fetch_window(code, start, end):
    """按源链取 [start, end] 全量日线, 返回 (rows, src); 全部失败返回 (None, "")。
    日线源 T+1 更新(如国证官网)导致缺当日时, 用腾讯实时补一根当日K线, 避免 as_of 停滞;
    此时 src 追加 '+rt' 标记, 页面来源列显示本次实际用到的源。"""
    diag = []
    for sname in src_chain(code):
        sym = SYMBOL.get(sname, lambda c: None)(code)
        if sym is None:
            diag.append(f"{sname}:unsupported")
            print(f"[DIAG] kline {code} src={sname} sym=UNSUPPORTED skip")
            continue
        rows = _kline_for(sname, sym, start, end)
        diag.append(f"{sname}:{len(rows) if rows else 0}")
        print(f"[DIAG] kline {code} [{start}~{end}] src={sname} sym={sym} rows={len(rows) if rows else 0}")
        if rows:
            norm, src = _norm(rows), sname
            if norm and norm[-1][0] < end:
                bar = _tencent_realtime_bar(code, end)
                if bar and bar[0] > norm[-1][0]:
                    norm.append(bar)
                    norm.sort()
                    src = sname + "+rt"
            print(f"[DIAG] kline {code} HIT src={src} tried={diag}")
            return norm, src
    print(f"[DIAG] kline {code} [{start}~{end}] ALL-MISS tried={diag}")
    return None, ""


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


def _tencent_segments(start, end):
    """把 [start, end] 按自然年切成小段, 每段日线数远小于 count 上限。

    腾讯 fqkline 对 count=10000 返回 param error(data=[]) 导致旧代码解析异常;
    按自然年切段后每段用 count=640, 覆盖一整年(<=250 交易日)绰绰有余。
    """
    s = dt_date.fromisoformat(str(start)[:10])
    e = dt_date.fromisoformat(str(end)[:10])
    out = []
    cur = s
    while cur <= e:
        stop = min(dt_date(cur.year, 12, 31), e)
        out.append((cur.isoformat(), stop.isoformat()))
        if stop >= e:
            break
        cur = dt_date(cur.year + 1, 1, 1)
    return out or [(str(start)[:10], str(end)[:10])]


def _tencent_ytd(code, start, end):
    """腾讯K线(ifzq.gtimg.cn): 按自然年分段抓取再合并, 绕开 count 上限。"""
    sym = TENCENT_KLINE_MAP.get(code, code.replace("rt_hk", "hk"))
    try:
        merged = {}
        for seg_s, seg_e in _tencent_segments(start, end):
            r = requests.get(TENCENT_KLINE_HOST,
                             params={"param": f"{sym},day,{seg_s},{seg_e},640,qfq"},
                             headers={**UA, "Referer": "https://gu.qq.com/"}, timeout=25)
            data = r.json().get("data")
            if not isinstance(data, dict):
                print(f"[DIAG] tencent {sym} [{seg_s}~{seg_e}] bad data "
                      f"type={type(data).__name__} msg={r.json().get('msg')!r}")
                continue
            d = data.get(sym, {}) or {}
            rows = d.get("qfqday") or d.get("day") or []
            for x in rows:
                ds = str(x[0])[:10]
                merged[ds] = (ds, float(x[3]), float(x[4]))
        if merged:
            return sorted(merged.values())
        print(f"[DIAG] tencent {sym} [{start}~{end}] ALL segments empty")
    except Exception as e:
        print(f"[DIAG] tencent {code} [{start}~{end}] EXC {type(e).__name__}: {str(e)[:100]}")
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
                print(f"[DIAG] yahoo {code} host={host} HTTP {r.status_code}")
                continue
            res = r.json()["chart"]["result"][0]
            ts = res["timestamp"]
            q = res["indicators"]["quote"][0]
            rows = [(__import__('time').strftime("%Y-%m-%d", __import__('time').localtime(t)),
                     h, l) for t, h, l in zip(ts, q["high"], q["low"]) if h and l]
            if rows:
                rows.sort()
                return rows
        except Exception as e:
            print(f"[DIAG] yahoo {code} [{start}~{end}] host={host} EXC {type(e).__name__}: {str(e)[:100]}")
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
        print(f"[DIAG] eastmoney {secid} [{start}~{end}] HTTP {r.status_code} klines=0 body={r.text[:100]!r}")
    except Exception as e:
        print(f"[DIAG] eastmoney {secid} [{start}~{end}] EXC {type(e).__name__}: {str(e)[:100]}")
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


def monitor_highs(episodes, state, today=None, rebuild=False,
                  starts=None, fixed_peaks=None, deadline_sec=900):
    """每个指数(按代码去重)的监控顶点及其后的最低点。

    口径（唯一真相）:
      - 监控起点 starts[code] = 该指数历史周期中最晚 low_date 的次日
      - 最高 = 监控期内盘中最高; 最低 = 该最高日之后(含当日)的盘中最低
        → 保证 high_date <= low_date（回撤口径: 高点日期必旧于低点日期）
      - fixed_peaks[code] = (peak, peak_date): 该指数没有历史周期, 顶点由 episodes.json
        固定(如中证旅游 2015 高点), 不参与"创新高"判定, 只刷新其后最低
      - 增量: 只抓 [as_of, today]（as_of = 上次数据的实际截止日, 含当天重叠）;
        顶点不变时取"窗口内 high_date 之后的全局最低"与缓存取更小;
        窗口内出现更高点则更新顶点, 并把最低重置为新顶点之后的最低
      - 缓存参与增量计算(顶点比较/低点取更小), 同时是抓取失败时的兜底展示;
        as_of 是下次增量起点, since 变化(归档周期)时自动作废并全量重扫
      - 新低判定交给调用方: low_date == as_of（最新数据日就是最低日）
    返回 {code: {"idx","high","high_date","low","low_date","since","as_of","src","ok"}}
    """
    today = today or dt_date.today().isoformat()
    starts = starts or {}
    fixed_peaks = fixed_peaks or {}
    deadline = time.time() + deadline_sec
    cache = state.setdefault("monitor", {})
    # 兼容旧口径缓存(带 last_checked/today_low, 缺 as_of): 统一字段并标为"本次未取到数据",
    # 避免旧字段永久残留; 一旦该品种 K 线源恢复, 下次运行会按新口径自动重算
    for rec in cache.values():
        if "as_of" not in rec:
            d = rec.pop("last_checked", None)
            rec.pop("today_low", None)
            rec["as_of"] = min(d if _is_date(d) else today, today)
            rec["ok"] = False
    out, seen = {}, set()
    for ep in episodes:
        code = ep["code"]
        if code in seen:
            continue
        seen.add(code)
        fp = fixed_peaks.get(code)
        since = starts.get(code) or (fp[1] if fp else None)
        if not since:
            continue
        c = None if rebuild else cache.get(code)
        if c and c.get("since") != since:
            c = None      # 监控起点变了(收录/归档周期), 旧缓存作废, 按新起点全量重扫
        full = c is None
        # 增量起点 = 上次数据截止日(含当天, 重叠一天无副作用); 越界则退回全量
        fetch_from = since if full else (c.get("as_of") or since)
        if fetch_from > today:
            fetch_from = since

        if not full and time.time() > deadline:
            out[code] = c
            continue
        rows, src = fetch_window(code, fetch_from, today)
        if not rows:
            print(f"[DIAG] monitor {ep['idx']}({code}) full={full} since={since} "
                  f"range=[{fetch_from}~{today}] "
                  f"cache={'沿用(不推进as_of)' if c else '无缓存->丢弃该品种监控行'}")
            if c:                       # 抓取失败: 沿用缓存, 不推进 as_of
                c["ok"] = False
                out[code] = c
            continue
        as_of = min(rows[-1][0], today)     # 防越界: 数据源给出未来日期时截断

        if fp:                              # 顶点由文件固定, 只刷新其后最低
            high, high_date = float(fp[0]), fp[1]
            low, low_date = _low_after(rows, high_date,
                                       None if full else c["low"],
                                       None if full else c["low_date"])
        elif full:                          # 无缓存: 全量扫描
            hit = scan_window(rows)
            if hit is None:
                continue
            high, high_date, low, low_date = hit
        else:                               # 增量
            wh_row = max(rows, key=lambda r: r[1])      # rows 已升序, 并列取最早
            wh, whd = wh_row[1], wh_row[0]
            if wh > c["high"]:              # 创新高: 顶点更新, 最低重置为新顶点之后
                high, high_date = wh, whd
                low, low_date = _low_after(rows, whd)
            else:                           # 顶点不变: 取窗口内 high_date 之后的最低
                high, high_date = c["high"], c["high_date"]
                low, low_date = _low_after(rows, high_date, c["low"], c["low_date"])

        if low is None or high is None:
            if c:
                out[code] = c
            continue
        # 校验: 日期合法且 since <= high_date <= low_date <= as_of, 数值合理
        if not (_is_date(high_date) and _is_date(low_date)
                and since <= high_date <= low_date <= as_of and low <= high):
            print(f"  ⚠️ {ep['idx']}: 扫描结果异常"
                  f"(since={since} high={high}@{high_date} low={low}@{low_date} as_of={as_of}), 沿用缓存")
            if c:
                out[code] = c
            continue
        # 跳变保护: 数据源返回离谱值时沿用缓存(低点只降不升, 脏数据会被永久记住)
        if c and not full and not fp:
            if low < c["low"] * 0.5 or high > c["high"] * 1.5:
                print(f"  ⚠️ {ep['idx']}: 数值跳变异常(low={low} vs {c['low']}, "
                      f"high={high} vs {c['high']}), 沿用缓存")
                out[code] = c
                continue
        rec = {"idx": ep["idx"], "high": high, "high_date": high_date,
               "low": low, "low_date": low_date, "since": since,
               "as_of": as_of, "src": src, "ok": True}
        cache[code] = rec
        out[code] = rec
        time.sleep(0.15)
    return out
