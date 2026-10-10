#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A 股六「值得」指数（全收益视角）—— 可交互网页生成器

功能：
  1. 拉取 6 个指数的「全收益」日线数据（真实数据用 akshare；演示数据用模拟）
  2. 归一化到 2010-05-31 = 1.0，绘制净值曲线对比
  3. 叠加中证红利全收益的长期趋势拟合线（含 R²）
  4. 输出一个自包含的交互式 HTML（Plotly），任意设备浏览器可看

用法：
  真实数据（部署到服务器/GitHub Actions 时用）：
      python3 generate_chart.py
  演示数据（无网络/调试时用）：
      python3 generate_chart.py --demo
  指定输出：
      python3 generate_chart.py --out index.html

数据说明：
  - A 股「全收益指数」代码为 H 开头（含分红再投资），如 H00922 = 中证红利全收益
  - 若某指数在 akshare 拉不到，会跳过并警告，不中断其他指数
  - 数据源：akshare -> 东方财富。请在能稳定访问 A 股数据源的环境运行
"""

import argparse
import os
import sys
from datetime import datetime

import numpy as np
import pandas as pd

try:
    import akshare as ak
except Exception:  # pragma: no cover
    ak = None

import plotly.graph_objects as go

# ---------------------------------------------------------------------------
# 配置：6 个指数。颜色尽量贴近原图风格。
# code = akshare 全收益指数代码（H 开头）。如与实际不一致，请在此修改。
# ---------------------------------------------------------------------------
INDICES = [
    {"name": "中证红利", "code": "H00922", "color": "#E07B39", "drift": 0.09, "vol": 0.14},
    {"name": "全指信息", "code": "H00993", "color": "#8FC1E3", "drift": 0.12, "vol": 0.28},
    {"name": "创业板指", "code": "H03906", "color": "#2C3E66", "drift": 0.11, "vol": 0.32},
    {"name": "全指消费", "code": "H00990", "color": "#2E8B57", "drift": 0.14, "vol": 0.22},
    {"name": "中证A500", "code": "H03900", "color": "#9AA0A6", "drift": 0.07, "vol": 0.18},
    {"name": "全指医药", "code": "H00991", "color": "#E0B020", "drift": 0.10, "vol": 0.24},
]

START_DATE = "20100531"          # 起点：2010-05-31
FIT_TARGET = "中证红利"          # 画趋势拟合线的指数


# ---------------------------------------------------------------------------
# 数据获取
# ---------------------------------------------------------------------------
def fetch_real(idx_conf):
    """用 akshare 拉取单个指数的全收益日线，返回归一化净值 Series。

    内置重试：GitHub Actions 的海外 runner 访问东方财富偶尔抖动，
    重试几次能显著提升成功率。
    """
    if ak is None:
        raise RuntimeError("akshare 未安装")
    last_err = None
    for attempt in range(3):
        try:
            df = ak.index_zh_a_hist(
                symbol=idx_conf["code"],
                period="daily",
                start_date=START_DATE,
                end_date=datetime.now().strftime("%Y%m%d"),
            )
            break
        except Exception as e:
            last_err = e
            import time
            time.sleep(3)
    else:
        raise RuntimeError(f"akshare 重试 3 次仍失败：{last_err}")
    df = df[["日期", "收盘"]].copy()
    df["日期"] = pd.to_datetime(df["日期"])
    series = df.set_index("日期")["收盘"].astype(float)
    series = series[series > 0]
    if series.empty:
        raise ValueError("返回数据为空")
    nav = series / series.iloc[0]          # 归一化到起点 = 1.0
    return nav


def fetch_demo(idx_conf, seed):
    """生成贴近真实长期特征的演示净值（几何布朗运动）。仅用于无网络调试。"""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2010-05-31", datetime.now())
    n = len(dates)
    drift, vol = idx_conf["drift"], idx_conf["vol"]
    daily_ret = rng.normal(drift / 252.0, vol / np.sqrt(252.0), n)
    # 叠加轻微长期趋势，避免纯随机看起来太飘
    trend = np.linspace(0, drift * 0.3, n)
    nav = np.cumprod(1.0 + daily_ret + trend / 252.0)
    return pd.Series(nav, index=dates)


def load_all(use_demo):
    series_map = {}
    for i, conf in enumerate(INDICES):
        try:
            if use_demo:
                s = fetch_demo(conf, seed=42 + i)
            else:
                s = fetch_real(conf)
            series_map[conf["name"]] = s
            print(f"[OK] {conf['name']}: {s.index[0].date()} ~ {s.index[-1].date()}, "
                  f"总收益 {s.iloc[-1]/s.iloc[0]-1:+.1%}")
        except Exception as e:
            print(f"[WARN] {conf['name']} 拉取失败，已跳过：{type(e).__name__}: {str(e)[:80]}")
    if not series_map:
        # 必须抛异常而不是 sys.exit：SystemExit 继承自 BaseException，
        # 编排脚本的 `except Exception` 抓不到，会导致失败通知被跳过（静默失败）。
        raise RuntimeError("没有任何指数数据可用（全部指数拉取失败）")
    return series_map


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------
def compute_stats(series_map):
    rows = []
    for conf in INDICES:
        name = conf["name"]
        if name not in series_map:
            continue
        s = series_map[name]
        first, last = s.iloc[0], s.iloc[-1]
        total_ret = last / first - 1.0
        days = (s.index[-1] - s.index[0]).days
        years = max(days, 1) / 365.25
        annual = (last / first) ** (1.0 / years) - 1.0 if years > 0 else 0
        rows.append({
            "name": name, "color": conf["color"],
            "start": s.index[0].date(), "end": s.index[-1].date(),
            "total": total_ret, "annual": annual,
        })
    return rows


# ---------------------------------------------------------------------------
# 绘图
# ---------------------------------------------------------------------------
def build_figure(series_map):
    fig = go.Figure()

    # 主线：归一化净值
    for conf in INDICES:
        name = conf["name"]
        if name not in series_map:
            continue
        s = series_map[name]
        fig.add_trace(go.Scatter(
            x=s.index, y=s.values, mode="lines", name=name,
            line=dict(width=2.2, color=conf["color"]),
            hovertemplate=f"{name}<br>%{{x|%Y-%m-%d}}<br>净值 %{{y:.3f}}<extra></extra>",
        ))

    # 趋势拟合线（针对 FIT_TARGET）
    if FIT_TARGET in series_map:
        s = series_map[FIT_TARGET]
        x_num = (s.index - s.index[0]).days.values.astype(float)
        y = s.values
        coeffs = np.polyfit(x_num, y, 1)
        fit_y = np.polyval(coeffs, x_num)
        ss_res = np.sum((y - fit_y) ** 2)
        ss_tot = np.sum((y - y.mean()) ** 2)
        r2 = 1 - ss_res / ss_tot if ss_tot > 0 else 0
        fig.add_trace(go.Scatter(
            x=s.index, y=fit_y, mode="lines",
            name=f"{FIT_TARGET} 趋势拟合 (R²={r2:.3f})",
            line=dict(width=1.6, color="#888", dash="dash"),
            hovertemplate="趋势拟合<br>%{x|%Y-%m-%d}<br>%{y:.3f}<extra></extra>",
        ))

    fig.update_layout(
        title=dict(
            text="A 股六「值得」指数（全收益视角）",
            x=0.5, font=dict(size=22, color="#222"),
        ),
        xaxis=dict(title="日期", showgrid=True, gridcolor="#eee",
                   rangeselector=dict(buttons=[
                       dict(count=1, label="1年", step="year", stepmode="backward"),
                       dict(count=5, label="5年", step="year", stepmode="backward"),
                       dict(count=15, label="15年", step="year", stepmode="backward"),
                       dict(step="all", label="全部"),
                   ]),
                   rangeslider=dict(visible=False)),
        yaxis=dict(title="净值（2010-05-31 = 1.0）", showgrid=True, gridcolor="#eee",
                   type="log"),  # 对数轴更直观对比长期收益
        hovermode="x unified",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="center", x=0.5),
        plot_bgcolor="white", paper_bgcolor="white",
        margin=dict(l=60, r=40, t=80, b=60),
        height=640,
        template="plotly_white",
    )
    return fig


# ---------------------------------------------------------------------------
# 输出 HTML（图 + 统计表 + 页脚）
# ---------------------------------------------------------------------------
def render_html(fig, stats, out_path):
    plot_div = fig.to_html(include_plotlyjs="cdn", full_html=False,
                           config={"displayModeBar": True, "responsive": True})

    # 统计表
    rows_html = ""
    for r in stats:
        rows_html += (
            f"<tr><td><span class='dot' style='background:{r['color']}'></span>{r['name']}</td>"
            f"<td>{r['start']} ~ {r['end']}</td>"
            f"<td class='num'>{r['total']:+.1%}</td>"
            f"<td class='num'>{r['annual']:+.1%}</td></tr>"
        )

    gen_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>A 股六「值得」指数（全收益视角）</title>
<style>
  body {{ font-family: -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif;
         margin: 0; background: #f7f8fa; color: #222; }}
  .wrap {{ max-width: 1100px; margin: 0 auto; padding: 24px 16px 48px; }}
  .card {{ background: #fff; border-radius: 12px; box-shadow: 0 2px 12px rgba(0,0,0,.06);
          padding: 16px 20px; margin-bottom: 20px; }}
  h2 {{ font-size: 18px; margin: 4px 0 14px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
  th, td {{ padding: 10px 8px; border-bottom: 1px solid #eee; text-align: left; }}
  th {{ color: #888; font-weight: 500; }}
  td.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .dot {{ display: inline-block; width: 10px; height: 10px; border-radius: 50%;
         margin-right: 8px; vertical-align: middle; }}
  .foot {{ color: #999; font-size: 12px; text-align: center; margin-top: 8px; }}
  .tip {{ color: #666; font-size: 13px; line-height: 1.6; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    {plot_div}
    <p class="tip">提示：点击图例可显隐曲线；工具栏可缩放、框选、下载 PNG；横轴可拖动时间窗。</p>
  </div>
  <div class="card">
    <h2>收益统计（全收益视角，起点 2010-05-31 = 1.0）</h2>
    <table>
      <thead><tr><th>指数</th><th>区间</th><th>总收益率</th><th>年化收益率</th></tr></thead>
      <tbody>{rows_html}</tbody>
    </table>
  </div>
  <p class="foot">数据来源：akshare（全收益指数） · 生成时间：{gen_time} · 仅供参考，非投资建议</p>
</div>
</body>
</html>
"""
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"[OK] 已生成 {out_path}")


# ---------------------------------------------------------------------------
def run(use_demo=False, out_path="index.html"):
    """生成图表并返回收益统计（供编排脚本调用）。"""
    print(f"== 模式：{'演示' if use_demo else '真实(akshare)'} ==")
    series_map = load_all(use_demo=use_demo)
    fig = build_figure(series_map)
    stats = compute_stats(series_map)
    render_html(fig, stats, out_path)
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="使用演示数据（无网络时）")
    ap.add_argument("--out", default="index.html", help="输出 HTML 路径")
    args = ap.parse_args()
    run(use_demo=args.demo, out_path=args.out)


if __name__ == "__main__":
    main()
