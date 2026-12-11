---
name: dalton-ai-chain-daily
description: "无人值守的 AI 产业链日报：按美东窗口采集公告、内部研究、X 动态、公开新闻与行情异动，事件去重入账，产出日报与重要事件内容。"
report_profiles: [ai-chain-daily]
report_profile_labels: {ai-chain-daily: {zh-CN: "AI 产业链日报", en-US: "AI Supply Chain Daily"}}
requires_capabilities: [fund_automations]
release: everflow_only
---

# AI 产业链日报

美东工作日早间无人值守运行一轮：直接执行，不提问，不派子任务。有重要事件时以 Markdown 正文提交，接收方由报告配置决定；正文和工具参数只写报告内容，接收方名称与群编号留在报告配置里。

安装路径 `.agents/skills/dalton-ai-chain-daily/`，脚本 `scripts/ai_chain_cli.py`（所有命令均带 `--workspace-dir <workspace>` 与 `--json`，路径均相对工作区根目录）。覆盖池名单见 `references/universe.json`，分级口径见 `references/severity.md`，定时规格见 `references/cron-spec.yaml`。

## 1. 生成窗口与查询计划（`plan`）

```bash
python3 .agents/skills/dalton-ai-chain-daily/scripts/ai_chain_cli.py \
  --json --workspace-dir <workspace> plan
```

窗口终点固定为排程时刻美东 08:50（周一回看 3 天覆盖上周五 08:50 至周一 08:50，周二至周五回看 1 天）。后续步骤统一沿用返回的 `window`、`report_run_id`（`ai-chain-daily-<date>`）、`paths` 与 `queries`。

## 2. 按五路数据源取数

逐路按 `plan` 返回的 `queries` 取数，只收录可核查的事实与原始链接。

### 2a. 美股公司公告（`dalton_sec`）

在 `ExecuteCode` 里按 `queries.sec.tickers` 检索 8-K、6-K、10-Q、10-K、20-F：

```python
from tools import dalton_sec

dalton_sec.list_filings(ticker=TICKER, forms="8-K,6-K,10-Q,10-K,20-F", limit=10)
```

只保留申报日期在窗口内的公告：`source` 写 `"sec"`，`source_id` 写 `accession_no`（申报编号），`url` 写 SEC 原文链接。

### 2b. 研报、电话会纪要与内部研究（`dalton_research_all`）

```python
from tools import dalton_research_all

dalton_research_all.search(query=QUERY, start=START_DATE, end=END_DATE, limit=20)
dalton_research_all.read(document=DOC_ID)
```

命中重点条目后读取全文核对数字。`source` 写 `"research_all"`，`source_id` 写 `document_id`（文档编号）。返回部分成功（`status == "partial"`）时，保留已返回结果，`scanned` 记实际扫描条数，失败子来源写入 `failed_subsources` 并做缺口上报。

### 2c. X 动态

<!-- DALTON_CAP:community_sources -->主来源使用社区 X 时间线接口，按 `queries.x.queries` 逐条检索；不要传嵌套参数 `params`，也不要传 `handle`（账号名）、`url`（原帖链接）、`tweet_id`（推文编号）或 `include_replies`（是否含回复）。`SINCE_DATE`（`since`，起始日期）、`UNTIL_DATE`（`until`，截止日期）与 `COUNT`（`count`，条数上限）统一取自 `queries.x.primary`（X 检索语法的 `until:` 不含当天，计划已顺延一天）：

<!-- DALTON_CAP:batch4_connectors -->```python
dalton_community.x_timeline(
    operation="search",
    query=QUERY,
    since=SINCE_DATE,
    until=UNTIL_DATE,
    count=COUNT,
)
```
<!-- DALTON_CAP_ELSE -->```python
community(
    route="x-timeline",
    operation="search",
    query=QUERY,
    since=SINCE_DATE,
    until=UNTIL_DATE,
    count=COUNT,
)
```
<!-- /DALTON_CAP -->
工具返回 `data.items`（帖子列表）及覆盖度字段：`has_more`（是否还有更早的未取回帖子）、`truncated`（是否因达到 `count` 上限被截断）和 `oldest_returned_at`（返回帖中最早的发布时间，若有）。逐条读取 `id`（原帖编号）、`author_handle`（作者账号）、`url`（原帖链接）、`created_at`（发布时间，UTC 即协调世界时）和 `text`（原文），并按 `created_at` 过滤到顶层 `window` 的精确窗口 `[window.start_time_utc, window.end_time_utc]` 内。若任一查询的 `has_more` 或 `truncated` 为 true（说明窗口内可能还有未取回的帖子），保留已核实条目，并按下方「数据不全处理约定」调用 `automation_report(action="gaps", ...)` 登记「X 时间线检索可能未取全」（有 `oldest_returned_at` 时注明最早只取到该时间）。

主来源取完后，再用直接工具 `x_search` 作补充检索（按 `queries.x.supplement` 传 `from_date`（开始日期）与 `to_date`（结束日期））；`x_search` 返回的是摘录，不保证原文完整：

```python
x_search(query=QUERY, from_date=START_DATE, to_date=END_DATE)
```

补充结果按原帖链接（`url`）或原帖编号（`id`）与主来源去重。对补充里新出现的候选帖，必须逐条调用 `operation="tweet"` 取回原帖（`url` 与 `tweet_id` 二选一，不要传 `params`、`since`、`until` 或 `count`）：

<!-- DALTON_CAP:batch4_connectors -->```python
dalton_community.x_timeline(
    operation="tweet",
    url=URL,
)
```
<!-- DALTON_CAP_ELSE -->```python
community(
    route="x-timeline",
    operation="tweet",
    url=URL,
)
```
<!-- /DALTON_CAP -->
核对 `operation="tweet"` 返回原帖的 `id`（须与候选状态链接中的帖子编号一致）、`author_handle`（作者）、`url`（原帖链接）、`text`（原文）与 `created_at`（发布时间，须落在顶层 `window` 精确窗口内），核对通过才以该原帖返回的同一 `id` 与原文收录；取帖失败、编号不一致或核对不通过则丢弃。

收录条目统一写 `source="x"`、`source_id` 写原帖 `id`、`url` 写原帖 `url`、`published_at` 写原帖 `created_at`。<!-- DALTON_CAP_ELSE -->当前环境未开启社区数据源，跳过 `x-timeline` 检索与原帖核验，先按下方缺口约定登记缺口，再改用直接工具 `x_search`（按 `queries.x.supplement` 传 `from_date`（开始日期）与 `to_date`（结束日期））作为 X 动态唯一来源：

```python
x_search(query=QUERY, from_date=START_DATE, to_date=END_DATE)
```

`x_search` 返回 `author`（作者）、`date`（由帖子编号换算出的 UTC 发布时间）、`url`（状态链接）与 `summary_excerpt`（摘要摘录），不含完整原文。按 `date` 过滤到顶层 `window` 的精确窗口 `[window.start_time_utc, window.end_time_utc]` 内；入账时 `source` 写 `"x"`、`source_id` 写状态链接 `/status/<id>` 中的帖子编号、`url` 写该状态链接、`published_at` 写 `date`、`summary` 写 `summary_excerpt`。`date` 为空、链接缺少帖子编号或无法确认作者与内容的条目不收录。<!-- /DALTON_CAP -->

### 2d. 公开新闻（`WebSearch`）

按 `queries.web_news` 调用默认 Serper 新闻检索（省略 `topic` 参数）：

```python
WebSearch(query=QUERY, search_type="news", start_date=START_DATE, end_date=END_DATE)
```

收录逐条可核查来源的标题与 `https://` 链接，核对发布时间后写入 `published_at`；`source` 写 `"web_news"`，`source_id` 写规范化 URL 或文章唯一编号。

### 2e. 行情异动与财报日历

在 `ExecuteCode` 里按 `queries.price.tickers` 和 `queries.price.history_period` 拉取历史日线，对照 `queries.price.anomaly_gate`（异动门槛）筛选异动：

```python
from tools import yf_price

yf_price.get_multiple_stocks_history(tickers=TICKERS, period=HISTORY_PERIOD, interval="1d")
```

价格异动永久归 `low`（仅写入事件账本），`source` 写 `"price"`、`kind` 写 `"price_move"`、`trading_date` 填该日收盘日线的实际交易日（`YYYY-MM-DD`），`source_id` 写 `<company_id>:<实际交易日>`；冷却去重由 `ingest` 按 `anomaly_gate` 与交易日规则自动执行。

同时调用 `yf_market` 的 `get_earnings_calendar`（按 `queries.price.earnings_calendar` 传 `start` 与 `end`）筛出覆盖池未来 7 天待公布财报，填入输入对象的 `upcoming_earnings`（只展示公司与日期，不参与重要程度分级）。

### 数据不全处理约定

任一路因能力关闭、超时、缺令牌或子来源异常未能取全数据时，其余通路照常执行，并立即登记缺口：

```python
automation_report(
    action="gaps",
    gaps=[{"item": "内部研究 / alphaengine", "reason": "子来源超时，已跳过", "source": "alphaengine"}],
)
```

## 3. 校验并去重入账（`ingest`）

对照 `references/severity.md` 标定每条事件的 `severity`（重要程度）与 `quantified_delta`（量化变化，单位如美元 USD、兆瓦 MW、百分比），写入 `state/ai-chain/runs/<date>-input.json`（对象含 `report_date`、`source_status`、`events`、`upcoming_earnings`）：

```json
{
  "report_date": "2026-12-10",
  "source_status": {"sec": {"ok": true, "status": "ok", "scanned": 12}, "research_all": {"ok": true, "status": "partial", "scanned": 14, "failed_subsources": [{"source": "alphaengine", "reason": "超时"}]}},
  "events": [{"source": "sec", "source_id": "0001045810-26-000123", "severity": "high", "company_id": "NVDA-US", "title": "季度指引上调", "quantified_delta": "下季收入指引中值上调 8% 至 USD 48.0B", "published_at": "2026-12-10T12:00:00Z", "url": "https://www.sec.gov/Archives/edgar/data/1045810/000104581026000123/index.htm"}],
  "upcoming_earnings": [{"company_id": "AVGO-US", "earnings_date": "2026-12-11", "session": "AMC"}]
}
```

再运行 `ingest`：

```bash
python3 .agents/skills/dalton-ai-chain-daily/scripts/ai_chain_cli.py \
  --json --workspace-dir <workspace> ingest \
  --date <date> --input state/ai-chain/runs/<date>-input.json
```

`ingest` 先校验全部字段（必填项、来源 `url`、摘要内 Markdown 链接、真实交易日、禁用标识如接收方编号与本机路径），不合格时直接报错且不写入账本；修正输入文件后重新运行 `ingest` 即可。校验通过后按 `source + source_id` 去重写入 `state/ai-chain/events.jsonl`，并更新 `state/ai-chain/source_health.json` 与 `state/ai-chain/upcoming_earnings.json`。

## 4. 生成日报与校验（`render` → `check`）

```bash
python3 .agents/skills/dalton-ai-chain-daily/scripts/ai_chain_cli.py \
  --json --workspace-dir <workspace> render --date <date>
python3 .agents/skills/dalton-ai-chain-daily/scripts/ai_chain_cli.py \
  --json --workspace-dir <workspace> check --date <date>
```

`render` 产出完整日报 `reports/ai-chain/<date>.md`，非平静日同时产出重要事件正文 `reports/ai-chain/<date>-highlights.md`。若 `render` 返回 `stale_sources`（连续零记录源），补充调用一次 `automation_report(action="gaps", ...)` 上报。`check` 确认标题结构、链接与平静日一致性均通过后再进入投递。

## 5. 投递与收尾（`automation_report`）

直接调用 `automation_report`，以 Markdown 正文提交，接收方由报告配置决定，`RUN_ID` 取 `plan` 的 `report_run_id`：

- **有重要事件（`is_quiet` 为 false）**：读取 `reports/ai-chain/<date>-highlights.md` 作为 `HIGHLIGHTS` 提交：

```python
automation_report(action="submit", report_run_id=RUN_ID, material="yes", text=HIGHLIGHTS)
automation_report(action="status", report_run_id=RUN_ID)
```

确认返回 `report_run_id` 一致、`ok` 为 true、`delivery_confirmed` 为 true 且 `status` 为 `sent`。未确认时用同一 `RUN_ID` 原样重试一次；遇 `content_conflict`（内容冲突）保持原稿并结束重试。

- **平静日（`is_quiet` 为 true）**：日报已落盘工作区留档，只上报平静：

```python
automation_report(action="submit", report_run_id=RUN_ID, material="no")
```

- **整轮失败**：五路数据源全部失败或脚本步骤报错无法成稿时，提交一行失败说明：

```python
automation_report(action="submit", report_run_id=RUN_ID, material="yes", failure_text="AI 产业链日报失败：<环节与直白原因>")
```

完成后最终回复只写 `NO_REPLY`。写作要求：先给判断与量化变化，再写事实与传导；美元金额写 `USD` 或 `美元`，区间用 `至` 或 `–`，使用正面直接的中文陈述。
