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
│   ├── config.json             #   品种表（7 个品种 + 行情适配器 src）
│   ├── trades.json             #   买卖点 + 关键点位（人工维护，核心）
│   ├── build.py                #   增量抓行情 → 校验 → 生成浅色图表页
│   ├── data/kline_<id>.csv     #   行情缓存（增量追加，date,open,high,low,close）
│   └── dashboard.html          #   生成物（不入库）
├── build_combined.py           # 仓库级：多页合成带 Tab 的单页
└── .github/workflows/daily.yml # 每日 18:17(北京) 全流程
```

## daily.yml 流程

1. **STEP1** 六值生成器（`SCT_DRY_RUN=1` 只产出消息到 `six-worth/msg.md`）
2. **STEP2** 回撤监控（`--out-file` 只产出消息；归档/解档在此改写 `common/episodes.json`）
3. **STEP2B** 买卖点图表（增量抓行情 → 生成 `trades/dashboard.html`）
4. **STEP3** 数据快照 commit 回本仓库（三个 `data/` 目录 + `common/episodes.json`）
5. **STEP4** `build_combined.py` 合成单页发布到 `index-monitor-pages`
6. **STEP5** 两块消息合并为一次 Server酱 微信推送（归档/解档运行跳过）

## 归档 / 解档（监控周期）

某个监控周期走完后（如指数已见底、不再按该轮顶点计算回撤），可把它冻结成历史周期：

1. 在 Pages 的「历史最大回撤」页，把鼠标移到监控行的 **监控** 标签上，标签变为 **归档**，点击复制周期 ID（格式 `名称@顶点日期`，如 `上证指数@2026-05-14`）。
2. 打开 [daily workflow](https://github.com/cjmme/index-monitor/actions/workflows/daily.yml) → **Run workflow** → 把 ID 粘贴到 `archive` 输入框 → 运行。
3. 本次运行会：用 `state.json` 里最新的顶点/低点回填该周期并写入 `common/episodes.json`（`role=history`、`ongoing=false`）→ 清掉该指数的监控缓存 → 把 `episodes.json` 与数据快照一起提交回 `main` → 重新发布 Pages。下一次定时运行会从该指数最晚低点之后自动开启新的监控周期。归档运行不推送微信。

**注意**

- 归档是「复制 ID + 手动运行 workflow」两步，页面按钮本身不会直接改数据；若剪贴板被浏览器拦截，页面会提示手动复制 ID。
- 页面上多数监控行是程序依据缓存**运行时生成**的，原本并不在 `episodes.json` 里；现在归档时会把它们作为一条新历史周期追加进去，无需先手工补数据。
- 误归档可在同一个 workflow 的 `unarchive` 输入框粘贴相同 ID 回滚；`archive` 与 `unarchive` 不能同时填写。
- 周期 ID 找不到、且监控缓存里也没有对应行情时，STEP2 会输出 `::error::` 并让该次运行失败，不会静默显示成功。
- 若该周期的低点就是最近交易日，新监控周期可能要等下一个交易日有数据后才出现，属正常现象。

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

**加关键点位**：编辑 `levels` 数组：

| 字段 | 说明 |
|---|---|
| `kind` | `support` 支撑/买入（紫色虚线）、`resistance` 压力/减仓（橙色虚线） |
| `label` | 右侧留白带显示的文字，建议把数值一起写进去 |
| `value` | 点位；区间时填下界 |
| `value2` | 可选，区间上界；填了会画两条边界线 + 中间淡色带 |

绿色幅度框取**第一条 `support`**，按 `(最新收盘 - 该位) ÷ 最新收盘` 计算，显示在该位标签正上方；多条线的标签按 y 自动错开，全部位于绘图区右侧留白带，不压行情。

**加品种**：`config.json` 追加一条，`src` 决定行情适配器：

| src | 数据源 | 适用 |
|---|---|---|
| `cnindex` | 国证指数网 | `399xxx` 全收益（如创业板R）；T+1 时用腾讯实时补当日 |
| `csindex` | 中证官网 | `000905` / `000300` / `000510` / `930955` / `399989` 等，返回完整 OHLC |
| `sge` | 上海黄金交易所 | `Au(T+D)`；接口返回 `[开,收,低,高]`，需重排为内部 OHLC |

> 中证官网对十几年超长区间会返回 403 拦截页，故 `fetch_csindex()` 按约 3 年分段抓取、失败段再按自然年拆一次；每日增量只取最近 30 天，请求量与单段相同。红利低波100 因官网 2018–2019 限流缺失，数据起点收敛到 2020 年。
> 本地跨零点验证可用 `TRADES_TODAY=2026-11-03 python3 trades/build.py` 固定日期。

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
