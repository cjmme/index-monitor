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
  - 明细图(每只): 每日份额变化量(柱状, 红增绿减) + 近10日份额变化(面积)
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

    # 组装 JS 数据: {code: [[date, 亿份], ...]}
    series = {}
    for c in codes:
        pts = [[d, round(SHARES[c][d] / 1e8, 4)]
               for d in all_dates if d in SHARES.get(c, {})]
        series[c] = pts

    blocks = []
    for g in CONF["groups"]:
        funds = g["funds"]
        cards = []
        for f in funds:
            c = f["code"]
            pts = series.get(c, [])
            shares_yi = pts[-1][1] if pts else None
            prev_yi = pts[-2][1] if len(pts) >= 2 else None
            delta = (shares_yi - prev_yi) if (shares_yi is not None and prev_yi is not None) else None
            pct = (delta / prev_yi * 100) if (delta is not None and prev_yi) else None
            px = close.get(c)
            inflow = (delta * 1e8 * px / 1e8) if (delta is not None and px) else None  # 亿元
            cards.append({
                "code": c, "name": f["name"], "shares": shares_yi,
                "delta": delta, "pct": pct, "inflow": inflow,
            })
        blocks.append({
            "key": g["key"], "name": g["name"], "color": g["color"],
            "cards": cards, "funds": funds,
        })

    return render(blocks, series, last_date)


def render(blocks, series, last_date):
    # 内联 echarts
    if VENDOR_JS.exists():
        js = "<script>" + VENDOR_JS.read_text(encoding="utf-8").replace("</script", "<\\/script") + "</script>"
    else:
        js = ('<script src="https://cdn.staticfile.org/echarts/5.5.0/echarts.min.js"></script>'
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
            cards_html.append(
                f'<div class="card {color_cls}">'
                f'<div class="cname">{c["name"]} · {c["code"]}</div>'
                f'<div class="cval">{shares_s}<span class="unit"> 亿份</span></div>'
                f'<div class="cdelta {cls}">{delta_s} 亿份 ({pct_s})</div>'
                f'<div class="cinflow {cls}">{inflow_s}</div>'
                f'</div>')
        # 每只 ETF 的明细图容器(用户要求: 不只一只, 5 只都画)
        details = []
        for f in b["funds"]:
            details.append(
                f'<div class="detail-pair">'
                f'<div class="detail"><div class="dtitle">每日份额变化量 — {f["name"]}</div>'
                f'<div class="chart" id="dd_{b["key"]}_{f["code"]}"></div></div>'
                f'<div class="detail"><div class="dtitle">近10日份额变化 — {f["name"]}</div>'
                f'<div class="chart" id="d10_{b["key"]}_{f["code"]}"></div></div>'
                f'</div>')
        parts.append(
            f'<section class="block" style="border-top:5px solid {b["color"]}">'
            f'<div class="bhead" style="background:{b["color"]}">'
            f'<span class="bname">{b["name"]}</span>'
            f'<span class="bmeta">{len(b["funds"])} 只 · {last_date}</span></div>'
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
.cards{{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;padding:14px}}
.card{{border:1px solid #e0e0e0;border-radius:7px;padding:10px 11px;background:#fafbfc}}
.card.red{{border-left:3px solid #d64545}} .card.green{{border-left:3px solid #2e9e5b}}
.cname{{font-size:11px;color:#555;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.cval{{font-size:19px;font-weight:bold;color:#111;margin:5px 0 2px}}
.unit{{font-size:11px;color:#888;font-weight:normal}}
.cdelta,.cinflow{{font-size:11px}}
.up{{color:#d64545}} .down{{color:#2e9e5b}}
.panel{{margin:0 14px 14px;border:1px solid #eee;border-radius:7px;padding:10px 12px}}
.ptitle,.dtitle{{font-size:12px;font-weight:bold;color:#333;margin-bottom:6px}}
.chart{{width:100%;height:230px}} .chart.big{{height:300px}}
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
function lineOpt(series, names){{
  return {{
    tooltip:{{trigger:'axis'}},
    legend:{{type:'scroll',data:names,top:0,textStyle:{{fontSize:10}}}},
    grid:{{left:45,right:20,top:30,bottom:30}},
    xAxis:{{type:'category',data:series[0]&&series[0].data?series[0].data.map(function(p){{return p[0]}}):[],axisLabel:{{fontSize:9,rotate:30}}}},
    yAxis:{{type:'value',axisLabel:{{fontSize:9,formatter:function(v){{return v>=1000?(v/1000).toFixed(0)+'k':v.toFixed(0)}}}}}},
    series:series.map(function(s){{return {{name:s.name,type:'line',data:s.data.map(function(p){{return p[1]}}),showSymbol:false,smooth:true,lineStyle:{{width:1.5}}}}}})
  }};
}}
DATA.blocks.forEach(function(b){{
  // 总份额曲线
  var ss=b.funds.map(function(f){{
    return {{name:f.name,data:DATA.series[f.code]||[]}};
  }}).filter(function(s){{return s.data.length}});
  var el=document.getElementById('total_'+b.key);
  if(el && ss.length) echarts.init(el).setOption(lineOpt(ss,ss.map(function(s){{return s.name}})));
  // 每只明细: 每日变化(柱) + 近10日(面积)
  b.funds.forEach(function(f){{
    var pts=DATA.series[f.code]||[];
    if(pts.length<2){{ // 历史不足(如深市新补当日): 显示提示, 不画空图
      ['dd_','d10_'].forEach(function(pre){{
        var x=document.getElementById(pre+b.key+'_'+f.code);
        if(x) x.innerHTML='<div style="color:#999;font-size:11px;text-align:center;padding-top:70px">历史份额累积中（当前仅当日快照）</div>';
      }});
      return;
    }}
    var dates=pts.map(function(p){{return p[0]}});
    var vals=pts.map(function(p){{return p[1]}});
    var deltas=vals.map(function(v,i){{return i?+(v-vals[i-1]).toFixed(2):0}});
    var dd=document.getElementById('dd_'+b.key+'_'+f.code);
    if(dd) echarts.init(dd).setOption({{
      tooltip:{{trigger:'axis'}},grid:{{left:55,right:15,top:15,bottom:30}},
      xAxis:{{type:'category',data:dates,axisLabel:{{fontSize:8,rotate:30}}}},
      yAxis:{{type:'value',axisLabel:{{fontSize:9}}}},
      series:[{{type:'bar',data:deltas.map(function(v){{return {{value:v,itemStyle:{{color:v>=0?RED:GREEN}}}}}})}}]
    }});
    var d10=document.getElementById('d10_'+b.key+'_'+f.code);
    if(d10) echarts.init(d10).setOption({{
      tooltip:{{trigger:'axis'}},grid:{{left:55,right:15,top:15,bottom:30}},
      xAxis:{{type:'category',data:dates.slice(-10),axisLabel:{{fontSize:9,rotate:30}}}},
      yAxis:{{type:'value',scale:true,axisLabel:{{fontSize:9}}}},
      series:[{{type:'line',data:vals.slice(-10),smooth:true,showSymbol:true,
        areaStyle:{{color:b.color+'33'}},lineStyle:{{color:b.color,width:2}},itemStyle:{{color:b.color}}}}]
    }});
  }});
}});
// 容器尺寸变化时重绘所有图表（Tab 切换 / 窗口缩放）
function resizeAll(){{ CHARTS.forEach(function(c){{ try{{c.resize()}}catch(e){{}} }}) }};
if(window.ResizeObserver){{
  var _ro=new ResizeObserver(function(entries){{
    // 只在容器从无到有(宽度>0)时触发, 避免 resize 自身引起循环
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
