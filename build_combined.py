# -*- coding: utf-8 -*-
"""把两个自包含 HTML 页面合并成一个带顶部切换按钮的单页应用。
用法: python3 build_combined.py <页面A.html> <页面B.html> <输出目录> [A的文件名] [B的文件名]
输出: 输出目录/index.html(带Tab的外壳) + 两个子页面
  默认子页面名: six-worth-chart.html(六值图表) / drawdown-monitor.html(回撤监控)
  例: python3 build_combined.py index.html dashboard.html pages/ chart.html drawdown.html
原理: 两个原页面原样保留, 外壳用 iframe 加载 + 按钮切换显示,
      支持 URL hash 直达(#chart / #drawdown) 和 localStorage 记忆上次选择。"""
import sys
from pathlib import Path


def build(a_path, b_path, out_dir,
          name_a="六值指数", name_b="历史最大回撤",
          file_a="six-worth-chart.html", file_b="drawdown-monitor.html"):
    a = Path(a_path).read_bytes()
    b = Path(b_path).read_bytes()
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / file_a).write_bytes(a)
    (out / file_b).write_bytes(b)

    shell = """<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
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
.frame{display:none;width:100%;height:calc(100vh - 49px);border:0}
.frame.show{display:block}
</style></head><body>
<nav>
  <span class="logo">📊 指数监控台</span>
  <button id="tab-a" onclick="show('a')">__NAME_A__</button>
  <button id="tab-b" onclick="show('b')">__NAME_B__</button>
</nav>
<iframe id="frame-a" class="frame show" src="__FILE_A__"></iframe>
<iframe id="frame-b" class="frame" src="__FILE_B__"></iframe>
<script>
function show(which){
  document.getElementById('frame-a').classList.toggle('show', which==='a');
  document.getElementById('frame-b').classList.toggle('show', which==='b');
  document.getElementById('tab-a').classList.toggle('active', which==='a');
  document.getElementById('tab-b').classList.toggle('active', which==='b');
  location.hash = which==='a' ? 'chart' : 'drawdown';
  try{ localStorage.setItem('activeTab', which) }catch(e){}
}
var h = location.hash;
show(h.indexOf('drawdown')>=0 ? 'b' :
     (h.indexOf('chart')>=0 ? 'a' :
      (localStorage.getItem('activeTab') || 'a')));
</script></body></html>"""
    shell = (shell.replace("__NAME_A__", name_a)
                  .replace("__NAME_B__", name_b)
                  .replace("__FILE_A__", file_a)
                  .replace("__FILE_B__", file_b))
    (out / "index.html").write_text(shell, encoding="utf-8")
    print(f"已生成: {out/'index.html'} (+ {file_a} / {file_b})")


if __name__ == "__main__":
    if len(sys.argv) < 4:
        print(__doc__)
        sys.exit(1)
    build(*sys.argv[1:4],
          *[sys.argv[4:5][0] if len(sys.argv) > 4 else "six-worth-chart.html",
            sys.argv[5:6][0] if len(sys.argv) > 5 else "drawdown-monitor.html"])
