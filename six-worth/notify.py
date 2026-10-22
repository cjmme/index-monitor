#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
统一推送模块 notify.py
==================================================================
所有自动化任务共用：把消息推到微信（Server酱 / PushPlus / 企业微信机器人）。
配置来源优先级：环境变量 > config.json。业务任务只调用 send()，不关心通道和 Key。

Key 来源（避免把密钥提交到公开仓库）：
  - 本地运行：写 config.json，或 export SERVERCHAN_KEY=...
  - GitHub Actions：在仓库 Secrets 配置 SERVERCHAN_KEY，自动注入环境变量

环境变量名（按通道）：
  serverchan -> SERVERCHAN_KEY
  pushplus  -> PUSHPLUS_TOKEN
  wecom     -> WECOM_WEBHOOK
  通道选择  -> NOTIFY_CHANNEL（缺省读 config.json 的 channel，再缺省 serverchan）

用法（命令行）：
  python3 notify.py --title "标题" --content "内容" [--type markdown|html|text]
用法（代码）：
  import notify
  notify.send(title="...", content="...", msg_type="markdown")
==================================================================
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")

# 通道 -> 该通道密钥的环境变量名
ENV_KEY_MAP = {
    "serverchan": "SERVERCHAN_KEY",
    "pushplus": "PUSHPLUS_TOKEN",
    "wecom": "WECOM_WEBHOOK",
}


def load_config():
    """读取 config.json；不存在时返回空 dict（交给环境变量兜底）。"""
    if not os.path.exists(CONFIG_PATH):
        return {}
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def resolve(channel=None, cfg=None):
    """合并环境变量与 config.json，返回 (channel, cfg)。环境变量优先。"""
    cfg = dict(cfg if cfg is not None else load_config())
    channel = (os.environ.get("NOTIFY_CHANNEL")
               or channel or cfg.get("channel") or "serverchan").strip().lower()
    env_name = ENV_KEY_MAP.get(channel)
    if env_name and os.environ.get(env_name):
        if channel == "serverchan":
            cfg["serverchan_key"] = os.environ[env_name]
        elif channel == "pushplus":
            cfg["pushplus_token"] = os.environ[env_name]
        elif channel == "wecom":
            cfg["wecom_webhook"] = os.environ[env_name]
    return channel, cfg


def _post_json(url, payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read().decode("utf-8", "ignore")


def send_serverchan(key, title, content):
    """Server酱：优先旧版 sc.ftqq.com/{key}.send（GET），失败回退新版 sctapi。
    两版均校验响应 code：非 0 一律抛异常，避免「HTTP 200 但被拒」的静默失败。"""
    old_url = (
        f"https://sc.ftqq.com/{urllib.parse.quote(key)}.send"
        f"?text={urllib.parse.quote(title)}&desp={urllib.parse.quote(content)}"
    )
    try:
        with urllib.request.urlopen(old_url, timeout=15) as r:
            body = r.read().decode("utf-8", "ignore")
            data = json.loads(body)
            if data.get("code") == 0:
                return body
    except Exception:
        pass
    new_url = (
        f"https://sctapi.ftqq.com/{urllib.parse.quote(key)}.send"
        f"?title={urllib.parse.quote(title)}"
        f"&desp={urllib.parse.quote(content)}"
    )
    with urllib.request.urlopen(new_url, timeout=15) as r:
        body = r.read().decode("utf-8", "ignore")
    try:
        data = json.loads(body)
    except Exception:
        raise RuntimeError(f"Server酱返回非JSON(可能被风控或Key无效): {body[:300]}")
    if data.get("code") != 0:
        raise RuntimeError(
            "Server酱推送被拒: code=%s message=%s 完整回包=%s"
            % (data.get("code"), data.get("message"),
               json.dumps(data, ensure_ascii=False)[:400]))
    return body


def send_pushplus(token, title, content, msg_type):
    template = msg_type if msg_type in ("html", "markdown", "txt") else "html"
    payload = {"token": token, "title": title, "content": content, "template": template}
    return _post_json("https://www.pushplus.plus/send", payload)


def send_wecom(webhook, title, content, msg_type):
    if msg_type == "markdown":
        body = {"msgtype": "markdown", "markdown": {"content": f"## {title}\n{content}"}}
    else:
        body = {"msgtype": "text", "text": {"content": f"{title}\n{content}"}}
    return _post_json(webhook, body)


def send(title, content, msg_type="markdown", channel=None):
    """统一发送入口（可被代码调用）。失败抛异常。"""
    # SCT_DRY_RUN=1：不真正推送，把内容写到当前目录 msg.md，供上层合并推送
    if os.environ.get("SCT_DRY_RUN", "").strip() == "1":
        out = os.path.join(os.getcwd(), "msg.md")
        with open(out, "w", encoding="utf-8") as f:
            f.write(content)
        print(f"[DRY-RUN] 推送改为写入 {out}")
        return out
    channel, cfg = resolve(channel)
    placeholders = ("", None, "替换为你的SendKey",
                   "替换为你的Token", "替换为你的企业微信机器人Webhook")

    if channel == "serverchan":
        key = cfg.get("serverchan_key")
        if key in placeholders:
            raise ValueError("serverchan_key 未配置（config.json 或环境变量 SERVERCHAN_KEY）")
        return send_serverchan(key, title, content)
    elif channel == "pushplus":
        token = cfg.get("pushplus_token")
        if token in placeholders:
            raise ValueError("pushplus_token 未配置（config.json 或环境变量 PUSHPLUS_TOKEN）")
        return send_pushplus(token, title, content, msg_type)
    elif channel == "wecom":
        wh = cfg.get("wecom_webhook")
        if wh in placeholders:
            raise ValueError("wecom_webhook 未配置（config.json 或环境变量 WECOM_WEBHOOK）")
        return send_wecom(wh, title, content, msg_type)
    else:
        raise ValueError(f"未知通道: '{channel}'（可选 serverchan / pushplus / wecom）")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--title", required=True, help="消息标题")
    ap.add_argument("--content", required=True, help="消息正文（支持 markdown/html）")
    ap.add_argument(
        "--type", default="markdown", choices=["markdown", "html", "text"],
        help="内容格式（默认 markdown）",
    )
    ap.add_argument("--channel", default=None, help="覆盖通道（默认读配置）")
    args = ap.parse_args()

    try:
        resp = send(title=args.title, content=args.content,
                    msg_type=args.type, channel=args.channel)
        print(f"[OK] 推送成功: {str(resp)[:160]}")
    except Exception as e:
        print(f"[ERR] 推送失败: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
