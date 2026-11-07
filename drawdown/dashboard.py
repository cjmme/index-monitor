# -*- coding: utf-8 -*-
# -*- coding: utf-8 -*-
"""每日更新的《历史最大回撤》仪表盘：
- 复刻用户原表格全部列（最高年/最大跌幅/最高/最低/持续天数/70位/80位/今日点位）
- 历史周期(role=history)来自 episodes.json, 只展示
- 监控周期(role=monitor)由 monitor.py 自动推导顶点与低点, 结果缓存在 data/state.json
- 颜色: 最高列红 / 最低列绿 / 监控行按当前回撤档位配色 / 盘中创新低的行橙底
- 抓取失败时沿用 state.json 里最近一次有效收盘并标注日期"""
import datetime as dt
import json
from html import escape
from pathlib import Path

BASE = Path(__file__).parent


SRC_CN = {"tencent": "腾讯", "csindex": "中证官网", "cnindex": "国证官网",
          "cnindex+rt": "国证官网+腾讯实时", "csindex+rt": "中证官网+腾讯实时",
          "tencent+rt": "腾讯(实时)", "eastmoney+rt": "东财+腾讯实时",
          "sina_hk+rt": "新浪+腾讯实时",
          "eastmoney": "东财", "sina_hk": "新浪",
          "nikkei": "日经官网", "yahoo": "Yahoo", "ytd": "—"}


def _load_state():

    f = BASE / "data" / "state.json"

    if f.exists():

        return json.loads(f.read_text(encoding="utf-8"))

    return {}





def _is_date(d):
    """是否为合法 YYYY-MM-DD（腾讯部分市场返回的日期曾出现 2026--1-0- 这类脏值）。"""
    d = str(d or "")
    return len(d) == 10 and d[4] == "-" and d[7] == "-" and d[:4].isdigit() \
        and d[5:7].isdigit() and d[8:].isdigit()


def update_snapshot(rows, state):
    """把今日收盘写进 state['last_close']（抓取失败时用于兜底展示）。
    新低判定已上移到 monitor.py: 最低日 == 最新数据日。
    顺带清掉顶点日期已变/周期已归档的孤儿 key，避免 last_close 无限堆积。"""
    today = dt.date.today().isoformat()
    last_close = state.setdefault("last_close", {})
    keys = {f"{r['ep']['idx']}@{r['ep']['peak_date']}" for r in rows}
    for k in list(last_close):
        if k not in keys:
            del last_close[k]
    for r in rows:
        ep = r["ep"]
        k = f"{ep['idx']}@{ep['peak_date']}"
        if r.get("close") is not None:
            d = r.get("date") or ""
            last_close[k] = {"v": r["close"],
                             "d": d if _is_date(d) else today}   # 日期异常不落库





def _n(x):
    """数值格式化：统一保留 2 位小数（整数位不补多余的 0）。"""
    if x is None:
        return "—"
    return f"{round(float(x), 2):,.2f}".rstrip("0").rstrip(".") if abs(float(x)) < 1e12 else "—"


def _mon_band(low, peak):
    """监控行所处回撤档位：返回 0/50/60/70/80（未跌破50%返回0）。
    口径与「最大跌幅」列保持一致：用该轮最低点对最高点计算，而非今日点位。"""
    if not low or not peak or low >= peak:
        return 0
    dd = (1 - low / peak) * 100
    for t in (80, 70, 60, 50):
        if dd >= t:
            return t
    return 0


def build_dashboard_html(rows, thresholds, new_low, today):
    state = _load_state()
    last_close = state.get("last_close", {})
    trs = []
    for r in rows:
        ep = r["ep"]
        k = f"{ep['idx']}@{ep['peak_date']}"
        peak = r.get("peak") or ep.get("peak")
        if r.get("close") is None:
            # 当日抓取失败: 沿用最近一次有效收盘并标注日期, 避免整行空白
            lc = last_close.get(k)
            if lc:
                r["close"] = lc["v"]
                stale_date = lc.get("d", "") if _is_date(lc.get("d", "")) else ""
                stale = True
            else:
                trs.append(
                    f'<tr><td class="name">{ep["idx"]}</td><td>{ep.get("yr","")}</td>'
                    f'<td colspan="11" class="err">今日数据缺失: {r.get("error","")}</td></tr>')
                continue
        else:
            stale, stale_date = False, ""
        # 最低/持续天数: 进行中动态更新; 新增监控项(如"今年")从快照推导
        low = ep.get("low")
        low_date = ep.get("low_date", "")
        days = ep.get("days", 0)
        is_mon = bool(ep.get("role") == "monitor")
        if is_mon:
            # 监控行: 顶点/最低点/最低日期均由 monitor.py 的全量+增量扫描给出(唯一口径)
            if low is None:
                low = r["close"]
            if not days and low_date:
                try:
                    days = (dt.date.fromisoformat(low_date)
                            - dt.date.fromisoformat(ep["peak_date"])).days
                except ValueError:
                    days = 0
            if low_date == dt.date.today().isoformat():
                low_date = "今日(进行中)"
        else:
            if low is None:
                low = r["close"]
            if ep.get("ongoing"):
                low_date = "进行中 今日"
                low = min(low, r["close"]) if r["close"] is not None else low
            if not days:
                try:
                    days = (dt.date.today() - dt.date.fromisoformat(ep["peak_date"])).days
                except ValueError:
                    days = 0
        max_dd = (low / peak - 1) * 100 if (low and peak) else 0
        # 新低高亮（今日盘中价创监控以来新低）
        row_cls, tag = "", ""
        if new_low.get(k):
            row_cls, tag = ' class="newlow"', ' <span class="tag">新低</span>'
        band = _mon_band(low, peak)
        # dec=True(商品/外汇等小点位品种): 保留原始小数; 其余品种四舍五入取整
        dec = bool(ep.get("dec"))

        def _pt(v, comma=False):
            """点位格式化: dec 品种保留原小数(整数值原样), 其他品种四舍五入取整。"""
            if v is None:
                return "—"
            if dec:
                if isinstance(v, int):
                    return str(v)
                s = f"{round(float(v), 6):.6f}".rstrip("0")
                return s + "0" if s.endswith(".") else s
            n = round(v)
            return f"{n:,}" if comma else str(n)
        if is_mon:
            row_cls = (f' class="mon b{band}"' if not row_cls
                       else f' class="mon b{band} newlow"')
            # ID 放 data-* 而非拼进 onclick，避免名称里的引号/特殊字符破坏脚本
            eid = escape(k, quote=True)
            tag += (f' <span class="mtag archbtn" title="点击复制周期ID，再到 Actions 归档：{eid}"'
                    f' data-id="{eid}" onclick="arch(this)">'
                    f'<b class="m1">监控</b><b class="m2">归档</b></span>')
            if band:
                tag += f' <span class="btag b{band}">跌破{band}%</span>'
            # 其他品种四舍五入取整; dec 品种(商品/外汇)保留原始小数
            peak_s, low_s, close_s = _pt(peak), _pt(low), _pt(r["close"])
            lv1, lv2 = (_pt(peak * 0.3), _pt(peak * 0.2)) if dec else (f"{round(peak*0.3)}", f"{round(peak*0.2)}")
        else:
            peak_s, low_s = _pt(peak, True), _pt(low, True)
            close_s = _pt(r["close"], True)
            lv1, lv2 = (_pt(peak * 0.3), _pt(peak * 0.2)) if dec else (f"{round(peak*0.3)}", f"{round(peak*0.2)}")
        trs.append(
            f'<tr{row_cls}><td class="name">{ep["idx"]}{tag}</td><td>{ep.get("yr","")}</td>'
            f'<td class="dd">{max_dd:.0f}%</td><td>{ep["peak_date"]}</td><td class="peak">{peak_s}</td>'
            f'<td>{low_date}</td><td class="lowc">{low_s}</td><td>{days}</td>'
            f'<td class="lv">{lv1}</td><td class="lv">{lv2}</td>'
            f'<td class="cur">{close_s}'
            + (f'<span class="stale">（{stale_date}收盘）</span>' if stale else '')
            + '</td>'
            f'<td class="code">{ep["code"]}</td><td>{SRC_CN.get(ep.get("src"),"—")}</td></tr>')
    return f"""<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<title>历史最大回撤 · {today}</title><style>
body{{background:#0a0a0a;color:#ccc;font-family:'SF Mono',Consolas,'Microsoft YaHei',monospace;margin:20px}}
h1{{font-size:19px;color:#eee}} h1 span{{color:#8b949e;font-size:13px}}
table{{border-collapse:collapse;font-size:12.5px;width:100%}}
th,td{{padding:4px 9px;border-bottom:1px solid #1c2128;text-align:center;white-space:nowrap}}
th{{color:#7d8590;border-bottom:1px solid #30363d}} td.name{{text-align:left;color:#e6edf3;font-weight:bold}}
.dd{{color:#3fb950;font-weight:bold}} .lv{{color:#79c0ff}} .cur{{color:#e3b341;font-weight:bold}}
.peak{{color:#f85149;font-weight:bold}} .lowc{{color:#3fb950;font-weight:bold}}
.code{{color:#8b949e}} .stale{{color:#f0883e;font-size:10px;margin-left:6px;font-weight:normal}}
.newlow{{background:#2a1d05}} .tag{{color:#f0883e;font-size:11px}}
.mon td{{background:#0d2b45;border-left:3px solid #1f6feb}}
.mon.b50 td{{background:#2d2410;border-left-color:#d29922}}
.mon.b60 td{{background:#33230f;border-left-color:#f0883e}}
.mon.b70 td{{background:#3a1a17;border-left-color:#f85149}}
.mon.b80 td{{background:#3d1226;border-left-color:#ff4d6d}}
.mon.b0 td{{background:#0d2b45;border-left-color:#1f6feb}}
.mtag{{color:#58a6ff;font-size:11px;border:1px solid #1f6feb;border-radius:3px;padding:0 4px;margin-left:4px}}
.mtag.archbtn{{cursor:pointer}}
.mtag .m2{{display:none}}
.mtag.archbtn:hover{{color:#f0883e;border-color:#f0883e}}
.mtag.archbtn:hover .m1{{display:none}}
.mtag.archbtn:hover .m2{{display:inline}}
.btag{{font-size:11px;border-radius:3px;padding:0 4px;margin-left:4px}}
.btag.b50{{color:#d29922;border:1px solid #d29922}}
.btag.b60{{color:#f0883e;border:1px solid #f0883e}}
.btag.b70{{color:#f85149;border:1px solid #f85149}}
.btag.b80{{color:#ff4d6d;border:1px solid #ff4d6d}}
.ong td{{background:#161b22}} .err{{color:#ff8a65}}
.legend{{color:#7d8590;font-size:12px;margin-top:10px;line-height:1.8}}
.tools{{margin:10px 0;display:flex;gap:10px;align-items:center}}
.tools button,.arch{{background:#161b22;color:#8b949e;border:1px solid #30363d;
    padding:3px 10px;border-radius:6px;cursor:pointer;font-size:11px;font-family:inherit}}
.tools button:hover,.arch:hover{{color:#c9d1d9;border-color:#8b949e}}
.tools span{{color:#6e7681;font-size:11px}}
</style></head><body>
<h1>《历史最大回撤》监控台 <span>更新于 {today}</span></h1>
<div class="tools">
  <button onclick="openActions()">打开 Actions 运行页</button>
  <span id="tip">鼠标移到监控行的“监控”标签上会变成“归档”，点击即复制周期 ID，再到 Actions → Run workflow 粘贴到 archive 输入框执行</span>
</div>
<script>
function arch(btn){{
  var id = btn.getAttribute('data-id');
  var tip = document.getElementById('tip');
  function report(ok){{
    tip.textContent = ok
      ? '已复制：' + id + '（去 Actions → daily → Run workflow → archive 粘贴运行）'
      : '自动复制失败，请手动复制周期 ID：' + id;
  }}
  function legacyCopy(){{
    try{{
      var ta = document.createElement('textarea');
      ta.value = id;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.top = '-1000px';
      document.body.appendChild(ta);
      ta.select();
      var ok = document.execCommand('copy');
      document.body.removeChild(ta);
      return ok;
    }}catch(e){{ return false; }}
  }}
  if (navigator.clipboard && navigator.clipboard.writeText) {{
    navigator.clipboard.writeText(id).then(
      function(){{ report(true); }},
      function(){{ report(legacyCopy()); }}
    );
  }} else {{
    report(legacyCopy());
  }}
}}
function openActions(){{
  window.open('https://github.com/cjmme/index-monitor/actions/workflows/daily.yml','_blank');
}}
</script>
<table><tr><th>指数</th><th>最高年</th><th>最大跌幅</th><th>最高日期</th><th>最高</th><th>最低日期</th><th>最低</th><th>持续天数</th><th>70位</th><th>80位</th><th>今日点位</th><th>指数代码</th><th>来源</th></tr>
{chr(10).join(trs)}
</table>
<p class="legend">
<b>列口径</b>：最高 = 该轮顶点的盘中最高点位；最低 = 顶点之后的盘中最低点位；
最大跌幅 = 最低/最高-1；持续天数 = 最高日期到最低日期的自然日天数（进行中按至今日计）；
70位 = 最高×30%，80位 = 最高×20%（代表再跌到该点位即为跌去 70%/80%）；
今日点位 = 最近一次收盘价（每日收盘后更新）。<br>
<b>颜色</b>： 监控行左边框与徽标按当前回撤档位：<span style="color:#d29922">50%</span> /
<span style="color:#f0883e">60%</span> / <span style="color:#f85149">70%</span> /
<span style="color:#ff4d6d">80%</span>｜橙底 = 最新数据日创监控以来新低（数据源延迟的品种顺延一天）<br>
<b>说明</b>：今日点位抓取失败时沿用最近一次有效收盘，并在其后标注 <span class="stale">（日期收盘）</span>。
</p></body></html>"""


def build_digest_md(rows, thresholds, today):
    """微信推送版(可与其它项目内容拼接)"""
    L = [f"## 📉 历史最大回撤监控 {today}\n",
         "| 指数 | 顶点 | 现价 | 回撤 | 档位 |", "|---|---|---:|---:|---|"]
    for r in rows:
        if r.get("close") is None or not r.get("levels"):
            continue
        ep = r["ep"]
        marks = "".join(("🔴" if r["levels"][t]["state"] == "new" else "▪") if r["levels"][t]["breached"]
                        else "·" for t in thresholds)
        L.append(f"| {ep['idx']} | {r['peak']:g} | {r['close']:g} | {r['dd']*100:.1f}% | {marks} |")
    return "\n".join(L)
