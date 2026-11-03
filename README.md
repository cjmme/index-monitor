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
│   ├── fetcher.py              #   数据抓取：按 sources.json 双链(点位/日线)，腾讯/中证/国证/东财/日经/Yahoo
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

## 数据源路由（common/sources.json）— 配置驱动

取数的**唯一真相源**。改源/加品种只改这一个 JSON，不改代码。分三段：

| 段 | 作用 |
|---|---|
| `routes` | **今日点位**有序源链（腾讯实时/中证/新浪/Yahoo 等），按序尝试、第一个成功即采用 |
| `kline_routes` | **区间日线 OHLC**源链覆盖（未登记则沿用 `routes`）。9 个深证/国证 `399xxx` 一律 `eastmoney` 优先，失败逐级回退 |
| `eastmoney` | 东财纯日线源的 `secids` 显式映射 + `prefix_rules` 前缀推导规则 + `kline_codes` 清单 |

```json
"sh000922": ["tencent", "csindex"],                    // routes: 今日点位
"sz399606": ["eastmoney", "cnindex", "tencent"],      // kline_routes: 区间日线
"prefix_rules": [{"prefix": "sz", "market": "0"}]     // sz399606 → secid 0.399606
```

**两条链为何分开**：今日点位要实时（腾讯最及时）；区间日线（监控最高/最低点、买卖点页 K 线）要**官方纯日线**。东财当日收盘后即含当日 OHLC，口径单一，不再用腾讯实时补当日（旧的 `+rt` 混源已删除）。

**东财 secid 规律**（`prefix_rules` 自动推导，特殊品种在 `secids` 显式登记）：

| 规范 code | secid | 例 |
|---|---|---|
| `sh` + 6 位 | `1.` + 代码 | `sh000001` → `1.000001` |
| `sz` + 6 位 | `0.` + 代码 | `sz399606` → `0.399606` |
| 中证自定义 `9xxxxx` / `Hxxxxx` | `2.` + 原生码 | `930633` → `2.930633` |
| `hk` / `^` | `100.` + 名称 | `hkHSHCI` → `100.HSHCI` |
| 美股/英股/日经/商品外汇 | 不适用（返回 `None`，不发无效请求） | — |

**code 规范格式**（`episodes.json` 与路由表共用同一套）：

| 市场 | 格式 | 例 |
|---|---|---|
| 沪深 | `sh`/`sz` + 6 位 | `sh000001`、`sh000922`、`sz399606` |
| 港股 / 美股 / 英股 | `hk` / `us` / `uk` + 代码 | `hkHSI`、`usINX`、`ukUKX` |
| 中证自定义（交易所无行情） | 中证原生 | `930633`、`H30533` |
| 全球指数 | `^` + 代码 | `^GDAXI`、`^TWII` |
| 日经 / 商品外汇 | 源原生 | `N225`、`BZ=F` |

各源用 `SYMBOL[src]` 适配器把规范 code 转成自己的符号（腾讯用 `sh000922`、中证用 `000922`、东财用 `0.399606`、新浪用 `rt_hkHSHCI`），返回 `None` 即该源不支持。

**加新品种**：`sources.json` 加一行 + `episodes.json` 加条目，code 用上表规范格式即可（前缀规则会自动推出东财 secid）。

> 中证官网限流频繁，今日点位主源尽量用腾讯；区间日线对 9 个 `399xxx` 用东财纯官方日线，国证官网/腾讯降为兜底。

## trades 模块

**加买卖点**：编辑 `trades/trades.json` 的 `trades` 数组，只填 `product`（中文备注，如"广发"）、`type`（buy/sell）、`date`；`point` 可留空，程序按当日收盘自动回填。日期必须是交易日，否则报错且不画点。

```json
{ "product": "广发", "type": "buy", "date": "2018-12-25", "amount": 10000, "note": "" }
```

**加关键点位**：编辑 `levels` 数组，`kind` 用 `support` / `resistance`（默认紫色虚线贯穿），或其他自定义值。

**加品种**：`config.json` 追加一条即可（id 用指数代码）；`src` 指定行情源，默认 `eastmoney`（东财纯官方日线，当日收盘后即含当日 OHLC），失败自动回退国证官网 `cnindex`。secid 映射统一读 `common/sources.json`，无需改代码。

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
