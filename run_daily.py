#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每日盘后编排 run_daily.py
==================================================================
1. 判断今天是否为 A 股交易日（tradingday.is_trading_day）
   - 非交易日：静默跳过，不推送、不部署（避免休市日误报）
2. 交易日：调用 generate_chart.run() 拉真实数据并生成 index.html
   - 成功：推 Server 酱收益卡片（含网页链接）；输出 generated=true
   - 失败：推"更新失败"通知；输出 generated=false；退出码 1
推送统一走 notify.send()，Key 由环境变量/SERVERCHAN_KEY 提供。

本地用法：  python3 run_daily.py
CI 用法：    GitHub Actions 调用，SERVERCHAN_KEY 由 Secrets 注入
==================================================================
"""
import datetime
import os
import sys

import tradingday
import generate_chart
import notify


def set_output(name, value):
    """向 GitHub Actions 输出变量（兼容 GITHUB_OUTPUT 文件）。"""
    path = os.environ.get("GITHUB_OUTPUT")
    line = f"{name}={value}\n"
    if path:
        with open(path, "a") as f:
            f.write(line)
    else:
        print(line.strip())


def site_url():
    """推断网页地址：优先 Secrets 的 SITE_URL，否则用 GitHub Pages 约定地址。"""
    if os.environ.get("SITE_URL"):
        return os.environ["SITE_URL"].rstrip("/") + "/"
    repo = os.environ.get("GITHUB_REPOSITORY")  # 形如 owner/repo
    if repo and "/" in repo:
        owner, name = repo.split("/", 1)
        return f"https://{owner.lower()}.github.io/{name.lower()}/"
    return "（未配置 SITE_URL，请在仓库 Secrets 设置你的网页地址）"


def build_summary_markdown(stats):
    lines = ["| 指数 | 总收益率 | 年化收益率 |", "| --- | --- | --- |"]
    for r in stats:
        lines.append(f"| {r['name']} | {r['total']:+.1%} | {r['annual']:+.2%} |")
    return "\n".join(lines)


def push_safe(title, content, msg_type="markdown"):
    """推送但失败不致命（核心任务已成功时，避免推送故障拖垮部署）。"""
    try:
        notify.send(title=title, content=content, msg_type=msg_type)
        print("[OK] 微信推送成功")
    except Exception as e:
        print(f"[WARN] 微信推送失败（不影响数据生成）：{e}", file=sys.stderr)


def main():
    today = datetime.date.today()
    # FORCE_RUN=1/true 时忽略交易日判断，便于手动重跑或补跑
    force = os.environ.get("FORCE_RUN", "").strip().lower() in ("1", "true", "yes")

    if force:
        print(f"[FORCE] 检测到 FORCE_RUN，忽略交易日判断（今日 {today}）")
    elif not tradingday.is_trading_day(today):
        print(f"[SKIP] 今日 {today} 非交易日，跳过生成与推送")
        set_output("generated", "false")
        return 0

    try:
        print(f"== 交易日 {today}，开始生成图表 ==")
        stats = generate_chart.run(use_demo=False, out_path="index.html")
        if not stats:
            raise RuntimeError("生成成功但未得到任何指数统计")
    except (Exception, SystemExit) as e:   # 连 sys.exit 也兜住，确保绝不静默失败
        print(f"[FAIL] 数据生成失败: {e}", file=sys.stderr)
        # 失败也要推送一条通知，绝不静默
        try:
            notify.send(
                title="A股指数盘后更新失败",
                content=f"失败原因：{e}\n日期：{today}",
                msg_type="markdown",
            )
            print("[OK] 失败通知已推送")
        except Exception as pe:
            print(f"[WARN] 失败通知推送也失败：{pe}", file=sys.stderr)
        set_output("generated", "false")
        sys.exit(1)

    # 成功（若有指数拉取失败，在推送里明确提示，绝不静默降级）
    missing = getattr(generate_chart, "MISSING", [])
    miss_note = ""
    if missing:
        miss_note = (f"\n\n> ⚠️ 以下指数本次拉取失败，图中暂缺：{'、'.join(missing)}")
        print(f"[WARN] 部分指数缺失：{missing}")
    summary = build_summary_markdown(stats)
    data_end = stats[0]["end"]
    url = site_url()
    content = (
        f"**数据日期**：{data_end}\n\n"
        f"{summary}\n\n"
        f"查看交互图：{url}{miss_note}"
    )
    push_safe(title=f"A股值得指数·盘后({today})", content=content, msg_type="markdown")
    set_output("generated", "true")
    return 0


if __name__ == "__main__":
    sys.exit(main())
