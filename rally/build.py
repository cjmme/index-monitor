# -*- coding: utf-8 -*-
"""每日更新的《历史最大涨幅》仪表盘（与回撤页严格对称，方向反过来）。

数据源（只读，零抓取、零缓存）：
  - common/episodes.json  : 历史涨幅行 = 本行 low → 下一行的 peak（15 品种 / 26 段）
  - rally/data/state.json : 监控行 = low → high / high_date（涨幅页独立 state，由 monitor.py 一次抓取喂两边生成）

口径：
  - 历史涨幅 = 下一行 peak / 本行 low − 1（已完成的一轮，正整数）
  - 监控行四段链(L1全局最低→H1其后最高→L2起涨点→H2本波峰值)：
    「最低」列按品种状态分两种: 还在创新低(L2==as_of)显示当日低点L2(避免像上证显示2019幽灵K线);
    已反弹(L2<as_of)显示历史最低点L1(如中证医疗 2024-09-18/5332)。「最高」列 = H2(本波峰值)。
    监控涨幅 = 当前点位/L2 − 1（「距今」口径, 反映从起涨点反弹到现在的幅度, 随行情变动；
    因最低列与涨幅基准可能不是同一个低点, 两列数值可能不对应, 已在涨幅单元格提示里说明）。
    独立计算, 不同步回撤谷底。
  - 新高标签: high_date == as_of（本波峰值在最新日）且不在创新低(low_date != as_of)；
    起涨点就是今天(还在跌)的品种涨幅≈0，不亮新高。
  - 突破档位: 20 / 50 / 100 / 200% 四档（对称回撤页跌破档）
  - 归档: 涨幅页不做独立归档，统一走回撤页；此页归档按钮只复制周期 ID
"""
import datetime as dt
import json
from pathlib import Path

BASE = Path(__file__).parent
ROOT = BASE.parent
EPISODES_FILE = ROOT / "common" / "episodes.json"
STATE_FILE = ROOT / "rally" / "data" / "state.json"
DD_STATE_FILE = ROOT / "drawdown" / "data" / "state.json"   # 仅用于补齐抓不到行情的海外品种占位行

SRC_CN = {"tencent": "腾讯", "csindex": "中证官网", "cnindex": "国证官网",
          "cnindex+rt": "国证官网+腾讯实时", "csindex+rt": "中证官网+腾讯实时",
          "tencent+rt": "腾讯(实时)", "eastmoney+rt": "东财+腾讯实时",
          "sina_hk+rt": "新浪+腾讯实时",
          "eastmoney": "东财", "sina_hk": "新浪",
          "nikkei": "日经官网", "yahoo": "Yahoo", "ytd": "—"}

BANDS = (20, 50, 100, 200)   # 突破档位（%）


def _is_date(d):
    d = str(d or "")
    return len(d) == 10 and d[4] == "-" and d[7] == "-" and d[:4].isdigit() \
        and d[5:7].isdigit() and d[8:].isdigit()


def _pt(v, dec=False, comma=False):
    """点位格式化: dec 品种保留原始小数(含 dec 标记的海外小点位), 其余四舍五入取整。"""
    if v is None:
        return "—"
    if dec:
        if isinstance(v, int):
            return str(v)
        s = f"{round(float(v), 6):.6f}".rstrip("0")
        return s + "0" if s.endswith(".") else s
    n = round(float(v))
    return f"{n:,}" if comma else str(n)


def _band(gain_pct):
    """当前涨幅所处档位: 返回 0/20/50/100/200（未达20%返回0）。"""
    b = 0
    for t in BANDS:
        if gain_pct >= t:
            b = t
    return b


def _days(lo_date, hi_date):
    try:
        return (dt.date.fromisoformat(hi_date) - dt.date.fromisoformat(lo_date)).days
    except (ValueError, TypeError):
        return 0


def load_data():
    """返回 (历史行, 监控行, close_by_idx, today)。两份数据源都是只读。"""
    eps = json.loads(EPISODES_FILE.read_text(encoding="utf-8"))["episodes"]
    state = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
    mon = state.get("monitor", {})
    last_close = state.get("last_close", {})
    # 回撤 state 仅用于补齐: 海外品种日线源限流时涨幅 state 无记录, 用回撤 low 生成涨幅 0 占位行
    dd_state = json.loads(DD_STATE_FILE.read_text(encoding="utf-8")) if DD_STATE_FILE.exists() else {}
    dd_mon = dd_state.get("monitor", {})
    today = dt.date.today().isoformat()

    # 同一 idx 的收盘价相同（不同顶点 key 指向同一当日收盘），按 idx 建索引
    close_by_idx = {}
    for k, v in last_close.items():
        idx = k.split("@")[0]
        close_by_idx[idx] = v

    dec_by_code = {e["code"]: bool(e.get("dec")) for e in eps}

    # —— 历史行: 按 code 分组, 本行 low → 下一行 peak ——
    groups = {}
    for e in eps:
        groups.setdefault(e["code"], []).append(e)
    hist = []
    for code, rows in groups.items():
        for a, b in zip(rows, rows[1:]):
            if not _is_date(a.get("low_date")) or not _is_date(b.get("peak_date")):
                continue
            if b["peak_date"] <= a["low_date"]:
                continue                      # 下一峰必须在本行谷底之后
            if not a.get("low") or not b.get("peak"):
                continue
            hist.append({
                "idx": a["idx"], "code": code, "src": a.get("src"),
                "yr": a["low_date"][:4],
                "low_date": a["low_date"], "low": a["low"],
                "peak_date": b["peak_date"], "peak": b["peak"],
                "days": _days(a["low_date"], b["peak_date"]),
                "dec": dec_by_code.get(code, False),
                "role": "history",
            })

    # —— 监控行: 从涨幅页自己的 state 读四段链（零抓取）——
    # 四段链: L1(全局最低) → H1(其后最高) → L2(起涨点) → H2(本波峰值)
    #   - 「最低」列显示 L1(历史最低点, 与线上旧版一致) —— disp_low/disp_low_date
    #   - low/low_date 仍是 L2(起涨点), 供"距今涨幅"计算(当前点位/L2−1)
    #   - 「最高」列显示 H2(high/high_date)
    mons = []
    for code, info in mon.items():
        low = info.get("low")            # L2 起涨点
        rh = info.get("high")            # H2 本波峰值
        ld = info.get("low_date")
        rhd = info.get("high_date")
        if not low or not _is_date(ld):
            continue
        # 显示用最低: 按品种状态分两种（两者情况不同, 不能用一条规则）:
        #   - 还在创新低(起涨点 L2 == as_of, 即今天仍在跌): 显示 L2(当天低点), 不用陈年 L1,
        #     否则像上证会显示 2019 年的幽灵K线日期(周六)——那种旧低点对此品种已无意义。
        #   - 已反弹离开谷底(L2 < as_of): 显示 L1(历史最低点, 与线上旧版一致), 如中证医疗 2024-09-18/5332。
        # 无 l1 字段(海外源限流)或日期无效的品种兜底用 L2。
        as_of = info.get("as_of")
        is_newlow = bool(as_of and ld == as_of)
        dlow = info.get("l1")
        dld = info.get("l1_date")
        if is_newlow or not dlow or not _is_date(dld):
            dlow, dld = low, ld
        # 兜底: 日线源限流导致本次未写入 high 时, 用谷底自身(涨幅 0),
        # 保证全部监控品种都有行——与回撤页"沿用缓存兜底"一致, 不误报反弹。
        if not rh or not _is_date(rhd):
            rh, rhd = low, ld
        mons.append({
            "idx": info["idx"], "code": code, "src": info.get("src"),
            "yr": dld[:4],
            "low_date": ld, "low": low,                       # 起涨点 L2(涨幅用)
            "disp_low_date": dld, "disp_low": dlow,           # 全局最低 L1(显示用)
            "peak_date": rhd, "peak": rh,
            "days": _days(ld, rhd),
            "as_of": info.get("as_of", ""),
            "high_date": info.get("high_date", ""),
            "dec": dec_by_code.get(code, False),
            "role": "monitor",
        })

    # 补齐: 回撤 state 有、但涨幅 state 完全没有的品种(海外源限流), 用回撤 low 占位(涨幅 0)。
    # 待源恢复后 rally scan 会用正确的四段链覆盖该记录, 占位行自动消失。
    have = {m["code"] for m in mons}
    for code, info in dd_mon.items():
        if code in have:
            continue
        low = info.get("low")
        ld = info.get("low_date")
        if not low or not _is_date(ld):
            continue
        mons.append({
            "idx": info["idx"], "code": code, "src": info.get("src"),
            "yr": ld[:4],
            "low_date": ld, "low": low,
            "disp_low_date": ld, "disp_low": low,   # 占位行无 l1, 用回撤谷底兜底
            "peak_date": ld, "peak": low,
            "days": 0,
            "as_of": info.get("as_of", ""),
            "high_date": info.get("high_date", ""),
            "dec": dec_by_code.get(code, False),
            "role": "monitor",
        })

    return hist, mons, close_by_idx, today


def build_html(today):
    hist, mons, close_by_idx, today = load_data()

    # 按 code 分组: 历史行按谷底日期升序, 监控行跟在该组最后（与回撤页一致）
    order = []
    grouped = {}
    for r in hist + mons:
        c = r["code"]
        if c not in grouped:
            grouped[c] = []
            order.append(c)
        grouped[c].append(r)
    rows = []
    for c in order:
        grp = grouped[c]
        hs = sorted((r for r in grp if r["role"] == "history"), key=lambda r: r["low_date"])
        ms = [r for r in grp if r["role"] == "monitor"]
        rows.extend(hs + ms)

    trs = []
    for r in rows:
        is_mon = r["role"] == "monitor"
        lo, hi = r["low"], r["peak"]
        lc = close_by_idx.get(r["idx"])
        cur = lc.get("v") if lc else None
        if is_mon and cur:
            # 方案B: 监控行涨幅 = 当前点位 / 起涨点L2 − 1（实时反弹幅度，随行情每天变动）
            # 「最高」列仍显示本波峰值 H2(r["peak"])，仅涨幅口径改用当前点位。
            gain = (cur / lo - 1) * 100 if lo else 0.0
        else:
            # 历史行(本轮谷底→峰顶) / 无当前点位的监控行: 仍用 峰值/谷底
            gain = (hi / lo - 1) * 100 if (lo and hi) else 0.0
        dec = r["dec"]
        tag = ""

        if is_mon:
            # 新高: 本波峰值 H2 出现在最新日(peak_date == as_of), 且起涨点不是今天。
            # 起涨点就是今天(low_date == as_of, 还在跌)的品种涨幅≈0, 亮"新高"会误导, 故抑制。
            is_newlow = bool(r["as_of"] and r["low_date"] == r["as_of"])
            new_high = bool(r["as_of"] and r["peak_date"] == r["as_of"] and not is_newlow)
            band = _band(gain)
            if new_high:
                tag += ' <span class="tag">新高</span>'
            # 归档按钮: 只复制周期 ID, 归档动作统一走回撤页
            k = f'{r["idx"]}@{r["high_date"]}'
            tag += (f' <span class="mtag archbtn" title="点击复制周期ID，再到 Actions 归档（走回撤页）：{k}"'
                    f' onclick="arch(this,\'{k}\')">'
                    f'<b class="m1">监控</b><b class="m2">归档</b></span>')
            if band:
                tag += f' <span class="btag b{band}">突破{band}%</span>'
            row_cls = f' class="mon b{band}{" newhigh" if new_high else ""}"'
            # 「最低」列显示全局最低 L1(disp), 涨幅仍按起涨点 L2(lo) 算
            low_s, peak_s = _pt(r["disp_low"], dec), _pt(hi, dec)
            low_date_s = r["disp_low_date"]
            peak_date_s = r["peak_date"]
        else:
            row_cls = ""
            low_s, peak_s = _pt(lo, dec, True), _pt(hi, dec, True)
            low_date_s = r["low_date"]
            peak_date_s = r["peak_date"]

        if lc:
            cur_s = _pt(lc.get("v"), dec, not dec)
            d = lc.get("d", "")
            if d and d != today:
                cur_s += f'<span class="stale">（{d}收盘）</span>'
        else:
            cur_s = "—"

        # 监控行涨幅是「距今」口径(当前点位/起涨点-1), 与「最低」「最高」列都不同, 加提示区分
        if is_mon:
            mon_is_newlow = bool(r["as_of"] and r["low_date"] == r["as_of"])
            low_col_note = ("当日低点（仍在创新低）" if mon_is_newlow
                            else f"历史最低点 {_pt(r['disp_low'], dec)}@{r['disp_low_date']}")
            # 方案A: 涨幅单元格内嵌起涨点L2小字, 不新增列(避免拥挤), 让"涨幅基准"一眼可见
            l2_s = _pt(lo, dec)
            gain_s = (f'<td class="gain" title="距今涨幅 = 当前点位 / 本波起涨点 − 1（随行情每天变动）；'
                      f'起涨点 {l2_s}@{r["low_date"]}。'
                      f'最低列={low_col_note}；最高列=本波峰值">'
                      f'<span class="hint">距今</span>{gain:.0f}%'
                      f'<span class="l2p">起涨 {l2_s}</span></td>')
        else:
            gain_s = f'<td class="gain">{gain:.0f}%</td>'

        trs.append(
            f'<tr{row_cls}><td class="name">{r["idx"]}{tag}</td><td>{r["yr"]}</td>'
            f'{gain_s}<td>{low_date_s}</td><td class="lowc">{low_s}</td>'
            f'<td>{peak_date_s}</td><td class="peak">{peak_s}</td><td>{r["days"]}</td>'
            f'<td class="cur">{cur_s}</td>'
            f'<td class="code">{r["code"]}</td><td>{SRC_CN.get(r["src"],"—")}</td></tr>')

    return f"""<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<title>历史最大涨幅 · {today}</title><style>
body{{background:#0a0a0a;color:#ccc;font-family:'SF Mono',Consolas,'Microsoft YaHei',monospace;margin:20px}}
h1{{font-size:19px;color:#eee}} h1 span{{color:#8b949e;font-size:13px}}
table{{border-collapse:collapse;font-size:12.5px;width:100%}}
th,td{{padding:4px 9px;border-bottom:1px solid #1c2128;text-align:center;white-space:nowrap}}
th{{color:#7d8590;border-bottom:1px solid #30363d}} td.name{{text-align:left;color:#e6edf3;font-weight:bold}}
.gain{{color:#f85149;font-weight:bold}} .cur{{color:#e3b341;font-weight:bold}}
.hint{{color:#7d8590;font-size:9px;font-weight:normal;margin-right:3px}}
.l2p{{color:#7d8590;font-size:9px;font-weight:normal;margin-left:4px;white-space:nowrap}}
.peak{{color:#f85149;font-weight:bold}} .lowc{{color:#3fb950;font-weight:bold}}
.code{{color:#8b949e}} .stale{{color:#f0883e;font-size:10px;margin-left:6px;font-weight:normal}}
.tag{{color:#ff4d6d;font-size:11px;font-weight:bold}}
.mon td{{background:#0d2b45;border-left:3px solid #1f6feb}}
.mon.b20 td{{background:#2d2410;border-left-color:#d29922}}
.mon.b50 td{{background:#33230f;border-left-color:#f0883e}}
.mon.b100 td{{background:#3a1a17;border-left-color:#f85149}}
.mon.b200 td{{background:#3d1226;border-left-color:#ff4d6d}}
.mon.newhigh td{{background:#3d1226}}
.mtag{{color:#58a6ff;font-size:11px;border:1px solid #1f6feb;border-radius:3px;padding:0 4px;margin-left:4px}}
.mtag.archbtn{{cursor:pointer}}
.mtag .m2{{display:none}}
.mtag.archbtn:hover{{color:#f0883e;border-color:#f0883e}}
.mtag.archbtn:hover .m1{{display:none}}
.mtag.archbtn:hover .m2{{display:inline}}
.btag{{font-size:11px;border-radius:3px;padding:0 4px;margin-left:4px}}
.btag.b20{{color:#d29922;border:1px solid #d29922}}
.btag.b50{{color:#f0883e;border:1px solid #f0883e}}
.btag.b100{{color:#f85149;border:1px solid #f85149}}
.btag.b200{{color:#ff4d6d;border:1px solid #ff4d6d}}
.legend{{color:#7d8590;font-size:12px;margin-top:10px;line-height:1.8}}
.tools{{margin:10px 0;display:flex;gap:10px;align-items:center}}
.tools button{{background:#161b22;color:#8b949e;border:1px solid #30363d;
    padding:3px 10px;border-radius:6px;cursor:pointer;font-size:11px;font-family:inherit}}
.tools button:hover{{color:#c9d1d9;border-color:#8b949e}}
.tools span{{color:#6e7681;font-size:11px}}
</style></head><body>
<h1>《历史最大涨幅》监控台 <span>更新于 {today}</span></h1>
<div class="tools">
  <button onclick="openActions()">打开 Actions 运行页</button>
  <span id="tip">涨幅页不独立归档；鼠标移到监控行“监控”标签变成“归档”，点击复制周期 ID，再到回撤页的 Actions 归档即可</span>
</div>
<script>
function arch(btn, id){{
  navigator.clipboard.writeText(id).then(function(){{
    document.getElementById('tip').textContent = '已复制：' + id + '（到 Actions → daily → archive 粘贴运行，归档走回撤页）';
  }});
}}
function openActions(){{
  window.open('https://github.com/cjmme/index-monitor/actions/workflows/daily.yml','_blank');
}}
</script>
<table><tr><th>指数</th><th>最低年</th><th>最大涨幅</th><th>最低日期</th><th>最低</th><th>最高日期</th><th>最高</th><th>持续天数</th><th>今日点位</th><th>指数代码</th><th>来源</th></tr>
{chr(10).join(trs)}
</table>
<p class="legend">
<b>列口径</b>：历史行 = 本轮谷底 → 其后峰顶（来自 episodes.json 现值配对），涨幅 = 峰顶/谷底-1；监控行 = 四段链「全局最低① → 其后最高② → 再跌下来的最低③(起涨点) → 再涨的最高④(本波峰值)」，
「最低」列：还在创新低的品种显示③当日低点，已反弹的品种显示①历史最低点；「最高」列 = ④本波峰值；涨幅 = 当前点位/③起涨点-1（「距今」实时幅度，涨幅格内「起涨 xxx」即③起涨点，鼠标悬停可见起涨日期与最低列口径）；持续天数 = 起涨点到本波峰值的自然日天数；今日点位 = 最近一次收盘价。<br>
<b>颜色</b>：涨幅/最高 = <span style="color:#f85149">红</span>，最低 = <span style="color:#3fb950">绿</span>（A 股涨红跌绿）｜
监控行左边框与徽标按涨幅档位：<span style="color:#d29922">20%</span> /
<span style="color:#f0883e">50%</span> / <span style="color:#f85149">100%</span> /
<span style="color:#ff4d6d">200%</span>｜红底 + “新高” = 本波峰值出现在最新数据日。<br>
<b>说明</b>：涨幅页读自己的 rally/data/state.json 与 episodes.json，不额外抓行情（与回撤页共用同一次抓取的缓存）；归档统一走回撤页，归档后本页自动同步新增一段历史涨幅。
单行品种暂无历史涨幅行，每归档一次即补齐一段。
</p></body></html>"""


def main():
    html = build_html(dt.date.today().isoformat())
    out = BASE / "dashboard.html"
    out.write_text(html, encoding="utf-8")
    hist, mons, _, _ = load_data()
    print(f"已生成 {out}（历史行 {len(hist)} / 监控行 {len(mons)}）")


if __name__ == "__main__":
    main()
