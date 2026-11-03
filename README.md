# index-monitor

指数监控工具集，包含三个自包含模块 + 一个公用目录：

```
index-monitor/
├── common/                     # 跨模块公用的数据与资源
│   ├── sources.json            #   源路由表：code → 有序源链（取数唯一真相源）
│   ├── episodes.json           #   历史周期数据（drawdown / trades 共用）
│   └── vendor/echarts.min.js   #   ECharts（页面内联，零外链）
├── six-worth/                  # 六值指数图
│   ├── run_daily.py            #   入口：交易日判断 → 生成图表 → 推送
│   ├── generate_chart.py / notify.py / tradingday.py
│   └── data/                   #   六值自身数据
├── drawdown/                   # 历史最大回撤监控
│   ├── config.json             #   回撤档位配置
│   ├── fetcher.py              #   数据抓取：按 sources.json 源链，腾讯/中证/国证/东财/日经/Yahoo
│   ├── monitor.py              #   分档状态机（50/60/70/80%报警，反弹2pp重置）
│   ├── dashboard.py            #   仪表盘 HTML 生成
│   └── data/                   #   state.json(报警状态+缓存) / history.json(每日快照)
├── trades/                     # 买卖点图表（新增）
│   ├── config.json             #   品种表（首个：创业板R 399606）
│   ├── trades.json             #   买卖点 + 关键点位（人工维护，核心）
│   ├── build.py                #   增量抓行情 → 校验 → 生成浅色图表页
│   ├── data/kline_<id>.csv     #   行情缓存（增量追加，date,open,high,low,close）
│   └── dashboard.html          #   生成物（不入库）
├── build_combined.py           # 仓库级：多页合成带 Tab 的单页
└── .github/workflows/daily.yml # 每日 18:17(北京) 全流程
```

## daily.yml 流程

1. **STEP1** 六值生成器（`SCT_DRY_RUN=1` 只产出消息到 `six-worth/msg.md`）
2. **STEP2** 回撤监控（`--out-file` 只产出消息；全球指数，A股休市日照常运行）
3. **STEP2B** 买卖点图表（增量抓行情 → 生成 `trades/dashboard.html`）
4. **STEP3** 数据快照 commit 回本仓库（`six-worth/data` + `drawdown/data` + `trades/data`）
5. **STEP4** `build_combined.py` 合成单页发布到 `index-monitor-pages`
6. **STEP5** 两块消息合并为一次 Server酱 微信推送（A股休市日只推回撤部分）

## Pages

- 发布仓库：`cjmme/index-monitor-pages`
- 访问地址：`https://cjmme.github.io/index-monitor-pages/`
- `index.html`：合并单页（Tab 切换，hash 路由 + localStorage 记忆）
- 子页面：`six-worth-chart.html` / `drawdown-monitor.html` / `trades-dashboard.html`

## 数据源路由（common/sources.json）

取数的**唯一真相源**。每个指数登记一条有序源链，程序按序尝试，第一个成功的即采用；不再逐个源猜测，不支持该代码的源直接跳过、不发无效请求。

```json
"sh000922": ["tencent", "csindex"],   // 主源腾讯，失败才退中证
"930633":   ["eastmoney", "csindex"], // 中证自定义指数，腾讯无此品种
```

**code 规范格式**（`episodes.json` 与路由表共用同一套）：

| 市场 | 格式 | 例 |
|---|---|---|
| 沪深 | `sh`/`sz` + 6 位 | `sh000001`、`sh000922`、`sz399606` |
| 港股 / 美股 / 英股 | `hk` / `us` / `uk` + 代码 | `hkHSI`、`usINX`、`ukUKX` |
| 中证自定义（交易所无行情） | 中证原生 | `930633`、`H30533` |
| 全球指数 | `^` + 代码 | `^GDAXI`、`^TWII` |
| 日经 / 商品外汇 | 源原生 | `N225`、`BZ=F` |

各源用 `SYMBOL[src]` 适配器把规范 code 转成自己的符号（如腾讯用 `sh000922`、中证用 `000922`、新浪用 `rt_hkHSHCI`），返回 `None` 即该源不支持。

**加新品种**：`sources.json` 加一行 + `episodes.json` 加条目，code 用上表规范格式即可。

> 中证官网限流频繁，故主源尽量用腾讯（当前 32 个），中证降为备源；仅 `H11136` 无替代仍以中证为主源。

## trades 模块

**加买卖点**：编辑 `trades/trades.json` 的 `trades` 数组，只填 `product`（中文备注，如"广发"）、`type`（buy/sell）、`date`；`point` 可留空，程序按当日收盘自动回填。日期必须是交易日，否则报错且不画点。

```json
{ "product": "广发", "type": "buy", "date": "2018-12-25", "amount": 10000, "note": "" }
```

**加关键点位**：编辑 `levels` 数组，`kind` 用 `support` / `resistance`（默认紫色虚线贯穿），或其他自定义值。

**加品种**：`config.json` 追加一条即可（id 用指数代码）。

> `amount`（投入金额）仅用于将来计算成本线，不在图上显示。成本线：份额 = 金额 ÷ 当日点位，成本点位 = Σ金额 ÷ Σ份额；目前 `cost.enabled=false`，不绘制。

## Secrets

| Secret | 用途 |
|---|---|
| `SERVERCHAN_KEY` | 微信推送 |
| `PAGES_DEPLOY_KEY` | Pages 仓库 SSH deploy key 私钥 |

## 本地运行

```bash
python3 six-worth/run_daily.py                    # 六值图表
python3 drawdown/monitor.py --dry-run             # 回撤监控（试运行不发送）
python3 trades/build.py                           # 买卖点图表
python3 build_combined.py out/ six-worth/index.html drawdown/dashboard.html trades/dashboard.html
```
