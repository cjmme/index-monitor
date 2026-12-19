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
QUARTER_DIR = BASE / "data" / "quarterly"
INDEX_DIR = BASE / "data" / "index"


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


def apply_adjustments(shares):
    """份额折算复权：对发生份额合并/拆分的 ETF，把折算日之前的份额乘以比例，
    使其与折算后口径可比（类比股票前复权）。
    - 事件表来自 config.json 的 adjustments: [{code, date, ratio, note}]
    - ratio = 折算后/折算前（如 510310 份额合并 0.49977589）。
    - 同一 ETF 多次折算：按日期从晚到早，逐段累乘（早于某次折算的份额需乘该次及之后所有比例）。
    - 直接原地修改 shares[code][date]（单位：份）。
    """
    events = CONF.get("adjustments", [])
    if not events:
        return
    by_code = {}
    for ev in events:
        by_code.setdefault(ev["code"], []).append(ev)
    for code, evs in by_code.items():
        if code not in shares:
            continue
        # 从晚到早排序
        evs = sorted(evs, key=lambda e: e["date"], reverse=True)
        for d in list(shares[code]):
            f = 1.0
            for ev in evs:
                if d < ev["date"]:  # 折算日之前的份额需要调整
                    f *= float(ev["ratio"])
            if f != 1.0:
                shares[code][d] = round(shares[code][d] * f, 4)


apply_adjustments(SHARES)


def load_quarter():
    """读 data/quarterly/*.csv → {code: {date: 份额(份)}}（季度末总份额）。"""
    out = {}
    if not QUARTER_DIR.exists():
        return out
    for p in sorted(QUARTER_DIR.glob("*.csv")):
        m = {}
        with p.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    m[row["date"]] = float(row["shares"])
                except (ValueError, TypeError, KeyError):
                    continue
        out[p.stem] = m
    return out


# 季度CSV(天天基金, 2011年起)曾用于给创业板5只展示ETF补早期历史, 并用虚线拼接季度+日线。
# 现该5只已全部补齐日频份额(2023-10起, 777个交易日), 季度拼接不再需要:
# 它会让2023-10之前只剩稀疏季度点且强制虚线, 与"统一纯日频实线"口径不符, 故停用。
# 保留 load_quarter() 与 data/quarterly/ 备查, 未来若需恢复改回 load_quarter() 即可。
QUARTER = {}  # 曾为 load_quarter(); 创业板已全量日频, 停用季度拼接


def load_index():
    """读 data/index/{key}.csv → {key: {date: 指数收盘点位}}（价格指数）。"""
    out = {}
    if not INDEX_DIR.exists():
        return out
    for p in sorted(INDEX_DIR.glob("*.csv")):
        m = {}
        with p.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    m[row["date"]] = float(row["close"])
                except (ValueError, TypeError, KeyError):
                    continue
        out[p.stem] = m
    return out


INDEX = load_index()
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
    """按周/月/季聚合: 取每个周期最后一个交易日的份额(期末值), 连成线。
    pts: [[date, 亿份], ...] 已按日期升序。返回同格式。"""
    if gran == "day" or len(pts) < 2:
        return pts
    buckets = {}
    for d, v in pts:
        y, m, dd = map(int, d.split("-"))
        if gran == "week":
            iso = dt.date(y, m, dd).isocalendar()
            key = f"{iso[0]}-W{iso[1]:02d}"
        elif gran == "month":
            key = f"{y}-{m:02d}"
        else:  # quarter
            key = f"{y}-Q{(m-1)//3+1}"
        buckets[key] = [d, v]  # 后写覆盖 → 期末最后一个交易日
    return [buckets[k] for k in sorted(buckets)]


def build_totals(blocks, series):
    """板块合计线：板块内相关 ETF 按日期对齐求和，从「基准齐全日」归一到 1。

    两种篮子口径（config 里配了 universe 才启用第二种）：
      1) 仅 funds（默认，其他板块）：共同齐全日 = 所有展示 ETF 都有数据的第一天，
         避免纳入数量变化造成虚假跳升。
      2) universe（全量，如沪深300 30只）：方案A——
         - 基准篮子 = 数据天数达到板块最大天数 80% 的长历史 ETF（如沪市23只）；
         - 起点 = 基准篮子全部齐全的第一天（保留 2023 起的长历史）；
         - 每个日期的合计 = 当天「所有有数据的 universe ETF」之和，
           深市短历史 ETF 在数据齐备后自动并入尾部，口径前后略有差异但趋势连续。
    - 返回 {key: {gran: [[date, norm, actual_yi], ...], '_dashed': bool}}
      norm=归一值(右轴), actual_yi=当日实际合计亿份(tooltip 用)。
    - 创业板(有季度CSV)在 day/week/month 把季度点并入各只序列后再对齐求和。
    """
    totals = {}
    for b in blocks:
        funds = [f["code"] for f in b["funds"]]
        universe = b.get("universe_codes") or funds  # 全量篮子（若有）否则退回 funds
        use_universe = bool(b.get("universe_codes"))
        has_q = any(c in QUARTER for c in universe)
        # 基准篮子: 全量模式下取长历史 ETF 定起点；否则用全部
        if use_universe:
            lens = {c: len(series.get(c, {}).get("day", [])) for c in universe}
            maxlen = max(lens.values()) if lens else 0
            core = ([c for c in universe if lens[c] >= maxlen * 0.8]
                    if maxlen else universe)
        else:
            core = universe
        per = {}
        for gran in ("day", "week", "month", "quarter"):
            maps = []
            for c in universe:
                m = {d: v for d, v in series.get(c, {}).get(gran, [])}
                if gran != "quarter" and c in QUARTER:
                    for d, v in series.get(c, {}).get("quarter", []):
                        if d not in m:
                            m[d] = v  # 季度历史采样点补齐早期
                maps.append((c, m))
            maps = [(c, m) for c, m in maps if m]
            if not maps:
                per[gran] = []
                continue
            if use_universe:
                # 起点 = 基准篮子全部齐全的第一天
                core_maps = [m for c, m in maps if c in core]
                if not core_maps:
                    per[gran] = []
                    continue
                common = set(core_maps[0])
                for m in core_maps[1:]:
                    common &= set(m)
                start = min(common) if common else None
                if not start:
                    per[gran] = []
                    continue
                # 合计 = 当天所有有数据的 ETF 之和（深市到位后自动并入）
                all_dates = sorted({d for c, m in maps for d in m if d >= start})
                sums = [(d, round(sum(m[d] for c, m in maps if d in m), 4))
                        for d in all_dates]
            else:
                common = set(maps[0][1])
                for c, m in maps[1:]:
                    common &= set(m)
                common = sorted(common)
                if not common:
                    per[gran] = []
                    continue
                sums = [(d, round(sum(m[d] for c, m in maps), 4)) for d in common]
            base = sums[0][1] if sums else 0
            per[gran] = ([[d, round(v / base, 4), v] for d, v in sums]
                         if base and base > 0 else [])
        per["_dashed"] = has_q
        totals[b["key"]] = per
    return totals


def build():
    codes = []  # 需读份额序列的全部代码 = funds ∪ universe（合计线用）
    for g in CONF["groups"]:
        for f in g["funds"]:
            if f["code"] not in codes:
                codes.append(f["code"])
        for u in g.get("universe", []):
            if u["code"] not in codes:
                codes.append(u["code"])
    close = fetch_close(codes)

    # 所有可用交易日(并集, 排序)
    all_dates = sorted({d for c in SHARES for d in SHARES[c]})
    if not all_dates:
        raise SystemExit("无份额数据, 请先运行 fetch.py")
    # 全局起点: 沪市ETF最早日期(2023-11-24), 是各板块展示线的共同起点。
    # 深市接口历史更长(2023-10起), 创业板/中证1000展示线会显示到10月; 仅对这些板块
    # 展示线单独裁到该起点以与其他板块一致, 不动 all_dates/合计线(避免core篮子阈值漂移)。
    sh_dates = [d for c in SHARES if c.startswith(("5", "6")) for d in SHARES[c]]
    global_start = min(sh_dates) if sh_dates else (all_dates[0] if all_dates else None)
    aligned_fund_codes = {f["code"] for g in CONF["groups"] if g["key"] in ("cyb", "zz1000")
                          for f in g.get("funds", [])}
    last_date = all_dates[-1]

    # 组装 JS 数据: {code: {gran: [[date, 亿份], ...]}}
    # 日=每日; 周=每周最后交易日; 月=每月最后交易日(取期末一点连成线)
    series = {}
    for c in codes:
        daily = [[d, round(SHARES[c][d] / 1e8, 4)]
                 for d in all_dates if d in SHARES.get(c, {})]
        # 展示线起点对齐: 深市数据可追到2023-10, 裁到沪市共同起点2023-11-24,
        # 与其他板块展示线口径一致(数据本身保留, 仅前端展示裁剪)。
        if c in aligned_fund_codes and global_start:
            daily = [p for p in daily if p[0] >= global_start]
        # 季度: 有季度CSV(创业板5只)直接用; 其余从日线resample出季末点
        if c in QUARTER:
            quarter = [[d, round(v / 1e8, 4)] for d, v in sorted(QUARTER[c].items())]
        else:
            quarter = resample(daily, "quarter")
        series[c] = {
            "day": daily,
            "week": resample(daily, "week"),
            "month": resample(daily, "month"),
            "quarter": quarter,
        }

    # 基准指数归一化序列: {指数code: {name, 各粒度序列}}。
    # 每个板块可配多条指数(多品种), 每条独立开关; 同一指数被多板块共用时只算一次。
    # 基准 = 全体份额序列的最早日期, 归一到 1.0; 只取该日期之后的指数点。
    # 指数按粒度 resample, 与份额线在同一横轴上逐点对齐。
    index_series = {}
    index_meta = {}
    global_start = all_dates[0] if all_dates else None
    for g in CONF["groups"]:
        for spec in g.get("indices", []):
            code = spec.get("code")
            if not code or code in index_series or not INDEX.get(code):
                continue
            pts = [[d, v] for d, v in sorted(INDEX[code].items()) if d >= global_start]
            if len(pts) < 2:
                continue
            base = pts[0][1]
            norm = [[d, round(v / base, 4)] for d, v in pts]
            index_series[code] = {
                "day": norm,
                "week": resample(norm, "week"),
                "month": resample(norm, "month"),
                "quarter": resample(norm, "quarter"),
            }
            index_meta[code] = {"name": spec.get("name", code), "code": code}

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
        idx_list = [{"code": sp["code"], "name": sp.get("name", sp["code"])}
                    for sp in g.get("indices", []) if sp.get("code") in index_series]
        blocks.append({
            "key": g["key"], "name": g["name"], "color": g["color"],
            "cards": cards, "funds": funds,
            "index_list": idx_list,
            "universe_codes": [u["code"] for u in g.get("universe", [])],
            "universe_size": len(g.get("universe", [])) or len(funds),
        })

    totals = build_totals(blocks, series)

    # 板块状态判定(近20交易日): 主指数涨跌 × 全量合计份额增减 → 四象限观察标签。
    # 指数用主指数(block.index_list[0]), 份额用全量合计线 day 归一序列。
    STATUS_N = 20
    for b in blocks:
        k = b["key"]
        st = {"label": None, "idx_chg": None, "share_chg": None, "hot": False,
              "start": None, "end": None}
        il = b.get("index_list") or []
        iseq = index_series.get(il[0]["code"], {}).get("day", []) if il else []
        tseq = totals.get(k, {}).get("day", [])
        if len(iseq) >= STATUS_N + 1 and len(tseq) >= STATUS_N + 1:
            # 按日期对齐取截止 last_date 的最近 N 交易日(两者都用各自序列末尾 N+1 点)
            ix_chg = (iseq[-1][1] / iseq[-1 - STATUS_N][1] - 1) * 100 if iseq[-1 - STATUS_N][1] else None
            sh_chg = (tseq[-1][1] / tseq[-1 - STATUS_N][1] - 1) * 100 if tseq[-1 - STATUS_N][1] else None
            if ix_chg is not None and sh_chg is not None:
                up, inc = ix_chg >= 0, sh_chg >= 0
                label = {(True, True): "上涨增份", (False, True): "逆势增份",
                         (True, False): "上涨减份", (False, False): "下跌减份"}[(up, inc)]
                st = {"label": label, "idx_chg": round(ix_chg, 2),
                      "share_chg": round(sh_chg, 2), "hot": (label == "逆势增份"),
                      "start": tseq[-1 - STATUS_N][0], "end": tseq[-1][0]}
        b["status"] = st

    return render(blocks, series, last_date, index_series, index_meta, totals)


def render(blocks, series, last_date, index_series=None, index_meta=None, totals=None):
    # 方案A: 共享公共 echarts.min.js（发布时复制到站点根目录），加载失败才回退 CDN
    js = ('<script src="echarts.min.js"></script>'
          '<script>if(typeof echarts==="undefined"){document.write('
          '\'<script src="https://cdn.staticfile.org/echarts/5.5.0/echarts.min.js">'
          '<\\/script>\');}</script>'
          '<script>if(typeof echarts==="undefined"){document.write('
          '\'<script src="https://cdn.jsdelivr.net/npm/echarts@5.5.0/dist/echarts.min.js">'
          '<\\/script>\');}</script>')

    payload = json.dumps({"blocks": blocks, "series": series,
                          "qcodes": sorted(QUARTER),
                          "index_series": index_series or {},
                          "index_meta": index_meta or {},
                          "totals": totals or {}},
                         ensure_ascii=False, separators=(",", ":"))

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
                f'</div>')
        # 板块状态卡片(近20交易日四象限): 放在5只ETF卡片之前
        status_html = ''
        st = b.get("status") or {}
        if st.get("label"):
            sc = {"上涨增份": "#c0392b", "逆势增份": "#8e44ad",
                  "上涨减份": "#d68910", "下跌减份": "#2ecc71"}[st["label"]]
            hot = " hot" if st.get("hot") else ""
            star = '<span class="ststar">★</span> ' if st.get("hot") else ''
            icls = "up" if st["idx_chg"] >= 0 else "down"
            scls = "up" if st["share_chg"] >= 0 else "down"
            date_range = (f'近20日 {st["start"]} ~ {st["end"]}'
                          if st.get("start") and st.get("end") else "近20日")
            status_html = (
                f'<div class="status-card{hot}" style="--sc:{sc}">'
                f'<div class="st-left"><span class="st-badge">{star}{st["label"]}</span>'
                f'<span class="st-sub">{date_range} · 指数×份额</span></div>'
                f'<div class="st-right">'
                f'<span class="st-metric">指数 <b class="{icls}">{st["idx_chg"]:+.2f}%</b></span>'
                f'<span class="st-metric">份额 <b class="{scls}">{st["share_chg"]:+.2f}%</b></span>'
                f'</div></div>')
        # 日/周/月 切换按钮(每个板块一组)
        switcher = (
            f'<span class="gran" data-gran-for="{b["key"]}">'
            f'<button class="gbtn active" data-gran="day" data-block="{b["key"]}">日</button>'
            f'<button class="gbtn" data-gran="week" data-block="{b["key"]}">周</button>'
            f'<button class="gbtn" data-gran="month" data-block="{b["key"]}">月</button>'
            f'<button class="gbtn" data-gran="quarter" data-block="{b["key"]}">季</button>'
            f'</span>')
        idx_toggle = ''
        if b.get("index_list"):
            # 多个指数独立勾选, 主指数(第一个)默认勾选; 放在 details 里做下拉菜单
            opts = ''.join(
                f'<label class="idxopt"><input type="checkbox" class="idxchk" '
                f'data-block="{b["key"]}" data-code="{sp["code"]}" value="{sp["code"]}"'
                f'{" checked" if i == 0 else ""}>'
                f'{sp["name"]}</label>'
                for i, sp in enumerate(b["index_list"]))
            idx_toggle = (
                f'<details class="idxmenu"><summary class="idxtoggle">叠加指数 ▾</summary>'
                f'<div class="idxpop"><div class="idxpop-t">基准指数（右轴，起点=1）</div>'
                f'{opts}</div></details>')
        parts.append(
            f'<section class="block" data-block="{b["key"]}" style="border-top:5px solid {b["color"]}">'
            f'<div class="bhead" style="background:{b["color"]}">'
            f'<span class="bname">{b["name"]}</span>'
            f'<span class="bmeta">'
            f'{("合计基于 " + str(b.get("universe_size") or len(b["funds"])) + " 只 · 展示 " + str(len(b["funds"])) + " 只") if b.get("universe_codes") else (str(len(b["funds"])) + " 只")}'
            f' · {last_date}</span>'
            f'{idx_toggle}{switcher}</div>'
            f'{status_html}'
            f'<div class="cards">{"".join(cards_html)}</div>'
            f'<div class="panel"><div class="ptitle">总份额变化曲线（全部）'
            f'<span class="plegend">黑粗线=板块合计（右轴①，起点=1）· 彩虚线=指数（右轴②独立缩放，起点=1）· 细彩线=单只（左轴，亿份）</span></div>'
            f'<div class="chart big" id="total_{b["key"]}"></div></div>'
            f'</section>')

    body = "".join(parts)

    # 折算复权说明（仅当配置了 adjustments 时显示）
    adj_notes = CONF.get("adjustments", [])
    adj_note_html = ""
    if adj_notes:
        detail = "；".join(
            f'{a["code"]} {a["date"]} 比例{a["ratio"]}' for a in adj_notes)
        adj_note_html = (f'<div class="adjnote">份额口径：已对发生份额合并/拆分的 ETF 做复权'
                         f'（折算日前的份额按比例调整，使曲线连续可比）；涉及 {detail}。</div>')

    return f"""<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ETF份额追踪 · {last_date}</title>
{js}
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{background:#f5f6f8;color:#222;font-family:'SF Mono',Consolas,'Microsoft YaHei',sans-serif;padding:16px;max-width:1500px;margin:0 auto}}
h1{{font-size:20px;text-align:center;color:#111;margin-bottom:4px}}
.sub{{text-align:center;color:#888;font-size:12px;margin-bottom:6px}}
.adjnote{{text-align:center;color:#a08040;font-size:11px;margin-bottom:16px;line-height:1.5}}
.block{{background:#fff;border-radius:8px;margin-bottom:22px;overflow:hidden;box-shadow:0 1px 4px #0001}}
.bhead{{padding:9px 14px;color:#fff;display:flex;align-items:center;gap:12px}}
.bname{{font-size:15px;font-weight:bold}}
.bmeta{{font-size:11px;opacity:.85;background:#fff3;border-radius:10px;padding:2px 9px}}
.idxmenu{{margin-left:auto;position:relative}}
.idxtoggle{{font-size:11px;color:#fff;cursor:pointer;list-style:none;background:#ffffff2e;border-radius:5px;padding:3px 9px;user-select:none;white-space:nowrap}}
.idxtoggle::-webkit-details-marker{{display:none}}
.idxtoggle:hover{{background:#ffffff45}}
.idxpop{{position:absolute;right:0;top:24px;z-index:20;background:#fff;color:#222;border:1px solid #ddd;border-radius:7px;box-shadow:0 3px 12px #0003;padding:9px 11px;min-width:160px}}
.idxpop-t{{font-size:10px;color:#888;margin-bottom:6px}}
.idxopt{{display:flex;align-items:center;gap:6px;font-size:12px;padding:3px 2px;cursor:pointer;white-space:nowrap}}
.idxopt input{{cursor:pointer}}
.gran{{margin-left:14px;display:inline-flex;background:#0003;border-radius:6px;padding:2px;gap:2px}}
.gbtn{{background:transparent;color:#fff;border:0;border-radius:4px;padding:3px 11px;font-size:11px;cursor:pointer;font-family:inherit;opacity:.75}}
.gbtn:hover{{opacity:1}} .gbtn.active{{background:#fff;color:#222;opacity:1;font-weight:bold}}
.status-card{{margin:14px 14px 0;padding:11px 14px;border:1px solid var(--sc);border-left:4px solid var(--sc);border-radius:7px;background:#fff;display:flex;align-items:center;justify-content:space-between;gap:12px}}
.status-card.hot{{box-shadow:0 0 0 1px var(--sc),0 0 11px rgba(142,68,173,.18)}}
.st-left{{display:flex;align-items:center;gap:12px;flex-wrap:wrap}}
.st-badge{{font-size:13px;font-weight:bold;color:#fff;background:var(--sc);border-radius:14px;padding:3px 12px;white-space:nowrap}}
.ststar{{color:#ffe08a}}
.st-sub{{font-size:10px;color:#999}}
.st-right{{display:flex;gap:18px;white-space:nowrap}}
.st-metric{{font-size:12px;color:#666}}
.st-metric b{{font-size:14px;margin-left:3px}}
@media(max-width:900px){{.status-card{{flex-direction:column;align-items:flex-start}}}}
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
.plegend{{font-weight:normal;color:#999;font-size:10px;margin-left:8px}}
.chart{{width:100%;height:250px}} .chart.big{{height:320px}}
.detail-pair{{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:0 14px 14px}}
.detail{{border:1px solid #eee;border-radius:7px;padding:10px 12px}}
@media(max-width:900px){{.cards{{grid-template-columns:repeat(2,1fr)}}.detail-pair{{grid-template-columns:1fr}}}}
</style></head><body>
<h1>ETF 份额追踪</h1>
<div class="sub">沪深交易所 · 基金规模（清算后数据）　|　数据更新：{last_date}</div>
{adj_note_html}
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
var IDX_ON={{}};  // 每个板块勾选的指数代码 {{key: [code, ...]}}, 默认全空
document.querySelectorAll('.idxchk').forEach(function(ch){{
  var k=ch.getAttribute('data-block');
  (IDX_ON[k]=IDX_ON[k]||[]);
  if(ch.checked) IDX_ON[k].push(ch.getAttribute('data-code'));
}});
var UNIT={{day:'日',week:'周',month:'月',quarter:'季'}};
var ZOOM_N={{day:120,week:52,month:24,quarter:16}};  // 默认显示近 N 周期（季:近16季=4年）

function zoomOpt(gran, withSlider){{
  // 用百分比近似: start = max(0, 1 - N/len)
  var a=ZOOM_N[gran];
  var startPct=function(len){{return gran==='quarter' ? 0 : (len>a ? Math.round((1-a/len)*100) : 0)}};
  var arr=[];
  if(withSlider!==false) arr.push({{type:'slider',bottom:6,height:16,start:0,end:100,
    startValue:undefined,textStyle:{{fontSize:9}},borderColor:'#ccc'}});
  arr.push({{type:'inside',start:0,end:100}});
  return {{arr:arr, startPct:startPct}};
}}

var IDX_COLORS=['#1565c0','#6a1b9a','#00838f','#c62828','#ef6c00','#3949ab'];
var TOTAL_COLOR='#111';  // 板块合计线: 黑色加粗, 与彩色指数区分
function lineOpt(series, names, gran, idxs, total){{
  var z=zoomOpt(gran, true);
  // 日期并集做统一横轴: 数据起点晚的品种在早期为 null(不连线), 而不是按索引错位左对齐
  var dset={{}};
  series.forEach(function(s){{ (s.data||[]).forEach(function(p){{ dset[p[0]]=1 }}) }});
  (idxs||[]).forEach(function(ix){{ (ix.data||[]).forEach(function(p){{ dset[p[0]]=1 }}) }});
  if(total && total.map){{ Object.keys(total.map).forEach(function(d){{dset[d]=1}}) }}
  var dates=Object.keys(dset).sort();
  var byDate=series.map(function(s){{
    var m={{}};
    (s.data||[]).forEach(function(p){{ m[p[0]]=p[1] }});
    // dashed=true: 创业板在日/周/月下的季度+日线拼接, 用虚线且跨缺口相连
    return {{name:s.name, type:'line', data:dates.map(function(d){{return m[d]===undefined?null:m[d]}}),
      showSymbol:false, smooth:true, connectNulls:!!s.dashed,
      lineStyle:{{width:1.5, type:s.dashed?'dashed':'solid'}}}};
  }});
  var hasTotal=!!(total && total.map);
  var hasIdx=!!(idxs && idxs.length);
  var nRight=(hasTotal?1:0)+(hasIdx?1:0);
  // 板块合计线(右轴①, 归一化起点=1, 加粗黑色, 默认显示); 创业板季度拼接用虚线
  if(hasTotal){{
    var tm=total.map;
    byDate.push({{name:total.name, type:'line', yAxisIndex:1, z:6,
      data:dates.map(function(d){{return tm[d]===undefined?null:{{value:tm[d][0],real:tm[d][1]}}}}),
      showSymbol:false, smooth:true, connectNulls:true,
      lineStyle:{{width:3,color:TOTAL_COLOR,opacity:.92,type:total.dashed?'dashed':'solid'}},
      itemStyle:{{color:TOTAL_COLOR}}}});
  }}
  // 叠加板块基准指数(右轴②, 独立缩放, 归一化起点=1.0); 每条指数独立颜色
  (idxs||[]).forEach(function(ix,ii){{
    var im={{}}; (ix.data||[]).forEach(function(p){{ im[p[0]]=p[1] }});
    var col=IDX_COLORS[ii%IDX_COLORS.length];
    byDate.push({{name:ix.name+'（右轴②=1）', type:'line', yAxisIndex:2,
      data:dates.map(function(d){{return im[d]===undefined?null:im[d]}}),
      showSymbol:false, smooth:true, connectNulls:true, z:5,
      lineStyle:{{width:2,color:col,opacity:.85,type:'dashed'}},
      itemStyle:{{color:col}}}});
  }});
  var sp=z.startPct(dates.length);
  z.arr.forEach(function(dz){{dz.start=sp; dz.end=100}});
  return {{
    animation:false,
    tooltip:{{trigger:'axis', formatter:function(ps){{
      if(!ps||!ps.length) return '';
      var head='<div style="font-size:11px;color:#666;margin-bottom:3px">'+ps[0].axisValue+'</div>';
      var rows=ps.map(function(p){{
        var val=p.value;  // 合计线的数值(ECharts 会展平到 .value)
        if(val===null||val===undefined) return '';
        var extra='';
        // 合计线的实际亿份挂在 p.data.real 上(p.value 只是归一化值)
        if(p.data && typeof p.data==='object' && p.data.real!=null)
          extra=' <span style="color:#888">· 合计 '+p.data.real.toFixed(0)+' 亿份</span>';
        var shown=(typeof val==='number')?(+val.toFixed(3)):val;
        return '<div>'+p.marker+p.seriesName+'：'+shown+extra+'</div>';
      }}).join('');
      return head+rows;
    }}}},
    legend:{{type:'scroll',data:names,top:0,textStyle:{{fontSize:10}},
      selected:(function(){{var o={{}};(series||[]).forEach(function(s){{o[s.name]=false}});return o}})()}},
    grid:{{left:45,right:(hasTotal&&hasIdx)?108:(nRight?52:20),top:30,bottom:58}},
    xAxis:{{type:'category',data:dates,axisLabel:{{fontSize:9,rotate:30}}}},
    yAxis:[
      {{type:'value',axisLabel:{{fontSize:9,formatter:function(v){{return v>=1000?(v/1000).toFixed(0)+'k':v.toFixed(0)}}}}}},
      {{type:'value',position:'right',scale:true,show:hasTotal,
        axisLabel:{{fontSize:9,color:TOTAL_COLOR,formatter:function(v){{return v.toFixed(2)}}}},
        splitLine:{{show:false}}}},
      {{type:'value',position:'right',offset:hasTotal?56:0,scale:true,show:hasIdx,
        axisLabel:{{fontSize:9,formatter:function(v){{return v.toFixed(2)}}}},
        splitLine:{{show:false}}}}
    ],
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
  var scope=document.querySelector('.block[data-block="'+b.key+'"]');
  if(scope) scope.querySelectorAll('.g-unit').forEach(function(e){{e.textContent=UNIT[gran]}});

  // 总份额曲线
  // 创业板(有季度CSV)在日/周/月: 把季度点并进序列, 用虚线且跨缺口相连;
  // 最后一个季度点紧接第一个周期点, 天然连成一段虚线。切到季度则纯季度序列、全部实线。
  var ss=b.funds.map(function(f){{
    var all=(DATA.series[f.code]||{{}})[gran]||[];
    var dashed=false;
    if(gran!=='quarter' && DATA.qcodes.indexOf(f.code)>=0){{
      var q=(DATA.series[f.code]||{{}}).quarter||[];
      if(q.length){{
        var seen={{}}; all.forEach(function(p){{seen[p[0]]=1}});
        var extra=q.filter(function(p){{return !seen[p[0]]}});
        all=all.concat(extra).sort(function(a,b){{return a[0]<b[0]?-1:a[0]>b[0]?1:0}});
        dashed=true;
      }}
    }}
    return {{name:f.name,data:all,dashed:dashed}};
  }}).filter(function(s){{return s.data.length}});
  var el=document.getElementById('total_'+b.key);
  if(el && ss.length){{
    var c=echarts.getInstanceByDom(el)||echarts.init(el);
    // 该板块勾选的指数: 每条取对应粒度序列
    var idxs=(IDX_ON[b.key]||[]).map(function(code){{
      var seq=(DATA.index_series[code]||{{}})[gran]||[];
      var meta=DATA.index_meta[code]||{{}};
      return {{name:meta.name||code, data:seq}};
    }}).filter(function(ix){{return ix.data.length}});
    // 板块合计线: 从共同齐全日归一到1, 走右轴; 创业板日/周/月用虚线(季度+日线拼接)
    var tb=DATA.totals[b.key]||{{}};
    var td=tb[gran]||[];
    var total=td.length ? {{name:'板块合计（右轴①=1）',
      map:td.reduce(function(o,p){{o[p[0]]=[p[1],p[2]];return o}},{{}}),
      dashed:(!!tb._dashed && gran!=='quarter')}} : null;
    var allNames=ss.map(function(s){{return s.name}})
      .concat(total?[total.name]:[])
      .concat(idxs.map(function(ix){{return ix.name+'（右轴②=1）'}}));
    c.setOption(lineOpt(ss,allNames,gran,idxs,total), true);
  }}

}}

// 初次渲染 + 绑定切换按钮
// 防御: 每个板块独立 try/catch, 任一板块异常只影响自己, 不再拖垮全部 66 个图
function safeRender(b, gran){{
  try{{ renderBlock(b, gran) }}
  catch(e){{ console.error('[etf-share] 板块 '+b.key+' 渲染失败:', e) }}
}}
DATA.blocks.forEach(function(b){{
  safeRender(b, 'day');
}});
document.querySelectorAll('.gbtn').forEach(function(btn){{
  btn.addEventListener('click', function(){{
    var key=btn.getAttribute('data-block'), gran=btn.getAttribute('data-gran');
    var b=DATA.blocks.filter(function(x){{return x.key===key}})[0];
    if(b) safeRender(b, gran);
  }});
}});
document.querySelectorAll('.idxchk').forEach(function(ch){{
  ch.addEventListener('change', function(){{
    var key=ch.getAttribute('data-block'), code=ch.getAttribute('data-code');
    var arr=IDX_ON[key]=IDX_ON[key]||[];
    var i=arr.indexOf(code);
    if(ch.checked && i<0) arr.push(code);
    if(!ch.checked && i>=0) arr.splice(i,1);
    var b=DATA.blocks.filter(function(x){{return x.key===key}})[0];
    if(b) safeRender(b, GRAN[key]||'day');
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
