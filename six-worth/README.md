# A 股六「值得」指数（全收益视角）—— 每日盘后自动更新

把 6 个 A 股指数的**全收益**净值曲线做成可交互网页，每日盘后自动刷新，任意设备浏览器都能看，并通过 Server 酱把每日收益卡片推到你的微信。

- 数据：`akshare`（全收益指数，含分红再投资）
- 绘图：`Plotly`（可缩放、显隐、下载 PNG）
- 自动化：**GitHub Actions**（免费，每个工作日 16:10 触发）
- 托管：**GitHub Pages**（免费静态站点，链接不变、每天自动覆盖）
- 推送：**Server 酱**（微信收卡片，失败也通知）

---

## 1. 文件结构

| 文件 | 作用 |
|---|---|
| `generate_chart.py` | 拉全收益数据 → 归一化 → 画 Plotly 交互图 + 收益统计表（含重试） |
| `run_daily.py` | 每日编排：交易日判断 → 生成 → 推微信（成功/失败都推） |
| `tradingday.py` | 交易日判断（本地节假日表，不依赖网络） |
| `notify.py` | 统一推送出口（Server 酱 / PushPlus / 企业微信），支持环境变量 |
| `config.example.json` | 配置模板（复制为 `config.json` 本地用） |
| `run.sh` | 本机 cron 入口（本地自托管时用） |
| `.github/workflows/update.yml` | GitHub Actions 自动更新 + 发布 Pages |
| `requirements.txt` | Python 依赖 |

> `config.json` 已被 `.gitignore` 排除，**不会提交到仓库**；CI 用 Secrets 注入 Key，公开仓库也不泄露。

---

## 2. 本地运行（先验证效果）

```bash
pip install -r requirements.txt
cp config.example.json config.json      # 填入你的 SERVERCHAN_KEY
python3 run_daily.py                    # 交易日：拉真实数据+生成+推微信；休市日：静默跳过
# 调试看效果（不联网、不推送）：python3 generate_chart.py --demo
```

打开生成的 `index.html` 即可。

---

## 3. GitHub Actions 部署（主线方案，免费）

### 3.1 创建仓库并推送
建议**私有仓库**（Actions 免费额度够用，且避免源码公开）。把本目录 push 上去：

```bash
git init && git add -A && git commit -m "init"
git remote add origin git@github.com:<你>/<仓库名>.git
git push -u origin main
```

### 3.2 配置 Secrets（微信推送 Key）
仓库 **Settings → Secrets and variables → Actions → New repository secret**：
- Name：`SERVERCHAN_KEY`
- Secret：`SCTxxxx`（你的 Server 酱 SendKey）

> 可选：再建一个 `SITE_URL`，填你自定义的网页地址（不填则自动用 GitHub Pages 默认地址）。

### 3.3 启用 GitHub Pages
仓库 **Settings → Pages → Build and deployment → Source 选 "GitHub Actions"**。
（工作流里已用 `actions/deploy-pages`，这一步只是开启开关。）

### 3.4 触发
- **自动**：每个工作日 16:10（北京时间）= UTC 08:10，Cron `10 8 * * 1-5`。
- **手动**：Actions 页 → 选中工作流 → `Run workflow`。
- 首次跑完，Pages 会给出 `https://<你>.github.io/<仓库>/` 的公开链接——这就是你"各设备都能看"的地址。

### 3.5 验证
- 微信收到"盘后(日期)"收益卡片 → 成功，点链接看最新交互图。
- 微信收到"更新失败"通知 → 数据拉取失败（见下方风险）。
- 休市日（周末/法定假日）→ 不推送、不部署，不会误报。

---

## 4. 交易日判断（避免休市日误报）

`tradingday.py` 用**本地节假日表**判断（不依赖网络，海外 runner 也稳）：
- 周六/周日为非交易日；
- `HOLIDAY_RANGES` 里的区间为休市；
- `EXTRA_TRADING_DAYS` 可补登"调休补班且开市"的周末。

⚠️ **节假日表请按「国务院当年节假日安排」核对更新**（文件里是 2026 年估计值）。
当前 `HOLIDAY_RANGES` 覆盖 2026 全年主要假期；跨年请同步修改。

---

## 5. 微信推送

统一走 `notify.py`，业务任务只调它：
```bash
python3 notify.py --title "标题" --content "内容" [--type markdown|html|text]
```
或直接代码调用：`notify.send(title=..., content=..., msg_type="markdown")`。

Key 读取优先级：**环境变量 > config.json**。
- 本地：填 `config.json` 或 `export SERVERCHAN_KEY=...`
- CI：由 Secrets 注入 `SERVERCHAN_KEY`

**失败也推送**：`run_daily.py` 数据生成失败时，仍推一条"更新失败"通知，绝不静默。

---

## 6. 自定义

- 改指数 / 配色 / 代码：编辑 `generate_chart.py` 顶部 `INDICES`。
- 改起点日期：`START_DATE`；改趋势拟合目标：`FIT_TARGET`。
- 离线打开（不依赖 CDN）：把 `render_html` 里 `include_plotlyjs="cdn"` 改为 `"inline"`。
- 换推送通道：改 `config.json` 的 `channel`（serverchan / pushplus / wecom），或在 Secrets 用 `NOTIFY_CHANNEL` 覆盖。

---

## 7. 风险与备选

- **海外 runner 拉 A 股数据**：GitHub Actions 在美国/欧洲，访问东方财富偶尔抖动（脚本已内置 3 次重试）。若长期失败：
  - 把"数据生成"挪到**境内机器**（`run.sh` + cron），只把生成的 `index.html` 推到 GitHub Pages / Cloudflare Pages；
  - 或改用**腾讯云函数 SCF / 阿里云函数计算**（大陆 IP，定时触发器，近乎免费）。
- **GitHub Pages 国内访问慢**：想要国内快，把托管换成 **Cloudflare Pages / Vercel**（免费），并在 Secrets 配 `SITE_URL`。
- **节假日表**：务必按当年国务院公告核对，否则可能在假期误触发（但已设计为"非交易日静默跳过"，不会误报失败）。
