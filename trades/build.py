# -*- coding: utf-8 -*-
"""买卖点图表模块（trades）。

流程
------------------------------------------------------------------
1. 行情: 按 config.json 的 src 指定数据源(配置驱动)。默认 eastmoney 纯官方日线
   (东财当日收盘后即含当日 OHLC, 不再用腾讯实时补当日); 源链与 secid 映射统一读
   common/sources.json。增量抓取存 data/kline_<id>.csv —— 每天只补最近一段,
   不全量重抓; CSV 增量追加, git diff 只有新增行。东财失败时回退国证官网。
2. 买卖点: 只维护 product/type/date(/amount/note); point 可留空, 由程序按当日收盘回填。
   date 必须命中交易日, 否则报错并不画点（不静默取邻近交易日）。
   已填 point 与行情不一致时, 以行情收盘画图并在页面提示。
3. 距支撑位跌幅: (最新收盘 - 支撑位) ÷ 最新收盘 × 100%, 保留 1 位小数,
   显示在绘图区右侧留白带的绿色方块内(不压行情)。
4. 页面: 浅色主题 ECharts —— 收盘折线 + 买卖圆点(红买/绿卖) + 支撑位紫色虚线贯穿
   + 最高/最低标注(取自 common/episodes.json) + 历史轮回撤幅度蓝色框(最低点左侧)
   + 右侧留白带内的绿色方块与支撑位文字。
"""
import datetime as dt
import json
import urllib.parse
import urllib.request
from pathlib import Path

BASE = Path(__file__).parent
ROOT = BASE.parent
DATA_DIR = BASE / "data"
DATA_DIR.mkdir(exist_ok=True)
EPISODES_FILE = ROOT / "common" / "episodes.json"
SOURCES_FILE = ROOT / "common" / "sources.json"

CNI_API = "http://hq.cnindex.com.cn/market/market/getIndexDailyDataWithDataFormat"
EM_API = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "Chrome/120.0 Safari/537.36")


def em_secid(code):
    """东财 secid(配置驱动): 优先查 sources.json 的 secids 显式表, 未命中按
    prefix_rules 由规范 code 的市场前缀推导; 都不匹配返回 None。
    code 可能是纯数字(如 399606, trades/config.json 用法)或规范码(如 sz399606)。"""
    try:
        cfg = json.loads(SOURCES_FILE.read_text(encoding="utf-8")).get("eastmoney", {})
    except Exception:
        return None
    for key in (code, "sz" + code if code.isdigit() else code):
        hit = cfg.get("secids", {}).get(key)
        if hit:
            return hit
        for rule in cfg.get("prefix_rules", []):
            p = rule.get("prefix") or ""
            if p and key.startswith(p) and len(key) > len(p):
                return f"{rule['market']}.{key[len(p):]}"
    return None

# 点位类型 → 默认样式（levels 里可显式覆盖）
LEVEL_STYLE = {
    "support":    {"color": "#a371f7", "style": "dashed"},   # 支撑位：紫色虚线
    "resistance": {"color": "#a371f7", "style": "dashed"},   # 压力位：紫色虚线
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


def fetch_eastmoney(code, start, end, retries=3):
    """东财 push2his 官方日线: 返回 [(date, open, high, low, close)] 升序, 失败返回 None。
    东财当日收盘后即含当日 OHLC(纯日线源), 不再需要腾讯实时补当日。
    接口字段 f51..f55 = 日期,开,收,高,低, 这里重排成 CSV 的 open,high,low,close 顺序。"""
    secid = em_secid(code)
    if not secid:
        print(f"[ERROR] {code} 无东财 secid 映射")
        return None
    params = urllib.parse.urlencode({
        "secid": secid, "fields1": "f1,f2,f3", "fields2": "f51,f52,f53,f54,f55",
        "klt": 101, "fqt": 0, "lmt": 1000000,
        "beg": start.replace("-", ""), "end": end.replace("-", "")})
    url = f"{EM_API}?{params}"
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8", "ignore"))
            kl = (payload.get("data") or {}).get("klines") or []
            out = []
            for line in kl:
                p = line.split(",")
                if len(p) < 5:
                    continue
                try:
                    # 日期, 开, 收, 高, 低 -> 日期, 开, 高, 低, 收
                    out.append((p[0], float(p[1]), float(p[3]),
                                float(p[4]), float(p[2])))
                except (TypeError, ValueError):
                    continue
            if not out:
                raise RuntimeError("接口返回空 K 线")
            out.sort(key=lambda x: x[0])
            return out
        except Exception as e:                  # noqa: BLE001
            last_err = e
            print(f"[RETRY] {code} 东财第 {attempt + 1} 次失败："
                  f"{type(e).__name__}: {str(e)[:80]}")
    print(f"[ERROR] {code} 东财行情抓取失败：{last_err}")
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
    """增量更新行情(配置驱动)。返回 (rows, stale) —— stale=True 表示抓取失败、沿用旧数据。
    src=eastmoney: 东财纯官方日线(当日收盘后即含当日 OHLC); 失败回退国证官网。
    src=cnindex: 国证官网。不再有腾讯实时补当日, 口径单一。"""
    path = DATA_DIR / f"kline_{sym['id']}.csv"
    old = read_csv(path)
    start = sym["start"]
    if old:
        start = (dt.date.fromisoformat(old[-1][0]) - dt.timedelta(days=30)).isoformat()

    src = sym.get("src", "eastmoney")
    if src == "eastmoney":
        fresh = fetch_eastmoney(sym["code"], start, today)
        if not fresh:
            print(f"[WARN] {sym['name']} 东财失败，回退国证官网")
            fresh = fetch_cnindex(sym["code"], start, today)
    else:
        fresh = fetch_cnindex(sym["code"], start, today)

    if fresh:
        merged = {d: (o, h, lo, c) for d, o, h, lo, c in old}
        for d, o, h, lo, c in fresh:
            merged[d] = (o, h, lo, c)
        rows = sorted((d, *v) for d, v in merged.items())
        write_csv(path, rows)
        return rows, False
    if old:
        print(f"[WARN] {sym['name']} 抓取失败，沿用 CSV 数据（截至 {old[-1][0]}）")
        return old, True
    return [], False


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


def support_value(levels):
    """取第一条 support（无则第一条 level）作为绿色方块的参照点位。"""
    for l in levels:
        if l.get("kind") == "support":
            return float(l["value"])
    return float(levels[0]["value"]) if levels else None


def build_symbol(sym, rows, conf, eps, stale, trades_doc, changed_flag):
    dates = [r[0] for r in rows]
    closes = [r[4] for r in rows]
    date_set, close_map = set(dates), dict(zip(dates, closes))

    levels = []
    for l in (conf.get("levels") or []):
        st = LEVEL_STYLE.get(l.get("kind"), {"color": "#a371f7", "style": "dashed"})
        levels.append({
            "kind": l.get("kind", ""),
            "label": l.get("label") or l.get("kind") or "点位",
            "value": float(l["value"]),
            "color": l.get("color") or st["color"],
            "style": l.get("style") or st["style"],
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
        if rec is None:
            t["point"] = round(mkt, 4)
            changed_flag["v"] = True
        else:
            try:
                if abs(float(rec) - mkt) > 0.01:
                    warnings.append(
                        f"买卖点 {d}（{prod}）记录点位 {fmt(rec)} 与行情收盘 {fmt(mkt)} 不一致，"
                        f"图上按行情 {fmt(mkt)} 绘制")
            except (TypeError, ValueError):
                t["point"] = round(mkt, 4)
                changed_flag["v"] = True
        pts.append({"date": d, "point": round(mkt, 4), "type": t.get("type"),
                    "product": prod, "note": t.get("note") or "",
                    "rec": rec})

    # 绿色方块：最新收盘距支撑位跌幅
    box = None
    sup = support_value(levels)
    if sup and closes:
        last_d, last_c = dates[-1], closes[-1]
        pct = (last_c - sup) / last_c * 100.0
        box = {"date": last_d, "value": sup, "text": f"{pct:.1f}%",
               "close": round(last_c, 4), "support": sup}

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
.main{flex:1;display:flex;flex-direction:column;min-width:0}
#chart{flex:1;width:100%}
.meta{color:#57606a;font-size:11px;padding:6px 14px;border-top:1px solid #d0d7de}
.warn{color:#cf222e;font-size:11px;padding:4px 14px;background:#fff5f5;
  border-top:1px solid #ffcecb;line-height:1.7}
</style></head><body>
<div class="wrap">
  <div class="side"><div class="t">品种</div><div id="symlist"></div></div>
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
var GR = 104;                 // 绘图区右侧留白带宽度：绿色框/支撑位文字放这里，不压行情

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
  (d.levels || []).forEach(function(l){
    ml.data.push({yAxis:l.value,
      lineStyle:{color:l.color, type:l.style, width:2},
      label:{show:false}});  // 支撑位文字改画到右侧留白带（updateBand）
  });
  var pts = (d.trades || []).map(function(t){
    return {value:[t.date, t.point],
      itemStyle:{color: t.type === 'buy' ? '#e5534b' : '#3fb950'},
      product:t.product, note:t.note, tdate:t.date, tpoint:t.point,
      kind:(t.type === 'buy' ? '买' : '卖')};
  });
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
       markLine:ml, markPoint:{data:marks}},
      {name:'买卖点', type:'scatter', data:pts, symbolSize:9, z:5,
       itemStyle:{borderColor:'#fff', borderWidth:1},
       tooltip:{trigger:'item', formatter:function(p){
         var t = p.data;
         var s = t.tdate + ' ' + t.kind + ' @ ' + t.tpoint;
         if (t.product) s += '<br/>产品：' + t.product;
         if (t.note) s += '<br/>备注：' + t.note;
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
    (d.box ? '　|　最新收盘 ' + d.box.close + '，距支撑位 ' + d.box.support +
             ' 的幅度 ' + d.box.text : '') + '　|　滚轮可缩放';
}

// 右侧留白带：紫色文字贴在紫色虚线右端(与线同高)，绿色幅度框叠在紫色文字正上方。
// 两者都在绘图区外，不压行情；graphic 用固定 id，缩放/窗口变化时按 y 轴重新换算像素。
function updateBand(){
  var d = DATA[cur];
  var x = chart.getWidth() - GR + 6;
  var yTop = 48, yBot = chart.getHeight() - 46;
  var sup = d.box ? d.box.value : ((d.levels && d.levels[0]) ? d.levels[0].value : null);
  var py = (sup == null) ? null : chart.convertToPixel({yAxisIndex:0}, sup);
  var els = [];
  if (py != null && !isNaN(py)){
    // 绿框最高点在 py-33，钳位保证绿框不越出绘图区顶部、文字不越出底部
    py = Math.max(yTop + 36, Math.min(yBot - 10, py));
    var txtTop = py - 7;                 // 紫色文字垂直居中于紫色虚线
    var boxTop = txtTop - 4 - 22;        // 绿框叠在紫色文字上方(间距 4px)
    els.push({id:'lvtxt', type:'text', left:x, top:txtTop, silent:true,
      style:{text:'支撑位 ' + sup, fill:'#a371f7',
             font:'bold 11px Consolas,"Microsoft YaHei",monospace'}});
    if (d.box){
      els.push({id:'boxrect', type:'rect', left:x, top:boxTop, silent:true,
        shape:{width:60, height:22, r:3}, style:{fill:'#2da44e'}});
      els.push({id:'boxtxt', type:'text', left:x + 8, top:boxTop + 3, silent:true,
        style:{text:d.box.text, fill:'#fff',
               font:'bold 12px Consolas,monospace'}});
    }
  }
  chart.setOption({graphic:els});   // 固定 id 合并；render 的 notMerge 已清空旧图元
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
    today = dt.date.today().isoformat()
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
    for w in data.get(list(data)[0], {}).get("warnings", []):
        print("  ⚠", w)
    for e in errors:
        print("  [ERROR]", e)
    print(f"已生成: {out}")


if __name__ == "__main__":
    main()
