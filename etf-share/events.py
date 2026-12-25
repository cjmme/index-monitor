# -*- coding: utf-8 -*-
"""ETF 生命周期事件台账与份额口径校正（清盘退出 / 吸收合并）。

原则：
  - 不删除、不修改任何历史份额 CSV；事件只作用于统计与展示口径。
  - 清盘退出：从 exit_date 起不再计入有效 ETF 总份额；合计线按「当前有效篮子」
    回溯重算，避免缩容台阶被误读为资金流出；退出日打事件标记。
  - 吸收合并 A→B：必须使用正式合并方案中的「份额转换比例」k（份额口径），
    不得用净值比例或资产规模比例。A 自 date 起退出；A 的历史份额 × k 换算到
    B 份额口径后并入合计线/共同篮子指标；B 自身历史份额不乘 k，合并日承接
    份额单独标记，避免重复计算或误判流入/流出。
  - 份额折算/拆分：沿用 config.json 的 adjustments（公告份额折算比例）。

用法：
  ETFSHARE_DEMO_EVENTS=1 python3 build.py   # 仅本地预览注入演示事件，不写台账
"""
import json
import os
from pathlib import Path

BASE = Path(__file__).parent
DATA_DIR = BASE / "data"
EVENTS_PATH = DATA_DIR / "events.json"
CANDIDATES_PATH = DATA_DIR / "exit_candidates.json"
DEMO_ENV = "ETFSHARE_DEMO_EVENTS"

# 仅用于本地预览的演示事件（不落盘、不推送）
DEMO_EVENTS = {
    "_demo": True,
    "说明": "演示事件，仅 ETFSHARE_DEMO_EVENTS=1 时注入，未登记正式台账",
    "delistings": [
        {"code": "159238", "name": "沪深300增强ETF景顺", "group": "hs300",
         "last_date": "2026-12-12", "exit_date": "2026-12-15",
         "reason": "基金合同终止/清盘（演示）", "source": "演示数据"}
    ],
    "mergers": [
        {"from": "159337", "to": "159500", "date": "2026-12-15",
         "ratio": 1.0, "reason": "吸收合并（演示）", "source": "演示数据"}
    ],
}


def load_events(demo=None):
    """读事件台账；demo=True 时返回演示事件（不写文件）。"""
    if demo is None:
        demo = os.environ.get(DEMO_ENV) == "1"
    if demo:
        return json.loads(json.dumps(DEMO_EVENTS))
    if EVENTS_PATH.exists():
        try:
            d = json.loads(EVENTS_PATH.read_text(encoding="utf-8"))
            return {"delistings": d.get("delistings", []),
                    "mergers": d.get("mergers", [])}
        except Exception:
            pass
    return {"delistings": [], "mergers": []}


def load_candidates():
    """读自动发现列出的「疑似退出」候选（需人工确认，不自动改口径）。"""
    if CANDIDATES_PATH.exists():
        try:
            return json.loads(CANDIDATES_PATH.read_text(encoding="utf-8")).get("items", [])
        except Exception:
            pass
    return []


def exit_map(events):
    """{code: {exit_date, reason, type, ...}}：清盘退出与吸收合并的退出方。"""
    out = {}
    for d in events.get("delistings", []):
        out[d["code"]] = {
            "exit_date": d.get("exit_date") or d.get("date") or "",
            "last_date": d.get("last_date", ""),
            "reason": d.get("reason", "清盘退出"),
            "type": "delist",
            "code": d["code"],
            "name": d.get("name", d["code"]),
            "group": d.get("group", ""),
        }
    for m in events.get("mergers", []):
        out[m["from"]] = {
            "exit_date": m["date"],
            "last_date": m.get("last_date", ""),
            "reason": m.get("reason", "吸收合并至 " + m["to"]),
            "type": "merger",
            "code": m["from"],
            "name": m.get("from_name", m["from"]),
            "to": m["to"],
            "ratio": m.get("ratio"),
            "group": m.get("group", ""),
        }
    return out


def merger_map(events):
    return {m["from"]: m for m in events.get("mergers", [])}


def valid_view(raw_shares, events):
    """构造用于「合计线 + 共同篮子指标」的份额视图，不修改原始 dict。

    - 清盘退出：该 ETF 全历史份额从视图剔除（方案A：统一为当前有效篮子口径）；
      退出日之后的数据也不再计入。
    - 吸收合并 A→B（份额转换比例 k）：A 的历史份额 × k 并入 B 的视图（仅合并日
      之前），合并日及之后 B 的份额已含承接份额，口径前后连续、不重复计入；
      B 自身历史份额不乘 k。
    - 其余 ETF 原样保留（折算复权已在调用方 apply_adjustments 完成）。
    """
    exits = exit_map(events)
    mgrs = merger_map(events)
    out = {}
    for c, m in raw_shares.items():
        ex = exits.get(c)
        if ex and ex["type"] == "delist":
            continue  # 清盘退出：回溯剔除，统一当前有效篮子
        if ex and ex["type"] == "merger":
            continue  # 合并退出方：由下方按 k 换算并入承接方
        out[c] = dict(m)
    for a, m in mgrs.items():
        k = float(m.get("ratio") or 1.0)
        b = m.get("to")
        if a not in raw_shares or b not in out:
            continue
        d_cut = m["date"]
        for d, v in raw_shares[a].items():
            if d < d_cut:
                out[b][d] = out[b].get(d, 0.0) + v * k
    return out


def verify_ratios(raw_shares, events, adjustments=None):
    """用公告份额比例反推校验实际份额跳变，返回校验明细列表。

    仅作提示，不自动改比例；份额取整/当日申赎会带来小幅残差。
    """
    out = []
    for a in (adjustments or []):
        c, d, r = a.get("code"), a.get("date"), a.get("ratio")
        m = raw_shares.get(c) or {}
        before = [x for x in sorted(m) if x < d]
        after = [x for x in sorted(m) if x >= d]
        if not before or not after or not r:
            continue
        s0, s1 = m[before[-1]], m[after[0]]
        implied = s1 / s0 if s0 else None
        diff = ((implied / float(r) - 1) * 100) if implied else None
        out.append({"kind": "折算", "code": c, "date": d, "ratio": float(r),
                    "implied": round(implied, 6) if implied else None,
                    "diff_pct": round(diff, 2) if diff is not None else None,
                    "ok": diff is None or abs(diff) <= 1.0})
    for m in events.get("mergers", []):
        a, b, d, k = m.get("from"), m.get("to"), m.get("date"), m.get("ratio")
        ma, mb = raw_shares.get(a) or {}, raw_shares.get(b) or {}
        ab = [x for x in sorted(ma) if x < d]
        bb = [x for x in sorted(mb) if x < d]
        ba = [x for x in sorted(mb) if x >= d]
        if not ab or not bb or not ba or not k:
            continue
        sa = ma[ab[-1]]
        delta = mb[ba[0]] - mb[bb[-1]]
        implied = delta / sa if sa else None
        diff = ((implied / float(k) - 1) * 100) if implied else None
        out.append({"kind": "合并", "code": f"{a}→{b}", "date": d, "ratio": float(k),
                    "implied": round(implied, 6) if implied else None,
                    "diff_pct": round(diff, 2) if diff is not None else None,
                    "ok": diff is None or abs(diff) <= 5.0})
    return out
