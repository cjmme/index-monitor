# -*- coding: utf-8 -*-
"""ETF 份额历史回填（针对深市创业板 5 只，一次性/按需运行）。

背景:
  - 沪市 ETF 的上交所接口可按任意 STAT_DATE 查历史(fetch.py 已用), 历史完整。
  - 深市 ETF 唯一免费官方源是深交所 fund_jjgm, 实测只保留最近约 11 个交易日,
    且日期参数无效, 无法一次拉全 2 年。因此深市历史只能"逐日累积"。
  - 本程序把 fund_jjgm 当前可得的全部历史拉下来写进 data/shares/{code}.csv,
    与 fetch.py 的日常增量共用同一落盘文件; 每天 workflow 跑 fetch.py 会继续累积。

用法:
  python3 etf-share/fetch_history.py            # 回填创业板5只当前可得历史
  python3 etf-share/fetch_history.py --all-sz   # 回填 config 里全部深市品种
  python3 etf-share/fetch_history.py --dry-run  # 只打印不写盘
"""
import argparse
import datetime as dt
from pathlib import Path

from fetch import (all_codes, fetch_szse_history, load_shares, save_shares,
                   recent_trade_dates, HISTORY_DAYS)

BASE = Path(__file__).parent


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--all-sz", action="store_true", help="回填全部深市品种(默认仅创业板5只)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    codes = all_codes()
    sz_all = {c for c, m in codes.items() if m == "sz"}
    cyb = {"159908", "159915", "159948", "159952", "159957"}
    targets = sz_all if args.all_sz else (sz_all & cyb)

    shares = load_shares()
    for c in targets:
        shares.setdefault(c, {})

    keep = set(recent_trade_dates(HISTORY_DAYS))
    print(f"目标 {len(targets)} 只深市 ETF: {', '.join(sorted(targets))}")
    total_new = 0
    for c in sorted(targets):
        hist = fetch_szse_history(c)
        hist = {d: v for d, v in hist.items() if d in keep}
        before = len(shares[c])
        for d, v in hist.items():
            shares[c][d] = v
        new = len(shares[c]) - before
        total_new += new
        ds = sorted(shares[c])
        print(f"  {c}: 现有 {len(shares[c])} 个交易日, 新增 {new}, "
              f"范围 {ds[0] if ds else '-'} ~ {ds[-1] if ds else '-'}")

    if not args.dry_run:
        save_shares(shares)
        print(f"已落盘, 新增 {total_new} 条份额记录")
    else:
        print(f"[dry-run] 未写盘, 可新增 {total_new} 条")


if __name__ == "__main__":
    main()
