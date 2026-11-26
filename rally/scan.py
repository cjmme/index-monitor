# -*- coding: utf-8 -*-
"""涨幅方向算法（纯函数层）：全局最低 → 其后最高 → 再跌下来的最低 → 再涨的最高。

四段链 scan_chain：
  L1 = 监控期全局最低
  H1 = L1 之后的最高
  L2 = H1 之后的最低  ← 起涨点（页面 low）
  H2 = L2 之后的最高  ← 本波峰值（页面 high），新高标签据此判定

涨幅 = H2 / L2 - 1。显示"跌下来之后又涨了多少"，而不是多年前的旧行情
（如中证医疗：L1=5332@2024-09-18 → H1=8503@2024-10-08 → L2=5683@2026-06-22 → H2=7216@2026-08-20）。

这是全局极值链，必须基于 since 起的完整历史全量重算；增量维护 4 个锚点会漂移，
故本模块只做纯函数，抓取统一由编排层 scan_once 以 since 起点全量抓取一次喂两边。

纯函数 find_rally 吃编排层给的 rows，不抓数据、不读写 state、不算起点。
"""
from common.market import _is_date, _norm


def scan_chain(rows):
    """全量四段链：返回 (L1,L1日, H1,H1日, L2,L2日, H2,H2日)，并列取最早。"""
    rows = _norm(rows)
    n = len(rows)
    if n == 0:
        return None
    i1 = min(range(n), key=lambda k: (rows[k][2], k))           # ① 全局最低
    i2 = max(range(i1, n), key=lambda k: (rows[k][1], -k))      # ② 其后最高
    i3 = min(range(i2, n), key=lambda k: (rows[k][2], k))       # ③ 再跌下来的最低
    i4 = max(range(i3, n), key=lambda k: (rows[k][1], -k))      # ④ 再涨的最高
    return (rows[i1][2], rows[i1][0],
            rows[i2][1], rows[i2][0],
            rows[i3][2], rows[i3][0],
            rows[i4][1], rows[i4][0])


def find_rally(rows, ep, since, c, full, as_of, src):
    """纯函数：四段链 low=L2(起涨点), high=H2(本波峰值)。全量重算，无缓存漂移。
    c/full 仅为兼容编排层调用签名而保留，算法本身不依赖缓存。
    返回 rec(dict) 或 None(算不出/异常, 由编排层沿用缓存兜底)。
    """
    rows = [r for r in rows if r[0] >= since]
    hit = scan_chain(rows)
    if hit is None:
        return None
    l1, l1d, h1, h1d, l2, l2d, h2, h2d = hit
    low, low_date, high, high_date = l2, l2d, h2, h2d
    # 校验: 四段日期依次递增且不晚于 as_of, 数值满足 低<=高
    if not (_is_date(low_date) and _is_date(high_date)
            and l1d <= h1d <= l2d <= h2d <= as_of
            and l1 <= h1 and l2 <= h1 and l2 <= h2 and low <= high):
        print(f"  ⚠️ [涨幅] {ep['idx']}: 四段链异常"
              f"(L1={l1}@{l1d} H1={h1}@{h1d} L2={l2}@{l2d} H2={h2}@{h2d} as_of={as_of})")
        return None
    return {"idx": ep["idx"],
            "low": low, "low_date": low_date,
            "high": high, "high_date": high_date,
            "l1": l1, "l1_date": l1d,
            "h1": h1, "h1_date": h1d,
            "since": since, "as_of": as_of, "src": src, "ok": True}
