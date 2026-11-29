"""抓取天天基金 F10「规模变动」中的期末总份额，落盘为季度份额文件。

数据源：https://fundf10.eastmoney.com/FundArchivesDatas.aspx?type=gmbd&code=XXXXXX
字段：日期、期间申购、期间赎回、期末总份额(亿份)、期末净资产(亿元)、净资产变动率
本程序只取「期末总份额(亿份)」，×1e8 转成「份」，与日频 shares CSV 单位一致。
输出：data/quarterly/{code}.csv，列 date,shares，按日期升序。

用法：
    python3 fetch_quarterly.py            # 默认抓 config 里 market=sz 的基金(创业板5只)
    python3 fetch_quarterly.py 159915 ... # 指定代码
"""
import json, re, sys, time
from pathlib import Path
import requests

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "config.json"
OUT = BASE / "data" / "quarterly"
URL = "https://fundf10.eastmoney.com/FundArchivesDatas.aspx"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
      "Referer": "https://fundf10.eastmoney.com/"}


def fetch_quarter(code):
    """返回 {date: shares(份)}，季度末快照。"""
    r = requests.get(URL, params={"type": "gmbd", "code": code}, headers=UA, timeout=20)
    r.raise_for_status()
    html = r.text
    result = {}
    for tr in re.findall(r"<tr>(.*?)</tr>", html, re.S):
        tds = [re.sub(r"<[^>]+>", "", x).strip() for x in
               re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(tds) < 4:
            continue
        m = re.match(r"(\d{4}-\d{2}-\d{2})", tds[0])
        if not m:
            continue
        date = m.group(1)
        shares_yi = tds[3].replace(",", "")
        try:
            shares = int(round(float(shares_yi) * 1e8))
        except ValueError:
            continue
        if shares > 0:
            result[date] = shares
    return result


def main():
    codes = sys.argv[1:]
    if not codes:
        conf = json.loads(CONFIG.read_text())
        codes = [f["code"] for g in conf["groups"] for f in g["funds"]
                 if f.get("market") == "sz"]
    OUT.mkdir(parents=True, exist_ok=True)
    for code in codes:
        try:
            q = fetch_quarter(code)
            if not q:
                print(f"{code}: 无数据")
                continue
            f = OUT / f"{code}.csv"
            lines = ["date,shares"] + [f"{d},{q[d]}" for d in sorted(q)]
            f.write_text("\n".join(lines) + "\n", encoding="utf-8")
            ds = sorted(q)
            print(f"{code}: {len(q)} 条 {ds[0]}~{ds[-1]} -> {f.relative_to(BASE)}")
        except Exception as e:
            print(f"{code}: ERR {type(e).__name__} {str(e)[:100]}")
        time.sleep(0.3)


if __name__ == "__main__":
    main()
