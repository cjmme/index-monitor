# -*- coding: utf-8 -*-
"""抓取 Polymarket 上美联储/利率相关市场的当日概率。

数据源: Gamma API (https://gamma-api.polymarket.com) 公开接口，无需认证。
策略(应对 tag slug 变动):
  1. 依次尝试 config.api.tags 里的每个 tag 拉 /events?tag=<slug>&closed=false
  2. 任一成功即合并；不足再用 search_queries 走 /public-search?q= 兜底
  3. 按 question 去重；outcomes/outcomePrices 是 JSON 字符串，二次解析
  4. 关键词评分分类（见 config.categories），跨年自动适配，不写死标题
  5. 落盘 data/markets.json（只存当日快照，不做历史曲线）

网络失败(本地 DNS 污染等): 保留上次快照，标 stale=true，不写空、不误报成功。
用法:
  python3 fed/fetch.py            # 正常抓取，失败则兜底
  python3 fed/fetch.py --force    # 强制重抓（忽略本地快照）
"""
import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path

try:
    import requests
except ImportError:
    requests = None

BASE = Path(__file__).resolve().parent
CONF = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
OUT = BASE / "data" / "markets.json"
API = CONF["api"]
CATS = CONF["categories"]


def _now_utc():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _get(url, params, timeout):
    if requests is None:
        raise RuntimeError("requests 未安装")
    r = requests.get(url, params=params, timeout=timeout,
                     headers={"User-Agent": "index-monitor-fed/1.0"})
    r.raise_for_status()
    return r.json()


def _parse_outcomes(m):
    """解析单个 market 的 outcomes/outcomePrices(JSON字符串) → [{label,prob}, ...]。"""
    op, oc = m.get("outcomePrices"), m.get("outcomes")
    if isinstance(op, str):
        try: op = json.loads(op)
        except Exception: op = []
    if isinstance(oc, str):
        try: oc = json.loads(oc)
        except Exception: oc = []
    if not isinstance(op, list): op = []
    if not isinstance(oc, list): oc = []
    out = []
    for i, label in enumerate(oc):
        try: p = float(op[i]) if i < len(op) else 0.0
        except (ValueError, TypeError): p = 0.0
        out.append({"label": str(label), "prob": round(p, 4)})
    return out


def _binary_yes(m):
    """二元市场取 Yes 的概率; 返回 (label, prob, 是否有效二元)。
    Gamma 二元 market: outcomes=['Yes','No'], outcomePrices=[p_yes,p_no]。
    也兼容 ['Yes','No'] 之外的大小写形式。"""
    outs = _parse_outcomes(m)
    if len(outs) != 2:
        return None
    yes_i = next((i for i, o in enumerate(outs) if o["label"].strip().lower() == "yes"), 0)
    lbl = outs[yes_i]["label"]
    # 档位标签优先用 market 的 question 中括号描述 / groupItemTitle, 否则用 Yes
    desc = (m.get("groupItemTitle") or "").strip()
    return desc or lbl, outs[yes_i]["prob"]


def parse_events(raw_events):
    """把 Gamma 的 event 数组压成一个个 event 记录, 分类用 event.title。

    FOMC 会议这类 event 下常拆成多个二元 market(25bp/50bp/不变... 各一个 Yes/No),
    这里把同一 event 下的二元 market 合并成一条: 每个二元 market 的 Yes 概率
    作为该 event 的一个 outcome(档位)。非二元/单 market 的 event 沿用其 outcomes。
    """
    out = []
    for ev in raw_events or []:
        title = (ev.get("title") or "").strip()
        markets = ev.get("markets") or []
        if not title or not markets:
            continue
        slug = ev.get("slug") or ""
        end = (ev.get("endDate") or "")[:10]
        vol = v24 = 0.0
        for m in markets:
            try: vol += float(m.get("volume") or 0)
            except (ValueError, TypeError): pass
            try: v24 += float(m.get("volume24hr") or (m.get("volumeNum") or 0))
            except (ValueError, TypeError): pass

        # 收集该 event 下所有二元 market 的 Yes 档位
        bins = [_binary_yes(m) for m in markets]
        bins = [b for b in bins if b]
        if len(bins) >= 2:
            # 会议决议: 多档二元合并
            outcomes = [{"label": lbl, "prob": prob, "chg": 0.0} for lbl, prob in bins]
        else:
            # 单一 market 或多选项 market: 取第一个有 outcomes 的
            outcomes = []
            for m in markets:
                parsed = _parse_outcomes(m)
                parsed = [o for o in parsed if o["prob"] > 0]
                if parsed:
                    outcomes = [{"label": o["label"], "prob": o["prob"], "chg": 0.0} for o in parsed]
                    break
        if not outcomes:
            continue
        out.append({
            "q": title, "slug": slug, "end": end,
            "outcomes": outcomes, "vol": round(vol), "v24": round(v24),
            "url": f"https://polymarket.com/event/{slug}" if slug else "https://polymarket.com/",
            "src": "gamma",
        })
    return out


def score_category(q):
    """关键词评分分类，返回 (key, 分数)。None 表示不匹配。"""
    t = q.lower()
    best, best_s = None, 0
    for c in CATS:
        allw = [w.lower() for w in c.get("all", [])]
        anyw = [w.lower() for w in c.get("any", [])]
        exc = [w.lower() for w in c.get("exclude", [])]
        if allw and not all(w in t for w in allw):
            continue
        if exc and any(w in t for w in exc):
            continue
        s = sum(1 for w in anyw if w in t) * 2 + len(allw)
        if c["key"] == "other":
            s = s / 2   # other 是兜底分类，同类命中时优先让位给具体分类
        if s > best_s:
            best, best_s = c["key"], s
    return best, best_s


def fetch_all():
    """多源抓取，返回合并去重后的市场列表。任一源成功即返回。"""
    merged = {}
    errors = []

    # 1. 按 tag 拉
    for tag in API["tags"]:
        try:
            data = _get(API["base"] + "/events",
                        {"tag": tag, "closed": "false", "active": "true",
                         "order": "volume24hr", "ascending": "false",
                         "limit": API["limit"]}, API["timeout"])
            if data:
                for m in parse_events(data):
                    merged.setdefault(m["q"], m)
                if merged:
                    break
        except Exception as e:
            errors.append(f"tag={tag}: {type(e).__name__}")

    # 2. tag 全失败或结果太少 → 关键词搜索兜底
    if len(merged) < 8:
        for q in API["search_queries"]:
            try:
                data = _get(API["base"] + "/public-search", {"q": q}, API["timeout"])
                for m in parse_events(data.get("events") or []):
                    merged.setdefault(m["q"], m)
            except Exception as e:
                errors.append(f"search={q}: {type(e).__name__}")

    if not merged:
        raise RuntimeError("所有数据源均失败: " + "; ".join(errors[:6]))

    # 3. 分类 + 过滤
    markets = []
    for m in merged.values():
        key, s = score_category(m["q"])
        if s < 2:            # 至少要命中一个 any 词
            continue
        if max(m["vol"], m["v24"]) < API["min_volume"]:
            continue
        m["cat"] = key
        markets.append(m)
    markets.sort(key=lambda x: (x["v24"], x["vol"]), reverse=True)
    return markets


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="强制重抓")
    args = ap.parse_args()

    stale = False
    try:
        markets = fetch_all()
        note = ""
        print(f"抓取成功: {len(markets)} 个市场")
    except Exception as e:
        if OUT.exists():
            old = json.loads(OUT.read_text(encoding="utf-8"))
            old["stale"] = True
            old["stale_reason"] = str(e)[:200]
            old["as_of"] = old.get("as_of") or _now_utc()
            OUT.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
            print(f"抓取失败，保留上次快照({len(old.get('markets', []))}个): {e}", file=sys.stderr)
            return 0
        print(f"抓取失败且无本地快照: {e}", file=sys.stderr)
        return 1

    OUT.parent.mkdir(parents=True, exist_ok=True)
    payload = {"as_of": _now_utc(), "source": "polymarket gamma api",
               "stale": False, "markets": markets}
    OUT.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"已写入 {OUT} ({OUT.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
