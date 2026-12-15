#!/usr/bin/env python3
"""全收益指数对比页: 计算指标 + 渲染深色四区块页面。

输入 fullreturn/data/{code}.csv(date,close), 输出 fullreturn/dashboard.html。
计算: 归一化(基日1000) / 累计涨幅 / CAGR / 历史最高点(日期) / 经典最大回撤, 按 CAGR 降序。
"""
import json
import datetime as dt
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONF = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
IDX = CONF["indices"]
DATA = BASE / "data"
OUT = BASE / "dashboard.html"


def load(code):
    out = {}
    p = DATA / f"{code}.csv"
    if not p.exists():
        return out
    for line in p.read_text(encoding="utf-8").strip().split("\n"):
        if not line or line.startswith("date"):
            continue
        try:
            d, c = line.split(",")[:2]
            out[d] = float(c)
        except (ValueError, IndexError):
            continue
    return out


def metrics(series):
    """series: {date: close}，基日=1000。返回该指数指标。"""
    dates = sorted(series)
    if len(dates) < 2:
        return None
    base = series[dates[0]]           # 基日点位(通常=1000)
    last = series[dates[-1]]
    cum = (last / base - 1) * 100
    years = (dt.date.fromisoformat(dates[-1]) - dt.date.fromisoformat(dates[0])).days / 365.25
    cagr = ((last / base) ** (1 / years) - 1) * 100 if years > 0 else 0
    peak, mdd, pk_at, tr_at = -1, 0.0, dates[0], dates[0]
    high, high_at = -1, dates[0]
    for d in dates:
        v = series[d]
        if v > high:
            high, high_at = v, d
        if v > peak:
            peak, pk_at = v, d
        dd = (v / peak - 1) * 100
        if dd < mdd:
            mdd, tr_at = dd, pk_at
    return {
        "start": dates[0], "end": dates[-1], "years": round(years, 2),
        "last": round(last, 2), "cum": round(cum, 2), "cagr": round(cagr, 2),
        "high": round(high, 2), "high_at": high_at, "mdd": round(mdd, 2),
        "mdd_peak_at": pk_at, "mdd_trough_at": tr_at,
    }


def build():
    series, meta = {}, {}
    for spec in IDX:
        code = spec["code"]
        s = load(code)
        if not s:
            print(f"[WARN] {spec['name']}({code}) 无数据, 跳过")
            continue
        series[code] = s
        m = metrics(s)
        if m:
            m.update({"code": code, "name": spec["name"], "color": spec["color"]})
            meta[code] = m
    # 主图: 日期并集, 各指数按序列填值(缺失=null)
    dates = sorted({d for s in series.values() for d in s})
    lines = {}
    for code, s in series.items():
        lines[code] = [s.get(d) for d in dates]   # null 让 ECharts 断开, 不虚假连线
    # 按 CAGR 降序排名
    ranked = sorted(meta.values(), key=lambda x: -x["cagr"])
    for i, m in enumerate(ranked, 1):
        m["rank"] = i
    payload = {
        "dates": dates,
        "lines": lines,
        "order": [m["code"] for m in ranked],
        "ranked": ranked,              # 按 CAGR 降序, 条形图与表格共用
        "meta": meta,
        "spec": {s["code"]: {"name": s["name"], "color": s["color"],
                             "base": s["base"]} for s in IDX},
    }
    render(payload, ranked)


def render(payload, ranked):
    js = ('<script src="echarts.min.js"></script>'
          '<script>if(typeof echarts==="undefined"){document.write('
          '\'<script src="https://cdn.staticfile.org/echarts/5.5.0/echarts.min.js">'
          '<\\/script>\');}</script>'
          '<script>if(typeof echarts==="undefined"){document.write('
          '\'<script src="https://cdn.jsdelivr.net/npm/echarts@5.5.0/dist/echarts.min.js">'
          '<\\/script>\');}</script>')
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    # 明细表行(按 CAGR 降序)
    rows = []
    for m in ranked:
        cum_cls = "up" if m["cum"] >= 0 else "down"
        cagr_cls = "up" if m["cagr"] >= 0 else "down"
        mdd_cls = "down" if m["mdd"] < 0 else ""
        rows.append(
            f'<tr><td class="rk">#{m["rank"]}</td>'
            f'<td><span class="dot" style="background:{m["color"]}"></span>{m["name"]}</td>'
            f'<td class="mono">{m["code"]}</td>'
            f'<td class="mono">{m["start"]}</td>'
            f'<td class="mono">{m["years"]:.2f}</td>'
            f'<td class="mono">{m["last"]:,.2f}</td>'
            f'<td class="mono {cum_cls}">+{m["cum"]:.2f}%</td>'
            f'<td class="mono {cagr_cls}">+{m["cagr"]:.2f}%</td>'
            f'<td class="mono">{m["high"]:,.2f}<small> ({m["high_at"][:7]})</small></td>'
            f'<td class="mono {mdd_cls}">{m["mdd"]:.2f}%</td></tr>')
    table_rows = "\n".join(rows)
    last_date = max((m["end"] for m in ranked), default="")
    n = len(ranked)

    html = f"""<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>全收益指数对比</title>
<style>
*{{margin:0;padding:0;box-sizing:border-box}}
body{{background:#0d1117;color:#c9d1d9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;padding:14px;font-size:13px}}
h1{{font-size:16px;color:#e6edf3;margin-bottom:4px}}
.note{{color:#8b949e;font-size:11px;margin-bottom:12px;line-height:1.5}}
.panel{{background:#161b22;border:1px solid #30363d;border-radius:8px;padding:12px;margin-bottom:12px}}
.ptitle{{font-size:13px;font-weight:bold;color:#e6edf3;margin-bottom:2px}}
.psub{{font-size:11px;color:#8b949e;margin-bottom:8px}}
#main{{width:100%;height:420px}}
.row2{{display:flex;gap:12px;flex-wrap:wrap}}
.row2>.panel{{flex:1 1 44%;min-width:300px}}
.bar{{width:100%;height:{max(260, n*30)}px}}
table{{width:100%;border-collapse:collapse;font-size:12px}}
th,td{{padding:7px 8px;text-align:right;border-bottom:1px solid #21262d;white-space:nowrap}}
th{{color:#8b949e;font-weight:600;position:sticky;top:0;background:#161b22}}
td:nth-child(2){{text-align:left}}
.rk{{color:#8b949e}}
.mono{{font-variant-numeric:tabular-nums}}
.dot{{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px}}
.up{{color:#f85149}}
.down{{color:#3fb950}}
small{{color:#6e7681}}
</style></head><body>
<h1>📈 全收益指数对比 · 各自基日（1000 点 = 0%）以来累计涨幅历史走势</h1>
<div class="note">数据截至 {last_date} · 全收益指数含分红再投资，反映长期真实回报 · 各指数按各自基日归一到 1000 点后对比 · 可拖动下方滑块缩放</div>

<div class="panel">
  <div class="ptitle">累计涨幅历史走势</div>
  <div class="psub">纵轴为相对基日的涨幅（%）；各指数起点为其基日，成立晚的指数在早期无数据（曲线断开）</div>
  <div id="main"></div>
</div>

<div class="row2">
  <div class="panel">
    <div class="ptitle">成立以来年化收益率排名（CAGR %）</div>
    <div class="psub">按时间长度折算的年化复利收益，衡量长期盈利能力</div>
    <div class="bar" id="bar_cagr"></div>
  </div>
  <div class="panel">
    <div class="ptitle">自基日（1000 点）以来累计涨幅（%）</div>
    <div class="psub">各指数从基日到最新的累计涨幅，展示时间与复利效应</div>
    <div class="bar" id="bar_cum"></div>
  </div>
</div>

<div class="panel">
  <div class="ptitle">全收益指数核心复利指标明细（按年化收益率排序）</div>
  <div class="psub">历史最高点 = 区间最大点位及日期；历史最大回撤 = 从局部峰值到其后谷底的最大跌幅</div>
  <div style="overflow-x:auto"><table>
  <thead><tr><th>排名</th><th>指数全称</th><th>全收益代码</th><th>基日</th><th>运行年数</th>
  <th>最新点位</th><th>累计涨幅</th><th>年化收益率</th><th>历史最高点（日期）</th><th>历史最大回撤</th></tr></thead>
  <tbody>{table_rows}</tbody></table></div>
</div>

{js}
<script>
var DATA = {data};
var P = DATA.meta, ORDER = DATA.order, SPEC = DATA.spec;
var MAIN = echarts.init(document.getElementById('main'), 'dark');
// 主图: 纵轴=归一点位(1000=基日), 用 formatter 显示为涨幅%
var mainSeries = ORDER.map(function(code){{
  var m = P[code];
  return {{name:m.name, type:'line', data:DATA.lines[code], showSymbol:false,
    smooth:true, connectNulls:false, lineStyle:{{width:1.8,color:m.color}},
    itemStyle:{{color:m.color}}, z:3}};
}});
MAIN.setOption({{
  backgroundColor:'transparent',
  animation:false,
  tooltip:{{trigger:'axis', valueFormatter:function(v){{return v==null?'-':((v/1000-1)*100).toFixed(2)+'%'}}}},
  legend:{{type:'scroll', top:0, textStyle:{{color:'#8b949e',fontSize:10}}, data:ORDER.map(function(c){{return P[c].name}})}},
  grid:{{left:58,right:20,top:34,bottom:70}},
  xAxis:{{type:'category', data:DATA.dates, axisLabel:{{color:'#8b949e',fontSize:9}}}},
  yAxis:{{type:'value', scale:true, axisLabel:{{color:'#8b949e',fontSize:9,
    formatter:function(v){{return ((v/1000-1)*100).toFixed(0)+'%'}}}},
    splitLine:{{lineStyle:{{color:'#21262d'}}}}}},
  dataZoom:[{{type:'inside'}},{{type:'slider',bottom:8,height:18,
    borderColor:'#30363d',fillerColor:'rgba(88,166,255,.15)',textStyle:{{color:'#8b949e'}}}}],
  series:mainSeries
}}, true);

function barOpt(list, field, colorFn){{
  var asc = list.slice().reverse();
  return {{
    backgroundColor:'transparent', animation:false,
    grid:{{left:110,right:56,top:6,bottom:6}},
    xAxis:{{type:'value',axisLabel:{{color:'#8b949e',fontSize:9,formatter:'{{value}}%'}},
      splitLine:{{lineStyle:{{color:'#21262d'}}}}}},
    yAxis:{{type:'category',data:asc.map(function(m){{return m.name}}),
      axisLabel:{{color:'#8b949e',fontSize:10}}}},
    tooltip:{{trigger:'axis',axisPointer:{{type:'shadow'}},
      formatter:function(p){{var m=asc[p[0].dataIndex];return m.name+'<br/>'+p[0].marker+' +'+m[field].toFixed(2)+'%'}}}},
    series:[{{type:'bar',data:asc.map(function(m){{return {{value:m[field],itemStyle:{{color:colorFn(m)}}}}}}),
      barWidth:'62%',label:{{show:true,position:'right',color:'#c9d1d9',fontSize:10,
        formatter:function(p){{return '+' + p.value.toFixed(2) + '%'}}}}}}]
  }};
}}
var RANKED = DATA.ranked;
var barCagr = echarts.init(document.getElementById('bar_cagr'),'dark');
barCagr.setOption(barOpt(RANKED,'cagr',function(m){{return m.color}}),true);
var barCum = echarts.init(document.getElementById('bar_cum'),'dark');
barCum.setOption(barOpt(RANKED,'cum',function(m){{return '#58a6ff'}}),true);
window.addEventListener('resize',function(){{MAIN.resize();barCagr.resize();barCum.resize()}});
</script></body></html>"""
    OUT.write_text(html, encoding="utf-8")
    print(f"已生成: {OUT}（{len(html)} 字符）")


if __name__ == "__main__":
    build()
