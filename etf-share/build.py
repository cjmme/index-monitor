# -*- coding: utf-8 -*-
"""ETF 份额追踪 - 页面渲染层（零抓取，只读已落盘数据）。

数据源（只读）：
  - etf-share/config.json     : 6 类 × 5 只 ETF 配置
  - etf-share/data/shares/{code}.csv: 每日份额(份,整数)，由 fetch.py 抓取落盘
  - 腾讯实时行情             : 取 ETF 收盘价，用于"当日流入 = 份额变化×收盘价"

口径：
  - 卡片: 份额(亿份) = 最新份额/1e8；较昨日 = 最新−昨一日；涨跌% = 变化/昨日；
          当日流入(亿元) = 份额变化 × 收盘价 / 1e8
  - 总份额变化曲线: 5 只 ETF 份额(亿份) 按交易日叠加
  - 明细图(每只): 每周期份额变化量(柱状, 红增绿减) + 近10周期份额变化(面积)
  - 日/周/月粒度: 周=每周最后交易日份额, 月=每月最后交易日份额(各取一点连成线)
  - dataZoom: 底部滑块 + 滚轮缩放, 同板块图表联动; 默认显示近 N 周期
"""
import csv
import datetime as dt
import json
import re
import urllib.request
from pathlib import Path

BASE = Path(__file__).parent
ROOT = BASE.parent
CONF = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
DATA_DIR = BASE / "data" / "shares"


def load_shares():
    """读 data/shares/*.csv → {code: {date: 份额(份)}}。"""
    out = {}
    if not DATA_DIR.exists():
        return out
    for p in sorted(DATA_DIR.glob("*.csv")):
        m = {}
        with p.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    m[row["date"]] = float(row["shares"])
                except (ValueError, TypeError, KeyError):
                    continue
        out[p.stem] = m
    return out


SHARES = load_shares()
VENDOR_JS = ROOT / "common" / "vendor" / "echarts.min.js"


def fetch_close(codes):
    """腾讯批量取 ETF 收盘价(昨收/现价)。返回 {code: price}。失败返回 {}。"""
    if not codes:
        return {}
    syms = []
    for c in codes:
        syms.append(("sh" if c.startswith(("5", "6")) else "sz") + c)
    url = "https://qt.gtimg.cn/q=" + ",".join(syms)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        raw = urllib.request.urlopen(req, timeout=15).read().decode("gbk", "ignore")
    except Exception:
        return {}
    out = {}
    for line in raw.split(";"):
        m = re.search(r'v_\w+="([^"]*)"', line)
        if not m:
            continue
        f = m.group(1).split("~")
        if len(f) > 4:
            code = f[2]
            try:
                out[code] = float(f[4])  # 索引4=现价(最新收盘)
            except ValueError:
                pass
    return out


def fmt_share(v):
    if v is None:
        return "—"
    return f"{v/1e8:,.2f}"


def fmt_delta(v):
    if v is None:
        return "—"
    s = f"{v/1e8:+,.2f}"
    return s


def resample(pts, gran):
    """按周/月聚合: 取每个周期最后一个交易日的份额(期末值), 连成线。
    pts: [[date, 亿份], ...] 已按日期升序。返回同格式。"""
    if gran == "day" or len(pts) < 2:
        return pts
    buckets = {}
    for d, v in pts:
        y, m, dd = map(int, d.split("-"))
        iso = dt.date(y, m, dd).isocalendar()
        key = f"{iso[0]}-W{iso[1]:02d}" if gran == "week" else f"{y}-{m:02d}"
        buckets[key] = [d, v]  # 后写覆盖 → 期末最后一个交易日
    return [buckets[k] for k in sorted(buckets)]


def build():
    codes = []
    for g in CONF["groups"]:
        for f in g["funds"]:
            codes.append(f["code"])
    close = fetch_close(codes)

    # 所有可用交易日(并集, 排序)
    all_dates = sorted({d for c in SHARES for d in SHARES[c]})
    if not all_dates:
        raise SystemExit("无份额数据, 请先运行 fetch.py")
    last_date = all_dates[-1]

    # 组装 JS 数据: {code: {gran: [[date, 亿份], ...]}}
    # 日=每日; 周=每周最后交易日; 月=每月最后交易日(取期末一点连成线)
    series = {}
    for c in codes:
        daily = [[d, round(SHARES[c][d] / 1e8, 4)]
                 for d in all_dates if d in SHARES.get(c, {})]
        series[c] = {
            "day": daily,
            "week": resample(daily, "week"),
            "month": resample(daily, "month"),
        }

    blocks = []
    for g in CONF["groups"]:
        funds = g["funds"]
        cards = []
        for f in funds:
            c = f["code"]
            pts = series.get(c, {}).get("day", [])
            shares_yi = pts[-1][1] if pts else None
            prev_yi = pts[-2][1] if len(pts) >= 2 else None
            delta = (shares_yi - prev_yi) if (shares_yi is not None and prev_yi is not None) else None
            pct = (delta / prev_yi * 100) if (delta is not None and prev_yi) else None
            px = close.get(c)
            inflow = (delta * 1e8 * px / 1e8) if (delta is not None and px) else None  # 亿元
            cards.append({
                "code": c, "name": f["name"], "shares": shares_yi,
                "delta": delta, "pct": pct, "inflow": inflow,
                "start": pts[0][0] if pts else None,
                "late": bool(pts and pts[0][0] > all_dates[0]),
            })
        blocks.append({
            "key": g["key"], "name": g["name"], "color": g["color"],
            "cards": cards, "funds": funds,
        })

    return render(blocks, series, last_date)


def render(blocks, series, last_date):
    # 方案A: 共享公共 echarts.min.js（发布时复制到站点根目录），加载失败才回退 CDN
    js = ('<script src="echarts.min.js"></script>'
          '<script>if(typeof echarts==="undefined"){document.write('
          '\'<script src="https://cdn.staticfile.org/echarts/5.5.0/echarts.min.js">'
          '<\\/script>\');}</script>'
          '<script>if(typeof echarts==="undefined"){document.write('
          '\'<script src="https://cdn.jsdelivr.net/npm/echarts@5.5.0/dist/echarts.min.js">'
          '<\\/script>\');}</script>')

    payload = json.dumps({"blocks": blocks, "series": series}, ensure_ascii=False, separators=(",", ":"))

    # 生成板块 HTML + 图表容器
    parts = []
    for b in blocks:
        cards_html = []
        for c in b["cards"]:
            up = (c["delta"] or 0) >= 0
            cls = "up" if up else "down"
            color_cls = "red" if up else "green"
            shares_s = fmt_share(c["shares"] * 1e8) if c["shares"] is not None else "—"
            delta_s = fmt_delta((c["delta"] or 0) * 1e8) if c["delta"] is not None else "—"
            pct_s = f"{c['pct']:+.2f}%" if c["pct"] is not None else "—"
            if c["inflow"] is not None:
                flow_word = "流入" if c["inflow"] >= 0 else "流出"
                inflow_s = f'当日{flow_word} {abs(c["inflow"]):,.2f} 亿元'
            else:
                inflow_s = "当日流入 —"
            start_hint = (f'<div class="cstart">数据起于 {c["start"]}（上市较晚）</div>'
                          if c.get("late") and c.get("start") else '')
            cards_html.append(
                f'<div class="card {color_cls}">'
                f'<div class="cname">{c["name"]} · {c["code"]}</div>'
                f'<div class="cval">{shares_s}<span class="unit"> 亿份</span></div>'
                f'<div class="cdelta {cls}">{delta_s} 亿份 ({pct_s})</div>'
                f'<div class="cinflow {cls}">{inflow_s}</div>'
                f'{start_hint}</div>')
        # 每只 ETF 的明细图容器(用户要求: 不只一只, 5 只都画)
        details = []
        for f in b["funds"]:
            details.append(
                f'<div class="detail-pair">'
                f'<div class="detail"><div class="dtitle">每<span class="g-unit">日</span>份额变化量 — {f["name"]}</div>'
                f'<div class="chart" id="dd_{b["key"]}_{f["code"]}"></div></div>'
                f'<div class="detail"><div class="dtitle">近10<span class="g-unit">日</span>份额变化 — {f["name"]}</div>'
                f'<div class="chart" id="d10_{b["key"]}_{f["code"]}"></div></div>'
                f'</div>')
        # 日/周/月 切换按钮(每个板块一组)
        switcher = (
            f'<span class="gran" data-gran-for="{b["key"]}">'
            f'<button class="gbtn active" data-gran="day" data-block="{b["key"]}">日</button>'
            f'<button class="gbtn" data-gran="week" data-block="{b["key"]}">周</button>'
            f'<button class="gbtn" data-gran="month" data-block="{b["key"]}">月</button>'
            f'</span>')
        parts.append(
            f'<section class="block" style="border-top:5px solid {b["color"]}">'
            f'<div class="bhead" style="background:{b["color"]}">'
            f'<span class="bname">{b["name"]}</span>'
            f'<span class="bmeta">{len(b["funds"])} 只 · {last_date}</span>'
            f'{switcher}</div>'
            f'<div class="cards">{"".join(cards_html)}</div>'
            f'<div class="panel"><div class="ptitle">总份额变化曲线（全部）</div>'
            f'<div class="chart big" id="total_{b["key"]}"></div></div>'
            f'{"".join(details)}'
            f'</section>')

    body = "".join(parts)

    return f"""<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ETF份额追踪 · {last_date}</title>
{js}
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{background:#f5f6f8;color:#222;font-family:'SF Mono',Consolas,'Microsoft YaHei',sans-serif;padding:16px;max-width:1500px;margin:0 auto}}
h1{{font-size:20px;text-align:center;color:#111;margin-bottom:4px}}
.sub{{text-align:center;color:#888;font-size:12px;margin-bottom:18px}}
.block{{background:#fff;border-radius:8px;margin-bottom:22px;overflow:hidden;box-shadow:0 1px 4px #0001}}
.bhead{{padding:9px 14px;color:#fff;display:flex;align-items:center;gap:12px}}
.bname{{font-size:15px;font-weight:bold}}
.bmeta{{font-size:11px;opacity:.85;background:#fff3;border-radius:10px;padding:2px 9px}}
.gran{{margin-left:auto;display:inline-flex;background:#0003;border-radius:6px;padding:2px;gap:2px}}
.gbtn{{background:transparent;color:#fff;border:0;border-radius:4px;padding:3px 11px;font-size:11px;cursor:pointer;font-family:inherit;opacity:.75}}
.gbtn:hover{{opacity:1}} .gbtn.active{{background:#fff;color:#222;opacity:1;font-weight:bold}}
.cards{{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;padding:14px}}
.card{{border:1px solid #e0e0e0;border-radius:7px;padding:10px 11px;background:#fafbfc}}
.card.red{{border-left:3px solid #d64545}} .card.green{{border-left:3px solid #2e9e5b}}
.cname{{font-size:11px;color:#555;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.cstart{{font-size:10px;color:#b8860b;margin-top:4px;line-height:1.3}}
.cval{{font-size:19px;font-weight:bold;color:#111;margin:5px 0 2px}}
.unit{{font-size:11px;color:#888;font-weight:normal}}
.cdelta,.cinflow{{font-size:11px}}
.up{{color:#d64545}} .down{{color:#2e9e5b}}
.panel{{margin:0 14px 14px;border:1px solid #eee;border-radius:7px;padding:10px 12px}}
.ptitle,.dtitle{{font-size:12px;font-weight:bold;color:#333;margin-bottom:6px}}
.chart{{width:100%;height:250px}} .chart.big{{height:320px}}
.detail-pair{{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:0 14px 14px}}
.detail{{border:1px solid #eee;border-radius:7px;padding:10px 12px}}
@media(max-width:900px){{.cards{{grid-template-columns:repeat(2,1fr)}}.detail-pair{{grid-template-columns:1fr}}}}
</style></head><body>
<h1>ETF 份额追踪</h1>
<div class="sub">沪深交易所 · 基金规模（清算后数据）　|　数据更新：{last_date}</div>
{body}
<script>
var DATA = {payload};
var RED='#d64545', GREEN='#2e9e5b';
// 收集所有 echarts 实例：iframe 隐藏(视口0)时初始化会把 canvas 宽度固化为 100px，
// 切换 Tab 显示后需 resize 重算。用 ResizeObserver 监听容器，宽度恢复时自动重绘。
var CHARTS=[];
var _echartsInit=echarts.init;
echarts.init=function(el,theme,opts){{var c=_echartsInit.call(echarts,el,theme,opts);CHARTS.push(c);return c;}};
var GRAN={{}};  // 每个板块当前粒度 {{key: 'day'|'week'|'month'}}
var UNIT={{day:'日',week:'周',month:'月'}};
var ZOOM_N={{day:120,week:52,month:24}};  // 默认显示近 N 周期

function zoomOpt(gran, withSlider){{
  // 用百分比近似: start = max(0, 1 - N/len)
  var a=ZOOM_N[gran];
  var startPct=function(len){{return len>a ? Math.round((1-a/len)*100) : 0}};
  var arr=[];
  if(withSlider!==false) arr.push({{type:'slider',bottom:6,height:16,start:0,end:100,
    startValue:undefined,textStyle:{{fontSize:9}},borderColor:'#ccc'}});
  arr.push({{type:'inside',start:0,end:100}});
  return {{arr:arr, startPct:startPct}};
}}

function lineOpt(series, names, gran){{
  var z=zoomOpt(gran, true);
  // 日期并集做统一横轴: 数据起点晚的品种在早期为 null(不连线), 而不是按索引错位左对齐
  var dset={{}};
  series.forEach(function(s){{ (s.data||[]).forEach(function(p){{ dset[p[0]]=1 }}) }});
  var dates=Object.keys(dset).sort();
  var byDate=series.map(function(s){{
    var m={{}};
    (s.data||[]).forEach(function(p){{ m[p[0]]=p[1] }});
    return {{name:s.name, type:'line', data:dates.map(function(d){{return m[d]===undefined?null:m[d]}}),
      showSymbol:false, smooth:true, connectNulls:false, lineStyle:{{width:1.5}}}};
  }});
  var sp=z.startPct(dates.length);
  z.arr.forEach(function(dz){{dz.start=sp; dz.end=100}});
  return {{
    animation:false,
    tooltip:{{trigger:'axis'}},
    legend:{{type:'scroll',data:names,top:0,textStyle:{{fontSize:10}}}},
    grid:{{left:45,right:20,top:30,bottom:58}},
    xAxis:{{type:'category',data:dates,axisLabel:{{fontSize:9,rotate:30}}}},
    yAxis:{{type:'value',axisLabel:{{fontSize:9,formatter:function(v){{return v>=1000?(v/1000).toFixed(0)+'k':v.toFixed(0)}}}}}},
    dataZoom:z.arr,
    series:byDate
  }};
}}

function renderBlock(b, gran){{
  GRAN[b.key]=gran;
  // 按钮状态
  document.querySelectorAll('.gbtn[data-block="'+b.key+'"]').forEach(function(btn){{
    btn.classList.toggle('active', btn.getAttribute('data-gran')===gran);
  }});
  // 标题单位文案
  var scope=document.querySelector('.block:has(.gbtn[data-block="'+b.key+'"])');
  if(scope) scope.querySelectorAll('.g-unit').forEach(function(e){{e.textContent=UNIT[gran]}});

  // 总份额曲线
  var ss=b.funds.map(function(f){{
    var all=(DATA.series[f.code]||{{}})[gran]||[];
    return {{name:f.name,data:all}};
  }}).filter(function(s){{return s.data.length}});
  var el=document.getElementById('total_'+b.key);
  if(el && ss.length){{
    var c=echarts.getInstanceByDom(el)||echarts.init(el);
    c.setOption(lineOpt(ss,ss.map(function(s){{return s.name}}),gran), true);
  }}

  // 每只明细: 周期变化(柱) + 近10周期(面积)
  b.funds.forEach(function(f){{
    var all=(DATA.series[f.code]||{{}})[gran]||[];
    if(all.length<2){{ // 历史不足: 显示提示, 不画空图
      ['dd_','d10_'].forEach(function(pre){{
        var x=document.getElementById(pre+b.key+'_'+f.code);
        if(x) x.innerHTML='<div style="color:#999;font-size:11px;text-align:center;padding-top:70px">历史份额累积中（当前仅当日快照）</div>';
      }});
      return;
    }}
    var dates=all.map(function(p){{return p[0]}});
    var vals=all.map(function(p){{return p[1]}});
    var deltas=vals.map(function(v,i){{return i?+(v-vals[i-1]).toFixed(2):0}});
    var z=zoomOpt(gran, true);
    var sp=z.startPct(dates.length);
    z.arr.forEach(function(dz){{dz.start=sp; dz.end=100}});
    var dd=document.getElementById('dd_'+b.key+'_'+f.code);
    if(dd){{
      var c1=echarts.getInstanceByDom(dd)||echarts.init(dd);
      c1.setOption({{
        animation:false, tooltip:{{trigger:'axis'}},grid:{{left:55,right:15,top:15,bottom:58}},
        xAxis:{{type:'category',data:dates,axisLabel:{{fontSize:8,rotate:30}}}},
        yAxis:{{type:'value',axisLabel:{{fontSize:9}}}},
        dataZoom:z.arr,
        series:[{{type:'bar',data:deltas.map(function(v){{return {{value:v,itemStyle:{{color:v>=0?RED:GREEN}}}}}})}}]
      }}, true);
    }}
    var d10=document.getElementById('d10_'+b.key+'_'+f.code);
    if(d10){{
      var c2=echarts.getInstanceByDom(d10)||echarts.init(d10);
      c2.setOption({{
        animation:false, tooltip:{{trigger:'axis'}},grid:{{left:55,right:15,top:15,bottom:30}},
        xAxis:{{type:'category',data:dates.slice(-10),axisLabel:{{fontSize:9,rotate:30}}}},
        yAxis:{{type:'value',scale:true,axisLabel:{{fontSize:9}}}},
        series:[{{type:'line',data:vals.slice(-10),smooth:true,showSymbol:true,
          areaStyle:{{color:b.color+'33'}},lineStyle:{{color:b.color,width:2}},itemStyle:{{color:b.color}}}}]
      }}, true);
    }}
  }});
}}

// 初次渲染 + 绑定切换按钮
DATA.blocks.forEach(function(b){{
  renderBlock(b, 'day');
  // 同板块图表联动(缩放一个, 其他同步)
  var ids=['total_'+b.key];
  b.funds.forEach(function(f){{ ids.push('dd_'+b.key+'_'+f.code) }});
  var insts=ids.map(function(id){{var e=document.getElementById(id); return e&&echarts.getInstanceByDom(e)}}).filter(Boolean);
  if(insts.length>1) echarts.connect(insts);
}});
document.querySelectorAll('.gbtn').forEach(function(btn){{
  btn.addEventListener('click', function(){{
    var key=btn.getAttribute('data-block'), gran=btn.getAttribute('data-gran');
    var b=DATA.blocks.filter(function(x){{return x.key===key}})[0];
    if(b) renderBlock(b, gran);
  }});
}});

// 容器尺寸变化时重绘所有图表（Tab 切换 / 窗口缩放）
function resizeAll(){{ CHARTS.forEach(function(c){{ try{{c.resize()}}catch(e){{}} }}) }};
if(window.ResizeObserver){{
  var _ro=new ResizeObserver(function(entries){{
    var changed=entries.some(function(en){{return en.contentRect.width>0}});
    if(changed) resizeAll();
  }});
  document.querySelectorAll('.chart').forEach(function(e){{_ro.observe(e)}});
}}
window.addEventListener('resize',resizeAll);
</script></body></html>"""


if __name__ == "__main__":
    html = build()
    out = BASE / "dashboard.html"
    out.write_text(html, encoding="utf-8")
    print(f"已生成 {out}（{len(html)} 字符）")
