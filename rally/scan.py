# -*- coding: utf-8 -*-
"""涨幅方向算法（纯函数层）：全局最低 → 其后最高（最大涨幅）。

与回撤方向严格对称，但 low 口径不同（这是关键）：
  - 回撤 low = 顶点之后的最低（high_date <= low_date）
  - 涨幅 low = 区间内全局最低，之后找最高（low_date <= peak_date）
涨幅页自己扫全程 low，不蹭回撤页的 low——否则"先跌后涨再跌"走势会漏报。

纯函数 find_rally 吃编排层给的 rows，不抓数据、不读写 state、不算起点。
抓取/起点/缓存兜底/as_of 对齐全部由 drawdown/monitor.py 的 scan_once 负责。
"""
from common.market import _is_date


def scan_rally_window(rows):
    """全量扫描：最低 = 区间内盘中最低(并列取最早)；最高 = 该最低日之后(含当日)的盘中最高。
    天然保证 low_date <= peak_date（涨幅口径要求低点日期必旧于高点日期）。"""
    if not rows:
        return None
    lo = min(range(len(rows)), key=lambda k: (rows[k][2], k))   # 并列取最早
    low, low_date = rows[lo][2], rows[lo][0]
    tail = rows[lo:]
    hi = max(range(len(tail)), key=lambda k: (tail[k][1], -k))  # 并列取最早
    return low, low_date, tail[hi][1], tail[hi][0]


def _high_after(rows, low_date, cur_high=None, cur_high_date=None):
    """取 low_date 之后(含当日)的盘中最高，并与 (cur_high, cur_high_date) 取更大者。
    并列时日期取更早的那天。与回撤 _low_after 镜像对称，供涨幅增量用。"""
    cand = [r for r in rows if r[0] >= low_date]
    if not cand:
        return cur_high, cur_high_date
    hi = max(range(len(cand)), key=lambda k: (cand[k][1], -k))
    hr = cand[hi]
    if cur_high is None or hr[1] > cur_high or (hr[1] == cur_high and hr[0] < cur_high_date):
        return hr[1], hr[0]
    return cur_high, cur_high_date


def find_rally(rows, ep, since, c, full, as_of, src):
    """纯函数: 从编排层给定的一份 rows 算涨幅记录(全局最低→其后最高)。
    c = 本次可用缓存(full=True 时为 None); as_of/src 由编排层统一给定。
    返回 rec(dict) 或 None(算不出/异常, 由编排层沿用缓存兜底)。
    """
    if full:                        # 无缓存: 全量扫描 全局最低→其后最高
        hit = scan_rally_window(rows)
        if hit is None:
            return None
        low, low_date, high, high_date = hit
    else:                           # 增量
        win_low_row = min(rows, key=lambda r: (r[2], r[0]))
        wl, wld = win_low_row[2], win_low_row[0]
        if wl < c["low"] or (wl == c["low"] and wld < c["low_date"]):
            # 创新低: 低点更新, 其后最高从本窗口重算(并兼容缓存中更晚的高点)
            low, low_date = wl, wld
            high, high_date = _high_after(rows, low_date)
        else:                       # 低点不变: low 用缓存, 高点取窗口与缓存更大者
            low, low_date = c["low"], c["low_date"]
            high, high_date = _high_after(
                rows, low_date, c.get("high"), c.get("high_date"))

    if low is None or high is None:
        return None
    # 校验: 日期合法且 since <= low_date <= high_date <= as_of, 数值合理
    if not (_is_date(low_date) and _is_date(high_date)
            and since <= low_date <= high_date <= as_of and low <= high):
        print(f"  ⚠️ [涨幅] {ep['idx']}: 扫描结果异常"
              f"(since={since} low={low}@{low_date} high={high}@{high_date} as_of={as_of})")
        return None
    # 跳变保护: 离谱值沿用缓存(低点只降不升)
    if c and not full:
        if low < c["low"] * 0.5 or high > c["high"] * 1.5:
            print(f"  ⚠️ [涨幅] {ep['idx']}: 数值跳变异常(low={low} vs {c['low']})")
            return None
    return {"idx": ep["idx"], "low": low, "low_date": low_date,
            "high": high, "high_date": high_date, "since": since,
            "as_of": as_of, "src": src, "ok": True}
