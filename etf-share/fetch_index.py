#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取各板块 ETF 对应的「价格指数」日线收盘，落盘 data/index/{key}.csv。

- 价格指数（ETF 跟踪标的），非全收益指数；中证系列走 csindex 官网，深证系列走国证。
- 落盘列 date,close（原始点位），渲染时由 build.py 归一化到起点=1。
- 增量抓取：已有 CSV 时只抓最近 INCREMENT_DAYS 天合并，失败沿用历史。
- 用法：
    python3 fetch_index.py                 # 抓全部配置了 index_code 的板块
    python3 fetch_index.py hs300           # 只抓指定板块
    python3 fetch_index.py hs300 --rebuild # 指定板块全量重建
"""
import sys
import csv
import base64
import json
import random
import string
import time
import urllib.request
import urllib.parse
import datetime as dt
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONF_PATH = BASE / "config.json"
INDEX_DIR = BASE / "data" / "index"
INDEX_DIR.mkdir(parents=True, exist_ok=True)

CSINDEX_API = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
CNINDEX_API = "http://hq.cnindex.com.cn/market/market/getIndexDailyDataWithDataFormat"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
HTTP_TIMEOUT = 30
INCREMENT_DAYS = 30


def fetch_csindex(code, start_date, end_date, retries=3):
    p = urllib.parse.urlencode({"indexCode": code, "startDate": start_date, "endDate": end_date})
    url = f"{CSINDEX_API}?{p}"
    last = None
    for a in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                j = json.loads(r.read().decode("utf-8", "ignore"))
            rows = j.get("data") or []
            out = []
            for row in rows:
                c = row.get("close")
                if c is None:
                    continue
                d = dt.datetime.strptime(str(row["tradeDate"]), "%Y%m%d").date()
                if d.weekday() >= 5:
                    continue
                out.append((d.isoformat(), round(float(c), 4)))
            if not out:
                raise RuntimeError("过滤后无有效数据")
            out.sort()
            return dict(out)
        except Exception as e:
            last = e
            time.sleep(2 + a * 2)
    raise RuntimeError(f"csindex {code} 失败: {last}")


def fetch_cnindex(code, start_date, end_date, retries=3):
    """国证指数网（深证系列，如 399006 创业板指、399395 国证有色）。

    接口 getIndexDailyDataWithDataFormat 返回 data.item(字段名数组) + data.data(行数组),
    close 列按 item 里的下标定位; 行是倒序的, 需排序。
    """
    p = urllib.parse.urlencode({
        "indexCode": code,
        "startDate": f"{start_date[:4]}-{start_date[4:6]}-{start_date[6:]}",
        "endDate": f"{end_date[:4]}-{end_date[4:6]}-{end_date[6:]}",
        "frequency": "day",
    })
    url = f"{CNINDEX_API}?{p}"
    last = None
    for a in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                j = json.loads(r.read().decode("utf-8", "ignore"))
            data = j.get("data") or {}
            items = data.get("item") or []
            rows = data.get("data") or []
            if not items or not rows:
                raise RuntimeError("接口返回空数据")
            i_date = items.index("timestamp")
            i_close = items.index("close")
            out = []
            for row in rows:
                c = row[i_close]
                ds = str(row[i_date]).replace("-", "")[:8]
                if c is None:
                    continue
                try:
                    d8 = dt.datetime.strptime(ds, "%Y%m%d").date()
                except ValueError:
                    continue
                if d8.weekday() >= 5:
                    continue
                out.append((d8.isoformat(), round(float(c), 4)))
            if not out:
                raise RuntimeError("过滤后无有效数据")
            out.sort()
            return dict(out)
        except Exception as e:
            last = e
            time.sleep(2 + a * 2)
    raise RuntimeError(f"cnindex {code} 失败: {last}")


SOUTHERN_API = "https://wap.southernfund.com/nffund/nfEStationNewWechat/OC065"
SOUTHERN_KEY = b"tkeynfjj08282016"


def _southern_sign(reqrandom):
    """前端固定密钥 AES-128-CBC(key=iv) 加密 16 位 reqrandom 后 base64。
    优先 cryptography，缺失时用系统 openssl，均不引入额外 pip 依赖。"""
    raw = reqrandom.encode()
    pad = 16 - len(raw) % 16       # PKCS7: 16 字节整块需再补一整块
    raw += bytes([pad]) * pad
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        enc = Cipher(algorithms.AES(SOUTHERN_KEY), modes.CBC(SOUTHERN_KEY)).encryptor()
        return base64.b64encode(enc.update(raw) + enc.finalize()).decode()
    except ImportError:
        import subprocess
        h = SOUTHERN_KEY.hex()
        out = subprocess.check_output(
            ["openssl", "enc", "-aes-128-cbc", "-K", h, "-iv", h, "-nopad"], input=raw)
        return base64.b64encode(out).decode()


def fetch_southern_sp(code, start_date, end_date, retries=3):
    """标普中国A股大盘红利低波50指数(SPCLLHCP.SPI) 真实价格指数点位：
    南方基金官方「红利温度计」历史接口 OC065，日频，2020-01 起。
    index_num 为价格指数点位（非全收益），与 Yahoo ^SPCLLHCP / FT 交叉校验一致。
    """
    headers = {
        "User-Agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
                       "AppleWebKit/605.1.15 Version/16.0 Mobile/15E148 Safari/604.1"),
        "Referer": "https://wap.southernfund.com/new/",
        "Origin": "https://wap.southernfund.com",
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
    }
    s = f"{start_date[:4]}-{start_date[4:6]}-{start_date[6:8]}"
    e = f"{end_date[:4]}-{end_date[4:6]}-{end_date[6:8]}"
    last = None
    for a in range(retries):
        try:
            rr = "".join(random.choices(string.digits + string.ascii_uppercase, k=16))
            form = urllib.parse.urlencode({
                "function": "OC065",
                "reqrandom": rr, "reqtoken": _southern_sign(rr),
                "platform": "mweb", "channel": "mweb", "clientversion": "77210",
                "devicetype": "", "udid": "", "uuid": "", "aid": "9W6YVNWAW5KJDOYR",
                "pn": "bonusThermometer/Index", "type": "4", "index_code": "SPCLLHCP.SPI",
            }).encode()
            req = urllib.request.Request(SOUTHERN_API, data=form, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=30) as r:
                j = json.loads(r.read().decode("utf-8", "ignore"))
            if j.get("code") != "ETS-5BP0000":
                raise RuntimeError(f"业务码异常 {j.get('code')} {j.get('message', '')}")
            out = {}
            for row in j.get("historyTemperature") or []:
                raw_d = str(row.get("trade_date") or "")
                v = row.get("index_num")
                if len(raw_d) != 8 or v in (None, ""):
                    continue
                d = f"{raw_d[:4]}-{raw_d[4:6]}-{raw_d[6:8]}"
                if s <= d <= e:
                    out[d] = round(float(v), 4)
            if not out:
                raise RuntimeError("接口返回区间内无有效点位")
            return out
        except Exception as exc:
            last = exc
            time.sleep(1.0 * (a + 1))
    raise RuntimeError(f"southern_sp {code} 失败: {last}")


def fetch_proxy_515450(code, start_date, end_date, retries=3):
    """标普中国A股大盘红利低波50指数(SPCLLHCP) 的代理基准：
    国内公开日线接口不可得，用 515450 不复权收盘价（同为价格口径）代替。
    日线来源为 fetch_market.py 落盘的 data/market/515450.csv。"""
    p = BASE / "data" / "market" / "515450.csv"
    if not p.exists():
        raise RuntimeError("缺少 data/market/515450.csv，请先运行 fetch_market.py")
    s = f"{start_date[:4]}-{start_date[4:6]}-{start_date[6:8]}"
    e = f"{end_date[:4]}-{end_date[4:6]}-{end_date[6:8]}"
    out = {}
    for row in csv.DictReader(open(p, encoding="utf-8")):
        d = row.get("date", "")
        if s <= d <= e and row.get("close"):
            out[d] = round(float(row["close"]), 4)
    if not out:
        raise RuntimeError("代理区间无有效收盘价")
    return out


def load_csv(path):
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text(encoding="utf-8").strip().splitlines()[1:]:
        parts = line.split(",")
        if len(parts) >= 2:
            out[parts[0]] = float(parts[1])
    return out


def save_csv(path, d):
    lines = ["date,close"] + [f"{k},{v}" for k, v in sorted(d.items())]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    rebuild = "--rebuild" in sys.argv
    conf = json.loads(CONF_PATH.read_text(encoding="utf-8"))
    want = set(args)  # 可传板块key或指数code
    today = dt.date.today().isoformat()
    for g in conf["groups"]:
        key = g["key"]
        for spec in g.get("indices", []):
            code = spec.get("code")
            src = spec.get("source", "csindex")
            name = spec.get("name", code)
            if not code:
                continue
            if want and key not in want and code not in want:
                continue
            path = INDEX_DIR / f"{code}.csv"  # 按指数代码命名, 板块间可共用
            hist = {} if rebuild else load_csv(path)
            start = "20100531" if (rebuild or not hist) else (
                (dt.date.fromisoformat(max(hist)) - dt.timedelta(days=INCREMENT_DAYS)).strftime("%Y%m%d"))
            if src == "cnindex":
                fn = fetch_cnindex
            elif src == "southern_sp":
                fn = fetch_southern_sp
            elif src.startswith("proxy"):
                fn = fetch_proxy_515450
            else:
                fn = fetch_csindex
            try:
                fresh = fn(code, start, today.replace("-", ""), retries=2)
            except Exception as e:
                print(f"[STALE] {name}({code}) 抓取失败, 沿用历史 {len(hist)} 行: {e}")
                continue
            merged = {**hist, **fresh}
            save_csv(path, merged)
            added = len(set(fresh) - set(hist))
            lo = min(merged) if merged else "-"
            hi = max(merged) if merged else "-"
            print(f"[OK] {name}({code}): +{added} 日, 共 {len(merged)} 行, {lo}~{hi}")


if __name__ == "__main__":
    main()
