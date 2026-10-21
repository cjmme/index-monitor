# -*- coding: utf-8 -*-
"""每日更新的《历史最大回撤》仪表盘：
- 复刻用户原表格全部列（最高年/最大跌幅/最高/最低/持续天数/70位/80位/今日点位）
- data/history.json 持续累积每日收盘快照（历史数据不丢）
- 特殊颜色标记：🟠 今日创监控以来新低 ｜ 🔴 今日新跌破档位 ｜ 进行中周期灰底
- 每行附走势迷你图（监控期内的每日收盘）"""
import datetime as dt
import json
from pathlib import Path

BASE = Path(__file__).parent
HIST_FILE = BASE / "data" / "history.json"


SRC_CN = {"tencent": "腾讯", "csindex": "中证官网", "sina_hk": "新浪",
          "nikkei": "日经官网", "yahoo": "Yahoo", "ytd": "—"}


def _runtime_lows():
    f = BASE / "data" / "state.json"
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8")).get("runtime_lows", {})
    return {}


def load_hist():
    if HIST_FILE.exists():
        return json.loads(HIST_FILE.read_text(encoding="utf-8"))
    return {}


def _lv(x):
    return x["v"] if isinstance(x, dict) else x


def _dt(x):
    return x.get("d") if isinstance(x, dict) else None


def update_history(rows, state):
    """把今日收盘追加进历史快照; 返回 {ep_id: is_new_low}"""
    hist = load_hist()
    today = dt.date.today().isoformat()
    new_low = {}
    lows = state.setdefault("runtime_lows", {})
    for r in rows:
        ep = r["ep"]
        if r.get("close") is None:
            continue
        k = f"{ep['idx']}@{ep['peak_date']}"
        h = hist.setdefault(k, {"idx": ep["idx"], "peak_date": ep["peak_date"],
                                "dates": [], "closes": []})
        if h["dates"] and h["dates"][-1] == today:
            h["closes"][-1] = r["close"]  # 同日重跑覆盖
        else:
            h["dates"].append(today)
            h["closes"].append(r["close"])
        # 新低判定: 与配置最低 + 监控期最低 比较
        base_low = ep.get("low")
        mon_low = lows.get(k)
        cur = min(x for x in [base_low, _lv(mon_low), r["close"]] if x is not None)
        is_new = (mon_low is not None and r["close"] < _lv(mon_low)) or \
                 (mon_low is None and base_low is not None and r["close"] < base_low)
        if is_new and ep.get("peak") and r["close"] < ep["peak"]:
            new_low[k] = True
            lows[k] = {"v": cur, "d": today}
        elif mon_low is None or cur < _lv(mon_low):
            lows[k] = {"v": cur, "d": _dt(mon_low) or (ep.get("low_date") or today)}
    HIST_FILE.parent.mkdir(exist_ok=True)
    HIST_FILE.write_text(json.dumps(hist, ensure_ascii=False), encoding="utf-8")
    return new_low


def _spark(closes, w=110, h=26):
    if len(closes) < 2:
        return ""
    lo, hi = min(closes), max(closes)
    rng = (hi - lo) or 1
    pts = " ".join(
        f"{i*w/(len(closes)-1):.1f},{h-2-(c-lo)/rng*(h-4):.1f}" for i, c in enumerate(closes))
    return (f'<svg width="{w}" height="{h}"><polyline points="{pts}" '
            f'fill="none" stroke="#58a6ff" stroke-width="1.5"/></svg>')


def _n(x):
    """数值格式化：统一保留 2 位小数（整数位不补多余的 0）。"""
    if x is None:
        return "—"
    return f"{round(float(x), 2):,.2f}".rstrip("0").rstrip(".") if abs(float(x)) < 1e12 else "—"


def _mon_band(close, peak):
    """监控行当前回撤所处档位：返回 0/50/60/70/80（未跌破50%返回0）。"""
    if not close or not peak or close >= peak:
        return 0
    dd = (1 - close / peak) * 100
    for t in (80, 70, 60, 50):
        if dd >= t:
            return t
    return 0


def build_dashboard_html(rows, thresholds, new_low, today):
    hist_all = load_hist()
    runtime_lows = _runtime_lows()
    trs = []
    for r in rows:
        ep = r["ep"]
        k = f"{ep['idx']}@{ep['peak_date']}"
        peak = r.get("peak") or ep.get("peak")
        if r.get("close") is None:
            # 当日抓取失败: 沿用最近一次有效收盘并标注日期, 避免整行空白
            h = hist_all.get(k, {})
            if h.get("closes"):
                r["close"] = h["closes"][-1]
                stale_date = h["dates"][-1]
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
        hist_closes = hist_all.get(k, {}).get("closes", [])
        if ep.get("monitor"):
            # 今年监控行: 最低日/最低价/持续天数来自年内K线(可能不是今日, 原样保留)
            if low is None:
                cand = [c for c in hist_closes if c is not None] + [r["close"]]
                low = min(cand)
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
                cand = [c for c in hist_closes if c is not None] + [r["close"]]
                low = min(cand)
            if ep.get("ongoing"):
                low_date = "进行中 今日"
                low = min(low, r["close"])
            if not days:
                try:
                    days = (dt.date.today() - dt.date.fromisoformat(ep["peak_date"])).days
                except ValueError:
                    days = 0
        max_dd = (low / peak - 1) * 100 if (low and peak) else 0
        # 新低高亮
        row_cls, tag = "", ""
        if new_low.get(k):
            row_cls, tag = ' class="newlow"', ' <span class="tag">新低</span>'
        spark = _spark(hist_all.get(k, {}).get("closes", []))
        is_mon = bool(ep.get("monitor"))
        band = _mon_band(r["close"], peak)
        if is_mon:
            row_cls = (f' class="mon b{band}"' if not row_cls
                       else f' class="mon b{band} newlow"')
            tag += ' <span class="mtag">监控</span>'
            if band:
                tag += f' <span class="btag b{band}">跌破{band}%</span>'
            # 运行期若创过更低, 用运行期值和日期
            rl = runtime_lows.get(k)
            if rl and _lv(rl) < low:
                low, low_date = _lv(rl), _dt(rl) or low_date
            # [监控数据四舍五入保留整数位]
            peak_s, low_s, close_s = f"{round(peak)}", f"{round(low)}", f"{round(r['close'])}"
            lv1, lv2 = f"{round(peak*0.3)}", f"{round(peak*0.2)}"
        else:
            peak_s, low_s, close_s = _n(peak), _n(low), _n(r["close"])
            lv1, lv2 = f"{round(peak*0.3)}", f"{round(peak*0.2)}"   # 70/80位同样取整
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
.btag{{font-size:11px;border-radius:3px;padding:0 4px;margin-left:4px}}
.btag.b50{{color:#d29922;border:1px solid #d29922}}
.btag.b60{{color:#f0883e;border:1px solid #f0883e}}
.btag.b70{{color:#f85149;border:1px solid #f85149}}
.btag.b80{{color:#ff4d6d;border:1px solid #ff4d6d}}
.ong td{{background:#161b22}} .err{{color:#ff8a65}}
.legend{{color:#7d8590;font-size:12px;margin-top:10px;line-height:1.8}}
</style></head><body>
<h1>《历史最大回撤》监控台 <span>更新于 {today} · 数据快照存于 data/history.json</span></h1>
<table><tr><th>指数</th><th>最高年</th><th>最大跌幅</th><th>最高日期</th><th>最高</th><th>最低日期</th><th>最低</th><th>持续天数</th><th>70位</th><th>80位</th><th>今日点位</th><th>指数代码</th><th>来源</th></tr>
{chr(10).join(trs)}
</table>
<p class="legend">
<b>列口径</b>：最高 = 该轮顶点的盘中最高点位；最低 = 顶点之后的盘中最低点位；
最大跌幅 = 最低/最高-1；持续天数 = 最高日期到最低日期的自然日天数（进行中按至今日计）；
70位 = 最高×30%，80位 = 最高×20%（代表再跌到该点位即为跌去 70%/80%）；
今日点位 = 最近一次收盘价（每日收盘后更新）。<br>
<b>颜色</b>：🔴最高列 ／ 🟢最低列 ／ 蓝底行 = <b>监控项</b>（顶点默认取今年最高点；中证红利、证券公司以 2024 年高点为顶点，见“最高日期”列）｜
监控行左边框与徽标按当前回撤档位：<span style="color:#d29922">50%</span> /
<span style="color:#f0883e">60%</span> / <span style="color:#f85149">70%</span> /
<span style="color:#ff4d6d">80%</span>｜🟠橙底 = 今日收盘创监控以来新低<br>
<b>说明</b>：历史周期（非蓝底行）仅展示、不推送提醒；仅监控项跌破档位时才触发微信推送。
今日点位抓取失败时沿用最近一次有效收盘，并在其后标注 <span class="stale">（日期收盘）</span>。
数据快照存于 <b>data/history.json</b>，每日不丢。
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
