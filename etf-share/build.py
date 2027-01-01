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
INDEX_WEIGHT_DIR = BASE / "data" / "index_weight"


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

import events as _ev
EVENTS = _ev.load_events()
EXITS = _ev.exit_map(EVENTS)
VALID = _ev.valid_view(SHARES, EVENTS)  # 合计线 + 共同篮子指标视图（清盘退出/吸收合并校正后）
RATIO_CHECKS = _ev.verify_ratios(SHARES, EVENTS, CONF.get("adjustments", []))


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
            core = ([c for c in universe if lens[c] >= maxlen * 0.9]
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
                start = b.get("totals_start") or (min(common) if common else None)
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


def audit_missing(codes):
    """核查全部配置 ETF 的份额是否取全, 生成页面最顶部的醒目提示条 HTML。

    基准交易日 = 最新有任意 ETF 落盘的日期(有落盘即证明是真实交易日);
    交易日期轴 = 所有已落盘日期, 截止基准日。
    对每只 ETF: 从自身首次日起到基准日之间缺少的轴日期均为缺失;
    上市前的日期不算缺失(新上市 ETF 不误报)。
    """
    from collections import Counter
    cnt = Counter(d for c in SHARES for d in SHARES[c])
    if not cnt:
        return ""
    base_date = max(cnt)
    axis = [d for d in sorted(cnt) if d <= base_date]

    info = {}
    for g in CONF["groups"]:
        for x in (g.get("funds") or []) + (g.get("universe") or []):
            info.setdefault(x["code"], (x.get("name", x["code"]), g["name"]))

    items = []
    n_retired = 0
    for c in dict.fromkeys(codes):
        ex = EXITS.get(c)
        if ex and ex.get("exit_date"):
            # 已退出监测范围：只检查退出日之前的历史，退出日之后不算缺失
            eff_end = (dt.date.fromisoformat(ex["exit_date"]) - dt.timedelta(days=1)).isoformat()
            c_axis = [d for d in axis if d <= eff_end]
            n_retired += 1
        else:
            c_axis = axis
        if not c_axis:
            continue
        end_date = c_axis[-1]
        m = SHARES.get(c) or {}
        if not m:
            items.append((c, info.get(c, (c, ""))[0], info.get(c, (c, ""))[1], [], "从未取到"))
            continue
        ds = sorted(m)
        first, last = ds[0], ds[-1]
        if first > end_date:
            continue
        miss = [d for d in c_axis if first <= d <= end_date and d not in m]
        if not miss:
            continue
        inner = [d for d in miss if d <= last]
        tail = [d for d in miss if d > last]
        typ = " / ".join(([f"末尾停更(末日 {last})"] if tail else []) +
                         (["中段缺口"] if inner else []))
        items.append((c, info.get(c, (c, ""))[0], info.get(c, (c, ""))[1], miss, typ))

    n_all = len(list(dict.fromkeys(codes)))
    n_active = n_all - n_retired
    if not items:
        tail = f' · 已退出 {n_retired} 只（不计缺失）' if n_retired else ''
        return ('<div class="data-ok">✓ 数据完整：'
                f'{n_active}/{n_active} 只有效 ETF 已取全 @ {base_date}{tail}</div>')

    total_miss = sum(len(x[3]) for x in items)
    groups = sorted({x[2] for x in items if x[2]})
    rows = []
    for c, name, grp, miss, typ in items:
        show = "、".join(miss[:4]) + (f" 等 {len(miss)} 日" if len(miss) > 4 else "")
        rows.append(
            f'<tr><td class="code">{c}</td><td>{name or "-"}</td><td>{grp or "-"}</td>'
            f'<td class="dates">{show}</td><td class="num">{len(miss)}</td>'
            f'<td class="typ">{typ}</td></tr>')
    thead = ('<table class="da-table"><thead><tr><th>代码</th><th>名称</th><th>板块</th>'
             '<th>缺失日期</th><th style="text-align:center">缺口</th><th>类型</th></tr></thead>')
    if len(rows) > 15:
        detail = (thead + '<tbody>' + "".join(rows[:15]) + '</tbody></table>'
                  '<details class="da-more"><summary>展开其余 ' + str(len(rows) - 15) +
                  ' 只明细</summary>' + thead + '<tbody>' + "".join(rows[15:]) +
                  '</tbody></table></details>')
    else:
        detail = thead + '<tbody>' + "".join(rows) + '</tbody></table>'
    return (
        '<div class="data-alert">'
        '<div class="da-bar"><span class="da-icon">!</span><div>'
        f'<div class="da-h">数据未取全：{len(items)} 只 ETF 缺失 {total_miss} 个交易日份额</div>'
        f'<div class="da-sub">基准交易日 {base_date} · 涉及板块：{"、".join(groups) or "—"} · '
        '缺失日的合计线按当日实际有数据的 ETF 求和，可能低估</div>'
        '</div><span class="da-tag">需关注</span></div>'
        + detail +
        '<div class="da-foot">说明：新上市 ETF 上市前的日期不计入缺失；'
        '已登记退出的 ETF 从退出日起不计入缺失；'
        '本提示由页面生成时逐只核查本地份额 CSV 得出，抓取失败不补造数据。</div>'
        '</div>')


def event_banner_html():
    """页面顶部生命周期事件条：清盘退出 / 吸收合并 / 待确认退出候选 / 比例反推校验。"""
    dl = EVENTS.get("delistings", [])
    mg = EVENTS.get("mergers", [])
    cand = _ev.load_candidates()
    if not dl and not mg and not cand:
        return ""
    demo_tag = ('<span class="ev-demo">演示事件 · 未登记正式台账</span>'
                if EVENTS.get("_demo") else '')
    rows = []
    for d in dl:
        c = d["code"]
        ed = d.get("exit_date") or d.get("date") or ""
        sh = SHARES.get(c, {})
        prev = [x for x in sorted(sh) if x < ed]
        shares_s = f'{sh[prev[-1]] / 1e8:.2f} 亿份' if prev else '—'
        rows.append(
            f'<div class="ev-row"><span class="ev-tag delist">▼ 清盘退出</span>'
            f'<b>{c}</b> {d.get("name", "") or ""}'
            f' · 退出日 {ed} · 退出前份额 {shares_s} · {d.get("reason", "清盘退出")}'
            f'<span class="ev-note">历史 CSV 保留；自退出日起不计入有效总份额，合计线按当前有效篮子回溯校正</span></div>')
    for m in mg:
        a, b, ed, k = m["from"], m["to"], m["date"], m.get("ratio")
        sh = SHARES.get(a, {})
        prev = [x for x in sorted(sh) if x < ed]
        shares_s = f'{sh[prev[-1]] / 1e8:.2f} 亿份' if prev else '—'
        rows.append(
            f'<div class="ev-row"><span class="ev-tag merger">⇄ 吸收合并</span>'
            f'<b>{a}</b> → <b>{b}</b> · 生效日 {ed} · 份额转换比例 {k}'
            f' · 退出方份额 {shares_s} · {m.get("reason", "吸收合并")}'
            f'<span class="ev-note">按正式方案份额转换比例将 A 历史份额换算到 B 口径并入合计线与指标；'
            f'B 自身历史不乘该比例，承接份额不重复计入</span></div>')
    checks = [x for x in RATIO_CHECKS if x.get("kind") == "合并"]
    for x in checks:
        flag = '' if x["ok"] else ' <span class="ev-warn">⚠ 比例反推偏差较大，请复核</span>'
        rows.append(
            f'<div class="ev-row ev-check"><span class="ev-tag check">比例校验</span>'
            f'{x["code"]} @ {x["date"]} · 登记比例 {x["ratio"]} · 实际反推 {x["implied"]}'
            f' · 偏差 {x["diff_pct"]}%{flag}</div>')
    cand_html = ''
    if cand:
        lst = "、".join(f'{x.get("code")} {x.get("name", "")}' for x in cand[:12])
        cand_html = (f'<div class="ev-row ev-cand"><span class="ev-tag cand">待确认</span>'
                     f'疑似退出监测范围 {len(cand)} 只：{lst}'
                     f'<span class="ev-note">仅自动发现列出，未确认前不改动统计口径；'
                     f'确认后登记 data/events.json 生效</span></div>')
    return (
        '<div class="event-bar">'
        '<div class="ev-head">生命周期事件与篮子校正' + demo_tag + '</div>'
        + "".join(rows) + cand_html + '</div>')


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
    aligned_fund_codes = {f["code"] for g in CONF["groups"]
                          if g["key"] in ("cyb", "zz1000", "hongli_zz", "hongli_lv100")
                          for f in g.get("funds", [])}
    last_date = all_dates[-1]
    alert_html = audit_missing(codes)

    # 组装 JS 数据: {code: {gran: [[date, 亿份], ...]}}
    # 日=每日; 周=每周最后交易日; 月=每月最后交易日(取期末一点连成线)
    # series: 单只展示线（基于 SHARES，退出日之后截断，保留真实历史）
    # vseries: 合计线/共同篮子指标视图（基于 VALID，清盘回溯剔除 + 合并按份额转换比例换算）
    def make_series(src, cuts=None):
        out = {}
        for c in codes:
            m = src.get(c) or {}
            cut = (cuts or {}).get(c)
            daily = [[d, round(m[d] / 1e8, 4)]
                     for d in all_dates if d in m and (not cut or d < cut)]
            # 展示线起点对齐: 深市数据可追到2023-10, 裁到沪市共同起点2023-11-24,
            # 与其他板块展示线口径一致(数据本身保留, 仅前端展示裁剪)。
            if c in aligned_fund_codes and global_start:
                daily = [p for p in daily if p[0] >= global_start]
            # 季度: 有季度CSV(创业板5只)直接用; 其余从日线resample出季末点
            if c in QUARTER and c not in (cuts or {}):
                quarter = [[d, round(v / 1e8, 4)] for d, v in sorted(QUARTER[c].items())]
            else:
                quarter = resample(daily, "quarter")
            out[c] = {
                "day": daily,
                "week": resample(daily, "week"),
                "month": resample(daily, "month"),
                "quarter": quarter,
            }
        return out

    cuts = {c: ex["exit_date"] for c, ex in EXITS.items() if ex.get("exit_date")}
    series = make_series(SHARES, cuts)
    vseries = make_series(VALID)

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

    # 新上市/新并入 ETF 标记: 份额数据首次日期 > 2023-11-24, 同日多只合并为一个点
    # 已登记退出的 ETF 不再标为新上市
    def new_listing_points(g):
        uni = g.get("universe") or g.get("funds") or []
        by = {}
        for u in uni:
            c = u["code"]
            if c in EXITS:
                continue
            sh = SHARES.get(c, {})
            if not sh:
                continue
            first = min(sh)
            if first <= "2023-11-24":
                continue
            by.setdefault(first, []).append({
                "code": c, "name": u.get("name", c),
                "date": first, "shares": round(sh[first] / 1e8, 2),
            })
        return [{"date": d, "funds": sorted(by[d], key=lambda x: x["code"])}
                for d in sorted(by)]

    # 清盘退出 / 吸收合并事件标记（同日多只合并为一个点）
    code_group, code_name = {}, {}
    for g in CONF["groups"]:
        for u in (g.get("universe") or g.get("funds") or []):
            code_group[u["code"]] = g["key"]
            code_name[u["code"]] = u.get("name", u["code"])

    def event_points(g):
        by = {}
        for d in EVENTS.get("delistings", []):
            c = d["code"]
            if code_group.get(c) != g["key"]:
                continue
            ed = d.get("exit_date") or d.get("date") or ""
            if not ed:
                continue
            sh = SHARES.get(c, {})
            prev = [x for x in sorted(sh) if x < ed]
            by.setdefault(ed, []).append({
                "type": "delist", "code": c,
                "name": d.get("name") or code_name.get(c, c),
                "date": ed, "reason": d.get("reason", "清盘退出"),
                "shares": round(sh[prev[-1]] / 1e8, 2) if prev else None,
            })
        for m in EVENTS.get("mergers", []):
            a = m["from"]
            if code_group.get(a) != g["key"]:
                continue
            ed = m["date"]
            sh = SHARES.get(a, {})
            prev = [x for x in sorted(sh) if x < ed]
            by.setdefault(ed, []).append({
                "type": "merger", "code": a,
                "name": m.get("from_name") or code_name.get(a, a),
                "to": m["to"], "to_name": code_name.get(m["to"], m["to"]),
                "ratio": m.get("ratio"), "date": ed,
                "reason": m.get("reason", "吸收合并"),
                "shares": round(sh[prev[-1]] / 1e8, 2) if prev else None,
            })
        return [{"date": dd, "events": sorted(by[dd], key=lambda x: x["code"])}
                for dd in sorted(by)]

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
            "totals_start": g.get("totals_start"),
            "universe_size": len([u for u in g.get("universe", []) if u["code"] not in EXITS])
                             or len(funds),
            "new_listings": new_listing_points(g),
            "events": event_points(g),
        })

    totals = build_totals(blocks, vseries)

    # ===== 板块状态判定(v2) =====
    # 两个独立指标:
    #   指标A 增减份幅度 = 实际份额变化率(主指标, 决定四象限分类与震荡判定)
    #   指标B 历史异常度 = 历史百分位(主) + Robust Z-score(补充), 仅描述罕见程度, 不参与分类
    # 三周期: 5日短期观察 / 20日主判断 / 60日中期确认
    import statistics as _st

    def _chg(seq, n):
        """指数涨跌幅: 归一化序列首尾比(指数不涉及篮子)。"""
        if len(seq) < n + 1:
            return None
        b = seq[-1 - n][1]
        return (seq[-1][1] / b - 1) * 100 if b else None

    def _common_chg(codes, d0, d1):
        """份额变化率(共同篮子): 只取起点日d0与终点日d1都有份额数据的ETF,
        各自复权份额求和后再比。基于 VALID(清盘退出回溯剔除、吸收合并按份额
        转换比例换算), 新上市ETF因d0时点不存在而自动排除, 不贡献增长率;
        退出ETF不再进入篮子, 合并承接不会重复计算或误判为流出/流入。"""
        s0 = s1 = 0.0
        cnt = 0
        for c in codes:
            m = VALID.get(c, {})
            if d0 in m and d1 in m and m[d0] and m[d1]:
                s0 += m[d0]
                s1 += m[d1]
                cnt += 1
        return (s1 / s0 - 1) * 100 if s0 and cnt else None

    def _roll_common(codes, dates, n):
        """历史每个时点 n 日共同篮子变化率(近500个有效样本≈2年), 与状态判定同口径。
        口径: 当前值 s20 只作被比较对象, 不进入历史分布; 样本终点严格早于当前日期
        (循环上界 len(dates)-1 排除终点=今天的窗口); 取此前的 500 个有效样本。
        这样 pct/RobustZ/增减份强度分位(ipos/ineg)全部不含当前样本。"""
        out = []
        for i in range(n, len(dates) - 1):
            v = _common_chg(codes, dates[i - n], dates[i])
            if v is not None:
                out.append(v)
        return out[-500:]

    def _robust_z(cur, vals):
        med = _st.median(vals)
        mad = _st.median([abs(v - med) for v in vals])
        sigma = 1.4826 * mad  # MAD→标准差的一致估计
        return (cur - med) / sigma if sigma else 0.0

    OSC_IDX = 2.0   # 震荡: 指数20日绝对幅度 <2%
    OSC_SH = 3.0    # 震荡: 份额20日绝对幅度 <3%
    for b in blocks:
        k = b["key"]
        st = {"label": None, "idx_chg": None, "share_chg": None, "hot": False,
              "start": None, "end": None, "periods": {}, "anom": None,
              "signal": "", "signal_detail": ""}
        il = b.get("index_list") or []
        iseq = index_series.get(il[0]["code"], {}).get("day", []) if il else []
        tseq = totals.get(k, {}).get("day", [])
        if len(iseq) >= 61 and len(tseq) >= 61:
            # 份额变化率用「共同篮子」: 起止两天都在篮子里的 ETF 才比较,
            # 新上市 ETF 因起点日不存在而自动排除, 不贡献增长率;
            # 但合计线(totals)仍按全量份额求和展示, 不受此影响。
            basket = b.get("universe_codes") or [f["code"] for f in b["funds"]]
            sh_dates = [p[0] for p in tseq]  # 交易日轴(取合计线日期)
            periods = {}
            for n in (5, 20, 60):
                # 每周期各自的起止日(份额序列为准, 份额是主指标)
                d0, d1 = sh_dates[-1 - n], sh_dates[-1]
                periods[n] = {"idx": _chg(iseq, n), "share": _common_chg(basket, d0, d1),
                              "start": d0, "end": d1}
            st["periods"] = periods
            i20, s20 = periods[20]["idx"], periods[20]["share"]
            s5, s60 = periods[5]["share"], periods[60]["share"]
            st["idx_chg"], st["share_chg"] = i20, s20
            st["start"], st["end"] = sh_dates[-21], sh_dates[-1]

            # 震荡判定: 只看实际幅度(不看Z)
            if abs(i20) < OSC_IDX and abs(s20) < OSC_SH:
                st["label"] = "震荡"
                st["hot"] = False
            else:
                up, inc = i20 >= 0, s20 >= 0
                st["label"] = {(True, True): "上涨增份", (False, True): "逆势增份",
                               (True, False): "上涨减份", (False, False): "下跌减份"}[(up, inc)]
                st["hot"] = (st["label"] == "逆势增份")

            # 历史异常度: 份额20日变化的历史百分位(主) + Robust Z(补充)
            # 同样用共同篮子口径, 与份额变化率保持一致(新上市 ETF 不进入历史分布)
            sv = _roll_common(basket, sh_dates, 20)
            if sv and s20 is not None:
                pct = sum(1 for v in sv if v <= s20) / len(sv) * 100
                rz = _robust_z(s20, sv)
                # 分方向强度: 当前值在"同方向"历史样本中的分位(越猛越高)
                # 增份样本=sv中>0, 减份样本=sv中<0取绝对值; 当前方向有值, 反向记None
                pos = [v for v in sv if v > 0]
                neg = [abs(v) for v in sv if v < 0]
                if s20 is not None and s20 > 0 and pos:
                    ipos = round(sum(1 for v in pos if v <= s20) / len(pos) * 100)
                else:
                    ipos = None
                if s20 is not None and s20 < 0 and neg:
                    ineg = round(sum(1 for v in neg if v <= abs(s20)) / len(neg) * 100)
                else:
                    ineg = None
                st["anom"] = {"pct": round(pct), "rz": round(rz, 2),
                              "samples": len(sv),
                              "ipos": ipos, "ineg": ineg}

            # 组合信号(三周期协同)
            sig, detail = "", ""
            if st["label"] != "震荡":
                if i20 < 0 and s20 > 0:  # 逆势增份
                    if s60 is not None and s60 > 0:
                        sig = "逆势申购信号强"
                        detail = "20日逆势增份 + 60日持续增份，中期资金趋势确认"
                    else:
                        sig = "或为短期变化"
                        detail = "20日逆势增份，但60日仍减份，尚未形成中期趋势"
                elif i20 > 0 and s20 < 0:  # 上涨减份
                    sig = "上涨兑现"
                    detail = "指数上行伴随份额流出，或为获利了结"
                elif i20 < 0 and s20 < 0:  # 下跌减份
                    sig = "量价齐跌"
                    detail = "指数与份额同步回落，资金撤离"
                else:  # 上涨增份
                    sig = "量价齐升"
                    detail = "指数上行伴随份额流入，趋势健康"
                # 5日拐点提示
                if s5 is not None and s20 is not None and (s5 > 0) != (s20 > 0):
                    detail += "；5日份额方向已反转，提示短期拐点"
            st["signal"], st["signal_detail"] = sig, detail
        b["status"] = st

    return render(blocks, series, last_date, index_series, index_meta, totals, alert_html)


def render(blocks, series, last_date, index_series=None, index_meta=None, totals=None, alert_html=None):
    if alert_html is None:
        codes = list(dict.fromkeys(x["code"] for g in CONF["groups"]
                                   for x in (g.get("funds") or []) + (g.get("universe") or [])))
        alert_html = audit_missing(codes)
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

    # 指数前十大权重：中证/国证官方每日收盘权重；标普指数官方权重暂不可得，忽略
    src_by_code = {sp["code"]: sp.get("source", "csindex")
                   for g in CONF["groups"] for sp in g.get("indices", [])}

    def render_top10(b):
        sp = (b.get("index_list") or [{}])[0]
        if not sp.get("code") or src_by_code.get(sp["code"]) == "southern_sp":
            return ""
        p = INDEX_WEIGHT_DIR / f"{sp['code']}.csv"
        if not p.exists():
            return ""
        with p.open(newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        if not rows:
            return ""
        as_of = max(r["date"] for r in rows)
        top = sorted((r for r in rows if r["date"] == as_of),
                     key=lambda r: float(r["weight_pct"] or 0), reverse=True)[:10]
        if not top:
            return ""
        mx = max(float(r["weight_pct"] or 0) for r in top) or 1.0
        idx_name = sp.get("name") or b["name"]
        items = []
        for i, r in enumerate(top, 1):
            ratio = float(r["weight_pct"] or 0)
            w = max(4, round(ratio / mx * 46))
            ind = f' · {r["industry"]}' if r.get("industry") else ""
            items.append(
                f'<div class="t10i" title="{r["stock_code"]} · 指数权重 {ratio:.2f}%{ind}">'
                f'<span class="t10n">{i}. {r["stock_name"]}</span>'
                f'<span class="t10bar"><i style="width:{w}px;background:{b["color"]}"></i></span>'
                f'<span class="t10v">{ratio:.2f}%</span></div>')
        return (
            f'<details class="t10" open style="--t10c:{b["color"]}">'
            f'<summary>{idx_name} 指数前十大权重 <span class="t10meta">'
            f'指数公司官方收盘权重 · 截至 {as_of}</span></summary>'
            f'<div class="t10grid">{"".join(items)}</div></details>')

    # 生成板块 HTML + 图表容器
    parts = []
    for b in blocks:
        cards_html = []
        for c in b["cards"]:
            shares_s = fmt_share(c["shares"] * 1e8) if c["shares"] is not None else "—"
            # 弱化: 单只ETF卡片不再突出(灰字、小字、无红绿边), 让状态卡片/总份额成为焦点
            cards_html.append(
                f'<div class="card">'
                f'<div class="cname">{c["name"]} · {c["code"]}</div>'
                f'<div class="cval">{shares_s}<span class="unit"> 亿份</span></div>'
                f'</div>')
        # 板块状态卡片(v2): 三周期判断 + 异常度 + 组合信号
        status_html = ''
        st = b.get("status") or {}
        if st.get("label"):
            sc = {"上涨增份": "#c0392b", "逆势增份": "#8e44ad", "上涨减份": "#d68910",
                  "下跌减份": "#2ecc71", "震荡": "#95a5a6"}[st["label"]]
            hot = " hot" if st.get("hot") else ""
            star = '<span class="ststar">★</span> ' if st.get("hot") else ''
            date_range = (f'近20日 {st["start"]} ~ {st["end"]}'
                          if st.get("start") and st.get("end") else "近20日")

            def pct_span(v):
                if v is None:
                    return '<b>—</b>'
                cls = "up" if v >= 0 else "down"
                return f'<b class="{cls}">{v:+.2f}%</b>'

            periods = st.get("periods") or {}
            p5, p20, p60 = periods.get(5, {}), periods.get(20, {}), periods.get(60, {})
            anom = st.get("anom") or {}
            anom_html = ''
            intense_html = ''
            if anom and anom.get("pct") is not None:
                p = anom["pct"]
                if p >= 80:
                    atxt, acls = f'份额近2年高位 P{p} ⚠', 'ahi'
                elif p <= 20:
                    atxt, acls = f'份额近2年低位 P{p}', 'alo'
                else:
                    atxt, acls = f'份额常态 P{p}', 'amid'
                anom_html = (f'<span class="st-anom {acls}" title="近2年历史百分位；'
                             f'Robust Z={anom.get("rz")}">{atxt}</span>')

                # 强度标签: 只显示当前方向(有值)的那一个, 反向不渲染, 避免"—"歧义
                def intense_tag(label, val):
                    if val is None:
                        return ''
                    if val >= 80:
                        word, cls, ico = '很猛', 'i4', '🔥'
                    elif val >= 60:
                        word, cls, ico = '偏猛', 'i3', ''
                    elif val >= 40:
                        word, cls, ico = '一般', 'i2', ''
                    elif val >= 20:
                        word, cls, ico = '温和', 'i1', ''
                    else:
                        word, cls, ico = '很弱', 'i0', ''
                    return f'<span class="st-intense {cls}" title="近2年{label}样本中共{anom.get("samples")}个样本, 排前{100-val}%">{ico}{label}{word} P{val}</span>'
                intense_html = (intense_tag('增份', anom.get('ipos'))
                                + intense_tag('减份', anom.get('ineg')))

            def cell(title, note, d, show_idx=True):
                inner = ''
                if show_idx:
                    inner += f'<span class="sc-r">指数 {pct_span(d.get("idx"))}</span>'
                inner += f'<span class="sc-r">份额 {pct_span(d.get("share"))}</span>'
                dr = (f'{d.get("start")} ~ {d.get("end")}'
                      if d.get("start") and d.get("end") else '')
                date_html = f'<span class="sc-date">{dr}</span>' if dr else ''
                return (f'<div class="sc-cell"><div class="sc-h"><b>{title}</b> · {note}</div>'
                        f'{inner}{date_html}</div>')

            cells = (cell("5日", "短期观察", p5)
                     + cell("20日", "主判断", p20)
                     + cell("60日", "中期确认", p60, show_idx=False))
            sig_html = ''
            if st.get("signal"):
                sig_html = (f'<div class="st-signal"><b>📌 {st["signal"]}</b>'
                            f'<span class="st-sigdetail">{st.get("signal_detail", "")}</span></div>')
            foot_html = ('<div class="st-foot">份额异常度 = 当前20日份额变化在近2年每个交易日20日变化率中的历史排位，'
                         'P≥80 为高位⚠ / P≤20 为低位 / 中间为常态；强度 = 当前变化在同方向样本中的排位，越靠前越猛。</div>')
            status_html = (
                f'<div class="status-card{hot}" style="--sc:{sc}">'
                f'<div class="st-top"><span class="st-badge">{star}{st["label"]}</span>'
                f'{anom_html}{intense_html}</div>'
                f'<div class="sc-grid">{cells}</div>'
                f'{sig_html}{foot_html}</div>')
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
            f'{render_top10(b)}'
            f'<div class="panel"><div class="ptitle">总份额变化曲线（全部）'
            f'<span class="plegend">黑粗线=板块合计（右轴①，起点=1）· 彩虚线=指数（右轴②独立缩放，起点=1）· 细彩线=单只（左轴，亿份）</span></div>'
            f'<div class="chart big" id="total_{b["key"]}"></div></div>'
            f'</section>')

    body = "".join(parts)

    # ===== 顶部宽基概览表: 一眼对比各板块关键指标 =====
    def ov_pct(v):
        if v is None:
            return '<span class="ov-na">—</span>'
        cls = "up" if v >= 0 else "down"
        return f'<b class="{cls}">{v:+.2f}%</b>'

    def ov_intensity(anom):
        # 只显示当前方向有值的那一个(增份/减份), 反向为空
        for lab, key in (("增份", "ipos"), ("减份", "ineg")):
            val = anom.get(key)
            if val is None:
                continue
            if val >= 80:   word, cls = '很猛', 'i4'
            elif val >= 60: word, cls = '偏猛', 'i3'
            elif val >= 40: word, cls = '一般', 'i2'
            elif val >= 20: word, cls = '温和', 'i1'
            else:           word, cls = '很弱', 'i0'
            return f'<span class="st-intense {cls}">{lab}{word} P{val}</span>'
        return '<span class="ov-na">—</span>'

    # 顶部概览卡片只保留 6 类宽基（红利三组与有色不进入概览，避免卡片挤出 6 列网格）
    OVERVIEW_KEYS = ("sz50", "hs300", "zz500", "zz1000", "cyb", "kechuang")
    ov_cards = []
    for b in blocks:
        if b["key"] not in OVERVIEW_KEYS:
            continue
        st = b.get("status") or {}
        label = st.get("label")
        if not label:
            continue
        sc = {"上涨增份": "#c0392b", "逆势增份": "#8e44ad", "上涨减份": "#d68910",
              "下跌减份": "#2ecc71", "震荡": "#95a5a6"}[label]
        star = '★' if st.get("hot") else ''
        periods = st.get("periods") or {}
        g5, g20, g60 = (periods.get(5, {}), periods.get(20, {}), periods.get(60, {}))
        i20 = g20.get("idx")
        anom = st.get("anom") or {}
        pc = anom.get("pct")
        if pc is None:
            anom_cell = '<span class="ov-na">—</span>'
        elif pc >= 80:
            anom_cell = f'<span class="st-anom ahi">高位 P{pc}⚠</span>'
        elif pc <= 20:
            anom_cell = f'<span class="st-anom alo">低位 P{pc}</span>'
        else:
            anom_cell = f'<span class="st-anom amid">常态 P{pc}</span>'
        sig = st.get("signal") or ""
        sig_html = (f'<div class="ov-sig">📌 {sig}</div>') if sig else ''
        ov_cards.append(
            f'<div class="ov-card" style="--oc:{sc}">'
            f'<div class="ovc-head"><span class="ovc-name">{b["name"]}</span>'
            f'<span class="ovc-badge">{star}{label}</span></div>'
            f'<div class="ovc-grid">'
            f'<div class="ovc-cell"><span class="ovc-k">指数20日</span>{ov_pct(i20)}</div>'
            f'<div class="ovc-cell"><span class="ovc-k">份额5日</span>{ov_pct(g5.get("share"))}</div>'
            f'<div class="ovc-cell"><span class="ovc-k">份额20日 · 主</span>{ov_pct(g20.get("share"))}</div>'
            f'<div class="ovc-cell"><span class="ovc-k">份额60日</span>{ov_pct(g60.get("share"))}</div>'
            f'</div>'
            f'<div class="ovc-foot">'
            f'<div class="ovc-tags">{anom_cell}{ov_intensity(anom)}</div>'
            f'{sig_html}</div>'
            f'</div>')
    overview_html = (
        '<div class="overview">'
        '<div class="ov-title">宽基概览 · 关键指标一览</div>'
        '<div class="ov-cards">' + "".join(ov_cards) + '</div>'
        '<div class="ov-note">份额变化率为共同篮子口径（新上市 ETF 不贡献增长率）；'
        '异常度 = 当前20日份额变化在近2年历史样本中的排位（P≥80 高位 / P≤20 低位 / 中间常态）；'
        '强度 = 当前变化在同方向样本中的排位，越靠前越猛。</div>'
        '</div>')

    # 折算复权说明（仅当配置了 adjustments 时显示）
    adj_notes = CONF.get("adjustments", [])
    adj_note_html = ""
    if adj_notes:
        detail = "；".join(
            f'{a["code"]} {a["date"]} 比例{a["ratio"]}' for a in adj_notes)
        adj_note_html = (f'<div class="adjnote">份额口径：已按正式方案的份额折算比例对发生份额合并/拆分的 ETF 做复权'
                         f'（折算日前的份额按比例调整，使曲线连续可比）；涉及 {detail}。'
                         f'清盘退出与吸收合并按顶部事件台账做篮子缩容校正，原始历史数据完整保留。</div>')
    sp_note_html = ""
    if any(sp.get("source") == "southern_sp"
           for g in CONF["groups"] for sp in g.get("indices", [])):
        sp_note_html = ('<div class="adjnote">基准指数口径：标普中国A股大盘红利低波50指数'
                        '(SPCLLHCP.SPI) 为南方基金官方价格指数日线点位（非全收益），'
                        '与 Yahoo ^SPCLLHCP / FT 交叉校验一致。</div>')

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
.status-card{{margin:14px 14px 0;padding:12px 14px;border:1px solid var(--sc);border-left:5px solid var(--sc);border-radius:8px;background:linear-gradient(180deg,#fff 0%,#fafafa 100%)}}
.status-card.hot{{box-shadow:0 0 0 1px var(--sc),0 0 13px rgba(142,68,173,.20)}}
.st-top{{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:10px}}
.st-badge{{font-size:15px;font-weight:bold;color:#fff;background:var(--sc);border-radius:14px;padding:4px 14px;white-space:nowrap}}
.ststar{{color:#ffe08a}}
.st-date{{font-size:10px;color:#999;margin-left:auto}}
.st-anom{{font-size:11px;font-weight:bold;border-radius:11px;padding:3px 10px;white-space:nowrap;cursor:help}}
.st-anom.ahi{{background:#fff0e6;color:#c0392b;border:1px solid #e8a06a}}
.st-anom.alo{{background:#eaf4fb;color:#2471a3;border:1px solid #85c1e9}}
.st-anom.amid{{background:#f2f2f2;color:#888;border:1px solid #ddd}}
.st-intense{{font-size:11px;font-weight:bold;border-radius:11px;padding:3px 9px;white-space:nowrap;cursor:help}}
.st-intense.i4{{background:#fdecea;color:#c0392b;border:1px solid #e8a0a0}}
.st-intense.i3{{background:#fef0e5;color:#d35400;border:1px solid #e8b48a}}
.st-intense.i2{{background:#f2f2f2;color:#7f8c8d;border:1px solid #ddd}}
.st-intense.i1{{background:#eaf4fb;color:#2471a3;border:1px solid #85c1e9}}
.st-intense.i0{{background:#f4f4f4;color:#aaa;border:1px solid #e0e0e0}}
.st-intense.idle{{background:#fafafa;color:#c0c0c0;border:1px dashed #ddd;font-weight:normal}}
.st-foot{{font-size:10px;color:#a0a0a0;line-height:1.6;margin-top:9px;padding-top:7px;border-top:1px dotted #e5e5e5}}
.sc-grid{{display:grid;grid-template-columns:repeat(3,1fr);gap:9px}}
.sc-cell{{border:1px solid #e8e8e8;border-radius:7px;padding:8px 11px;background:#fff}}
.sc-h{{font-size:11px;color:#888;margin-bottom:5px}}
.sc-h b{{font-size:13px;color:#333}}
.sc-r{{font-size:12px;color:#555;display:block;margin:2px 0}}
.sc-r b{{font-size:14px;margin-left:3px}}
.sc-date{{display:block;font-size:10px;color:#aaa;margin-top:5px;padding-top:4px;border-top:1px dashed #eee}}
.st-signal{{margin-top:10px;background:#f3eaf8;border-left:3px solid var(--sc);padding:7px 11px;border-radius:5px;font-size:12px}}
.st-signal b{{color:var(--sc)}}
.st-sigdetail{{color:#666;margin-left:8px;font-size:11px}}
@media(max-width:900px){{.sc-grid{{grid-template-columns:1fr}}.st-date{{margin-left:0}}}}
.cards{{display:grid;grid-template-columns:repeat(5,1fr);gap:8px;padding:14px}}
.card{{border:1px solid #ececec;border-radius:6px;padding:7px 9px;background:#fafbfc;opacity:.62}}
.cname{{font-size:10px;color:#888;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.cstart{{font-size:10px;color:#b8860b;margin-top:4px;line-height:1.3}}
.cval{{font-size:14px;font-weight:bold;color:#666;margin:4px 0 0}}
.unit{{font-size:10px;color:#aaa;font-weight:normal}}
.cdelta,.cinflow{{font-size:11px}}
.up{{color:#d64545}} .down{{color:#2e9e5b}}
.panel{{margin:0 14px 14px;border:1px solid #eee;border-radius:7px;padding:10px 12px}}
.ptitle,.dtitle{{font-size:12px;font-weight:bold;color:#333;margin-bottom:6px}}
.plegend{{font-weight:normal;color:#999;font-size:10px;margin-left:8px}}
.chart{{width:100%;height:250px}} .chart.big{{height:320px}}
.detail-pair{{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:0 14px 14px}}
.detail{{border:1px solid #eee;border-radius:7px;padding:10px 12px}}
@media(max-width:900px){{.cards{{grid-template-columns:repeat(2,1fr)}}.detail-pair{{grid-template-columns:1fr}}}}
/* 指数前十大重仓（定期报告近似） */
.t10{{margin:0 12px 12px;border:1px solid #e8eaed;border-radius:8px;background:#fafbfc;padding:6px 10px}}
.t10 summary{{cursor:pointer;font-size:12px;font-weight:600;color:#333;list-style:none}}
.t10 summary::-webkit-details-marker{{display:none}}
.t10 summary:before{{content:'▾ ';color:var(--t10c,#888)}}
.t10:not([open]) summary:before{{content:'▸ '}}
.t10meta{{font-weight:400;color:#999;margin-left:6px;font-size:11px}}
.t10grid{{display:grid;grid-template-columns:repeat(2,1fr);gap:2px 18px;margin-top:6px}}
.t10i{{display:flex;align-items:center;gap:6px;font-size:11px;line-height:1.85;white-space:nowrap;overflow:hidden}}
.t10n{{flex:0 0 118px;color:#444;overflow:hidden;text-overflow:ellipsis}}
.t10bar{{flex:1;height:5px;background:#eceff3;border-radius:3px;overflow:hidden}}
.t10bar i{{display:block;height:100%;border-radius:3px;opacity:.75}}
.t10v{{flex:0 0 40px;text-align:right;color:#666;font-variant-numeric:tabular-nums}}
@media(max-width:620px){{.t10grid{{grid-template-columns:1fr}}}}
/* 顶部宽基概览卡片 */
.overview{{background:#fff;border-radius:8px;margin-bottom:22px;padding:14px 16px;box-shadow:0 1px 4px #0001}}
.ov-title{{font-size:14px;font-weight:bold;color:#222;margin-bottom:11px;padding-left:2px}}
.ov-cards{{display:grid;grid-template-columns:repeat(6,1fr);gap:10px}}
.ov-card{{border:1px solid #e6e9ed;border-top:4px solid var(--oc);border-radius:9px;padding:11px 12px;background:#fff;box-shadow:0 1px 3px #0001}}
.ovc-head{{display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:10px}}
.ovc-name{{font-size:13px;font-weight:bold;color:#222;white-space:nowrap}}
.ovc-badge{{color:#fff;background:var(--oc);border-radius:11px;padding:3px 9px;font-size:11px;font-weight:bold;white-space:nowrap}}
.ovc-grid{{display:grid;grid-template-columns:1fr 1fr;gap:7px}}
.ovc-cell{{background:#f7f8fa;border-radius:6px;padding:6px 8px;font-size:13px}}
.ovc-k{{display:block;font-size:10px;color:#999;margin-bottom:2px}}
.ovc-foot{{margin-top:9px;padding-top:8px;border-top:1px dotted #e5e5e5}}
.ovc-tags{{display:flex;flex-wrap:wrap;gap:6px}}
.ov-sig{{color:#555;font-size:11px;line-height:1.4;margin-top:7px;background:#faf7fc;border-left:2px solid var(--oc);border-radius:4px;padding:5px 8px}}
.ov-na{{color:#bbb}}
.ov-note{{font-size:10px;color:#a0a0a0;margin-top:11px;line-height:1.6;padding-top:8px;border-top:1px dotted #e5e5e5}}
@media(max-width:1280px){{.ov-cards{{grid-template-columns:repeat(2,1fr)}}}}
@media(max-width:620px){{.ov-cards{{grid-template-columns:1fr}}}}
/* 顶部数据完整性告警 */
.data-alert{{background:#fff2f0;border:1px solid #f3b8b0;border-left:6px solid #c0392b;border-radius:8px;margin-bottom:16px;box-shadow:0 2px 8px #c0392b18;overflow:hidden}}
.da-bar{{display:flex;align-items:center;gap:12px;padding:12px 16px}}
.da-icon{{width:28px;height:28px;flex:0 0 28px;border-radius:50%;background:#c0392b;color:#fff;font-size:18px;font-weight:bold;display:flex;align-items:center;justify-content:center}}
.da-h{{font-size:15px;font-weight:bold;color:#a93226;line-height:1.3}}
.da-sub{{font-size:11px;color:#8e5a55;margin-top:3px;line-height:1.5}}
.da-tag{{margin-left:auto;flex:0 0 auto;background:#c0392b;color:#fff;font-size:11px;font-weight:bold;border-radius:12px;padding:4px 12px;white-space:nowrap}}
.da-table{{width:100%;border-collapse:collapse;font-size:12px;border-top:1px solid #f6d2cd}}
.da-table th{{background:#fde9e6;color:#a93226;font-size:11px;text-align:left;padding:7px 14px;border-bottom:1px solid #f3b8b0}}
.da-table td{{padding:7px 14px;border-bottom:1px solid #f9dfdb;color:#444}}
.da-table tr:last-child td{{border-bottom:0}}
.da-table td.code{{font-family:Consolas,monospace;font-weight:bold;color:#a93226}}
.da-table td.dates{{color:#c0392b;font-family:Consolas,monospace}}
.da-table td.num{{text-align:center;font-weight:bold;color:#c0392b}}
.da-table td.typ{{color:#8e5a55;font-size:11px}}
.da-foot{{padding:7px 14px;background:#fff8f7;font-size:10px;color:#a08080;border-top:1px dashed #f3b8b0;line-height:1.5}}
.da-more summary{{cursor:pointer;padding:6px 14px;font-size:11px;color:#a93226;font-weight:bold;background:#fff8f7;user-select:none}}
.da-more summary:hover{{background:#fde9e6}}
.data-ok{{background:#eaf7ef;border:1px solid #b7e2c7;border-left:6px solid #2e9e5b;border-radius:8px;margin-bottom:16px;padding:9px 16px;font-size:12px;color:#1e7a45;font-weight:bold}}
@media(max-width:620px){{.da-bar{{flex-wrap:wrap}}.da-tag{{margin-left:0}}.da-table{{font-size:11px}}}}
/* 生命周期事件条 */
.event-bar{{background:#f4f6fb;border:1px solid #d5dceb;border-left:6px solid #5b6fa8;border-radius:8px;margin-bottom:16px;padding:10px 15px;box-shadow:0 1px 4px #0001}}
.ev-head{{font-size:13px;font-weight:bold;color:#34446e;margin-bottom:7px}}
.ev-demo{{margin-left:10px;font-size:10px;font-weight:bold;color:#fff;background:#e67e22;border-radius:10px;padding:2px 9px}}
.ev-row{{font-size:11px;color:#444;line-height:1.6;padding:4px 0;border-top:1px dashed #dde3f0}}
.ev-row b{{font-family:Consolas,monospace;color:#2c3a5e}}
.ev-tag{{display:inline-block;font-size:10px;font-weight:bold;color:#fff;border-radius:10px;padding:2px 8px;margin-right:7px;white-space:nowrap}}
.ev-tag.delist{{background:#7f8c8d}} .ev-tag.merger{{background:#6c5ce7}} .ev-tag.check{{background:#2980b9}} .ev-tag.cand{{background:#d68910}}
.ev-note{{display:block;color:#8892a8;font-size:10px;padding-left:2px}}
.ev-warn{{color:#c0392b;font-weight:bold}}
@media(max-width:620px){{.event-bar{{padding:9px 11px}}}}
</style></head><body>
{alert_html}
{event_banner_html()}
<h1>ETF 份额追踪</h1>
<div class="sub">沪深交易所 · 基金规模（清算后数据）　|　数据更新：{last_date}</div>
{adj_note_html}{sp_note_html}
<div class="adjnote">权重口径：各板块「指数前十大权重」取中证/国证指数公司官方每日收盘权重（按自由流通市值加权、随行情每日更新），与 ETF 实际持仓存在现金替代、申赎在途等小幅偏离；标普中国A股大盘红利低波50 官方权重暂不可得，该板块未展示。</div>
{overview_html}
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
function lineOpt(series, names, gran, idxs, total, marks, evmarks){{
  var z=zoomOpt(gran, true);
  // 日期并集做统一横轴: 数据起点晚的品种在早期为 null(不连线), 而不是按索引错位左对齐
  var dset={{}};
  series.forEach(function(s){{ (s.data||[]).forEach(function(p){{ dset[p[0]]=1 }}) }});
  (idxs||[]).forEach(function(ix){{ (ix.data||[]).forEach(function(p){{ dset[p[0]]=1 }}) }});
  if(total && total.map){{ Object.keys(total.map).forEach(function(d){{dset[d]=1}}) }}
  // 新上市 / 生命周期事件标记日期也纳入横轴
  (marks||[]).forEach(function(mk){{ if(mk.date) dset[mk.date]=1 }});
  (evmarks||[]).forEach(function(mk){{ if(mk.date) dset[mk.date]=1 }});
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
  // 新上市/新并入 ETF 标记点: 落在合计线(右轴①)上, 橙色圆点; 同日多只合并为一点
  if(marks && marks.length){{
    var tm0=total && total.map ? total.map : null;
    var mkData=dates.filter(function(d){{ return marks.some(function(mk){{return mk.date===d}}) }})
      .map(function(d){{
        var mk=marks.filter(function(x){{return x.date===d}})[0];
        var y=tm0 && tm0[d] ? tm0[d][0] : (function(){{ // 合计线该粒度无此日: 取紧邻的下一个合计点
          var ks=Object.keys(tm0||{{}}).sort();
          for(var i=0;i<ks.length;i++){{ if(ks[i]>=d) return tm0[ks[i]][0] }}
          return null;
        }})();
        return {{value:[d, y], mk:mk}};
      }}).filter(function(p){{return p.value[1]!==null}});
    if(mkData.length){{
      byDate.push({{name:'__新上市', type:'scatter', yAxisIndex:hasTotal?1:0, z:8,
        symbolSize:9, data:mkData,
        itemStyle:{{color:'#e67e22',borderColor:'#fff',borderWidth:1.2}}}});
    }}
  }}
  // 清盘退出 / 吸收合并事件标记: 落在合计线上, 灰色/紫色菱形, 同日多只合并
  if(evmarks && evmarks.length){{
    var tm1=total && total.map ? total.map : null;
    var evData=dates.filter(function(d){{ return evmarks.some(function(mk){{return mk.date===d}}) }})
      .map(function(d){{
        var mk=evmarks.filter(function(x){{return x.date===d}})[0];
        var y=tm1 && tm1[d] ? tm1[d][0] : (function(){{
          var ks=Object.keys(tm1||{{}}).sort();
          for(var i=0;i<ks.length;i++){{ if(ks[i]>=d) return tm1[ks[i]][0] }}
          return null;
        }})();
        if(y===null){{
          var ks2=Object.keys(tm1||{{}}).sort();
          for(var i=ks2.length-1;i>=0;i--){{ if(ks2[i]<=d) return {{value:[d, tm1[ks2[i]][0]], mk:mk}} }}
        }}
        return {{value:[d, y], mk:mk}};
      }}).filter(function(p){{return p.value[1]!==null}});
    if(evData.length){{
      byDate.push({{name:'__生命周期', type:'scatter', yAxisIndex:hasTotal?1:0, z:9,
        symbol:'diamond', symbolSize:11, data:evData,
        itemStyle:{{color:'#7f8c8d',borderColor:'#fff',borderWidth:1.2}}}});
    }}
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
        // 新上市标记散点: 显示该日合并入篮的 ETF 列表
        if(p.seriesName==='__新上市' && p.data && p.data.mk){{
          var mk=p.data.mk;
          var lis=mk.funds.map(function(f){{
            return '<div style="padding-left:10px;line-height:1.5">· '+f.code+' '+f.name+'（'+f.shares+'亿份）</div>';
          }}).join('');
          return '<div style="color:#e67e22;font-weight:bold">▲ '+mk.funds.length+' 只新上市并入</div>'+lis;
        }}
        if(p.seriesName==='__生命周期' && p.data && p.data.mk){{
          var mk=p.data.mk;
          var lis=mk.events.map(function(e){{
            var head=e.type==='delist'
              ? '<span style="color:#7f8c8d">▼ 清盘退出</span>'
              : '<span style="color:#6c5ce7">⇄ 吸收合并</span>';
            var txt=e.code+' '+e.name+(e.shares!=null?'（'+e.shares+'亿份）':'');
            if(e.type==='merger') txt+=' → '+e.to+' '+(e.to_name||'')+' · 份额转换比例 '+e.ratio;
            return '<div style="padding-left:10px;line-height:1.6">· '+head+' '+txt+'</div>';
          }}).join('');
          return '<div style="color:#5b6fa8;font-weight:bold">◆ 篮子生命周期事件</div>'+lis;
        }}
        var val=p.value;  // 合计线的数值(ECharts 会展平到 .value)
        if(val===null||val===undefined) return '';
        if(Array.isArray(val)) return '';  // 散点已单独处理, 不重复显示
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
    c.setOption(lineOpt(ss,allNames,gran,idxs,total,b.new_listings||[],b.events||[]), true);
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
