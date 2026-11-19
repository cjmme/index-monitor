# -*- coding: utf-8 -*-
"""买卖点图表模块（trades）。

流程
------------------------------------------------------------------
1. 行情: 按 config.json 的 src 选择适配器, 增量抓取存 data/kline_<id>.csv
   - cnindex  国证指数网, 覆盖 399xxx 全收益(如 399606 创业板R); T+1 时用腾讯实时补当日
   - csindex  中证官网, 覆盖 000905/000300/000510/930955/399989, 返回完整 OHLC
   - sge      上海黄金交易所 Au(T+D), 返回 [开,收,低,高] 需重排
2. 买卖点: 只维护 product/type/date(/amount/note); point 可留空, 由程序按当日收盘回填。
   date 必须命中交易日, 否则报错并不画点（不静默取邻近交易日）。
3. 点位: levels[].value(+value2) 支持单点与区间; support=紫(支撑/买入),
   resistance=橙(压力/减仓); 区间画双边界线 + 淡色带。绿框取第一条 support
   计算 (最新收盘 - 该位) ÷ 最新收盘 × 100%。
4. 页面: 浅色主题 ECharts, 左侧品种按钮切换 —— 收盘折线 + 买卖圆点(红买/绿卖)
   + 点位虚线/区间带 + 最高最低标注(取自 common/episodes.json)
   + 历史轮回撤蓝框 + 右侧留白带内的各点位标签与绿色幅度框(均不压行情)。
"""
import datetime as dt
import json
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

BASE = Path(__file__).parent
ROOT = BASE.parent
DATA_DIR = BASE / "data"
DATA_DIR.mkdir(exist_ok=True)
EPISODES_FILE = ROOT / "common" / "episodes.json"

CNI_API = "http://hq.cnindex.com.cn/market/market/getIndexDailyDataWithDataFormat"
CSI_API = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
SGE_API = "https://www.sge.com.cn/graph/Dailyhq"
TENCENT_RT = "https://qt.gtimg.cn/q="
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "Chrome/120.0 Safari/537.36")

# 点位类型 → 默认样式（levels 里可显式覆盖）
# support = 下方的支撑/买入位；resistance = 上方的压力/减仓位
LEVEL_STYLE = {
    "support":    {"color": "#a371f7", "style": "dashed", "band": "rgba(163,113,247,0.08)"},
    "resistance": {"color": "#e3852b", "style": "dashed", "band": "rgba(227,133,43,0.08)"},
}


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save_json(path, obj):
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=1) + "\n",
                          encoding="utf-8")


def norm_code(code):
    """去掉 sh/sz 前缀，便于与 episodes.json 的代码对齐。"""
    code = str(code)
    return code[2:] if code[:2] in ("sh", "sz") else code


def fmt(v):
    """点位显示：整数原样，小数去掉多余的 0。"""
    if v is None:
        return "—"
    if isinstance(v, int):
        return str(v)
    s = f"{float(v):.2f}".rstrip("0").rstrip(".")
    return s or "0"


# ---------------------------------------------------------------------------
# 行情：国证指数网（增量）
# ---------------------------------------------------------------------------
def fetch_cnindex(code, start, end, retries=3):
    """返回 [(date, open, high, low, close)] 升序。失败返回 None。"""
    params = urllib.parse.urlencode({
        "indexCode": code, "startDate": start, "endDate": end, "frequency": "day"})
    url = f"{CNI_API}?{params}"
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                payload = json.loads(resp.read().decode("utf-8", "ignore"))
            data = payload.get("data") or {}
            items = data.get("item") or []
            if not items or not data.get("data"):
                raise RuntimeError("接口返回空数据")
            idx = {name: i for i, name in enumerate(items)}
            out = []
            for r in data["data"]:
                d = str(r[idx["timestamp"]])[:10]
                try:
                    o = float(r[idx["open"]])
                    h = float(r[idx["high"]])
                    lo = float(r[idx["low"]])
                    c = float(r[idx["close"]])
                except (TypeError, ValueError):
                    continue
                out.append((d, o, h, lo, c))
            if not out:
                raise RuntimeError("无有效行情")
            out.sort(key=lambda x: x[0])          # 接口倒序返回
            return out
        except Exception as e:                    # noqa: BLE001
            last_err = e
            print(f"[RETRY] {code} 第 {attempt + 1} 次失败：{type(e).__name__}: {str(e)[:80]}")
    print(f"[ERROR] {code} 行情抓取失败：{last_err}")
    return None


def _csindex_seg(code, start, end, retries=4):
    """中证官网单段请求（<=3 年），返回 [(date, o, h, l, c)]。失败返回 None。"""
    url = f"{CSI_API}?{urllib.parse.urlencode({'indexCode': code, 'startDate': start.replace('-', ''), 'endDate': end.replace('-', '')})}"
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA, "Accept": "application/json",
                              "Referer": "https://www.csindex.com.cn/"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                payload = json.loads(resp.read().decode("utf-8", "ignore"))
            rows = []
            for r in payload.get("data") or []:
                # 官网 tradeDate 形如 20261103（无横杠），需归一成 ISO
                raw = str(r.get("tradeDate") or "")
                d = (f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
                     if len(raw) >= 8 and raw[:8].isdigit() else raw[:10])
                if not re.match(r"^\d{4}-\d{2}-\d{2}$", d) or not (start <= d <= end):
                    continue
                try:
                    o, h, lo, c = (float(r["open"]), float(r["high"]),
                                   float(r["low"]), float(r["close"]))
                except (KeyError, TypeError, ValueError):
                    continue
                if h >= lo > 0 and c > 0:
                    rows.append((d, o, h, lo, c))
            if rows:
                rows.sort()
                return rows
            last_err = RuntimeError("接口返回空数据")
        except Exception as e:                    # noqa: BLE001
            last_err = e
            print(f"[RETRY] {code} 中证官网 {start[:4]} 段第 {attempt + 1} 次失败："
                  f"{type(e).__name__}: {str(e)[:60]}")
        time.sleep(1 + attempt)
    print(f"[WARN] {code} 中证官网段 {start}~{end} 失败：{last_err}")
    return None


def fetch_csindex(code, start, end):
    """中证官网区间日线：返回 [(date, open, high, low, close)] 升序。失败返回 None。
    官网对十几年超长区间返回 403 WAF 拦截页，故按约 3 年一段抓取后合并去重。
    增量（几十天）时只有一段，请求量与原来相同。"""
    a, b = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    merged, failed = {}, 0
    cur = a
    while cur <= b:
        nxt = min(cur + dt.timedelta(days=1095), b)
        rows = _csindex_seg(code, cur.isoformat(), nxt.isoformat())
        if rows is None:
            # 整段失败(偶发 WAF 拦截/限流)：按自然年再拆一次，尽量补齐历史
            for yy in range(cur.year, nxt.year + 1):
                s0 = max(cur, dt.date(yy, 1, 1))
                e0 = min(nxt, dt.date(yy, 12, 31))
                if s0 > e0:
                    continue
                sub = _csindex_seg(code, s0.isoformat(), e0.isoformat())
                if sub is None:
                    failed += 1
                else:
                    for d, o, h, lo, c in sub:
                        merged[d] = (o, h, lo, c)
                time.sleep(0.6)
        else:
            for d, o, h, lo, c in rows:
                merged[d] = (o, h, lo, c)
        cur = nxt + dt.timedelta(days=1)
        if cur <= b:
            time.sleep(0.6)
    if failed:
        print(f"[WARN] {code} 中证官网 {failed} 段未取到，已用其余 {len(merged)} 个交易日")
    if not merged:
        print(f"[ERROR] {code} 中证官网抓取失败：全部段无数据")
        return None
    return sorted((d, *v) for d, v in merged.items())


def fetch_sge(code, start, end, retries=3):
    """上金所官方日线：返回 [(date, open, high, low, close)] 升序。失败返回 None。
    接口返回 time=[[日期, 开, 收, 低, 高], ...]，需重排为内部 OHLC；
    夜盘归属次日，故严格按 end(=今天) 截断，避免画出未来日期。"""
    last_err = None
    body = urllib.parse.urlencode({"instid": code}).encode()
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                SGE_API, data=body,
                headers={"User-Agent": UA, "Referer": "https://www.sge.com.cn/",
                         "X-Requested-With": "XMLHttpRequest"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                payload = json.loads(resp.read().decode("utf-8", "ignore"))
            rows = []
            for x in payload.get("time") or []:
                if len(x) < 5:
                    continue
                d = str(x[0])[:10]
                if not re.match(r"^\d{4}-\d{2}-\d{2}$", d) or not (start <= d <= end):
                    continue
                try:
                    o, c, lo, h = (float(x[1]), float(x[2]),
                                   float(x[3]), float(x[4]))
                except (TypeError, ValueError):
                    continue
                if h >= lo > 0 and o > 0 and c > 0:
                    rows.append((d, o, h, lo, c))   # 重排为 开,高,低,收
            if rows:
                rows.sort()
                return rows
            last_err = RuntimeError("接口返回空数据")
        except Exception as e:                    # noqa: BLE001
            last_err = e
            print(f"[RETRY] {code} 上金所第 {attempt + 1} 次失败："
                  f"{type(e).__name__}: {str(e)[:60]}")
        time.sleep(1 + attempt)
    print(f"[ERROR] {code} 上金所抓取失败：{last_err}")
    return None


def fetch_by_src(sym, start, today):
    """按 config.json 的 src 分派行情适配器。"""
    src = sym.get("src") or "cnindex"
    if src == "csindex":
        return fetch_csindex(sym["code"], start, today)
    if src == "sge":
        return fetch_sge(sym["code"], start, today)
    return fetch_cnindex(sym["code"], start, today)


def tencent_symbol(code):
    """国证纯代码 → 腾讯实时符号(需 sh/sz 前缀)。"""
    c = str(code)
    if c[:2] in ("sh", "sz", "hk", "us", "uk"):
        return c
    if c.startswith("399"):                 # 深证/国证指数
        return "sz" + c
    if c.startswith("000"):                 # 上证指数
        return "sh" + c
    if c[:2] in ("00", "15", "16", "30"):  # 深市股票/基金
        return "sz" + c
    return "sh" + c


def fetch_tencent_today(code, max_date):
    """腾讯实时补一根「最新交易日」K线: 返回 (date, open, high, low, close) 或 None。
    取实时接口给出的最新交易日(收盘后为确定值), 只要不晚于 max_date 且 high >= low > 0;
    调用方再用 bar[0] > 日线最后一天 过滤, 所以跨零点/非交易日运行、境外昨夜收盘、
    停牌旧数据都不会被误补。"""
    sym = tencent_symbol(code)
    if not sym:
        return None
    try:
        req = urllib.request.Request(
            TENCENT_RT + sym,
            headers={"User-Agent": UA, "Referer": "https://gu.qq.com/"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            text = resp.read().decode("gbk", "ignore")
        for line in text.strip().split(";"):
            if "~" not in line:
                continue
            f = line.split("~")
            if len(f) < 35:
                continue
            raw = f[30].strip()
            if len(raw) >= 8 and raw[:8].isdigit():        # 20261103161418
                d = f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
            else:                                          # 2026/11/03 15:57:33
                m = re.match(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", raw)
                d = (f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
                     if m else "")
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", d) or d > max_date:
                return None

            def to_f(x):
                try:
                    return float(x)
                except (TypeError, ValueError):
                    return 0.0

            o, h, lo, c = to_f(f[5]), to_f(f[33]), to_f(f[34]), to_f(f[3])
            if h >= lo > 0 and c > 0:
                return (d, o, h, lo, c)
    except Exception as e:                  # noqa: BLE001
        print(f"[WARN] 腾讯实时补当日失败：{type(e).__name__}: {str(e)[:60]}")
    return None


def read_csv(path):
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines()[1:]:
        parts = line.split(",")
        if len(parts) < 5:
            continue
        try:
            rows.append((parts[0], float(parts[1]), float(parts[2]),
                         float(parts[3]), float(parts[4])))
        except ValueError:
            continue
    rows.sort(key=lambda x: x[0])
    return rows


def write_csv(path, rows):
    lines = ["date,open,high,low,close"]
    for d, o, h, lo, c in rows:
        lines.append(f"{d},{o:.4f},{h:.4f},{lo:.4f},{c:.4f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_quote(sym, today):
    """增量更新行情。返回 (rows, stale) —— stale=True 表示本次抓取失败、沿用旧数据。"""
    path = DATA_DIR / f"kline_{sym['id']}.csv"
    old = read_csv(path)
    start = sym["start"]
    if old:
        start = (dt.date.fromisoformat(old[-1][0]) - dt.timedelta(days=30)).isoformat()
    fresh = fetch_by_src(sym, start, today)
    if fresh:
        merged = {d: (o, h, lo, c) for d, o, h, lo, c in old}
        for d, o, h, lo, c in fresh:
            merged[d] = (o, h, lo, c)
        rows = sorted((d, *v) for d, v in merged.items())
        write_csv(path, rows)
        stale = False
    elif old:
        print(f"[WARN] {sym['name']} 抓取失败，沿用 CSV 数据（截至 {old[-1][0]}）")
        rows, stale = old, True
    else:
        return [], False
    # 仅国证官网 T+1 需补当日: 中证官网/上金所当日收盘后即有官方日线, 不做混源
    if (sym.get("src") or "cnindex") == "cnindex" and rows and rows[-1][0] < today:
        bar = fetch_tencent_today(sym["code"], today)
        if bar and bar[0] > rows[-1][0]:
            print(f"[INFO] {sym['name']} 日线截至 {rows[-1][0]}，"
                  f"补腾讯实时当日K线 {bar[0]}（收盘 {bar[4]}）")
            rows = sorted(rows + [bar])
            if not stale:
                write_csv(path, rows)   # 落盘快照; 次日国证真实值自动覆盖
    return rows, stale


# ---------------------------------------------------------------------------
# 标注与校验
# ---------------------------------------------------------------------------
def episode_marks(eps, code, date_set):
    """最高/最低标注：历史周期标最高+最低；监控中周期只标最高。"""
    marks, skipped = [], []
    for e in eps:
        if norm_code(e.get("code")) != code:
            continue
        pd_, pv = e.get("peak_date"), e.get("peak")
        if pv and pd_:
            if pd_ in date_set:
                marks.append({"date": pd_, "value": float(pv), "pos": "top",
                              "text": f"{pd_[:4]}年 最高 {fmt(pv)}"})
            else:
                skipped.append(f"周期 {e.get('yr')} 顶点日期 {pd_} 不在行情内")
        if e.get("role") == "monitor":
            continue                              # 监控中只标最高
        ld, lv = e.get("low_date"), e.get("low")
        if lv and ld:
            if ld in date_set:
                dd = (float(lv) / float(pv) - 1.0) * 100.0 if pv else None
                marks.append({"date": ld, "value": float(lv), "pos": "bottom",
                              "text": f"{ld[:4]}年 最低 {fmt(lv)}",
                              "dd": f"{dd:.1f}%" if dd is not None else None})
            else:
                skipped.append(f"周期 {e.get('yr')} 低点日期 {ld} 不在行情内")
    marks.sort(key=lambda m: m["date"])
    return marks, skipped


def build_symbol(sym, rows, conf, eps, stale, trades_doc, changed_flag):
    dates = [r[0] for r in rows]
    closes = [r[4] for r in rows]
    date_set, close_map = set(dates), dict(zip(dates, closes))

    levels = []
    default_style = {"color": "#a371f7", "style": "dashed",
                     "band": "rgba(163,113,247,0.08)"}
    for l in (conf.get("levels") or []):
        st = LEVEL_STYLE.get(l.get("kind"), default_style)
        v2 = l.get("value2")
        levels.append({
            "kind": l.get("kind", ""),
            "label": l.get("label") or l.get("kind") or "点位",
            "value": float(l["value"]),
            "value2": float(v2) if v2 is not None else None,
            "color": l.get("color") or st["color"],
            "style": l.get("style") or st["style"],
            "band": l.get("band") or st["band"],
            "from": l.get("from"),
            "to": l.get("to"),
        })

    warnings = list(stale and [f"行情抓取失败，当前沿用 CSV 数据（截至 {rows[-1][0]}）"] or [])

    # 最高/最低标注
    marks, skipped = episode_marks(eps, sym["code"], date_set)
    warnings.extend(skipped)

    # 买卖点校验
    pts = []
    trades = conf.get("trades") or []
    for t in trades:
        d = str(t.get("date", ""))[:10]
        prod = t.get("product") or ""
        kind = "买" if t.get("type") == "buy" else ("卖" if t.get("type") == "sell" else "?")
        if d not in date_set:
            warnings.append(f"买卖点 {d}（{prod} {kind}）不是交易日/无行情，已跳过")
            continue
        mkt = close_map[d]
        rec = t.get("point")
        # 记录点数按当日收盘四舍五入取整，与精确收盘的小数尾差属预期，不再提示"点位不一致"
        if rec is None:
            t["point"] = round(mkt, 4)
            changed_flag["v"] = True
        else:
            try:
                float(rec)
            except (TypeError, ValueError):
                t["point"] = round(mkt, 4)
                changed_flag["v"] = True
        try:
            qty = int(t.get("qty") or 1)
        except (TypeError, ValueError):
            qty = 1
        pts.append({"date": d, "point": round(mkt, 4), "type": t.get("type"),
                    "product": prod, "note": t.get("note") or "",
                    "qty": qty, "rec": rec})

    # 绿色方块：最新收盘距「主位」(第一条 support) 的幅度；标签用该位自己的名称
    box = None
    sup_lv = next((l for l in levels if l["kind"] == "support"),
                  levels[0] if levels else None)
    if sup_lv and closes:
        sup = sup_lv["value"]
        last_d, last_c = dates[-1], closes[-1]
        pct = (last_c - sup) / last_c * 100.0
        box = {"date": last_d, "value": sup, "text": f"{pct:.1f}%",
               "close": round(last_c, 4), "support": sup,
               "label": sup_lv["label"], "color": sup_lv["color"]}

    return {
        "id": sym["id"], "name": sym["name"],
        "dates": dates, "closes": [round(c, 4) for c in closes],
        "levels": levels, "marks": marks, "trades": pts, "box": box,
        "warnings": warnings,
        "updated": rows[-1][0],
    }


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------
HTML = """<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>买卖点 · __TODAY__</title>
__ECHARTS_JS__
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{background:#ffffff;color:#24292f;font-family:'SF Mono',Consolas,'Microsoft YaHei',monospace}
.wrap{display:flex;height:100vh}
.side{width:132px;flex:0 0 132px;border-right:1px solid #d0d7de;padding:10px 8px;overflow-y:auto}
.side .t{color:#57606a;font-size:11px;margin:4px 0 8px 4px}
.side button{display:block;width:100%;text-align:left;background:#fff;color:#24292f;
  border:1px solid #d0d7de;border-radius:6px;padding:7px 9px;margin-bottom:5px;
  font-size:12px;cursor:pointer;font-family:inherit}
.side button:hover{border-color:#1f6feb;color:#0969da}
.side button.on{background:#1f6feb;color:#fff;border-color:#1f6feb}
.side .divider{height:1px;background:#d0d7de;margin:12px 4px 8px}
.main{flex:1;display:flex;flex-direction:column;min-width:0}
#chart{flex:1;width:100%}
.meta{color:#57606a;font-size:11px;padding:6px 14px;border-top:1px solid #d0d7de}
.warn{color:#cf222e;font-size:11px;padding:4px 14px;background:#fff5f5;
  border-top:1px solid #ffcecb;line-height:1.7}
</style></head><body>
<div class="wrap">
  <div class="side">
    <div class="t">显示</div>
    <button id="toggleTrades" class="on" onclick="toggleTrades()">买卖点：开</button>
    <button id="cycleFilter" onclick="cycleFilter()" title="点击切换：全部→长线→波段">类型：全部</button>
    <div class="divider"></div>
    <div class="t">品种</div><div id="symlist"></div>
  </div>
  <div class="main">
    <div id="chart"></div>
    <div id="warn" class="warn" style="display:none"></div>
    <div class="meta" id="meta"></div>
  </div>
</div>
<script>
var DATA = __DATA__;
var ids = Object.keys(DATA);
var chart = echarts.init(document.getElementById('chart'));
var cur = ids[0];
var showTrades = true;               // 买卖点显示开关（跨品种保持）
var filterMode = 'all';              // 类型筛选: all / 长线 / 波段（跨品种保持）
var ptsCache = {};                   // 每个品种的买卖点数据，供切换时复用
// 按当前筛选模式返回可见点
function visiblePts(){
  var all = ptsCache[cur] || [];
  if (filterMode === 'all') return all;
  return all.filter(function(p){ return p.note === filterMode; });
}
// 把当前可见点写回图表（买卖点开关 + 类型筛选共用）
function applyTrades(){
  var s = chart.getOption().series || [];
  for (var i = 0; i < s.length; i++){
    if (s[i].id === 'trades'){
      chart.setOption({series:[{id:'trades', data: showTrades ? visiblePts() : []}]});
      break;
    }
  }
}
function toggleTrades(){
  showTrades = !showTrades;
  var b = document.getElementById('toggleTrades');
  b.textContent = '买卖点：' + (showTrades ? '开' : '关');
  b.className = showTrades ? 'on' : '';
  applyTrades();
}
function cycleFilter(){
  filterMode = filterMode === 'all' ? '长线' : (filterMode === '长线' ? '波段' : 'all');
  var label = filterMode === 'all' ? '全部' : filterMode;
  var b = document.getElementById('cycleFilter');
  b.textContent = '类型：' + label;
  b.className = filterMode === 'all' ? '' : 'on';
  applyTrades();
}
var GR = 176;                 // 绘图区右侧留白带宽度：各点位标签/绿色幅度框放这里，不压行情
// 标签文字比虚线深一档，浅紫在白底上对比度不足
function labelInk(c){
  return c === '#a371f7' ? '#8250df' : (c === '#e3852b' ? '#bf5b00' : c);
}

function render(id){
  cur = id;
  var d = DATA[id], marks = [];
  (d.marks || []).forEach(function(m){
    marks.push({coord:[m.date, m.value], symbol:'circle', symbolSize:7,
      itemStyle:{color: m.pos === 'top' ? '#d73a49' : '#0969da'},
      label:{formatter:m.text, position:m.pos, color:'#24292f',
             fontSize:11, fontWeight:'bold'}});
    if (m.dd){                // 历史轮：蓝框挪到最低点文字的左边、与文字同一行
      // 圆点 label 在 bottom(text 中心约 +15px)，蓝框下移对齐该行并再往左让开文字宽度
      marks.push({coord:[m.date, m.value], symbol:'rect',
        symbolSize:[52,20], symbolOffset:[-76,15],
        itemStyle:{color:'#0969da'},
        label:{formatter:m.dd, position:'inside', color:'#fff',
               fontSize:11, fontWeight:'bold'}});
    }
  });
  var ml = {silent:true, symbol:'none', data:[]};
  var ma = {silent:true, data:[]};
  (d.levels || []).forEach(function(l){
    ml.data.push({yAxis:l.value,
      lineStyle:{color:l.color, type:l.style, width:2},
      label:{show:false}});  // 点位文字统一画到右侧留白带（updateBand）
    if (l.value2 != null && l.value2 !== l.value){
      ml.data.push({yAxis:l.value2,
        lineStyle:{color:l.color, type:'dotted', width:1.4},
        label:{show:false}});
      ma.data.push([{yAxis:Math.min(l.value, l.value2), itemStyle:{color:l.band}},
                    {yAxis:Math.max(l.value, l.value2)}]);
    }
  });
  var pts = (d.trades || []).map(function(t){
    var q = t.qty || 1;
    return {value:[t.date, t.point], symbolSize:(q > 1 ? 17 : 9),
      itemStyle:{color: t.type === 'buy' ? '#f64a7e' : '#67fbcb',
                 borderColor:(q > 1 ? '#a3124a' : '#fff'), borderWidth:(q > 1 ? 2 : 1)},
      product:t.product, note:t.note, qty:q, tdate:t.date, tpoint:t.point,
      kind:(t.type === 'buy' ? '买' : '卖')};
  });
  ptsCache[id] = pts;
  var prevYear = {};
  var opt = {
    backgroundColor:'#ffffff',
    title:{text:d.name + ' · 买卖点', left:'center', top:8,
           textStyle:{fontSize:15, color:'#24292f'}},
    grid:{left:68, right:GR, top:48, bottom:46},
    tooltip:{trigger:'axis', axisPointer:{type:'cross'}},
    xAxis:{type:'category', data:d.dates, boundaryGap:false,
      axisLine:{lineStyle:{color:'#8c959f'}},
      axisTick:{show:false},
      axisLabel:{color:'#57606a', fontSize:10,
        interval:function(i, v){
          if (i === 0) { prevYear = {}; return true; }
          var y = String(v).slice(0,4);
          if (prevYear[y]) return false;
          prevYear[y] = 1; return true;
        },
        formatter:function(v){ return String(v).slice(0,4); }},
      splitLine:{show:false}},
    yAxis:{type:'value', scale:true,
      axisLine:{lineStyle:{color:'#8c959f'}},
      axisLabel:{color:'#57606a', fontSize:10},
      splitLine:{lineStyle:{color:'#eaeef2'}}},
    dataZoom:[{type:'inside'}],
    series:[
      {name:'收盘', type:'line', data:d.closes, showSymbol:false,
       lineStyle:{width:1.1, color:'#1f6feb'},
       markLine:ml, markArea:ma, markPoint:{data:marks}},
      {id:'trades', name:'买卖点', type:'scatter',
       data: showTrades ? (filterMode === 'all' ? pts : pts.filter(function(p){return p.note === filterMode;})) : [],
       symbolSize:9, z:5,
       itemStyle:{borderColor:'#fff', borderWidth:1},
       tooltip:{trigger:'item', formatter:function(p){
         var t = p.data;
         var s = t.tdate + ' ' + t.kind + ' @ ' + t.tpoint;
         if (t.product) s += '<br/>产品：' + t.product;
         if (t.note) s += '<br/>备注：' + t.note;
         if (t.qty && t.qty > 1) s += '<br/>份数：' + t.qty;
         return s;
       }}}
    ]
  };
  chart.setOption(opt, true);
  updateBand();                         // 右侧留白带：绿色框 + 支撑位文字（按 y 轴换算像素）
  var w = document.getElementById('warn');
  if (d.warnings && d.warnings.length){
    w.style.display='block';
    w.innerHTML = '⚠ ' + d.warnings.join('<br/>⚠ ');
  } else { w.style.display='none'; }
  document.getElementById('meta').textContent =
    '数据日期 ' + d.updated + '　|　' + d.dates.length + ' 个交易日' +
    (d.box ? '　|　最新收盘 ' + d.box.close + '，距 ' + d.box.label +
             ' 的幅度 ' + d.box.text : '') + '　|　滚轮可缩放';
}

// 右侧留白带：每条点位线在右端标自己的名称(按 y 排序、相邻自动错开)，
// 主位额外把绿色幅度框叠在其标签正上方。全部在绘图区外，不压行情；
// 缩放/窗口变化时按 y 轴重新换算像素。不可见的线也 push 空元素，避免旧图元残留。
function updateBand(){
  var d = DATA[cur];
  var x = chart.getWidth() - GR + 6;
  var yTop = 48, yBot = chart.getHeight() - 46;
  var els = [], items = [];
  (d.levels || []).forEach(function(l, i){
    var py = chart.convertToPixel({yAxisIndex:0}, l.value);
    var visible = (py != null && !isNaN(py) && py >= yTop - 10 && py <= yBot + 10);
    items.push({i:i, py: visible ? py : yTop, label: visible ? l.label : '',
                color:l.color, visible:visible,
                main: !!(d.box && d.box.value === l.value)});
  });
  items.sort(function(a, b){ return a.py - b.py; });
  var lastTop = -999, mainTop = null;
  items.forEach(function(it){
    if (!it.visible){
      els.push({id:'lv' + it.i, type:'text', left:x, top:yTop, silent:true,
        style:{text:'', fill:it.color, font:'10px sans-serif'}});
      return;
    }
    var top = Math.max(it.py - 6, lastTop + 17);
    if (it.main) top = Math.max(top, lastTop + 40);   // 主位上方留 26px 给绿框
    top = Math.min(top, yBot - 12);
    lastTop = top;
    if (it.main) mainTop = top;
    els.push({id:'lv' + it.i, type:'text', left:x, top:top, silent:true,
      style:{text:it.label, fill:labelInk(it.color),
             font:'bold 10px Consolas,"Microsoft YaHei",monospace'}});
  });
  if (d.box && mainTop != null){
    var boxTop = Math.max(yTop + 2, mainTop - 26);
    els.push({id:'boxrect', type:'rect', left:x, top:boxTop, silent:true,
      shape:{width:60, height:22, r:3}, style:{fill:'#2da44e'}});
    els.push({id:'boxtxt', type:'text', left:x + 8, top:boxTop + 3, silent:true,
      style:{text:d.box.text, fill:'#fff', font:'bold 12px Consolas,monospace'}});
  } else {
    els.push({id:'boxrect', type:'rect', left:x, top:yTop, silent:true,
      shape:{width:0, height:0}, style:{fill:'transparent'}});
    els.push({id:'boxtxt', type:'text', left:x, top:yTop, silent:true,
      style:{text:'', fill:'transparent', font:'10px sans-serif'}});
  }
  chart.setOption({graphic:els});
}

var box = document.getElementById('symlist');
ids.forEach(function(id){
  var b = document.createElement('button');
  b.textContent = DATA[id].name;
  b.onclick = function(){
    cur = id;
    Array.prototype.forEach.call(box.children, function(x){ x.className=''; });
    b.className = 'on';
    render(id);
  };
  if (id === cur) b.className = 'on';
  box.appendChild(b);
});
render(cur);
chart.on('datazoom', updateBand);
window.addEventListener('resize', function(){ chart.resize(); updateBand(); });
</script></body></html>"""


VENDOR_JS = ROOT / "common" / "vendor" / "echarts.min.js"
CDN_FALLBACK = (
    '<script src="https://cdn.staticfile.org/echarts/5.5.0/echarts.min.js"></script>'
    '<script>if (typeof echarts === "undefined") {'
    'document.write(\'<script src="https://cdn.jsdelivr.net/npm/echarts@5.5.0/'
    'dist/echarts.min.js"><\\/script>\');}</script>'
)


def echarts_js():
    """优先内联 common/vendor 的 ECharts（页面零外链，与六值页一致）。"""
    if VENDOR_JS.exists():
        js = VENDOR_JS.read_text(encoding="utf-8")
        return "<script>" + js.replace("</script", "<\\/script") + "</script>"
    return CDN_FALLBACK


def main():
    # 本地跨零点验证/补跑时可显式指定日期；Actions 默认按运行日(UTC)取当日
    today = os.environ.get("TRADES_TODAY") or dt.date.today().isoformat()
    cfg = load_json(BASE / "config.json")
    doc = load_json(BASE / "trades.json")
    eps = load_json(EPISODES_FILE)["episodes"]

    changed_flag = {"v": False}
    data, errors = {}, []
    for sym in cfg["symbols"]:
        rows, stale = load_quote(sym, today)
        if not rows:
            errors.append(f"{sym['name']} 无行情数据（首次抓取失败且无 CSV 缓存）")
            continue
        conf = doc.setdefault("symbols", {}).setdefault(sym["id"], {})
        data[sym["id"]] = build_symbol(sym, rows, conf, eps, stale, doc, changed_flag)

    if changed_flag["v"]:
        save_json(BASE / "trades.json", doc)
        print("已回填 point 并写回 trades.json")

    html = (HTML.replace("__DATA__", json.dumps(data, ensure_ascii=False))
                .replace("__ECHARTS_JS__", echarts_js())
                .replace("__TODAY__", today))
    out = BASE / "dashboard.html"
    out.write_text(html, encoding="utf-8")

    for sid, d in data.items():
        print(f"[{d['name']}] {len(d['dates'])} 个交易日，截至 {d['updated']}，"
              f"标注 {len(d['marks'])} 个，买卖点 {len(d['trades'])} 个"
              + (f"，方块 {d['box']['text']}" if d["box"] else ""))
    for d in data.values():
        for w in d.get("warnings", []):
            print(f"  ⚠ [{d['name']}]", w)
    for e in errors:
        print("  [ERROR]", e)
    print(f"已生成: {out}")


if __name__ == "__main__":
    main()
