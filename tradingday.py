#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
交易日判断 tradingday.py
==================================================================
判断某天是否为 A 股交易日（非周末、非法定节假日）。

设计原则：
  - 优先使用「本地节假日表」（不依赖网络），保证在 GitHub Actions 等
    海外/受限环境也能稳定判断，避免休市日误触发导致"失败通知"误报。
  - 可选调用 akshare 的交易日历做校准（is_trading_day_strict），
    需要网络，默认不启用。

⚠️ 节假日表请按「国务院当年节假日安排」核对更新。下面的 2026 年数据为
    编写时的估计，跨年或政策调整时请同步修改 HOLIDAY_RANGES。
==================================================================
"""

import datetime

# 2026 年 A 股休市区间（含起止，闭区间）。按国务院节假日安排整理，请核对。
# 说明：调休放假的周一到周五、以及所有周末都视为休市。
HOLIDAY_RANGES = [
    ("2026-01-01", "2026-01-01"),   # 元旦
    ("2026-02-15", "2026-02-22"),   # 春节（含除夕，约 8 天，含周末）
    ("2026-04-04", "2026-04-06"),   # 清明
    ("2026-05-01", "2026-05-05"),   # 劳动节
    ("2026-06-19", "2026-06-21"),   # 端午
    ("2026-09-25", "2026-09-27"),   # 中秋
    ("2026-10-01", "2026-10-07"),   # 国庆
]

# 调休补班且股市开市的周末（若交易所公告某周末开市，在此补充）。
# 形如 {"2026-02-14", "2026-02-28"}。默认空。
EXTRA_TRADING_DAYS = set()


def _parse(d):
    return datetime.date.fromisoformat(d)


def is_holiday(dt):
    for s, e in HOLIDAY_RANGES:
        if _parse(s) <= dt <= _parse(e):
            return True
    return False


def is_trading_day(dt=None):
    """本地判断：非周末 且 非休市日。EXTRA_TRADING_DAYS 中的周末视为开市。"""
    dt = dt or datetime.date.today()
    if dt.isoformat() in EXTRA_TRADING_DAYS:
        return True
    if dt.weekday() >= 5:          # 周六(5)/周日(6)
        return False
    if is_holiday(dt):
        return False
    return True


def next_trading_day(dt=None):
    """返回 dt（含）之后的下一个交易日。"""
    dt = dt or datetime.date.today()
    d = dt
    while not is_trading_day(d):
        d += datetime.timedelta(days=1)
    return d


def is_trading_day_strict(dt=None):
    """用 akshare 交易日历校准（需网络）。失败则回退本地判断。"""
    dt = dt or datetime.date.today()
    try:
        import akshare as ak
        df = ak.tool_trade_date_hist_sina()
        # df 列含 'trade_date'，格式如 2026-10-09
        dates = set(pd_to_date_str(x) for x in df["trade_date"].tolist())
        return dt.isoformat() in dates
    except Exception:
        return is_trading_day(dt)


def pd_to_date_str(x):
    try:
        return str(x)[:10]
    except Exception:
        return str(x)


if __name__ == "__main__":
    today = datetime.date.today()
    print(f"今日 {today} 是否交易日：{is_trading_day(today)}")
    print(f"下一交易日：{next_trading_day()}")
