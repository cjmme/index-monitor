# -*- coding: utf-8 -*-
"""指数历史最大回撤监控（每日更新仪表盘 + 生成推送摘要）

口径:
  - episodes.json 中 role=history 的历史周期只展示, 不参与提醒
  - 每个指数最多一行"监控周期": 起点 = 该指数所有历史周期中最晚 low_date 的次日,
    监控期内最高 = 盘中最高点, 最低 = 该最高日之后(含当日)的盘中最低
    (保证 high_date <= low_date); 全量重算 + 增量(按数据截止日 as_of)合并
  - 新低标记: 最低日 == 最新数据日(数据及时即"今日"), 幂等, 与运行次数无关
  - 不再有分档警报推送; 每天只产一份摘要, 与六值指数合并成一条微信消息

用法:
    python3 monitor.py                    # 正常运行（增量抓取, 结果缓存进 state.json）
    python3 monitor.py --dry-run          # 只算不写消息文件
    python3 monitor.py --out-file M.md    # 把摘要写入文件（供合并推送）
    python3 monitor.py --rebuild          # 忽略缓存, 从监控起点全量重扫
    python3 monitor.py --no-cache         # 本次不读写缓存
    python3 monitor.py --archive "名称@顶点日期"   # 把监控周期冻结为历史周期
    python3 monitor.py --unarchive "名称@顶点日期" # 把历史周期改回监控周期
"""
import argparse
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))               # 让 common.market 可导入
sys.path.insert(0, str(Path(__file__).parent))
from common.market import fetch_quotes, fetch_window, _next_day, _is_date  # noqa: E402
from drawdown.state import find_drawdown  # noqa: E402  (回撤算法: 纯函数)
from rally.scan import find_rally  # noqa: E402  (涨幅算法: 纯函数)
from dashboard import update_snapshot, build_dashboard_html, build_digest_md  # noqa: E402

BASE = Path(__file__).parent
CONFIG = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
EPISODES_FILE = BASE.parent / "common" / "episodes.json"   # 周期数据已上移到 common/ (与 trades 模块共用)
EPISODES = json.loads(EPISODES_FILE.read_text(encoding="utf-8"))["episodes"]
STATE_FILE = BASE / "data" / "state.json"
RALLY_STATE_FILE = BASE.parent / "rally" / "data" / "state.json"
REPORTS = BASE / "reports"


def ep_id(ep):
    return f"{ep['idx']}@{ep['peak_date']}"


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def load_rally_state():
    if RALLY_STATE_FILE.exists():
        return json.loads(RALLY_STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_rally_state(rally_state):
    RALLY_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    RALLY_STATE_FILE.write_text(json.dumps(rally_state, ensure_ascii=False, indent=1), encoding="utf-8")


def _migrate_cache(cache, today, dec_codes=None):
    """兼容旧口径缓存(缺 as_of): 统一字段并标为本次未取到数据。
    dec_codes: 小点位品种代码集合, 给旧记录补 dec 字段(历史行有 dec 但监控缓存没有)。"""
    dec_codes = dec_codes or set()
    for code, rec in cache.items():
        if "as_of" not in rec:
            d = rec.pop("last_checked", None)
            rec.pop("today_low", None)
            rec["as_of"] = min(d if _is_date(d) else today, today)
            rec["ok"] = False
        if code in dec_codes and "dec" not in rec:
            rec["dec"] = True


def scan_once(episodes, dd_state, rally_state, starts, fps, today,
              rebuild=False, deadline_sec=900):
    """A 方案核心: 每个品种只抓一次日线, 同一份 rows 喂给回撤/涨幅两个纯函数。

    - 抓取起点统一: 涨幅四段链(全局最低→其后最高→再跌→再涨)是全局极值,
      必须基于 since 起的完整历史定位, 无法用增量窗口恢复。故每次都从 since
      全量抓取一次, 同一份 rows 喂回撤/涨幅两边。全量极值幂等、不依赖缓存起点,
      天然免疫"起点漂移"; as_of 写同一个值保持两页对齐。
    - as_of 对齐: 两页都写同一个 as_of = min(rows末日, today), 下次起点自动一致,
      分叉一次修复后不再漂。
    - 失败兜底: 抓不到 rows 时两页各自沿用 last-known-good, 都不推进 as_of,
      下次仍从 min 起点重试; 谁先跑/谁失败互不影响。
    - 算法层不抓数据、不读写 state, 顺序无关。

    返回 (mon, rmon): 两份 {code: rec}, 同时原地更新两份 state 的 monitor。
    """
    deadline = time.time() + deadline_sec
    dd_cache = dd_state.setdefault("monitor", {})
    rl_cache = rally_state.setdefault("monitor", {})
    # 小点位品种(episodes.json 里带 dec) → 监控缓存补 dec, 供 dashboard 监控行保留小数
    dec_codes = {ep["code"] for ep in episodes if ep.get("dec")}
    _migrate_cache(dd_cache, today, dec_codes)
    _migrate_cache(rl_cache, today)

    mon, rmon = {}, {}
    seen = set()
    for ep in episodes:
        code = ep["code"]
        if code in seen:
            continue
        seen.add(code)
        if not _is_date(ep.get("low_date")):
            continue
        fp = fps.get(code)
        since = starts.get(code) or (fp[1] if fp else None)
        if not since:
            continue

        dd_cached = None if rebuild else dd_cache.get(code)
        rl_cached = None if rebuild else rl_cache.get(code)
        # since 变了(归档/收录)则旧缓存作废, 不作兜底; 否则留作抓取失败时的 last-known-good
        dd_c = dd_cached if (dd_cached and dd_cached.get("since") == since) else None
        rl_c = rl_cached if (rl_cached and rl_cached.get("since") == since) else None

        # 涨幅四段链每次从 since 全量抓, 无需缓存起点判断; c 仅留作抓取失败兜底。
        fetch_from = since
        if fetch_from > today:
            fetch_from = since

        if time.time() > deadline:
            if dd_cached:
                mon[code] = dd_cached
            if rl_cached:
                rmon[code] = rl_cached
            continue

        rows, src = fetch_window(code, fetch_from, today)
        if not rows:
            # 两页各自沿用缓存(last known good), 都不推进 as_of
            fb = dd_c or dd_cached
            if fb:
                fb["ok"] = False
                mon[code] = fb
            fb = rl_c or rl_cached
            if fb:
                fb["ok"] = False
                rmon[code] = fb
            continue

        as_of = min(rows[-1][0], today)     # 两页共用同一 as_of → 自动对齐

        # 每次都是 since 起的全量 rows, 两页都走全量分支(full=True), 不读增量缓存。
        dd_rec = find_drawdown(rows, ep, fp, since, dd_c, True, as_of, src)
        if dd_rec:
            dd_cache[code] = mon[code] = dd_rec
        else:
            fb = dd_c or dd_cached
            if fb:
                mon[code] = fb

        # 涨幅独立算四段链(全局最低→最高→再跌→再涨), low=起涨点 L2, high=本波峰值 H2。
        # 不再同步回撤谷底 —— 两页口径不同, 各算各的, 共享同一份 rows。
        rl_rec = find_rally(rows, ep, since, rl_c, True, as_of, src)
        if rl_rec:
            rl_cache[code] = rmon[code] = rl_rec
        else:
            fb = rl_c or rl_cached
            if fb:
                rmon[code] = fb
        time.sleep(0.15)
    return mon, rmon


# ---------------------------------------------------------------- 档位判定
def evaluate(episodes, quotes, thresholds):
    """返回 rows: 每个周期(历史行 + 监控行)的当前状态。
    只做"是否跌破档位"的展示判定, 不再有警报状态机(警报推送已取消)。"""
    rows = []
    for ep in episodes:
        q = quotes.get(ep["code"])
        peak = ep.get("peak")
        if not q or not q.ok or not peak:
            rows.append({"ep": ep, "error": (q.err if q else "行情缺失"),
                         "close": None, "dd": None, "levels": {}, "peak": peak})
            continue
        close = q.close
        dd = close / peak - 1.0
        levels = {}
        for t in thresholds:
            levels[t] = {"price": peak * (1 - t), "breached": dd <= -t, "state": "display"}
        rows.append({"ep": ep, "close": close, "date": q.date, "dd": dd, "peak": peak,
                     "levels": levels, "error": None})
    return rows


# ---------------------------------------------------------------- Server酱
def serverchan_send(key, title, desp_md):
    r = requests.post(f"https://sctapi.ftqq.com/{key}.send",
                      data={"title": title, "desp": desp_md}, timeout=20)
    j = r.json()
    if j.get("code") == 0:
        return True, ""
    return False, j.get("message", str(j))


def get_sendkey():
    return os.environ.get("SERVERCHAN_SENDKEY", "")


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
        L.append(f"| {ep['idx']} | {ep['peak_date']} | {r['peak']:g} | {r['close']:g} | {dd_s} | " + " | ".join(marks) + f" | {gap_s} |")
    return "\n".join(L)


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


# ---------------------------------------------------------------- 归档 / 解档
def _save_episodes(eps):
    doc = json.loads(EPISODES_FILE.read_text(encoding="utf-8"))
    doc["episodes"] = eps
    EPISODES_FILE.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")


def archive(ep_id_str, state, unarchive=False):
    """把监控周期冻结成历史周期(或反向)。返回提示文本。

    找不到周期时抛 ValueError，由 CLI 层转成非零退出——否则 workflow 会静默
    显示 success，让人误以为归档成功。错误信息里顺带给出该指数可用的周期 ID。
    """
    idx, sep, peak_date = ep_id_str.partition("@")
    eps = json.loads(EPISODES_FILE.read_text(encoding="utf-8"))["episodes"]
    hit = [e for e in eps if e["idx"] == idx and e["peak_date"] == peak_date]
    if not hit:
        same = [e for e in eps if e["idx"] == idx]
        msg = f"未找到周期: {ep_id_str}"
        if not sep or not peak_date:
            msg += "；格式应为「指数名@最高日期」（@ 后不是最低日期）"
        elif any(e.get("low_date") == peak_date for e in same):
            right = sorted({e["peak_date"] for e in same
                            if e.get("low_date") == peak_date})
            msg += (f"；{peak_date} 是【最低日期】，应填【最高日期】: "
                    + "、".join(f"{idx}@{d}" for d in right))
        if same:
            ids = sorted({f"{idx}@{e['peak_date']}" for e in same})
            msg += "；可用周期 ID: " + ", ".join(ids)
        else:
            msg += f"；不存在名为「{idx}」的指数，请核对名称"
        raise ValueError(msg)
    ep = hit[0]
    ep["role"] = "history" if not unarchive else "monitor"
    ep["ongoing"] = False if not unarchive else True
    if not unarchive and not ep.get("days"):
        try:
            ep["days"] = (dt.date.fromisoformat(ep["low_date"])
                          - dt.date.fromisoformat(ep["peak_date"])).days
        except (ValueError, KeyError):
            pass
    _save_episodes(eps)
    # 清掉该代码的监控缓存, 下次运行自动从新的起点开始一轮监控
    code = ep["code"]
    state.get("monitor", {}).pop(code, None)
    save_state(state)
    verb = "已归档为历史周期" if not unarchive else "已改回监控周期"
    return f"{ep_id_str} {verb}；下次运行将从该指数最晚低点之后自动开启新的监控周期"


def order_episodes(episodes, ytd_eps):
    """把同一指数的所有周期聚在一起，动态监控行插在该指数最后一条之后。

    episodes.json 里后来手工追加的归档行常落在文件末尾（如深证综指 2015、
    证券公司 2020），只靠「插在最后一个同名行之后」会让同名行散落两处。
    这里按每个指数【首次出现】的顺序稳定分组，保证页面上同名行始终连续；
    对本来连续的品种，输出顺序完全不变。
    """
    groups, order = {}, []
    for e in episodes:
        if e["idx"] not in groups:
            groups[e["idx"]] = []
            order.append(e["idx"])
        groups[e["idx"]].append(e)
    mon_by_idx = {}
    for e in ytd_eps:                    # 同一 idx 可能有多条动态行，不能用字典只留一条
        mon_by_idx.setdefault(e["idx"], []).append(e)
    ordered = []
    for idx in order:
        ordered.extend(groups[idx])
        ordered.extend(mon_by_idx.pop(idx, []))
    for rest in mon_by_idx.values():     # idx 不在 episodes.json 中的动态行放末尾
        ordered.extend(rest)
    return ordered


# ---------------------------------------------------------------- 主流程
def monitor_starts(eps):
    """监控起点 = 该指数所有【历史周期】中最晚 low_date 的次日（低点当天属于上一轮周期）。
    只看 role=history: 监控行自身的 low_date 每天在变, 不能拿来当起点, 否则窗口会漂移。"""
    latest = {}
    for e in eps:
        if e.get("role") != "history":
            continue
        d = e.get("low_date") or e["peak_date"]
        if e["code"] not in latest or d > latest[e["code"]]:
            latest[e["code"]] = d
    return {c: _next_day(d) for c, d in latest.items()}


def fixed_peaks(eps, starts):
    """没有历史周期的监控行(如中证旅游/中证消费): 顶点由 episodes.json 固定, 只刷新其后最低。
    起点 = 该行的 peak_date（顶点当天也要算进去）。"""
    out = {}
    for e in eps:
        if e.get("role") == "monitor" and e["code"] not in starts:
            if e.get("peak") and e.get("peak_date"):
                out[e["code"]] = (e["peak"], e["peak_date"])
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--out-file", metavar="MD", help="把摘要写入该文件而不发送(用于与其它项目合并推送)")
    ap.add_argument("--rebuild", action="store_true", help="忽略缓存, 从监控起点全量重扫")
    ap.add_argument("--no-cache", action="store_true", help="本次不读写监控缓存")
    ap.add_argument("--archive", metavar="ID", help='归档: 冻结为历史周期, 例 "中国互联@2021-02-16"')
    ap.add_argument("--unarchive", metavar="ID", help="解档: 历史周期改回监控周期")
    args = ap.parse_args()

    state = load_state()
    if args.no_cache:
        state.pop("monitor", None)

    if args.archive or args.unarchive:
        try:
            print(archive(args.archive or args.unarchive, state,
                          unarchive=bool(args.unarchive)))
        except ValueError as e:
            print(f"[ERROR] {e}", file=sys.stderr)
            sys.exit(1)
        return

    thresholds = CONFIG["thresholds"]
    episodes = [dict(e) for e in EPISODES]          # 副本, 避免污染文件数据
    for e in episodes:
        if e["low_date"] < e["peak_date"]:
            print(f"  ⚠️ 数据异常(低点早于高点): {e['idx']}@{e['peak_date']}")

    # —— 监控周期: 起点自动推导(该指数最晚的历史低点), 结果增量缓存 ——
    starts = monitor_starts(episodes)
    fps = fixed_peaks(episodes, starts)
    mon_codes = {e["code"] for e in episodes if e["role"] == "monitor"}
    src_by_code = {e["code"]: e.get("src") for e in episodes}

    # A 方案: 一次抓取喂两边。每个品种只 fetch_window 一次, 同一份 rows 分别算
    # 回撤(顶点→其后最低)与涨幅(全局最低→其后最高), 写两份独立 state。
    # 抓取起点由编排层统一算 min(两页 as_of), as_of 对齐, 顺序无关。
    today = dt.date.today().isoformat()
    rally_state = load_rally_state()
    if args.no_cache:
        rally_state.pop("monitor", None)
    mon, rmon = scan_once(episodes, state, rally_state, starts, fps, today,
                          rebuild=args.rebuild)
    print(f"涨幅监控行: {len(rmon)} 个")

    ytd_eps = []
    for code, info in mon.items():
        if code in mon_codes:
            continue        # 该指数的监控行已在 episodes.json 中, 不重复生成
        try:
            days = (dt.date.fromisoformat(info["low_date"])
                    - dt.date.fromisoformat(info["high_date"])).days
        except (ValueError, KeyError):
            days = 0
        ytd_eps.append({"idx": info["idx"], "code": code,
                        "src": info.get("src") or src_by_code.get(code),
                        "peak_date": info["high_date"], "peak": info["high"],
                        "low": info["low"], "low_date": info["low_date"],
                        "days": days, "yr": info["high_date"][:4],
                        "role": "monitor", "ongoing": True})

    # episodes.json 中的监控行: 顶点与低点都用本次扫描结果直接赋值(可自愈, 不再单向只降)
    for e in episodes:
        if e["role"] != "monitor":
            continue
        info = mon.get(e["code"])
        if not info:
            continue
        e["src"] = info.get("src", e["src"])
        e["peak"], e["peak_date"] = info["high"], info["high_date"]
        e["low"], e["low_date"] = info["low"], info["low_date"]
        try:
            e["days"] = (dt.date.fromisoformat(e["low_date"])
                         - dt.date.fromisoformat(e["peak_date"])).days
        except (ValueError, KeyError):
            pass

    # 排序: 同一指数的所有周期聚在一起, 动态监控行跟在该组最后一条下面
    episodes = order_episodes(episodes, ytd_eps)

    n_hist = sum(1 for e in episodes if e["role"] == "history")
    print(f"历史周期(仅展示): {n_hist} 个 | 监控周期: {len(episodes) - n_hist} 个")
    miss = [e["idx"] for e in episodes
            if e["role"] == "monitor" and e["code"] not in mon]
    if miss:
        print(f"  ⚠️ 监控数据未获取(数据源限流?): {', '.join(sorted(set(miss)))}")

    print("抓取行情...")
    quotes = fetch_quotes(episodes)
    ok_n = sum(1 for q in quotes.values() if q.ok)
    print(f"  行情源返回 {ok_n}/{len(quotes)}")

    rows = evaluate(episodes, quotes, thresholds)
    update_snapshot(rows, state)          # 只维护 last_close(抓取失败时的兜底展示)
    # 新低 = 最低日 == 最新数据日: 数据及时的品种即"今日创新低", 数据延迟的品种在补上那天也会标;
    # 与运行次数无关(幂等), 首次建缓存/补历史数据不会误标
    new_low = {}
    for info in mon.values():
        if not info.get("ok"):
            continue
        ld, ao = info.get("low_date"), info.get("as_of")
        if ld and ao and ld == ao:
            new_low[f"{info['idx']}@{info['high_date']}"] = True
    # 涨幅页的"今日点位"列复用同一份收盘快照(一次抓取)
    rally_state["last_close"] = state.get("last_close", {})
    save_state(state)
    save_rally_state(rally_state)

    REPORTS.mkdir(exist_ok=True)
    (REPORTS / f"{dt.date.today()}.md").write_text(build_report_md(rows, thresholds), encoding="utf-8")
    (REPORTS / f"{dt.date.today()}.html").write_text(build_report_html(rows, thresholds), encoding="utf-8")
    (BASE / "dashboard.html").write_text(
        build_dashboard_html(rows, thresholds, new_low, dt.date.today()), encoding="utf-8")
    if new_low:
        print(f"  今日创监控以来盘中新低: {', '.join(k.split('@')[0] for k in new_low)}")

    print(f"\n{'指数':<12s}{'回撤':>9s}  档位   [监控行]")
    for r in rows:
        if r.get("error"):
            print(f"{r['ep']['idx']:<10s}   数据缺失: {r['error']}")
            continue
        marks = "".join("█" if r["levels"][t]["breached"] else "·" for t in thresholds)
        tag = " ◀监控" if r["ep"].get("role") == "monitor" else ""
        print(f"{r['ep']['idx']:<12s}{r['dd']*100:>8.1f}%  {marks}{tag}")

    msg = build_digest_md(rows, thresholds, dt.date.today())
    title = f"回撤监控日报 {dt.date.today()}"
    if args.out_file:
        Path(args.out_file).write_text(msg, encoding="utf-8")
        print(f"\n摘要已写入 {args.out_file} (未发送, 供合并推送)")
        return
    if args.dry_run:
        print("\n[dry-run] 不推送微信")
        return
    key = get_sendkey()
    if not key:
        print("\n未配置 SERVERCHAN_SENDKEY 环境变量, 跳过微信推送")
    else:
        ok, err = serverchan_send(key, title, msg)
        print(f"\n微信推送: {'成功' if ok else '失败 ' + err}")


if __name__ == "__main__":
    main()
