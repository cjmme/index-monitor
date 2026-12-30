# -*- coding: utf-8 -*-
"""ETF 新增监控 - 自动发现新上市的相关 ETF 并纳入追踪。

流程（每日 workflow STEP2C 前运行）：
  1. 扫两所全市场 ETF 清单（沪 ETFGM_SEARCH_L / 深 1000_lf）。
  2. 名称粗筛候选（含 300/500/1000/创业板 关键词）——只为减少查官网次数。
  3. 排除已在 config 的、已在台账的（保证幂等）。
  4. 逐个去天天基金 F10 查「跟踪标的」字段，精确判定板块（避免 A500/标普500/AH300 等误判）。
  5. 确认属于 4 个全量板块的新 ETF：
     - 写台账 data/new_listings.json（代码/名称/上市日/板块/跟踪标的/发现日期）。
     - 追加进 config.json 对应板块的 universe（fetch.py 下次即自动抓其份额）。
     - 抓该 ETF 的历史份额落盘（沪按交易日、深 fund_jjgm 分段），使其立即计入总份额与指标。

覆盖板块（均含全量 universe，纳入后自动生效）：
  6 宽基：sz50 上证50 / hs300 沪深300 / zz500 中证500 / zz1000 中证1000 / cyb 创业板 / kechuang 科创50
  3 红利：hongli_zz 中证红利 / hongli_lv50 标普大盘红利低波50 / hongli_lv100 中证红利低波动100

用法:
  python3 discover.py             # 发现即写入(台账+config+抓历史)
  python3 discover.py --dry-run   # 只报告候选与判定, 不写任何文件
"""
import argparse
import datetime as dt
import json
import re
import time
from pathlib import Path

import requests

BASE = Path(__file__).parent
CONF_PATH = BASE / "config.json"
DATA_DIR = BASE / "data"
LEDGER_PATH = DATA_DIR / "new_listings.json"
EXIT_CAND_PATH = DATA_DIR / "exit_candidates.json"
import events as _ev

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/88.0"}
SSE_URL = "https://query.sse.com.cn/commonQuery.do"
SSE_SQLID = "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L"
SZSE_URL = "https://fund.szse.cn/api/report/ShowReport/data"
F10_URL = "https://fundf10.eastmoney.com/jbgk_{code}.html"

# 监控板块: 跟踪标的精确值 -> 板块key。
# 现有 universe 的跟踪标的高度统一(上证50指数/沪深300指数/中证500指数/中证1000指数/
# 创业板指数(价格)/上证科创板50成份指数),
# 因此用精确等值匹配, 排除"沪深300红利指数""中证500低波动""科创100""科创芯片"等主题/策略指数。
TRACK_EXACT = {
    "上证50指数": "sz50",
    "沪深300指数": "hs300",
    "中证500指数": "zz500",
    "中证1000指数": "zz1000",
    "创业板指数(价格)": "cyb",
    "创业板指数": "cyb",
    "上证科创板50成份指数": "kechuang",
    "中证红利指数": "hongli_zz",
    "标普中国A股大盘红利低波50指数": "hongli_lv50",
    "中证红利低波动100指数": "hongli_lv100",
}
# 名称粗筛关键词(仅减少查官网次数; 真正的归属由跟踪标的精确匹配决定)
NAME_HINT = re.compile(r"50|300|500|1000|创业板|红利|低波|股息")


def is_lof(code, name):
    """排除 LOF/场外联接基金: 名称含 LOF 或代码 16 开头(深市 LOF 代码段)。"""
    return "LOF" in name.upper() or code.startswith("16")


def classify_track(target):
    """跟踪标的 -> 板块key。精确等值匹配, 主题/策略指数一律不纳入。"""
    if not target:
        return None
    t = target.replace(" ", "")
    return TRACK_EXACT.get(t)


def scan_sse(retries=3):
    """沪市全市场 ETF 清单 -> {code: {name, listing}}。listing 沪市接口无, 留空。
    周末/节假日接口返回空, 自动回退到最近有数据的交易日。"""
    h = {**UA, "Referer": "https://www.sse.com.cn/"}
    # 回退最近 10 个自然日, 取第一个有数据的交易日
    for back in range(10):
        d = (dt.date.today() - dt.timedelta(days=back)).isoformat()
        p = {"isPagination": "true", "pageHelp.pageSize": "10000",
             "pageHelp.pageNo": "1", "pageHelp.beginPage": "1",
             "pageHelp.cacheSize": "1", "pageHelp.endPage": "1",
             "sqlId": SSE_SQLID, "STAT_DATE": d}
        for a in range(retries):
            try:
                rows = requests.get(SSE_URL, params=p, headers=h, timeout=25).json().get("result") or []
                if rows:
                    return {str(r["SEC_CODE"]).zfill(6): {"name": r.get("SEC_NAME", ""), "listing": ""}
                            for r in rows}
            except Exception:
                if a + 1 < retries:
                    time.sleep(1.5)
    return {}


def scan_szse(retries=4, max_pages=70):
    """深市全市场 ETF 清单 -> {code: {name, listing}}。listing 取 ssrq(上市日)。
    1000_lf 每页固定 20 条且 metadata 无 pagecount, 需逐页翻到末尾。
    接口抖动较多: 失败重试; 连续 3 页无新代码才判定到末尾, 避免误停。"""
    h = {**UA, "Referer": "https://fund.szse.cn/marketdata/fundslist/index.html"}
    out = {}
    empty_streak = 0
    for page in range(1, max_pages + 1):
        before = set(out)
        p = {"SHOWTYPE": "JSON", "CATALOGID": "1000_lf", "TABKEY": "tab1",
             "random": str(page * 0.1 + 0.1), "PAGENO": str(page), "PAGESIZE": "20"}
        rows = []
        for a in range(retries):
            try:
                blocks = requests.get(SZSE_URL, params=p, headers=h, timeout=25).json()
                for blk in blocks:
                    rows.extend(blk.get("data") or [])
                if rows:
                    break
            except Exception:
                pass
            if a + 1 < retries:
                time.sleep(1.0 * (a + 1))
        if not rows:
            empty_streak += 1
            if empty_streak >= 3:
                break
            continue
        empty_streak = 0
        for row in rows:
            cm = re.search(r"(\d{6})", str(row.get("sys_key", "")))
            nm = re.search(r"name=([^&'\"]+)", str(row.get("jjjcurl", "")))
            if not cm:
                continue
            code = cm.group(1)
            out[code] = {"name": nm.group(1) if nm else "",
                         "listing": str(row.get("ssrq", ""))[:10]}
    return out


def f10_info(code, retries=2):
    """天天基金 F10 档案 -> (跟踪标的, 成立日期)。失败返回 (None, None)。"""
    h = {**UA, "Referer": "https://fund.eastmoney.com/"}
    for a in range(retries):
        try:
            r = requests.get(F10_URL.format(code=code), headers=h, timeout=12)
            r.encoding = "utf-8"
            t = r.text
            m = re.search(r"跟踪标的</th>\s*<td>([^<]+)</td>", t)
            d = re.search(r"成立日期：<span>([^<]+)</span>", t)
            track = m.group(1).strip() if m else None
            found = d.group(1).strip() if d else ""
            if track:
                return track, found
        except Exception:
            if a + 1 < retries:
                time.sleep(1)
    return None, ""


def load_ledger():
    if LEDGER_PATH.exists():
        try:
            return json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"说明": "自动发现的新上市 ETF 台账(discover.py 维护)。", "items": []}


def save_ledger(ledger):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = LEDGER_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(LEDGER_PATH)


def detect_exit_candidates(conf, all_market):
    """已配置但当前两市 ETF 清单中均消失的品种 -> 待确认疑似退出（不自动改口径）。"""
    if not all_market:  # 清单拉取失败时不判退出, 避免接口抖动误报
        return []
    registered = set(_ev.exit_map(_ev.load_events()))
    out = []
    for g in conf["groups"]:
        for u in (g.get("universe") or g.get("funds") or []):
            c = u["code"]
            if c in all_market or c in registered:
                continue
            out.append({"code": c, "name": u.get("name", c), "group": g["key"],
                        "detected": dt.date.today().isoformat()})
    return out


def save_exit_candidates(items):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = EXIT_CAND_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({
        "说明": "自动发现列出的疑似退出候选，需人工核实公告并登记 data/events.json 后才改统计口径。",
        "items": items,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(EXIT_CAND_PATH)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只报告不写入")
    args = ap.parse_args()

    conf = json.loads(CONF_PATH.read_text(encoding="utf-8"))
    existing = set()
    group_of = {}
    for g in conf["groups"]:
        for u in (g.get("universe") or g["funds"]):
            existing.add(u["code"])
            group_of[u["code"]] = g["key"]
    ledger = load_ledger()
    recorded = {it["code"] for it in ledger.get("items", [])}

    print("[1/4] 扫两所全市场 ETF 清单...")
    sh = scan_sse()
    sz = scan_szse()
    print(f"      沪市 {len(sh)} 只 / 深市 {len(sz)} 只")
    all_market = {}
    for c, v in sh.items():
        all_market[c] = {**v, "market": "sh"}
    for c, v in sz.items():
        all_market[c] = {**v, "market": "sz"}

    # 疑似退出候选: 已配置但两市清单均消失, 只列待确认, 不自动改统计口径
    exit_cand = detect_exit_candidates(conf, all_market)
    if not args.dry_run:
        save_exit_candidates(exit_cand)
    if exit_cand:
        print(f"      疑似退出待确认 {len(exit_cand)} 只："
              + "、".join(f"{x['code']} {x['name']}" for x in exit_cand[:10]))

    print("[2/4] 名称粗筛 + 排除已有/已记账/LOF...")
    cand = []
    for c, v in all_market.items():
        if c in existing or c in recorded:
            continue
        if not NAME_HINT.search(v.get("name", "")):
            continue
        if is_lof(c, v.get("name", "")):  # 排除 LOF/场外联接基金
            continue
        cand.append((c, v))
    print(f"      候选 {len(cand)} 只（场内 ETF, 名称含关键词且不在清单/台账）")

    print("[3/4] 并发查 F10 跟踪标的, 精确判定板块...")
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(lambda cv: (cv[0], cv[1], f10_info(cv[0])), cand))
    found = []
    for c, v, (track, found_date) in results:
        key = classify_track(track)
        if key:
            listing = v.get("listing", "") or found_date
            found.append({"code": c, "name": v["name"], "market": v["market"],
                          "listing": listing, "track": track, "group": key})
            print(f"      ✓ 新增 {c} {v['name']} -> {key}（跟踪 {track}, 成立 {found_date}）")

    if not found:
        print("[4/4] 无新增 ETF, 结束。")
        return

    if args.dry_run:
        print(f"[4/4] --dry-run: 发现 {len(found)} 只, 不写入。")
        for f in found:
            print("      ", json.dumps(f, ensure_ascii=False))
        return

    # [4/4] 写入: 台账 + config universe。份额历史交给随后运行的 fetch.py 抓取。
    today = dt.date.today().isoformat()
    for f in found:
        f["discovered"] = today
    ledger.setdefault("items", []).extend(found)
    save_ledger(ledger)

    for f in found:
        for g in conf["groups"]:
            if g["key"] == f["group"]:
                g.setdefault("universe", []).append({
                    "code": f["code"], "market": f["market"], "name": f["name"]})
                break
    CONF_PATH.write_text(json.dumps(conf, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"[4/4] 已写入: 台账 {len(found)} 条, config universe 已追加。"
          f"随后 fetch.py 会自动抓取这些 ETF 的份额历史。")


if __name__ == "__main__":
    main()
