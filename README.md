# index-monitor

指数监控工具集（原 six-worth-index-chart），包含两个自包含模块：

```
index-monitor/
├── six-worth/                  # 六值指数图（原代码整体迁入，逻辑未改）
│   ├── run_daily.py            #   入口：交易日判断 → 生成图表 → 推送
│   ├── generate_chart.py / notify.py / tradingday.py / vendor/
│   └── data/                   #   六值自身数据
├── drawdown/                   # 历史最大回撤监控（新增）
│   ├── config.json             #   60个历史周期 + 监控指数配置
│   ├── fetcher.py              #   数据抓取：中证官网→腾讯K线→东财→日经CSV→Yahoo（全免费）
│   ├── monitor.py              #   分档状态机（50/60/70/80%报警，反弹2pp重置）
│   ├── dashboard.py            #   仪表盘 HTML 生成
│   └── data/                   #   state.json(报警状态+缓存) / history.json(每日快照)
├── build_combined.py           # 仓库级：两页合成带Tab的单页
└── .github/workflows/daily.yml # 每日 18:10(北京) 全流程
```

## daily.yml 流程

1. **STEP1** 六值生成器（`SCT_DRY_RUN=1` 只产出消息到 `six-worth/msg.md`）
2. **STEP2** 回撤监控（`--out-file` 只产出消息；全球指数，A股休市日照常运行）
3. **STEP3** 数据快照 commit 回本仓库（`six-worth/data` + `drawdown/data`）
4. **STEP4** `build_combined.py` 合成单页发布到 `index-monitor-pages`
5. **STEP5** 两块消息合并为一次 Server酱 微信推送（A股休市日只推回撤部分）

## Pages

- 发布仓库：`cjmme/index-monitor-pages`
- 访问地址：`https://cjmme.github.io/index-monitor-pages/`
- `index.html`：合并单页（Tab 切换，hash 路由 + localStorage 记忆）
- 子页面：`six-worth-chart.html` / `drawdown-monitor.html`

## Secrets

| Secret | 用途 |
|---|---|
| `SERVERCHAN_KEY` | 微信推送 |
| `SITE_URL` | 图表页地址（微信卡片链接） |
| `PAGES_DEPLOY_KEY` | Pages 仓库 SSH deploy key 私钥 |

## 本地运行

```bash
python3 six-worth/run_daily.py              # 六值图表
python3 drawdown/monitor.py --dry-run       # 回撤监控（试运行不发送）
python3 build_combined.py six-worth/index.html drawdown/dashboard.html out/
```
