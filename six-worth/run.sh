#!/bin/bash
# 本地盘后自动更新入口（用于本机 cron / 任务计划程序）
# 用法：把本文件放在项目目录，定时调用即可
#   - 交易日：拉真实数据生成 index.html + 推微信
#   - 休市日：静默跳过
#   - 失败：推"更新失败"通知
#
# 前置：config.json 已填 Key，或已 export SERVERCHAN_KEY=...
set -e
cd "$(dirname "$0")"
python3 run_daily.py
echo "运行结束: $(date '+%Y-%m-%d %H:%M:%S')"
