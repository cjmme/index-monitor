# -*- coding: utf-8 -*-
"""
腾讯云函数 SCF 入口：A股六值得指数 每日盘后更新
===================================================================
执行流程（与 GitHub Actions 版一致，只是运行环境换成大陆 IP）：
  1. 交易日判断（休市日静默跳过）
  2. generate_chart.run() 拉东财全收益真实数据并生成 index.html
  3. 通过 GitHub API 把 index.html 更新到公开 Pages 仓库
  4. Server酱 推送微信（成功发收益卡片 / 失败发失败通知，绝不静默）

必需环境变量（在 SCF 控制台「函数配置 -> 环境变量」里设置）：
  SERVERCHAN_KEY   微信推送 Key（必填）
  GITHUB_TOKEN     有目标公开仓库写权限的令牌（必填，用于更新网页）
  PAGES_REPO       公开仓库，默认 cjmme/six-worth-chart-pages
  SITE_URL         微信卡片里的链接，默认 https://<owner>.github.io/<repo>/
  FORCE_RUN        设为 1 可忽略交易日判断（补跑/测试用）

入口：index.main_handler
===================================================================
"""
import base64
import datetime
import json
import os
import sys
import urllib.error
import urllib.request

# 让 SCF 能找到同包内的模块
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import tradingday  # noqa: E402
import generate_chart  # noqa: E402
import notify  # noqa: E402


# ---------------------------------------------------------------------------
def gh_api(path, token, method="GET", payload=None):
    """调用 GitHub REST API。"""
    url = f"https://api.github.com{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "scf-chart-bot")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def upload_index_html(local_path, repo, token, branch="main"):
    """把生成的网页更新到公开仓库（GitHub Pages 会自动重新发布）。"""
    with open(local_path, "rb") as f:
        content = base64.b64encode(f.read()).decode("utf-8")

    sha = None
    try:
        cur = gh_api(f"/repos/{repo}/contents/index.html?ref={branch}", token)
        sha = cur.get("sha")
    except Exception:
        sha = None  # 首次创建时文件不存在

    payload = {
        "message": f"更新图表 {datetime.date.today()}",
        "content": content,
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha
    gh_api(f"/repos/{repo}/contents/index.html", token, method="PUT", payload=payload)
    return True


def build_summary(stats):
    lines = ["| 指数 | 总收益率 | 年化收益率 |", "| --- | --- | --- |"]
    for r in stats:
        lines.append(f"| {r['name']} | {r['total']:+.1%} | {r['annual']:+.1%} |")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
def main_handler(event, context):
    today = datetime.date.today()
    force = os.environ.get("FORCE_RUN", "").strip().lower() in ("1", "true", "yes")
    result = {"date": str(today), "force": force}

    # 1) 交易日判断
    if force:
        print(f"[FORCE] 忽略交易日判断（今日 {today}）")
    elif not tradingday.is_trading_day(today):
        print(f"[SKIP] 今日 {today} 非交易日，跳过")
        result["status"] = "skip"
        return result

    # 2) 拉真实数据并生成图表（SCF 只有 /tmp 可写）
    out_path = "/tmp/index.html"
    try:
        stats = generate_chart.run(use_demo=False, out_path=out_path)
        if not stats:
            raise RuntimeError("生成成功但未得到任何指数统计")
    except Exception as e:
        print(f"[FAIL] 数据生成失败: {e}")
        notified = True
        try:
            notify.send(
                title="A股指数盘后更新失败",
                content=f"失败原因：{e}\n日期：{today}",
                msg_type="markdown",
            )
        except Exception as pe:
            notified = False
            print(f"[WARN] 失败通知推送也失败：{pe}")
        result.update(status="fail", error=str(e), notified=notified)
        return result

    # 3) 更新网页到公开仓库
    repo = os.environ.get("PAGES_REPO", "cjmme/six-worth-chart-pages")
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    owner, name = repo.split("/", 1)
    url = os.environ.get("SITE_URL", f"https://{owner}.github.io/{name}/")

    uploaded, upload_err = False, None
    if token:
        try:
            upload_index_html(out_path, repo, token)
            uploaded = True
            print("[OK] 网页已更新")
        except Exception as ue:
            upload_err = str(ue)
            print(f"[WARN] 网页更新失败：{ue}")
    else:
        upload_err = "未配置 GITHUB_TOKEN"

    # 4) 推送微信（若有指数拉取失败，在推送里明确提示，绝不静默降级）
    missing = getattr(generate_chart, "MISSING", [])
    miss_note = ""
    if missing:
        miss_note = f"\n\n> ⚠️ 以下指数本次拉取失败，图中暂缺：{'、'.join(missing)}"
        print(f"[WARN] 部分指数缺失：{missing}")
    content = (
        f"**数据日期**：{stats[0]['end']}\n\n"
        f"{build_summary(stats)}\n\n"
        f"查看交互图：{url}{miss_note}"
    )
    notified = True
    try:
        notify.send(title=f"A股值得指数·盘后({today})", content=content, msg_type="markdown")
        print("[OK] 微信推送成功")
    except Exception as e:
        notified = False
        print(f"[WARN] 微信推送失败：{e}")

    result.update(
        status="success",
        uploaded=uploaded,
        upload_error=upload_err,
        notified=notified,
        url=url,
    )
    return result


if __name__ == "__main__":
    # 本地自测：python3 index.py
    print(json.dumps(main_handler({}, None), ensure_ascii=False, indent=2))
