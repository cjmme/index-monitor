#!/usr/bin/env python3
"""抓取定期报告（半年报/年报）前十大持有人中的「国家队」持仓 → data/holders/{code}.csv

字段：report_date,holder_name,shares,ratio_pct
数据源：
  - 公告目录：天天基金 api.fund.eastmoney.com/f10/JJGG (type=3)
  - 报告正文：东财公告 PDF pdf.dfcfw.com/pdf/H2_{ID}_1.pdf
             （curl 下载，requests 会触发反爬 JS 挑战；pdftotext -layout 提取正文）
筛选：持有人名称含 中央汇金 / 汇金资管单一资产管理计划 / 证金 / 中国证券金融 /
      国新 / 诚通；仅保留「期末上市基金前十名持有人」表格中的记录。
增量：data/holders/index.json 记录已处理公告 ID 与解析结果，每日只查目录接口，
      仅新报告发布时才下载解析 PDF；无国家队记录的 ETF 不建 CSV。

用法:
  python3 fetch_holders.py                 # 增量更新全部
  python3 fetch_holders.py 510300 159919   # 只处理指定代码
  python3 fetch_holders.py --reparse       # 清空缓存全量重抓
"""
import argparse
import csv
import datetime
import json
import re
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

BASE = Path(__file__).parent
CONF = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
HOLDERS_DIR = BASE / "data" / "holders"
INDEX_PATH = HOLDERS_DIR / "index.json"
FIELDS = ["report_date", "holder_name", "shares", "ratio_pct"]

JJGG_API = "https://api.fund.eastmoney.com/f10/JJGG"
PDF_URL = "https://pdf.dfcfw.com/pdf/H2_{id}_1.pdf"
UA = {"User-Agent": "Mozilla/5.0", "Referer": "https://fundf10.eastmoney.com/"}

CN_NUM = {"零": 0, "〇": 0, "○": 0, "一": 1, "二": 2, "三": 3, "四": 4,
          "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
REPORT_RE = re.compile(r"([0-9]{4}|[一二三四五六七八九零〇○0]{4})年(?:中期|半年度|年度)报告\s*$")
NUM = re.compile(r"(\d[\d,]*\.\d{2})\s+(\d+\.\d{2,4})\s*%?\s*$")
KW = re.compile(r"(中央汇金|中国证券金融|中国国新|北京诚通|中国诚通|"
                r"汇金资管单一资产管理计划|证金|国新|诚通)")
END = re.compile(r"(专项资产管理计划|集合资产管理计划|资产管理计划|资管计划|"
                 r"有限责任公司|股份有限公司|有限公司|控股集团|投资公司|"
                 r"信托计划|证券投资基金|计划|公司)")
SECTION_RE = re.compile(r"(?:[89])\.2\s*期末上市基金前十名持有人")
NEXT_RE = re.compile(r"(?:[89])\.3\s|§(?:9|10)\s")


def all_codes():
    out = []
    for g in CONF.get("groups", []):
        for u in (g.get("universe") or []) + (g.get("funds") or []):
            if u["code"] not in out:
                out.append(u["code"])
    return sorted(out)


def report_date_of(title):
    """从公告标题解析报告期；非年报/中报正文返回 None。"""
    if "摘要" in title or "更正" in title or "英文" in title:
        return None
    m = REPORT_RE.search(title.strip())
    if not m:
        return None
    ys = m.group(1)
    year = int(ys) if ys.isdigit() else int("".join(str(CN_NUM.get(ch, 0)) for ch in ys))
    if "半年度" in title or "中期" in title:
        return f"{year}-06-30"
    return f"{year}-12-31"


def fetch_notices(code, retries=3):
    """返回该 ETF 的定期报告公告列表。"""
    out = []
    for attempt in range(retries):
        try:
            page = 1
            while page <= 10:
                r = requests.get(JJGG_API, params={"fundCode": code, "pageIndex": page,
                                                   "pageSize": 100, "type": 3},
                                 headers=UA, timeout=25)
                rows = (r.json().get("Data") or [])
                out.extend(rows)
                if len(rows) < 100:
                    break
                page += 1
            return out
        except Exception:
            pass
        time.sleep(0.5 * (attempt + 1))
    return out


def parse_holders(text):
    """解析正文「期末上市基金前十名持有人」表，返回 (has_table, 国家队记录列表)。"""
    hits = [m.start() for m in SECTION_RE.finditer(text)]
    hits = [p for p in hits if "....." not in text[p:p + 120]]
    if not hits:
        return False, []
    seg = text[hits[-1]:]
    m = NEXT_RE.search(seg[30:])
    if m:
        seg = seg[:30 + m.start()]
    lines = []
    for ln in seg.splitlines():
        if re.search(r"第\s*\d+\s*页\s*共\s*\d+\s*页", ln):
            continue
        if "中期报告" in ln or "年度报告" in ln or "半年度报告" in ln:
            continue
        lines.append(ln.rstrip())
    hi = next((i for i, l in enumerate(lines) if "持有人名称" in l and "持有份额" in l), 0)
    lines = lines[hi + 1:]
    anchors = []
    for i, ln in enumerate(lines):
        mm = NUM.search(ln)
        if mm:
            anchors.append((i, mm.group(1).replace(",", ""), mm.group(2)))
    if not anchors:
        return True, []

    anchor_rows = {i: (shares, ratio) for i, shares, ratio in anchors}
    anchor_lines = [i for i, _, _ in anchors]
    clean = {}
    for i, ln in enumerate(lines):
        s = ln[:NUM.search(ln).start()] if i in anchor_rows else ln
        s = re.sub(r"^\s*\d{1,2}\s+", "", s)
        s = re.sub(r"\s+", "", s)
        clean[i] = s if (s and not re.match(r"^[\d,.\-]+$", s)) else ""

    def full_end(joined, start):
        """从关键词起点截取完整机构名；「－」连接的后缀未补全时返回 None。"""
        rest = joined[start:]
        pos = 0
        for _ in range(3):
            em = END.search(rest, pos)
            if not em or em.end() > 70:
                return None
            if em.end() < len(rest) and rest[em.end()] in "－-—":
                pos = em.end()
                continue
            return rest[:em.end()]
        return None

    # 关键词可能跨折行（如「中央汇」+「金资产管理…」），按全文拼接定位起始行
    all_joined = "".join(clean.get(x, "") for x in range(len(lines)))
    pos_line = []
    for x in range(len(lines)):
        pos_line.extend([x] * len(clean.get(x, "")))
    kw_lines = sorted({pos_line[m.start()] for m in KW.finditer(all_joined)
                       if not re.match(r"^(?:公司|责任公司|有限公司|理计划|管理计划)",
                                       clean.get(pos_line[m.start()], ""))})

    # 以含关键词的折行名称块为中心，向上下补全机构名，再关联到对应的份额锚点
    by_anchor = {}
    for j in kw_lines:
        a = b = j
        for _ in range(4):
            if a - 1 < 0 or (a - 1) in anchor_rows or not clean.get(a - 1):
                break
            if clean[a - 1].startswith("注"):
                break
            up = "".join(clean[x] for x in range(a, j + 1))
            km_up = KW.search(up)
            if km_up and full_end(up, km_up.start()):
                break
            a -= 1
        crossed = 0
        for _ in range(6):
            nxt = b + 1
            if nxt >= len(lines) or clean.get(nxt, "").startswith("注"):
                break
            if nxt in anchor_rows:
                crossed += 1
                if crossed > 1:
                    break
            joined = "".join(clean[x] for x in range(a, nxt + 1))
            km_j = KW.search(joined)
            if km_j and full_end(joined, km_j.start()):
                b = nxt
                break
            b = nxt
        joined = "".join(clean[x] for x in range(a, b + 1))
        km = KW.search(joined)
        if not km:
            continue
        start = km.start()
        # 资管计划通道前缀只取关键词所在行内的部分
        kw_line = j
        line_start = sum(len(clean[x]) for x in range(a, kw_line))
        tail = joined[line_start:start]
        if "－" in tail and len(tail) <= 14:
            start = line_start
        name = full_end(joined, start) or joined[start:start + 30]
        name = name.lstrip("－-—")
        in_block = [x for x in anchor_lines if a <= x <= b]
        if in_block:
            ai = in_block[0]
        else:
            before = [x for x in anchor_lines if x < a]
            after = [x for x in anchor_lines if x > b]
            cands = []
            if before and a - before[-1] <= 3:
                cands.append(before[-1])
            if after and after[0] - b <= 3:
                cands.append(after[0])
            ai = min(cands, key=lambda x: abs(x - j)) if cands else None
        if ai is None or abs(ai - j) > 4:
            continue
        prev = by_anchor.get(ai)
        if prev is None or len(name) > len(prev["holder_name"]):
            shares, ratio = anchor_rows[ai]
            by_anchor[ai] = {"holder_name": name, "shares": shares, "ratio_pct": ratio}
    out = [by_anchor[ai] for ai in sorted(by_anchor)]
    return True, out


def download_and_parse(ann_id):
    """下载公告 PDF 并解析；失败返回 None 以便下次重试。"""
    url = PDF_URL.format(id=ann_id)
    with tempfile.TemporaryDirectory(prefix="etf_holders_") as td:
        pdf = Path(td) / f"{ann_id}.pdf"
        txt = Path(td) / f"{ann_id}.txt"
        try:
            r = subprocess.run(["curl", "-sL", "--max-time", "90", "-o", str(pdf), url],
                               capture_output=True, timeout=100)
            if r.returncode != 0 or pdf.exists() is False or pdf.read_bytes()[:4] != b"%PDF":
                return None
            subprocess.run(["pdftotext", "-layout", str(pdf), str(txt)],
                           check=True, capture_output=True, timeout=60)
            has_table, records = parse_holders(txt.read_text(encoding="utf-8", errors="ignore"))
            return {"has_table": has_table, "records": records}
        except Exception:
            return None


def load_index():
    if INDEX_PATH.exists():
        try:
            d = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
            if isinstance(d.get("processed"), dict):
                return d
        except Exception:
            pass
    return {"version": 1, "processed": {}}


def save_index(idx):
    HOLDERS_DIR.mkdir(parents=True, exist_ok=True)
    idx["updated"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tmp = INDEX_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(idx, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(INDEX_PATH)


def write_csv(code, index):
    """按 (report_date, holder_name) 去重，按报告期升序、份额降序重写该 code 的 CSV。"""
    p = HOLDERS_DIR / f"{code}.csv"
    best = {}
    for rec in index["processed"].values():
        if rec["code"] != code or not rec.get("records"):
            continue
        rd, pub = rec["report_date"], rec.get("publish_date", "")
        for r in rec["records"]:
            key = (rd, r["holder_name"])
            prev = best.get(key)
            if prev is None or pub >= prev[0]:
                best[key] = (pub, {"report_date": rd, **r})
    if not best:
        if p.exists():
            p.unlink()
        return 0
    rows = sorted((v[1] for v in best.values()),
                  key=lambda x: (x["report_date"], -float(x["shares"])))
    tmp = p.with_suffix(".csv.tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    tmp.replace(p)
    return len(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("codes", nargs="*", help="仅处理指定代码，默认全部")
    ap.add_argument("--reparse", action="store_true", help="清空缓存全量重抓")
    args = ap.parse_args()

    codes = args.codes or all_codes()
    idx = {"version": 1, "processed": {}} if args.reparse else load_index()
    processed = idx["processed"]

    t0 = time.time()
    def fetch_code(c):
        notices = fetch_notices(c)
        todo = []
        for x in notices:
            title = x.get("TITLE") or ""
            rd = report_date_of(title)
            aid = x.get("ID")
            if not rd or not aid or aid in processed:
                continue
            todo.append({"id": aid, "code": c, "report_date": rd,
                         "title": title, "publish_date": x.get("PUBLISHDATEDesc") or ""})
        return c, todo

    with ThreadPoolExecutor(max_workers=10) as ex:
        results = list(ex.map(fetch_code, codes))
    todos = [t for _, lst in results for t in lst]
    # 同一报告期可能先发正式报告、后发更正报告；按发布日期升序处理，后者覆盖前者
    todos.sort(key=lambda t: t["publish_date"])
    print(f"目录检查 {len(codes)} 只, 新公告 {len(todos)} 份, 缓存 {len(processed)} 份")

    if todos:
        def work(t):
            res = download_and_parse(t["id"])
            return t, res
        done = ok = fail = with_state = 0
        with ThreadPoolExecutor(max_workers=8) as ex:
            for t, res in ex.map(work, todos):
                done += 1
                if res is None:
                    fail += 1
                    continue
                ok += 1
                if res["records"]:
                    with_state += 1
                processed[t["id"]] = {"code": t["code"], "report_date": t["report_date"],
                                      "title": t["title"], "publish_date": t["publish_date"],
                                      "has_table": res["has_table"], "records": res["records"]}
                if done % 100 == 0:
                    print(f"  已解析 {done}/{len(todos)} ...", flush=True)
        print(f"PDF 解析完成 {ok}/{len(todos)}, 其中含国家队记录 {with_state} 份, 失败 {fail} 份")
    save_index(idx)

    total_rows = 0
    files = 0
    for c in codes:
        n = write_csv(c, idx)
        if n:
            files += 1
            total_rows += n
    print(f"写出 {files}/{len(codes)} 个 CSV, 共 {total_rows} 条记录, 耗时 {round(time.time()-t0,1)}s")
    for c in ("510300", "510050", "159919", "588000"):
        p = HOLDERS_DIR / f"{c}.csv"
        if p.exists():
            rs = list(csv.DictReader(open(p, encoding="utf-8")))
            if rs:
                print("  sample", c, len(rs), rs[0]["report_date"], rs[-1]["report_date"],
                      "|", rs[-1]["holder_name"], rs[-1]["shares"], rs[-1]["ratio_pct"])


if __name__ == "__main__":
    main()
