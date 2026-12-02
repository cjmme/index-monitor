# -*- coding: utf-8 -*-
"""渲染 Polymarket 美联储/利率概率页（自包含 HTML，无外部依赖）。

输入: fed/data/markets.json（fetch.py 产出）
输出: fed/dashboard.html

展示: 按分类分组，组内按 24h 成交额排序；每个市场一行，
      概率条(横向堆叠) + 各结果概率数字 + 24h 变化箭头。
红涨绿跌(A股习惯)：概率上升红、下降绿。
"""
import datetime as dt
import html
import json
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONF = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
DATA = BASE / "data" / "markets.json"
OUT = BASE / "dashboard.html"
CATS = CONF["categories"]


def fmt_vol(v):
    if v >= 1e6: return f"${v/1e6:.1f}M"
    if v >= 1e3: return f"${v/1e3:.0f}K"
    return f"${v:.0f}"


def fmt_pct(p):
    return f"{p*100:.1f}%" if p * 100 < 10 else f"{p*100:.0f}%"


def build():
    d = json.loads(DATA.read_text(encoding="utf-8"))
    markets = d.get("markets", [])
    as_of = d.get("as_of", "")[:16].replace("T", " ")
    stale = d.get("stale", False)
    src = d.get("source", "")

    # 按分类归组
    groups = {c["key"]: [] for c in CATS}
    for m in markets:
        k = m.get("cat") or "other"
        groups.setdefault(k, []).append(m)
    for v in groups.values():
        v.sort(key=lambda x: (x.get("v24", 0), x.get("vol", 0)), reverse=True)

    parts = []
    for c in CATS:
        rows = groups.get(c["key"], [])
        if not rows:
            continue
        cards = []
        for m in rows:
            outs = m.get("outcomes", [])
            total = sum(o.get("prob", 0) for o in outs) or 1
            # 概率条
            segs = []
            for o in outs:
                w = o.get("prob", 0) / total * 100
                segs.append(f'<span class="seg" style="width:{w:.2f}%;background:{c["color"]}"></span>')
            # 结果行
            chips = []
            for o in outs:
                chg = o.get("chg", 0) or 0
                if chg > 0.0005:
                    arrow = f'<span class="up">▲{chg*100:.0f}</span>'
                elif chg < -0.0005:
                    arrow = f'<span class="dn">▼{abs(chg)*100:.0f}</span>'
                else:
                    arrow = '<span class="flat">—</span>'
                chips.append(
                    f'<div class="chip"><span class="lbl">{html.escape(o["label"])}</span>'
                    f'<span class="prob">{fmt_pct(o["prob"])}</span>{arrow}</div>')
            vol = fmt_vol(max(m.get("v24", 0), m.get("vol", 0)))
            end = m.get("end", "")
            cards.append(
                f'<div class="mkt">'
                f'<div class="q"><a href="{html.escape(m["url"])}" target="_blank" rel="noopener">'
                f'{html.escape(m["q"])} ↗</a>'
                f'<span class="meta">成交额 {vol}' + (f' · 截止 {end}' if end else '') + f'</span></div>'
                f'<div class="bar">{"".join(segs)}</div>'
                f'<div class="chips">{"".join(chips)}</div>'
                f'</div>')
        parts.append(
            f'<section class="cat" style="--c:{c["color"]}">'
            f'<h2>{c["name"]} <small>{len(rows)} 个市场</small></h2>'
            f'{"".join(cards)}</section>')

    if stale:
        kind = d.get("stale_kind", "fetch_fail")
        lead = "⚠ 本次数据异常偏少，沿用上次快照" if kind == "drop" else "⚠ 抓取失败，显示上次快照"
        stale_banner = '<div class="stale">' + lead + '（' + html.escape(d.get("stale_reason", "未知原因")) + '）</div>'
    else:
        stale_banner = ''
    total = len(markets)

    doc = HTML.format(
        date=dt.date.today().isoformat(), as_of=html.escape(as_of),
        stale=stale_banner, src=html.escape(src), total=total,
        cats="".join(parts))
    OUT.write_text(doc, encoding="utf-8")
    print(f"已生成 {OUT} ({OUT.stat().st_size} bytes, {total} 个市场)")


HTML = """<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Polymarket 利率概率 · {date}</title>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{background:#ffffff;color:#24292f;font-family:'SF Mono',Consolas,'Microsoft YaHei',monospace;padding:16px 20px 60px}}
.wrap{{max-width:1080px;margin:0 auto}}
h1{{font-size:19px;margin-bottom:4px}}
.sub{{font-size:11px;color:#57606a;margin-bottom:14px}}
.stale{{background:#fff5f5;color:#cf222e;border:1px solid #ffcecb;padding:8px 12px;border-radius:6px;font-size:12px;margin-bottom:14px}}
.cat{{margin-bottom:26px}}
.cat h2{{font-size:14px;color:var(--c);border-left:4px solid var(--c);padding-left:8px;margin-bottom:10px}}
.cat h2 small{{font-weight:normal;color:#8b949e;font-size:11px}}
.mkt{{border:1px solid #d0d7de;border-radius:6px;padding:10px 12px;margin-bottom:8px;background:#fafbfc}}
.q{{font-size:12px;font-weight:600;line-height:1.4;margin-bottom:7px}}
.q a{{color:#0969da;text-decoration:none}}
.q a:hover{{text-decoration:underline}}
.meta{{display:block;font-weight:normal;color:#8b949e;font-size:10px;margin-top:2px}}
.bar{{display:flex;height:9px;border-radius:5px;overflow:hidden;background:#eaeef2;margin-bottom:8px}}
.seg{{display:block;height:100%;min-width:1px}}
.chips{{display:flex;flex-wrap:wrap;gap:6px}}
.chip{{display:flex;align-items:center;gap:6px;background:#fff;border:1px solid #d0d7de;border-radius:5px;padding:3px 8px;font-size:11px}}
.chip .lbl{{color:#57606a}}
.chip .prob{{font-weight:700;color:#24292f}}
.up{{color:#d64545;font-size:10px}} .dn{{color:#2e9e5b;font-size:10px}} .flat{{color:#c0c6cc;font-size:10px}}
.foot{{font-size:10px;color:#8b949e;margin-top:24px;border-top:1px solid #d0d7de;padding-top:8px}}
</style></head><body><div class="wrap">
<h1>🇺🇸 Polymarket · 美联储利率概率</h1>
<div class="sub">数据时间 {as_of} · 共 {total} 个市场 · 来源 {src} · 概率上升红/下降绿</div>
{stale}
{cats}
<div class="foot">概率 = Polymarket 市场份额价格（ buys 1 美元若结果发生）。非投资建议。点击标题打开原市场。</div>
</div></body></html>"""


if __name__ == "__main__":
    build()
