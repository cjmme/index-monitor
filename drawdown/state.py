# -*- coding: utf-8 -*-
"""回撤方向算法（纯函数层）：顶点 → 其后最低（最大回撤）。
- scan_window: 全量扫描 顶点→其后最低
- _low_after: 增量刷新回撤 low
- find_drawdown: 吃编排层给的 rows, 算单品种回撤记录; 不抓数据、不读写 state。

抓取/起点/缓存兜底/as_of 对齐全部由 drawdown/monitor.py 的 scan_once 负责。
"""
from common.market import _is_date, _norm


def scan_window(rows):
    """全量扫描: 最高 = 区间内盘中最高(并列取最早); 最低 = 该最高日之后(含当日)的盘中最低。
    天然保证 high_date <= low_date（回撤口径要求高点日期必旧于低点日期）。"""
    rows = _norm(rows)
    if not rows:
        return None
    i = max(range(len(rows)), key=lambda k: (rows[k][1], -k))   # 并列取最早
    peak, peak_date = rows[i][1], rows[i][0]
    tail = rows[i:]
    j = min(range(len(tail)), key=lambda k: (tail[k][2], k))    # 并列取最早
    return peak, peak_date, tail[j][2], tail[j][0]


def _low_after(rows, high_date, cur_low=None, cur_low_date=None):
    """取 high_date 之后(含当日)的最低, 并与 (cur_low, cur_low_date) 取更小者。
    元组比较: 先比点位, 点位相同取日期更早的那天。"""
    cand = [r for r in rows if r[0] >= high_date]
    if not cand:
        return cur_low, cur_low_date
    lr = min(cand, key=lambda r: (r[2], r[0]))
    if cur_low is None or (lr[2], lr[0]) < (cur_low, cur_low_date):
        return lr[2], lr[0]
    return cur_low, cur_low_date


def find_drawdown(rows, ep, fp, since, c, full, as_of, src):
    """纯函数: 从编排层给定的一份 rows 算回撤记录。
    c = 本次可用缓存(full=True 时为 None); as_of/src 由编排层统一给定。
    返回 rec(dict) 或 None(算不出/异常, 由编排层沿用缓存兜底)。
    """
    if fp:                              # 顶点由文件固定, 只刷新其后最低
        high, high_date = float(fp[0]), fp[1]
        low, low_date = _low_after(rows, high_date,
                                   None if full else c["low"],
                                   None if full else c["low_date"])
    elif full:                          # 无缓存: 全量扫描
        hit = scan_window(rows)
        if hit is None:
            return None
        high, high_date, low, low_date = hit
    else:                               # 增量
        wh_row = max(rows, key=lambda r: r[1])      # rows 已升序, 并列取最早
        wh, whd = wh_row[1], wh_row[0]
        if wh > c["high"]:              # 创新高: 顶点更新, 最低重置为新顶点之后
            high, high_date = wh, whd
            low, low_date = _low_after(rows, whd)
        else:                           # 顶点不变: 取窗口内 high_date 之后的最低
            high, high_date = c["high"], c["high_date"]
            low, low_date = _low_after(rows, high_date, c["low"], c["low_date"])

    if low is None or high is None:
        return None
    # 校验: 日期合法且 since <= high_date <= low_date <= as_of, 数值合理
    if not (_is_date(high_date) and _is_date(low_date)
            and since <= high_date <= low_date <= as_of and low <= high):
        print(f"  ⚠️ {ep['idx']}: 扫描结果异常"
              f"(since={since} high={high}@{high_date} low={low}@{low_date} as_of={as_of})")
        return None
    # 跳变保护: 数据源返回离谱值时沿用缓存(低点只降不升, 脏数据会被永久记住)
    if c and not full and not fp:
        if low < c["low"] * 0.5 or high > c["high"] * 1.5:
            print(f"  ⚠️ {ep['idx']}: 数值跳变异常(low={low} vs {c['low']}, "
                  f"high={high} vs {c['high']})")
            return None
    return {"idx": ep["idx"], "high": high, "high_date": high_date,
            "low": low, "low_date": low_date, "since": since,
            "as_of": as_of, "src": src, "ok": True,
            "dec": bool(ep.get("dec"))}   # 小点位品种(商品/外汇): 监控行也保留小数
