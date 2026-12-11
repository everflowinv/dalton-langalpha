---
name: kr-leverage-monitor
description: 韩国市场散户/机构杠杆率与拥挤度日频监控。历史数字资料库 + 持久化 HTML 看板。
disable-model-invocation: true
---

# kr-leverage-monitor

韩国市场散户/机构杠杆率与拥挤度日频监控。历史数字资料库 + 持久化 HTML 看板。

## 用法

```bash
bash skills/kr-leverage-monitor/run.sh self-test   # 数据源连通性自检
bash skills/kr-leverage-monitor/run.sh run         # 日常: 增量更新 + 重建看板
bash skills/kr-leverage-monitor/run.sh update      # 只更新数据不重建看板
bash skills/kr-leverage-monitor/run.sh dashboard   # 只重建看板
bash skills/kr-leverage-monitor/run.sh backfill    # 全量回补 (Naver 自 2002 + 资金流 2 年 + ETF 自上市)
```

`--json` 放在子命令前输出机器可读结果。

## 输出（research output，不在 temp）

- 看板: `research-outputs/kr-leverage/index.html`（自包含，内嵌 `assets/echarts.min.js`，直接浏览器打开）
- 历史库: `research-outputs/kr-leverage/data/*.csv`（按日期增量补缺，只增不删，已存在历史日期不被覆盖）

## 数据源与字段

| 文件 | 来源 | 内容 |
|---|---|---|
| `naver_deposit.csv` | Naver `stock.naver.com/api/domestic/market/trendDeposit` | 客户预托金、信用融资余额（亿₩，唯一来源；看板与下游统一读此文件，需要百万₩时在读取处 ×100） |
| `kofia_credit.csv` | 历史至 2026-11-25（KOFIA 存档，不再写入） | 保留历史 KOSPI/KOSDAQ 分项、大株、担保融资，供历史曲线展示 |
| `kofia_funds.csv` | 历史至 2026-11-25（KOFIA 存档，不再写入） | 保留历史未收款、强制平仓金额/占比，供历史曲线展示；强制平仓占比停更，不进入当前读数 |
| `kofia_kospi.csv` / `kofia_kosdaq.csv` | 历史至 2026-11-25 为 KOFIA；2026-11-26 起从 Naver `api.finance.naver.com/siseJson.naver` 更新 | `index_close` 持续更新；`mcap`、`foreign_mcap`、`foreign_pct`、`volume`、`value` 因 Naver 无同口径历史序列留空 |
| `naver_flows_{kospi,kosdaq,futures}.csv` | Naver `stock.naver.com/api/domestic/market/trend/daily` | 日度分主体净买入（现货亿₩，期货合约张数） |
| `etf_2x_snapshots.csv` | Naver `etfItemList.nhn` | 单股 2x + 指数杠杆/反向 ETF 快照（AUM/NAV/成交额/份额估算） |
| `etf_2x_prices.csv` | Naver `siseJson.naver` | OHLCV |
| `hk_etf_snapshots.csv` / `hk_etf_prices.csv` / `hk_nav_daily.csv` | HKEX / Yahoo / HKEXnews | 港股 CSOP 单股 L&I（7709/7747/7347）行情与官方份额 |
| `vkospi.csv` | investing.com (`curl_cffi`) | VKOSPI 日频 OHLC |

## 约束与口径说明

- KOFIA FreeSIS（`freesis.kofia.or.kr`）自 2026-11-27 起从境外网络无法连通，已移除 FreeSIS 抓取；2026-11-25 及之前的历史行保留原样不被覆盖。
- 信用余额与客户预托金统一只用 Naver `trendDeposit` 单一来源（`naver_deposit.csv`，原始单位亿₩；下游与看板需要百万₩时在读取处 ×100），不再写入 `kofia_credit.csv` / `kofia_funds.csv`，避免来源切换在接缝处产生假台阶。
- 停更列（`融资/总市值`、强制平仓相关、担保融资、KOSPI/KOSDAQ 信用拆分）仅保留历史曲线，在顶部 KPI 与综合拥挤度里按最新一行取值，为空则显示 `—` 且不计入综合分。
- Naver `siseJson.naver` 仅提供 `KOSPI` / `KOSDAQ` 指数收盘价（`index_close`），不提供同口径的两市总市值（`mcap`）与外资持股比例；对应列留空。
- **payload 必须清洗 NaN/Infinity**：pandas 计算可能产生 NaN/inf，写入前经 `_finite()` 递归清洗并开启 `allow_nan=False`。
- **ECharts 内嵌不走 CDN**：`assets/echarts.min.js` 构建时内联，看板零外部依赖。
