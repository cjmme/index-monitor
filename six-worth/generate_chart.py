#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A 股「值得」指数（全收益视角）—— 可交互网页生成器（零依赖版）

设计要点
------------------------------------------------------------------
1. 数据源改为「中证指数官网 csindex.com.cn」的官方全收益指数接口。
   原因：东方财富对海外 IP 直接 403/断连（GitHub Actions 拉不到数据），
   而中证官网在国内（腾讯云 SCF）和海外（GitHub Actions）都能直连。
2. 全收益指数 = 含分红再投资，长期对比才公平。普通价格指数会低估收益。
3. 零第三方依赖：只用 Python 标准库（urllib + json + math），
   不需要 akshare / pandas / numpy / plotly，代码包只有几十 KB，
   腾讯云 SCF 上传秒过、冷启动毫秒级。
4. 图表用 ECharts（本地公共文件优先，CDN 兜底），手机端可缩放、点图例显隐。
5. 数据落盘到 data/{code}.csv：首次全量迁移后，每日只增量抓最近约 12 天合并，
   避免每天全量拉 4007 条导致的超时；抓取失败时用 CSV 历史兜底，品种不消失。

用法
------------------------------------------------------------------
    python3 generate_chart.py               # 真实数据（读 CSV + 增量），输出 index.html
    python3 generate_chart.py --demo        # 演示数据（无网络调试用，不读写 CSV）
    python3 generate_chart.py --out a.html  # 指定输出
    python3 generate_chart.py --rebuild     # 全量重抓并覆盖 CSV（迁移/修复用）
"""

import argparse
import csv
import json
import math
import os
import random
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
# 数据源 A：中证指数官网「指数行情」接口（无需 token，官方公开，国内外都能直连）
CSINDEX_API = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
# 数据源 B：国证指数网（深证信息，官方）行情接口
#   深证系列全收益指数（如 399606 创业板R、399002 深成指R）由这里发布，
#   海外 IP 也能直连，比东方财富稳
CNI_API = "http://hq.cnindex.com.cn/market/market/getIndexDailyDataWithDataFormat"
# 数据源 C：东方财富历史 K 线（备用；对海外 IP 会返回 403，仅国内可用）
EM_API = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# 全部为「全收益」指数（含分红再投资），长期对比才公平
#   source=csindex -> 中证官网；source=em -> 东方财富（secid 格式 市场.代码，0=深 1=沪）
# 颜色与用户原图保持一致（从原图像素采样）：
#   红利=红 信息=金黄 创业板=浅蓝 消费=粉 A500=深蓝 医药=青绿
INDICES = [
    {"name": "中证红利", "code": "H00922", "source": "csindex",
     "color": "#FE0000", "drift": 0.09, "vol": 0.14},
    {"name": "全指信息", "code": "H00993", "source": "csindex",
     "color": "#FEC000", "drift": 0.12, "vol": 0.28},
    {"name": "创业板指", "code": "399606", "sources": ["cni", "em"], "em_code": "0.399606",
     "color": "#81AAFE", "drift": 0.11, "vol": 0.32},
    {"name": "全指消费", "code": "H00990", "source": "csindex",
     "color": "#D86ECB", "drift": 0.14, "vol": 0.22},
    # 中证A500 全收益：中证官网的「衍生指数」编码 = 主代码 + 币种 + 类型码
    # （000510CNY010 = 全收益，000510CNY020 = 净收益）
    {"name": "中证A500", "code": "000510CNY010", "source": "csindex",
     "color": "#0000FE", "drift": 0.08, "vol": 0.19},
    {"name": "全指医药", "code": "H00991", "source": "csindex",
     "color": "#00CAA6", "drift": 0.10, "vol": 0.24},
]

START_DATE = "20100531"          # 起点 2010-05-31，归一化 = 1.0
FIT_TARGET = "中证红利"          # 画长期趋势拟合线的指数
HTTP_TIMEOUT = 30

# 数据落盘：每个指数一个 CSV（date,close 原始点位），首次全量迁移后每日只增量抓最近几天。
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
INCREMENT_DAYS = 12              # 每日增量回溯的自然日（覆盖周末/节假日，宁多抓几天去重）


# ---------------------------------------------------------------------------
# 数据落盘（CSV）
# ---------------------------------------------------------------------------
def csv_path(code):
    return os.path.join(DATA_DIR, f"{code}.csv")


def load_csv(code):
    """读取已落盘的历史 [(date, close), ...]，按日期升序；文件不存在返回 []。"""
    path = csv_path(code)
    if not os.path.exists(path):
        return []
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            reader = csv.reader(f)
            next(reader, None)                      # 跳过表头 date,close
            for row in reader:
                if len(row) < 2:
                    continue
                try:
                    d = datetime.strptime(row[0], "%Y-%m-%d").date()
                    out.append((d, float(row[1])))
                except ValueError:
                    continue
    except Exception as e:      # noqa: BLE001
        print(f"[WARN] 读取 CSV 失败 {code}: {type(e).__name__}: {str(e)[:80]}")
        return []
    out.sort(key=lambda x: x[0])
    return out


def save_csv(code, rows):
    """原子写 CSV：rows 为 [(date, close), ...]，整份重写（增量 merge 后）。"""
    os.makedirs(DATA_DIR, exist_ok=True)
    path = csv_path(code)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "close"])
        for d, v in rows:
            w.writerow([d.isoformat(), round(v, 4)])
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# 数据获取
# ---------------------------------------------------------------------------
def fetch_csindex(code, start_date=START_DATE, end_date=None, retries=3):
    """从中证指数官网拉取「全收益」指数收盘序列。

    返回 [(datetime.date, float), ...]（已按日期升序、剔除周末填充值）。
    """
    end_date = end_date or datetime.now().strftime("%Y%m%d")
    params = urllib.parse.urlencode({
        "indexCode": code, "startDate": start_date, "endDate": end_date,
    })
    url = f"{CSINDEX_API}?{params}"
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                payload = json.loads(resp.read().decode("utf-8", "ignore"))
            rows = payload.get("data") or []
            if not rows:
                raise RuntimeError("接口返回空数据（该代码可能无全收益数据）")
            out = []
            for row in rows:
                close = row.get("close")
                if close is None:
                    continue
                d = datetime.strptime(str(row["tradeDate"]), "%Y%m%d").date()
                if d.weekday() >= 5:      # 官网会对周末填充上一交易日收盘，剔除
                    continue
                out.append((d, float(close)))
            if not out:
                raise RuntimeError("过滤后无有效数据")
            out.sort(key=lambda x: x[0])
            return out
        except Exception as e:      # noqa: BLE001
            last_err = e
            print(f"[RETRY] {code} 第 {attempt + 1} 次失败：{type(e).__name__}: {str(e)[:80]}")
            time.sleep(2 + attempt * 2)
    raise RuntimeError(f"{code} 重试 {retries} 次仍失败：{last_err}")


def fetch_cnindex(code, start_date=START_DATE, retries=3):
    """从国证指数网（深证信息）拉指数收盘序列，支持全收益指数（如 399606 创业板R）。"""
    start = datetime.strptime(start_date, "%Y%m%d").date()
    params = urllib.parse.urlencode({
        "indexCode": code,
        "startDate": f"{start_date[:4]}-{start_date[4:6]}-{start_date[6:]}",
        "endDate": datetime.now().strftime("%Y-%m-%d"),
        "frequency": "day",
    })
    url = f"{CNI_API}?{params}"
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                payload = json.loads(resp.read().decode("utf-8", "ignore"))
            data = (payload.get("data") or {})
            if not data.get("data"):
                raise RuntimeError("接口返回空数据（该代码可能无数据）")
            items = data.get("item") or []
            i_date = items.index("timestamp")
            i_close = items.index("close")
            out = []
            for row in data["data"]:
                d = datetime.strptime(str(row[i_date]), "%Y-%m-%d").date()
                if d < start or row[i_close] is None:
                    continue
                out.append((d, float(row[i_close])))
            if not out:
                raise RuntimeError("过滤后无有效数据")
            out.sort(key=lambda x: x[0])     # 接口是倒序返回的
            return out
        except Exception as e:      # noqa: BLE001
            last_err = e
            print(f"[RETRY] {code} 第 {attempt + 1} 次失败：{type(e).__name__}: {str(e)[:80]}")
            time.sleep(2 + attempt * 2)
    raise RuntimeError(f"{code} 重试 {retries} 次仍失败：{last_err}")


def fetch_eastmoney(secid, start_date=START_DATE, retries=3):
    """从东方财富拉历史 K 线（收盘价）。secid 形如 '0.399606'（0=深市 1=沪市）。

    注意：东方财富对海外 IP 直接返回 403，此源仅在国内（腾讯云 SCF / 本地）可用。
    """
    params = urllib.parse.urlencode({
        "secid": secid, "ut": "7eea3edcaed734bea9cbfc24409ed989",
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        "klt": "101", "fqt": "0", "beg": "0", "end": "20500000", "lmt": "1000000",
    })
    url = f"{EM_API}?{params}"
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                payload = json.loads(resp.read().decode("utf-8", "ignore"))
            data = payload.get("data") or {}
            klines = data.get("klines") or []
            if not klines:
                raise RuntimeError("接口返回空数据（该 secid 可能无效）")
            start = datetime.strptime(start_date, "%Y%m%d").date()
            out = []
            for line in klines:
                # 日期,开盘,收盘,最高,最低,成交量,成交额,...
                parts = line.split(",")
                d = datetime.strptime(parts[0], "%Y-%m-%d").date()
                if d < start:
                    continue
                out.append((d, float(parts[2])))
            if not out:
                raise RuntimeError("过滤后无有效数据")
            return out
        except Exception as e:      # noqa: BLE001
            last_err = e
            print(f"[RETRY] {secid} 第 {attempt + 1} 次失败：{type(e).__name__}: {str(e)[:80]}")
            time.sleep(2 + attempt * 2)
    raise RuntimeError(f"{secid} 重试 {retries} 次仍失败：{last_err}")


def fetch_demo(conf, seed):
    """演示数据（几何布朗运动），仅用于无网络调试。"""
    rng = random.Random(seed)
    start = datetime.strptime(START_DATE, "%Y%m%d").date()
    days = (date.today() - start).days
    drift, vol = conf["drift"], conf["vol"]
    out, nav, d = [], 1.0, start
    for _ in range(days):
        if d.weekday() < 5:
            nav *= 1.0 + rng.gauss(drift / 252.0, vol / math.sqrt(252.0))
            out.append((d, nav))
        d += timedelta(days=1)
    return out


def fetch_with_fallback(conf, start_date=START_DATE):
    """按 conf['sources'] 顺序依次尝试各数据源，第一个成功的即用。"""
    sources = conf.get("sources") or [conf.get("source", "csindex")]
    last_err = None
    for src in sources:
        try:
            if src == "csindex":
                return fetch_csindex(conf["code"], start_date=start_date)
            if src == "cni":
                return fetch_cnindex(conf["code"], start_date=start_date)
            if src == "em":
                return fetch_eastmoney(conf.get("em_code") or conf["code"], start_date=start_date)
            raise RuntimeError(f"未知数据源 {src}")
        except Exception as e:      # noqa: BLE001
            last_err = e
            print(f"[FAIL] {conf['name']} 数据源 {src} 失败：{type(e).__name__}: {str(e)[:80]}")
    raise RuntimeError(f"{conf['name']} 所有数据源均失败：{last_err}")


MISSING = []      # 本次拉取失败且无历史可兜底的指数名（供调用方判断是否要告警）
STALE = []        # 本次增量失败、沿用 CSV 历史的指数名 [{"name":..., "as_of":...}]


def _merge_rows(hist, fresh):
    """合并历史与增量：按日期去重，新抓覆盖同日旧值，日期升序。"""
    by_date = {d: v for d, v in hist}
    for d, v in fresh:
        by_date[d] = v
    return sorted(by_date.items())


def load_all(use_demo=False, rebuild=False):
    """返回 {指数名: [(date, 净值), ...]}，已归一化到起点 = 1.0。

    正常模式：每个指数先从 CSV 读历史，再只增量抓最近 INCREMENT_DAYS 天合并；
    抓取失败则从 CSV 历史兜底并记入 STALE（品种不消失）；CSV 也为空才记入 MISSING。
    rebuild 模式：忽略 CSV，从 START_DATE 全量重抓并覆盖 CSV（迁移/修复用）。
    demo 模式：用演示数据，不读写 CSV。
    """
    global MISSING, STALE
    MISSING, STALE = [], []
    series_map = {}
    for i, conf in enumerate(INDICES):
        name, code = conf["name"], conf["code"]
        try:
            if use_demo:
                raw = fetch_demo(conf, seed=42 + i)
            else:
                hist = load_csv(code)
                # 增量起点：历史最后一天往前回溯 INCREMENT_DAYS 天（含周末缓冲）
                if rebuild or not hist:
                    inc_start = START_DATE
                else:
                    inc_start = (hist[-1][0] - timedelta(days=INCREMENT_DAYS)).strftime("%Y%m%d")
                try:
                    fresh = fetch_with_fallback(conf, start_date=inc_start)
                    raw = _merge_rows(hist, fresh)
                    save_csv(code, raw)
                    added = sum(1 for d, _ in fresh if d > (hist[-1][0] if hist else date.min))
                    mode = "全量" if (rebuild or not hist) else "增量"
                    print(f"[OK] {name}({code}): {mode} +{added} 日, 历史共 {len(raw)} 日, 最新 {raw[-1][0]}")
                except Exception as fe:      # noqa: BLE001
                    # 增量抓取失败：用 CSV 历史兜底，品种不消失
                    if hist:
                        STALE.append({"name": name, "as_of": str(hist[-1][0])})
                        raw = hist
                        print(f"[STALE] {name} 增量失败，沿用 CSV 历史至 {hist[-1][0]}："
                              f"{type(fe).__name__}: {str(fe)[:80]}")
                    else:
                        raise   # 无历史可兜底，交外层记 MISSING
            base = raw[0][1]
            if base <= 0:
                raise ValueError("起点收盘价异常")
            nav = [(d, v / base) for d, v in raw]
            series_map[name] = nav
            if use_demo:
                print(f"[OK] {name}({code}): {nav[0][0]} ~ {nav[-1][0]}, "
                      f"共 {len(nav)} 个交易日, 总收益 {nav[-1][1] - 1:+.1%}")
        except Exception as e:      # noqa: BLE001
            MISSING.append(name)
            print(f"[WARN] {name} 拉取失败且无历史，已跳过：{type(e).__name__}: {str(e)[:100]}")
    if not series_map:
        # 必须抛异常，不能 sys.exit：SystemExit 不是 Exception 子类，
        # 编排脚本的 except 抓不到会导致失败通知被跳过（静默失败）。
        raise RuntimeError("没有任何指数数据可用（全部指数拉取失败）")
    return series_map


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------
def compute_stats(series_map):
    rows = []
    for conf in INDICES:
        name = conf["name"]
        if name not in series_map:
            continue
        s = series_map[name]
        total = s[-1][1] / s[0][1] - 1.0
        years = max((s[-1][0] - s[0][0]).days, 1) / 365.25
        annual = (s[-1][1] / s[0][1]) ** (1.0 / years) - 1.0
        rows.append({
            "name": name, "color": conf["color"],
            "start": str(s[0][0]), "end": str(s[-1][0]),
            "total": total, "annual": annual,
        })
    return rows


def exp_fit(series):
    """对归一化净值序列做非线性最小二乘指数拟合 y = A·e^(k·t)（t 为距起点年数）。

    直接在净值(线性)空间最小化绝对残差平方 Σ(yi - A·e^(k·ti))²；
    与「取 ln 后线性最小二乘」(最小化相对误差、偏重早期低净值) 不同。
    给定 k 时 A 有闭式解，故只需一维搜索 k（黄金分割），无第三方依赖。
    返回 (拟合净值序列, R²)，R² 同样在线性空间计算。
    """
    x0 = series[0][0]
    xs = [(d - x0).days / 365.25 for d, _ in series]
    ys = [v for _, v in series]
    n = len(xs)
    mean_y = sum(ys) / n
    ss_tot = sum((y - mean_y) ** 2 for y in ys)

    def profile(k):
        e = [math.exp(k * x) for x in xs]
        den = sum(v * v for v in e)
        A = sum(y * v for y, v in zip(ys, e)) / den if den else 0.0
        ss_res = sum((y - A * v) ** 2 for y, v in zip(ys, e))
        return ss_res, A, e

    # 用对数线性化斜率作搜索区间参考，避免固定区间在高/低增长品种上失效
    log_ys = [math.log(y) for y in ys if y > 0]
    mean_x = sum(xs) / n
    mean_log = sum(log_ys) / len(log_ys)
    sxx = sum((x - mean_x) ** 2 for x in xs)
    k0 = (sum((x - mean_x) * (ly - mean_log) for x, ly in zip(xs, log_ys)) / sxx
          if sxx else 0.08)
    lo, hi = min(-0.02, k0 - 0.10), max(0.25, k0 + 0.10)
    gr = (math.sqrt(5) - 1) / 2
    a, b = lo, hi
    c, d = b - gr * (b - a), a + gr * (b - a)
    for _ in range(100):
        if profile(c)[0] < profile(d)[0]:
            b = d
        else:
            a = c
        c, d = b - gr * (b - a), a + gr * (b - a)
    k = (a + b) / 2
    _, A, e = profile(k)
    fitted = [A * v for v in e]
    r2 = 1 - sum((y - f) ** 2 for y, f in zip(ys, fitted)) / ss_tot if ss_tot > 0 else 0.0
    return fitted, r2


# ---------------------------------------------------------------------------
# 输出 HTML（ECharts）
# ---------------------------------------------------------------------------
HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, user-scalable=yes">
<title>__TITLE__</title>
__ECHARTS_JS__
<style>
  * { box-sizing: border-box; }
  body { font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif;
         margin: 0; background: #f5f6f8; color: #222; -webkit-text-size-adjust: 100%; }
  .wrap { max-width: 1120px; margin: 0 auto; padding: 20px 12px 40px; }
  .card { background: #fff; border-radius: 14px; box-shadow: 0 2px 14px rgba(0,0,0,.06);
          padding: 16px 14px; margin-bottom: 18px; }
  h1 { font-size: 20px; margin: 6px 0 2px; text-align: center; }
  h2 { font-size: 16px; margin: 2px 0 12px; }
  .sub { text-align: center; color: #888; font-size: 12px; margin-bottom: 10px; }
  #chart { width: 100%; height: 560px; }
  @media (max-width: 640px) { #chart { height: 420px; } }
  table { width: 100%; border-collapse: collapse; font-size: 14px; }
  th, td { padding: 10px 6px; border-bottom: 1px solid #f0f0f0; text-align: left; }
  th { color: #999; font-weight: 500; font-size: 13px; }
  td.num { text-align: right; font-variant-numeric: tabular-nums; }
  .dot { display: inline-block; width: 10px; height: 10px; border-radius: 50%;
         margin-right: 8px; vertical-align: middle; }
  .up { color: #d24b4b; } .down { color: #2e8b57; }
  .tip { color: #777; font-size: 12px; line-height: 1.7; margin: 10px 2px 0; }
  .foot { color: #aaa; font-size: 12px; text-align: center; margin-top: 6px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <h1>__TITLE__</h1>
    <div class="sub">起点 __START_LABEL__ = 0% · 数据截至 __END_LABEL__ · 全收益指数（含分红再投资）</div>
    <div id="chart"></div>
    <p class="tip">点击图例可显隐曲线；手势/滚轮缩放，下方滑块可拖动时间窗；右上角可下载 PNG。</p>
  </div>
  <div class="card">
    <h2>收益统计</h2>
    <table>
      <thead><tr><th>指数</th><th>区间</th><th>总收益率</th><th>年化收益率</th></tr></thead>
      <tbody>__ROWS__</tbody>
    </table>
    <p class="tip">注：中证A500 于 2024 年发布，2024 年之前为指数回溯计算值；其余指数为同期实际发布值。</p>
  </div>
  <p class="foot">数据来源：中证指数官网（csindex.com.cn）· 生成时间：__GEN_TIME__ · 仅供参考，非投资建议</p>
</div>
<script>
var series = __SERIES_JSON__;
var chart = echarts.init(document.getElementById('chart'));
var option = {
  animation: false,
  color: __COLORS__,
  tooltip: {
    trigger: 'axis',
    axisPointer: { type: 'cross', label: { backgroundColor: '#6a7985' } },
    backgroundColor: 'rgba(255,255,255,.95)',
    borderColor: '#ddd', borderWidth: 1, textStyle: { color: '#222', fontSize: 12 },
    formatter: function (ps) {
      if (!ps || !ps.length) return '';
      var html = '<b>' + ps[0].axisValue + '</b>';
      for (var i = 0; i < ps.length; i++) {
        var p = ps[i];
        if (p.value === null || p.value === undefined) continue;
        var v = (typeof p.value === 'object') ? p.value[1] : p.value;
        var cls = v >= 0 ? 'up' : 'down';
        html += '<br/>' + p.marker + p.seriesName + '：<span class="' + cls + '">' +
                (v >= 0 ? '+' : '') + Number(v).toFixed(1) + '%</span>';
      }
      return html;
    }
  },
  legend: { top: 0, itemGap: 14, textStyle: { fontSize: 12 }, data: __LEGEND__ },
  grid: { left: 56, right: 230, top: 48, bottom: 78 },
  xAxis: {
    type: 'category', data: __DATES__, boundaryGap: false,
    axisLine: { lineStyle: { color: '#ccc' } },
    axisLabel: { color: '#888', fontSize: 11, rotate: 40, hideOverlap: true }
  },
  yAxis: {
    type: 'value', name: '累计收益率（线性）', nameTextStyle: { color: '#888', fontSize: 11 },
    min: function (v) { return Math.floor(v.min / 50) * 50; },
    max: function (v) { return Math.ceil(v.max / 50) * 50; },
    splitLine: { lineStyle: { color: '#f0f0f0' } },
    axisLabel: { color: '#888', fontSize: 11, formatter: '{value}%' }
  },
  dataZoom: [
    { type: 'inside', start: 0, end: 100 },
    { type: 'slider', height: 26, bottom: 16, borderColor: '#eee',
      fillerColor: 'rgba(91,143,249,.12)', handleStyle: { color: '#5B8FF9' },
      textStyle: { color: '#888', fontSize: 10 } }
  ],
  toolbox: { right: 12, top: 0, feature: { saveAsImage: { title: '保存图片' }, restore: { title: '重置' } } },
  graphic: __FIT_GRAPHIC__,
  series: series
};
chart.setOption(option);
window.addEventListener('resize', function () { chart.resize(); });
</script>
</body>
</html>
"""


VENDOR_JS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "common", "vendor", "echarts.min.js")   # 已上移到 common/ (与 trades 模块共用)
ECHARTS_LOCAL = '<script src="echarts.min.js"></script>'
CDN_FALLBACK = (
    '<script>if (typeof echarts === "undefined") {'
    'document.write(\'<script src="https://cdn.staticfile.org/echarts/5.5.0/echarts.min.js"><\\/script>\');}</script>'
    '<script>if (typeof echarts === "undefined") {'
    'document.write(\'<script src="https://cdn.jsdelivr.net/npm/echarts@5.5.0/dist/echarts.min.js"><\\/script>\');}</script>'
)


def echarts_js(inline=True):
    """ECharts 引入：优先同目录公共文件 echarts.min.js，加载失败再回退 CDN。"""
    return ECHARTS_LOCAL + CDN_FALLBACK


def render_html(series_map, stats, out_path, inline=True):
    # 统一时间轴：取所有序列日期的并集（对齐用），ECharts 用 category + null 对齐
    all_dates = sorted({d for s in series_map.values() for d, _ in s})
    index_of = {d: i for i, d in enumerate(all_dates)}
    date_strings = [d.isoformat() for d in all_dates]

    echarts_series = []
    for conf in INDICES:
        name = conf["name"]
        if name not in series_map:
            continue
        aligned = [None] * len(all_dates)
        for d, v in series_map[name]:
            aligned[index_of[d]] = round((v - 1) * 100, 2)
        # 折线右端的彩色边框标签框：文案含总收益/年化，边框+文字用曲线同色。
        # 末端位置=最终净值，起点与终点日期一致时净值序=年化序，天然自上而下按年化排列。
        st = next((r for r in stats if r["name"] == name), None)
        end_label = {"show": False}
        if st:
            pct = st["total"] * 100
            annual = st["annual"] * 100
            label_text = f"{name}全收益: {pct:.0f}% (年化 {annual:.2f}%)"
            end_label = {
                "show": True,
                "formatter": label_text,
                "color": conf["color"],
                "fontSize": 11,
                "fontWeight": "bold",
                "backgroundColor": "rgba(255,255,255,0.92)",
                "borderColor": conf["color"],
                "borderWidth": 1,
                "borderRadius": 3,
                "padding": [4, 6],
                "distance": 6,
                "align": "left",
            }
        echarts_series.append({
            "name": name, "type": "line", "showSymbol": False,
            "sampling": "lttb", "smooth": False,
            "lineStyle": {"width": 2.2}, "itemStyle": {"color": conf["color"]},
            "endLabel": end_label,
            # 末端标签挨得太近时（收益接近）自动上下错开，避免重叠
            "labelLayout": {"moveOverlap": "shiftY", "hideOverlap": False},
            "data": aligned,
        })

    # 非线性最小二乘指数拟合线 y = A·e^(k·t)（仅在右下角标注 R²，不进图例）
    fit_graphic = []
    if FIT_TARGET in series_map:
        fitted, r2 = exp_fit(series_map[FIT_TARGET])
        aligned = [None] * len(all_dates)
        s = series_map[FIT_TARGET]
        for (d, _), f in zip(s, fitted):
            aligned[index_of[d]] = round((f - 1) * 100, 2)
        echarts_series.append({
            "name": f"{FIT_TARGET} 指数拟合", "type": "line",
            "showSymbol": False, "sampling": "lttb", "z": 3, "data": aligned,
            "lineStyle": {"width": 1.5, "type": "dotted", "color": "#333"},
            "itemStyle": {"color": "#333"},
        })
        fit_graphic = [{
            "type": "text", "right": 240, "bottom": 92, "silent": True,
            "style": {
                "text": f"R² = {r2:.4f}\n长期趋势拟合线（{FIT_TARGET}全收益）",
                "textAlign": "right", "fill": "#555", "lineHeight": 18,
                "font": "12px -apple-system, BlinkMacSystemFont, 'PingFang SC', sans-serif",
            },
        }]

    rows_html = ""
    for r in stats:
        cls = "up" if r["total"] >= 0 else "down"     # 中国习惯：涨红跌绿
        rows_html += (
            f"<tr><td><span class='dot' style='background:{r['color']}'></span>{r['name']}</td>"
            f"<td>{r['start']} ~ {r['end']}</td>"
            f"<td class='num {cls}'>{r['total']:+.1%}</td>"
            f"<td class='num {cls}'>{r['annual']:+.2%}</td></tr>"
        )

    # 沿用快照的指数：在副标题标出，避免误以为是当天数据
    stale_note = ""
    if STALE:
        parts = [f"{x['name']}（截至 {x['as_of']}）" for x in STALE]
        stale_note = ' · <span style="color:#d24b4b">快照：' + "、".join(parts) + "</span>"

    title = "A 股 六大「值得」指数（全收益视角）"
    legend_names = [c["name"] for c in INDICES if c["name"] in series_map]
    html = (HTML_TEMPLATE
            .replace("__ECHARTS_JS__", echarts_js(inline=inline))
            .replace("__TITLE__", title)
            .replace("__SERIES_JSON__", json.dumps(echarts_series, ensure_ascii=False))
            .replace("__COLORS__", json.dumps([c["color"] for c in INDICES], ensure_ascii=False))
            .replace("__LEGEND__", json.dumps(legend_names, ensure_ascii=False))
            .replace("__FIT_GRAPHIC__", json.dumps(fit_graphic, ensure_ascii=False))
            .replace("__DATES__", json.dumps(date_strings))
            .replace("__ROWS__", rows_html)
            .replace("__GEN_TIME__", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            .replace("__START_LABEL__", stats[0]["start"] if stats else START_DATE)
            .replace("__END_LABEL__", (stats[0]["end"] if stats else "") + stale_note))

    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)
    size_kb = len(html.encode("utf-8")) / 1024
    print(f"[OK] 已生成 {out_path}（{size_kb:.0f} KB，{len(all_dates)} 个交易日）")


# ---------------------------------------------------------------------------
def run(use_demo=False, out_path="index.html", inline=True, rebuild=False):
    """生成图表并返回收益统计（供 run_daily.py / SCF 入口调用）。

    inline=True（默认）把 ECharts 内联进 HTML，页面零外部依赖；
    inline=False 则用 CDN，文件更小但需要联网加载。
    rebuild=True 全量重抓覆盖 CSV（迁移/修复用）。
    """
    mode = "演示" if use_demo else ("真实-全量重建" if rebuild else "真实-CSV增量")
    print(f"== 模式：{mode} ==")
    series_map = load_all(use_demo=use_demo, rebuild=rebuild)
    stats = compute_stats(series_map)
    render_html(series_map, stats, out_path, inline=inline)
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="使用演示数据（无网络调试用）")
    ap.add_argument("--out", default="index.html", help="输出 HTML 路径")
    ap.add_argument("--cdn", action="store_true", help="用 CDN 加载 ECharts（默认内联，零外链）")
    ap.add_argument("--rebuild", action="store_true", help="全量重抓并覆盖 CSV（迁移/修复用）")
    args = ap.parse_args()
    run(use_demo=args.demo, out_path=args.out, inline=not args.cdn, rebuild=args.rebuild)


if __name__ == "__main__":
    main()
