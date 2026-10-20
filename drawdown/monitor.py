# -*- coding: utf-8 -*-
"""指数历史最大回撤分档监控 + Server酱微信提醒

用法:
    python3 monitor.py                # 正式运行: 抓行情 -> 判定档位 -> 触发则推送微信 -> 生成报告
    python3 monitor.py --dry-run      # 只算不发微信
    python3 monitor.py --digest       # 无论是否触发, 都把今日完整报告推到微信
    python3 monitor.py --reset        # 清空档位触发状态(重新开始监控)
"""
import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent))
from fetcher import fetch_quotes, resolve_auto_peaks, ytd_highs  # noqa: E402
from dashboard import update_history, build_dashboard_html, build_digest_md  # noqa: E402

BASE = Path(__file__).parent
CONFIG = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
STATE_FILE = BASE / "data" / "state.json"
REPORTS = BASE / "reports"


def ep_id(ep):
    return f"{ep['idx']}@{ep['peak_date']}"


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------------------------------------------------------- 档位判定
def evaluate(episodes, quotes, state, thresholds, hysteresis):
    """返回 (rows, alerts)
    rows: 每个顶点周期的当前状态
    alerts: 本次新触发的档位列表
    状态机: 跌破档位 -> alerted(只报一次); 回升到 档位+hysteresis 之上 -> 重置, 再跌可再报"""
    rows, alerts = [], []
    trig = state.setdefault("triggered", {})
    auto_peaks = state.get("auto_peaks", {})

    for ep in episodes:
        q = quotes.get(ep["code"])
        peak = ep["peak"] if ep.get("peak") is not None else auto_peaks.get(ep_id(ep))
        if not q or not q.ok or not peak:
            rows.append({"ep": ep, "error": (q.err if q else "行情缺失") + ("" if peak else "; 顶点未知"),
                         "close": None, "dd": None, "levels": {}, "peak": peak})
            continue

        close = q.close
        dd = close / peak - 1.0  # 负数
        levels = {}
        for t in thresholds:
            k = f"{ep_id(ep)}|{t}"
            level_price = peak * (1 - t)
            breached = dd <= -t
            prev = trig.get(k)
            st = "normal"
            if breached and not prev and ep.get("monitor"):
                trig[k] = {"since": dt.date.today().isoformat(), "close": close}
                st = "new"
                alerts.append({"ep": ep, "t": t, "close": close, "dd": dd,
                               "level_price": level_price, "peak": peak})
            elif breached and not prev:
                st = "display"   # 历史周期: 显示已跌破, 但不提醒
            elif breached and prev:
                st = "held"
            elif prev and dd > -t + hysteresis:
                del trig[k]
                st = "reset"
            elif prev:
                st = "recovering"
            levels[t] = {"price": level_price, "breached": breached, "state": st}
        rows.append({"ep": ep, "close": close, "date": q.date, "dd": dd, "peak": peak,
                     "levels": levels, "error": None,
                     "warn": ep.get("unc")})

    # 数据源口径校验: 与表格今日点位差异过大给出提示
    state["_ref_check"] = {}
    for r in rows:
        ep = r["ep"]
        if r.get("close") and ep.get("ref"):
            state["_ref_check"][ep_id(ep)] = round((r["close"] / ep["ref"] - 1) * 100, 1)
    return rows, alerts


# ---------------------------------------------------------------- Server酱
def serverchan_send(key, title, desp_md):
    r = requests.post(f"https://sctapi.ftqq.com/{key}.send",
                      data={"title": title, "desp": desp_md}, timeout=20)
    j = r.json()
    if j.get("code") == 0:
        return True, ""
    return False, j.get("message", str(j))


def get_sendkey():
    v = CONFIG.get("serverchan_sendkey", "env:SERVERCHAN_SENDKEY")
    if v.startswith("env:"):
        return os.environ.get(v[4:], "")
    return v


def build_alert_md(alerts, rows):
    lines = [f"共 **{len(alerts)}** 个档位被跌破（{dt.date.today():%Y-%m-%d}）\n"]
    for a in alerts:
        ep = a["ep"]
        lines.append(
            f"### {ep['idx']}（{ep['peak_date']} 顶）\n"
            f"- 顶点 {a['peak']:g} → 现价 **{a['close']:g}**，当前回撤 **{a['dd']*100:.1f}%**\n"
            f"- 跌破 **{int(a['t']*100)}%档**（档位价 {a['level_price']:g}）\n")
    lines.append("\n---\n*本提醒为分档首次触发推送；反弹退出档位后自动重置，再次跌破会再次提醒。*")
    return "\n".join(lines)


# ---------------------------------------------------------------- 报告
def build_report_md(rows, thresholds):
    today = dt.date.today()
    L = [f"# 指数历史最大回撤监控 {today}", "",
         "| 指数 | 顶点日期 | 顶点 | 现价 | 当前回撤 | " + " | ".join(f"{int(t*100)}%" for t in thresholds) + " | 下一档距现价 |",
         "|---|---|---:|---:|---:|" + "---|" * len(thresholds) + "---|"]
    for r in rows:
        ep = r["ep"]
        if r.get("error"):
            L.append(f"| {ep['idx']} | {ep['peak_date']} | {ep.get('peak') or '—'} | — | 数据缺失({r['error']}) | " + " | " * len(thresholds) + " |")
            continue
        marks = []
        next_gap = None
        for t in thresholds:
            lv = r["levels"][t]
            if lv["state"] == "new":
                marks.append(f"**🔴新破{int(t*100)}**")
            elif lv["breached"]:
                marks.append(f"🔴{int(t*100)}")
            else:
                marks.append(f"·{int(t*100)}")
                if next_gap is None:
                    next_gap = lv["price"] / r["close"] - 1
        gap_s = f"{next_gap*100:+.1f}%" if next_gap is not None else "已破80%"
        dd_s = f"**{r['dd']*100:.1f}%**"
        warn = " ⚠️" if r.get("warn") else ""
        L.append(f"| {ep['idx']}{warn} | {ep['peak_date']} | {r['peak']:g} | {r['close']:g} | {dd_s} | " + " | ".join(marks) + f" | {gap_s} |")
    bad = {k: v for k, v in state_ref_check(rows).items() if abs(v) > 8}
    if bad:
        L.append("\n## ⚠️ 口径校验异常（现价与表格今日点位差异>8%，请核对指数代码）")
        for k, v in bad.items():
            L.append(f"- {k}: {v:+.1f}%")
    return "\n".join(L)


def state_ref_check(rows):
    out = {}
    for r in rows:
        ep = r["ep"]
        if r.get("close") and ep.get("ref"):
            out[ep["idx"] + "@" + ep["peak_date"]] = round((r["close"] / ep["ref"] - 1) * 100, 1)
    return out


HTML_TMPL = """<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<title>指数最大回撤监控 {today}</title>
<style>
body{{background:#0d1117;color:#c9d1d9;font-family:'SF Mono',Consolas,'Microsoft YaHei',monospace;margin:24px}}
h1{{font-size:20px;color:#e6edf3}} table{{border-collapse:collapse;font-size:13px;width:100%}}
th,td{{padding:5px 10px;border-bottom:1px solid #21262d;text-align:center;white-space:nowrap}}
th{{color:#8b949e}} td.name{{text-align:left;color:#e6edf3}}
.down{{color:#00e676;font-weight:bold}} .flat{{color:#8b949e}}
.b70{{color:#ff5252}} .b80{{color:#ff1744;background:#3d0b0b}} .new{{background:#4d1946;color:#ff80ab;font-weight:bold}}
.warn{{color:#ffd54f}} .err{{color:#ff8a65}}
.legend{{color:#8b949e;font-size:12px;margin-top:12px}}
</style></head><body>
<h1>指数历史最大回撤分档监控 · {today}</h1>
<table><tr><th>指数</th><th>顶点日期</th><th>顶点</th><th>现价</th><th>当前回撤</th>{ths}<th>距下一档</th></tr>
{rows}
</table>
<p class="legend">🔴=已处于该档之下 &nbsp; 新破=今日首次跌破(将推送微信) &nbsp; ·=未触发 &nbsp; ⚠️=指数代码待确认 &nbsp; 档位=距该轮顶点的跌幅</p>
</body></html>"""


def build_report_html(rows, thresholds):
    trs = []
    for r in rows:
        ep = r["ep"]
        if r.get("error"):
            trs.append(f'<tr><td class="name">{ep["idx"]}</td><td>{ep["peak_date"]}</td>'
                       f'<td colspan="{3+len(thresholds)+1}" class="err">数据缺失: {r["error"]}</td></tr>')
            continue
        tds, next_gap = [], None
        for t in thresholds:
            lv = r["levels"][t]
            cls = ""
            if lv["state"] == "new":
                cls = ' class="new"'
            elif lv["breached"]:
                cls = ' class="b80"' if t == 0.8 else ' class="b70"'
            elif next_gap is None:
                next_gap = lv["price"] / r["close"] - 1
            label = ("新破" if lv["state"] == "new" else "") + f"{int(t*100)}%" if lv["breached"] or lv["state"] == "new" else f"·{int(t*100)}"
            tds.append(f"<td{cls}>{label}</td>")
        dd_cls = "down" if r["dd"] <= -0.5 else ""
        gap = f"{next_gap*100:+.1f}%" if next_gap is not None else "已破80%"
        warn = ' <span class="warn">⚠️</span>' if r.get("warn") else ""
        trs.append(
            f'<tr><td class="name">{ep["idx"]}{warn}</td><td>{ep["peak_date"]}</td>'
            f'<td>{r["peak"]:g}</td><td>{r["close"]:g}</td>'
            f'<td class="{dd_cls}">{r["dd"]*100:.1f}%</td>' + "".join(tds) + f"<td>{gap}</td></tr>")
    ths = "".join(f"<th>{int(t*100)}%</th>" for t in thresholds)
    return HTML_TMPL.format(today=dt.date.today(), ths=ths, rows="\n".join(trs))


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--digest", action="store_true")
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--out-file", metavar="MD", help="把微信消息内容写入该文件而不发送(用于与其它项目合并推送)")
    args = ap.parse_args()

    if args.reset and STATE_FILE.exists():
        STATE_FILE.unlink()
    state = load_state()
    if args.reset:
        state = {}

    episodes = CONFIG["episodes"]
    thresholds = CONFIG["thresholds"]
    hyst = CONFIG.get("hysteresis", 0.02)

    # —— 监控口径：历史周期(2007/2015/2021...)仅用于表格展示;
    #    真正监控的是每个指数的"今年最高点"回撤, 每年自动重置。
    #    排序：每个指数的今年监控行插在它自己历史数据的最后一条下面。
    year = dt.date.today().year
    monitor_since = CONFIG.get("monitor_since", {})
    # config 中显式标记 monitor=True 的"现行监控行"(如全指消费2021顶等), 不再生成其(今年)行
    config_monitor_codes = {ep["code"] for ep in episodes if ep.get("monitor")}
    src_by_code = {ep["code"]: ep.get("src") for ep in episodes}   # 供"来源"列显示
    ytd = ytd_highs(episodes, year, state, monitor_since=monitor_since)
    n_hist = len(episodes)
    ytd_eps = []
    for code, info in ytd.items():
        if code in config_monitor_codes:
            continue   # 已有现行监控行, 不重复
        # 监控行字段与历史行同构: 顶点/最高日期 + 其后的最低/最低日期 + 持续天数
        try:
            days = (dt.date.fromisoformat(info["low_date"])
                    - dt.date.fromisoformat(info["high_date"])).days
        except (ValueError, KeyError):
            days = 0
        since_year = info["since"][:4]
        label = f"{info['idx']}({since_year}年顶)" if since_year != str(year) \
            else f"{info['idx']}(今年)"
        ytd_eps.append({"idx": label, "code": code,
                        "src": src_by_code.get(code, "ytd"),
                        "peak_date": info["high_date"], "peak": info["high"],
                        "low": info["low"], "low_date": info["low_date"],
                        "days": days, "yr": since_year, "ref": None,
                        "monitor": True, "ongoing": True})
    hist = episodes[:n_hist]
    for ep in hist:
        ep["monitor"] = bool(ep.get("monitor"))   # 仅 config 显式标记的为监控行
    # 监控行按指数名归组(标签可能是"(今年)"或"(2024年顶)")
    by_idx = {ep["idx"].split("(")[0]: ep for ep in ytd_eps}
    last_pos = {}
    for i, ep in enumerate(hist):
        last_pos[ep["idx"]] = i
    ordered = []
    for i, ep in enumerate(hist):
        ordered.append(ep)
        if last_pos.get(ep["idx"]) == i and ep["idx"] in by_idx:
            ordered.append(by_idx.pop(ep["idx"]))   # 今年监控行归入本指数
    ordered.extend(by_idx.values())                 # 未匹配到的放末尾
    episodes = ordered
    n_codes = len({ep["code"] for ep in CONFIG["episodes"]})
    print(f"历史周期(仅展示): {n_hist} 个 | 今年最高点(监控): {len(ytd)}/{n_codes} 个指数")
    miss = [ep["idx"] for ep in CONFIG["episodes"]
            if ep["code"] not in ytd and ep["code"] not in {e["code"] for e in ytd_eps}]
    if miss:
        print(f"  ⚠️ 年内高点未获取(数据源限流?): {', '.join(sorted(set(miss)))}")

    print("抓取行情...")
    quotes = fetch_quotes(episodes)
    ok_n = sum(1 for q in quotes.values() if q.ok)
    print(f"  行情源返回 {ok_n}/{len(quotes)}")

    if resolve_auto_peaks(episodes, quotes, state):
        print("  自动顶点已更新(进行中的新高)")
    save_state(state)

    rows, alerts = evaluate(episodes, quotes, state, thresholds, hyst)
    new_low = update_history(rows, state)
    save_state(state)

    REPORTS.mkdir(exist_ok=True)
    md = build_report_md(rows, thresholds)
    html = build_report_html(rows, thresholds)
    (REPORTS / f"{dt.date.today()}.md").write_text(md, encoding="utf-8")
    html_path = REPORTS / f"{dt.date.today()}.html"
    html_path.write_text(html, encoding="utf-8")
    dash_path = BASE / "dashboard.html"
    dash_path.write_text(build_dashboard_html(rows, thresholds, new_low, dt.date.today()),
                         encoding="utf-8")
    if new_low:
        print(f"  🟠 今日创监控以来新低: {', '.join(k.split('@')[0] for k in new_low)}")

    # 控制台摘要
    print(f"\n{'指数':<12s}{'回撤':>9s}  档位状态   [监控=今年最高点]")
    for r in rows:
        if r.get("error"):
            print(f"{r['ep']['idx']:<10s}   数据缺失: {r['error']}")
            continue
        marks = "".join("█" if r["levels"][t]["breached"] else "·" for t in thresholds)
        tag = " ◀监控" if r["ep"].get("monitor") else ""
        print(f"{r['ep']['idx']:<12s}{r['dd']*100:>8.1f}%  {marks}{tag}")

    # 微信推送
    msg = build_alert_md(alerts, rows) if alerts else build_digest_md(rows, thresholds, dt.date.today())
    title = (f"回撤警报:{alerts[0]['ep']['idx']}跌破{int(alerts[0]['t']*100)}%" if len(alerts) == 1
             else (f"回撤警报:{len(alerts)}个档位跌破" if alerts else f"回撤监控日报 {dt.date.today()}"))
    if args.out_file:
        Path(args.out_file).write_text(msg, encoding="utf-8")
        print(f"\n消息内容已写入 {args.out_file} (未发送, 可与其它项目内容合并后统一推送)")
        return
    key = get_sendkey()
    if not key:
        print("\n未配置 SERVERCHAN_SENDKEY 环境变量, 跳过微信推送")
        print("配置方法: export SERVERCHAN_SENDKEY=你的SendKey (https://sct.ftqq.com 获取)")
    elif args.dry_run:
        print("\n[dry-run] 不推送微信")
    elif alerts or args.digest:
        ok, err = serverchan_send(key, title, msg)
        print(f"\n微信推送: {'成功' if ok else '失败 ' + err}")
    else:
        print("\n无新增触发, 不推送 (加 --digest 可强制推送日报)")


if __name__ == "__main__":
    main()
