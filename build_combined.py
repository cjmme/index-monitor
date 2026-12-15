# -*- coding: utf-8 -*-
"""把多个自包含 HTML 页面合并成一个带顶部切换按钮的单页应用。

用法:
    python3 build_combined.py <输出目录> <页面1.html> [页面2.html ...]

输出:
    输出目录/index.html(带 Tab 的外壳) + 各子页面

显示名与输出文件名按页面所在目录自动匹配（见 PAGE_META）；未匹配的
页面用父目录名兜底，因此新增模块无需改本文件。
原理: 原页面原样保留, 外壳用 iframe 加载 + 按钮切换显示,
      支持 URL hash 直达(#trades 等) 和 localStorage 记忆上次选择。
"""
import sys
from pathlib import Path

# 方案A: ECharts 抽成公共文件，所有子页面共享一份（浏览器只缓存一次）
ROOT = Path(__file__).resolve().parent
VENDOR_JS = ROOT / "common" / "vendor" / "echarts.min.js"

# (目录关键字, Tab 显示名, 输出文件名)
PAGE_META = [
    ("six-worth", "六值指数", "six-worth-chart.html"),
    ("drawdown", "历史最大回撤", "drawdown-monitor.html"),
    ("rally", "历史最大涨幅", "rally-dashboard.html"),
    ("trades", "买卖点", "trades-dashboard.html"),
    ("etf-share", "ETF份额追踪", "etf-share-dashboard.html"),
    ("fullreturn", "全收益指数对比", "fullreturn-dashboard.html"),
    ("fed", "美联储利率", "fed-dashboard.html"),
]

SHELL = """<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>指数监控台</title><style>
*{margin:0;padding:0;box-sizing:border-box}
body{background:#0a0a0a;font-family:'SF Mono',Consolas,'Microsoft YaHei',monospace}
nav{position:sticky;top:0;z-index:99;display:flex;gap:8px;align-items:center;
    padding:10px 16px;background:#0d1117ee;backdrop-filter:blur(8px);
    border-bottom:1px solid #21262d}
nav .logo{color:#8b949e;font-size:13px;margin-right:8px}
nav button{background:#161b22;color:#8b949e;border:1px solid #30363d;
    padding:6px 18px;border-radius:6px;cursor:pointer;font-size:14px;font-family:inherit}
nav button:hover{color:#c9d1d9;border-color:#8b949e}
nav button.active{background:#1f6feb;color:#fff;border-color:#1f6feb}
.frame{display:none;width:100%;height:calc(100vh - 49px);border:0;background:#fff}
.frame.show{display:block}
</style></head><body>
<nav>
  <span class="logo">📊 指数监控台</span>
__NAV__
</nav>
__FRAMES__
<script>
var PAGES = __PAGES__;
function show(k){
  PAGES.forEach(function(p){
    document.getElementById('frame-' + p.key).classList.toggle('show', p.key === k);
    document.getElementById('tab-' + p.key).classList.toggle('active', p.key === k);
  });
  location.hash = k;
  try{ localStorage.setItem('activeTab', k) }catch(e){}
}
var h = location.hash.replace('#', '');
var saved = localStorage.getItem('activeTab');
var keys = PAGES.map(function(p){ return p.key; });
show(keys.indexOf(h) >= 0 ? h : (keys.indexOf(saved) >= 0 ? saved : keys[0]));
</script></body></html>"""


def meta_for(path):
    parts = Path(path).parts
    for key, name, fname in PAGE_META:
        if key in parts:
            return key, name, fname
    key = Path(path).parent.name or "page"
    return key, key, f"{key}.html"


def build(out_dir, pages):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    # 方案A: 把公共 ECharts 复制到输出目录，子页面用 <script src="echarts.min.js"> 引用
    if VENDOR_JS.exists():
        (out / "echarts.min.js").write_bytes(VENDOR_JS.read_bytes())
    items = []
    for p in pages:
        key, name, fname = meta_for(p)
        (out / fname).write_bytes(Path(p).read_bytes())
        items.append((key, name, fname))

    nav = "\n".join(
        f'  <button id="tab-{k}" onclick="show(\'{k}\')">{n}</button>'
        for k, n, f in items)
    frames = "\n".join(
        f'<iframe id="frame-{k}" class="frame{" show" if i == 0 else ""}" src="{f}"></iframe>'
        for i, (k, n, f) in enumerate(items))
    pages_js = "[" + ",".join(
        '{"key":"%s","name":"%s"}' % (k, n) for k, n, f in items) + "]"

    html = (SHELL.replace("__NAV__", nav)
                 .replace("__FRAMES__", frames)
                 .replace("__PAGES__", pages_js))
    (out / "index.html").write_text(html, encoding="utf-8")
    print(f"已生成: {out/'index.html'} (+ {', '.join(f for _, _, f in items)})")


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    build(sys.argv[1], sys.argv[2:])
