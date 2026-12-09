---
name: dalton-earnings-calendar
description: "逐家核实覆盖名单下一次财报的公司官方披露日期，维护三态台账并为已确认标的自动排程财报前瞻、快讯与次日深度链任务。定期巡检或需要确认覆盖公司财报日期并排定跟踪计划时使用；几分钟内可完成。"
command: dalton-earnings-calendar
depends_on_skills: [dalton-conventions]
supersedes_upstream: [catalyst-calendar]
---

# Dalton 财报日历维护（`dalton-earnings-calendar`）

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.
公司认知按 `.agents/skills/dalton-knowledge/SKILL.md` 的读序读；本 skill 在 Home 运行（研究总监），通过 `dalton_watch_event` 将财报事件同步至各公司 `agenda.watch.events`，收尾通过 `dalton_resolve_signals` 关闭唤醒信号。

---

## 目标与硬约束

每周六 09:00（北京时间，即美东周五收盘后）或按需对 `Home/dalton/coverage.yaml` 覆盖名单逐家核查下一次财报的**公司官方**披露日期，维护 `pending / confirmed / reported` 三态台账（`Home/dalton/earnings-calendar.json`）。

<!-- DALTON_CAP:batch4_connectors -->- **只认公司官方来源**：仅公司 IR 新闻稿、IR Events 页面、美股 SEC 8-K/6-K 或港股/A 股交易所法定排期公告（通过 <!-- DALTON_CAP:cn_hk -->`dalton_cnhk.filings(...)` 或披露易 HKEXnews <!-- DALTON_CAP_ELSE -->披露易 HKEXnews 或巨潮资讯 <!-- /DALTON_CAP -->原文核实的董事会会议召期通告、定期报告预约披露时间表）明确披露未来发布日期时，才标为 `confirmed`（`date_status: confirmed`）并创建财报链自动任务。
<!-- DALTON_CAP_ELSE -->- **只认公司官方来源**：仅公司 IR 新闻稿、IR Events 页面、美股 SEC 8-K/6-K 或港股/A 股交易所法定排期公告（通过 <!-- DALTON_CAP:researchdata_bridge -->`researchdata.finance(route="cn-hk", operation="filings", ...)` 或披露易 HKEXnews <!-- DALTON_CAP_ELSE -->披露易 HKEXnews 或巨潮资讯 <!-- /DALTON_CAP -->原文核实的董事会会议召期通告、定期报告预约披露时间表）明确披露未来发布日期时，才标为 `confirmed`（`date_status: confirmed`）并创建财报链自动任务。
<!-- /DALTON_CAP -->- **聚合日历一律标“待确认”**：FMP、yfinance、Nasdaq、Zacks、Earnings Whispers、WSJ、MarketWatch、`get_earnings_calendar` 等给出的日期只记为 `pending`（附 `tentative_date`、`tentative_sources`），`date_status: estimated`，界面与总结显示“待确认”，**在官方公布前绝不建 `tm3/t0/tp1` 自动任务**（若 `tentative_date` 在 10 天内，只建一条 T-5 的 `once` 日期复查任务，仅复查日期不做研究）。详见 [`references/classification.md`](references/classification.md)。
- **个人自动化任务与受覆盖单元管理的自动化任务分入口管理**：个人自动化任务通过 `.agents/user/automations/` 下的文件管理。受覆盖单元管理的自动化任务禁止直接通过文件新建、修改、删除或改名。财报任务的新建、改期和剩余窗口补建统一调用 `dalton_schedule_automation(action="upsert", name=..., trigger_type="once", next_run_at=..., instruction=..., description=..., timezone_name=..., workspace_id=..., ticker=...)`。标准四项自动跟踪（含 `move-up` / `move-down` 价格触发）在自动维护时统一调用 `dalton_coverage_tracking(action="enable", source="coverage_finish", ticker=..., workspace_id=...)` 开启与补建：自动维护时 `source` 必须传 `"coverage_finish"`，保留 `paused_by_user` 标记，不恢复用户主动暂停的跟踪和财报任务；仅当用户明确要求恢复跟踪时 `source` 才传 `"user"`。
- **无工作区不建链**：只为 `workspace.status=active` 的公司创建自动任务链；没有工作区的 Core 公司列入总结“缺工作区”，严禁在 Home 工作区跑出无知识层支撑的前瞻。

---

## 台账格式（`Home/dalton/earnings-calendar.json`）

```json
{
  "updated": "2026-10-18",
  "entries": {
    "META": {
      "name": "Meta Platforms",
      "tier": "Core",
      "workspace_id": "<uuid|null>",
      "fiscal_note": "FY=CY",
      "status": "confirmed",
      "date_status": "confirmed",
      "quarter": "FY26Q3",
      "date": "2026-10-28",
      "timing": "AMC",
      "release_time_et": "16:05",
      "call_time_et": "16:30",
      "confidence": "high",
      "source_url": "<IR 新闻稿链接>",
      "source_type": "company_ir",
      "automations": {
        "tm3": "dalton-meta-earn-fy26q3-tm3.json",
        "t0": "dalton-meta-earn-fy26q3-t0.json",
        "tp1": "dalton-meta-earn-fy26q3-tp1.json"
      },
      "checked_at": "2026-10-18T07:12:00-04:00",
      "history": [
        {
          "at": "2026-10-18T07:12:00-04:00",
          "from": { "date": "2026-10-29" },
          "to": { "date": "2026-10-28" },
          "reason": "公司改期公告"
        }
      ]
    }
  },
  "reported": [
    {
      "ticker": "META",
      "quarter": "FY26Q2",
      "date": "2026-07-29",
      "timing": "AMC",
      "automations": {
        "tm3": "dalton-meta-earn-fy26q2-tm3.json",
        "t0": "dalton-meta-earn-fy26q2-t0.json",
        "tp1": "dalton-meta-earn-fy26q2-tp1.json"
      }
    }
  ]
}
```

---

## 7 步执行流程

### Step 1：预检（Pre-check）

读取覆盖名单 `Home/dalton/coverage.yaml` 与台账 `Home/dalton/earnings-calendar.json`，运行 CLI（命令行工具）核对唯一代码数、分档与工作区激活状态；进入财报日历的分档由各档「加入财报日历」开关决定（Radar 雷达档默认关闭），逐家核查以 `list` 的结果为准：

```bash
python3 .agents/skills/dalton-earnings-calendar/scripts/calendar_state.py --json list
```

当 `list` 返回 0 家时，脚本会自动写出本轮空扫描文件 `dalton/research/earnings-scan-<YYYY-MM-DD>.jsonl`，执行 `roll` 后直接进入 Step 6 对账与 Step 7 发布收尾。只读台账或确认无过期条目不等于完成扫描。

### Step 2：滚动（Roll）

将**业绩发布日**（`date`，不是电话会日）已过的 `confirmed` 条目整条移入 `reported` 数组，并以该公司下一财季重新登记为 `pending`：

```bash
python3 .agents/skills/dalton-earnings-calendar/scripts/calendar_state.py --json roll --today $(date +%F)
```

### Step 3：扫描与落盘（Scan）

按“先 `pending` 后 `confirmed`、Core 优先于 Watch”的顺序逐家核查：

1. **检索词与时间窗**：先算 `SEARCH_START_DATE = 今天 - 180 天`。每家公司执行两条检索：
   - `"{公司}" "to report" "{季度}" results`（限 180 天内）
   - `"{公司}" earnings date announcement`（限 180 天内）
<!-- DALTON_CAP:batch4_connectors -->2. **官方源确认**：美股阅读公司 IR 页面（`coverage.yaml` 中的 `earnings.ir_url`）或 SEC 8-K/6-K 原文确认；港股与 A 股<!-- DALTON_CAP:cn_hk -->调用 `dalton_cnhk.filings(ticker=CODE_5_OR_6, start=SEARCH_START_DATE, end=TODAY, limit=20)`（港股传 5 位零填充纯数字如 `"00700"`，A 股传 6 位纯数字如 `"600519"`）检索巨潮资讯披露的董事会会议召期通告（Date of Board Meeting）或定期报告预约披露公告原文（港股若 `dalton_cnhk.filings` 未覆盖则用 `WebSearch` 查披露易 `site:hkexnews.hk` 原文链接确认）<!-- DALTON_CAP_ELSE -->通过 `WebSearch` 检索港交所披露易（`site:hkexnews.hk`）、巨潮资讯或交易所官网披露的董事会会议召期通告（Date of Board Meeting）与定期报告预约披露公告原文链接确认<!-- /DALTON_CAP -->。判定标准严格执行 [`references/classification.md`](references/classification.md)。
<!-- DALTON_CAP_ELSE -->2. **官方源确认**：美股阅读公司 IR 页面（`coverage.yaml` 中的 `earnings.ir_url`）或 SEC 8-K/6-K 原文确认；港股与 A 股<!-- DALTON_CAP:researchdata_bridge -->调用 `researchdata.finance(route="cn-hk", operation="filings", ticker=CODE_5_OR_6, start=SEARCH_START_DATE, end=TODAY, limit=20)`（港股传 5 位零填充纯数字如 `"00700"`，A 股传 6 位纯数字如 `"600519"`）检索巨潮资讯披露的董事会会议召期通告（Date of Board Meeting）或定期报告预约披露公告原文（港股若 `cn-hk filings` 未覆盖则用 `WebSearch` 查披露易 `site:hkexnews.hk` 原文链接确认）<!-- DALTON_CAP_ELSE -->通过 `WebSearch` 检索港交所披露易（`site:hkexnews.hk`）、巨潮资讯或交易所官网披露的董事会会议召期通告（Date of Board Meeting）与定期报告预约披露公告原文链接确认<!-- /DALTON_CAP -->。判定标准严格执行 [`references/classification.md`](references/classification.md)。
<!-- /DALTON_CAP -->3. **逐家追加 JSONL**：每查完一家，立即用 `json.dumps` 追加一行到 `dalton/research/earnings-scan-<YYYY-MM-DD>.jsonl`（本 skill 在 Home 工作区运行，路径相对 Home 根；禁止手写字符串拼接）。字段固定为：
   `ticker, name, status, earnings_date, timing, quarter_label, confidence, source_url, evidence, notes`
   - 工具报错或超时写 `"status": "scan_failed"`，**严禁写成 `"not_announced"`**。
   - 仅有聚合网站、FMP 或 yfinance 日期时，写 `"status": "pending"`，在 `earnings_date` 记录候选日期，`confidence` 写 `"estimated"`，并在 `notes` 注明候选来源（含“待确认”）。
4. **大名单并行分片**：当待扫名单 > 30 家时，可用 workflow 内联脚本按 tier 分 4 组 `parallel` 扫描（每组派一个 `dalton-evidence` 子智能体，各写分片 jsonl），主智能体收齐后进入合并。

### Step 4：合并与容错解析（Merge）

逐行调用 `json.loads`（每行独立 `try/except`，单行损坏不得影响其余行）：

- **坏行补救**：若能从损坏行原文辨认出 `ticker` 与日期，当场重新检索核实该公司后进入 Step 5；无法辨认的按 `not_announced` 处理。
- **强制上报**：所有坏行无论是否补救成功，都必须原样列入 Step 7 总结的“**解析失败行**”，禁止静默丢弃。

### Step 5：逐家处理（不批量：Check → 建/改自动任务 → Mark → 同步议程）

对每家公司逐一闭环处理，做完一家再做下一家：

1. **状态检查**：
   ```bash
   python3 .agents/skills/dalton-earnings-calendar/scripts/calendar_state.py --json check --ticker META --date 2026-10-28
   ```
   - 先读取返回结果中的 `allowed_stages`（实时分档与策略允许创建的财报阶段列表），后续仅对 `allowed_stages` 内的阶段创建或更新自动任务。
   - `recorded: true` 且日期未变 → 跳过建任务，仅确认议程已同步。
   - `date_changed: true`（已确认日期发生变更）：
     - 先按本次 `check` 返回的 `allowed_stages` 核对当前允许阶段；
     - 对仍在 `allowed_stages` 内且尚未执行的 `once` 自动任务，调用 `dalton_schedule_automation(action="upsert", name=..., trigger_type="once", next_run_at=..., workspace_id=..., ticker=...)` **原地更新** `next_run_at`，并在台账 `history` 记录改期原因；
     - 若某条 `once` 已经执行完毕，只为 `allowed_stages` 内尚未执行的剩余窗口调用 `dalton_schedule_automation` 补建新任务（不要直接写自动化文件）。
2. **计算触发时间（官方 `confirmed` 且 `workspace.status=active`）**：
   - **前瞻（`tm3`）**：用 `trading_days.py` 计算发布日前 3 个交易日，设为当天市场时区 `08:00`（带 UTC 偏移）：
     ```bash
     python3 .agents/skills/dalton-earnings-calendar/scripts/trading_days.py --date 2026-10-28 --minus 3 --exchange XNYS --at 08:00 --timezone America/New_York --json
     ```
   - **快讯（`t0`）**：
     - `AMC`：`release_time_et + N`（N 默认 `2.5` 小时，例如 `16:05` → `18:35` ET）；
     - `BMO`：`release_time_et + N`（N 默认 `2.0` 小时）；
     - `unknown`：发布日当地市场时区 `20:00`。
     - N 可按 `coverage.yaml` 公司级配置覆盖。
   - **深度链（`tp1`）**：用 `trading_days.py` 计算发布日后 1 个交易日，设为当天市场时区 `20:00`（带 UTC 偏移）：
     ```bash
     python3 .agents/skills/dalton-earnings-calendar/scripts/trading_days.py --date 2026-10-28 --plus 1 --exchange XNYS --at 20:00 --timezone America/New_York --json
     ```
   - **按实时分档与策略建链（以 `check` 返回的 `allowed_stages` 为准）**：
     - `Core`（核心，有活跃工作区）：默认建 `["tm3", "t0", "tp1"]` 三条；无工作区时仅记录日历。
     - `Watch`（跟踪，有活跃工作区）：默认仅建 `["t0"]` 快讯一条。
     - `Radar`（雷达）：「加入财报日历」默认关；开启后默认仅记录个人财报日历，自动任务按 `allowed_stages` 执行。
3. **调用 `dalton_schedule_automation` 写入自动任务**：
   调用 `dalton_schedule_automation(action="upsert", name="dalton-<t>-earn-<period>-<tm3|t0|tp1>", trigger_type="once", next_run_at=..., instruction=..., description=..., timezone_name=..., workspace_id=..., ticker=...)` 创建或更新自动任务（模板见下节；`<t>` 为小写 ticker、`.` 换 `-`，`<period>` 为小写财季如 `fy26q3`）。
4. **候选日期（`pending` + `tentative_date`）处理**：
   - 不建 `tm3/t0/tp1`；
   - 若 `tentative_date` 距今天 ≤ 10 天，调用 `dalton_schedule_automation(action="upsert", name="dalton-<t>-earn-<period>-recheck", trigger_type="once", ...)` 建一条 T-5 的 `once` 复查任务 `dalton-<t>-earn-<period>-recheck.json`（仅复查官方是否公布日期，不做前瞻研究）。
5. **更新台账（Mark）**：
   ```bash
   python3 .agents/skills/dalton-earnings-calendar/scripts/calendar_state.py --json mark \
     --ticker META --status confirmed --quarter FY26Q3 --date 2026-10-28 \
     --timing AMC --release-time-et 16:05 --call-time-et 16:30 \
     --source-url "https://investor.atmeta.com/..." --source-type company_ir \
     --tm3 dalton-meta-earn-fy26q3-tm3.json \
     --t0 dalton-meta-earn-fy26q3-t0.json \
     --tp1 dalton-meta-earn-fy26q3-tp1.json
   ```
6. **同步公司议程（`dalton_watch_event`）**：
   调用 `dalton_watch_event` 将事件 upsert 至该公司 `agenda.watch.events`（字段严格对齐 `agenda.schema.json`，不传 `timing`、`source_url`、`tentative_date` 等非 schema 字段）：
   - **官方确认**：传 `workspace_id`、`type` 传 `"earnings"`、`date="<YYYY-MM-DD>"`、`date_status="confirmed"`、`source="<官方来源 URL>"`、`plan="T-3 dalton-<t>-earn-<period>-tm3 / T0 dalton-<t>-earn-<period>-t0 / T+1 dalton-<t>-earn-<period>-tp1"`（Watch 公司仅写 `T0`），把财季、发布时点与电话会时间写进 `note`（例如 `"FY26Q3 财报 · 盘后 16:05 ET · 电话会 16:30"`）；
   - **候选待确认**：传 `workspace_id`、`type` 传 `"earnings"`、`date="<候选 YYYY-MM-DD>"`、`date_status="estimated"`（显示“待确认”）、`source="<候选来源说明>"`、`note="FY26Q3 财报 · 待确认"`，**不写 `plan`**；
   - **改期**：传 `event_id`（或不传 `event_id`，由工具按相同 `type`〔`"earnings"`〕且 `note` 开头的财季标识如 `FY26Q3` 自动匹配已有事件更新），更新为新 `date`，并在 `note` 中保留旧日期与改期说明（例如 `"FY26Q3 财报 · 盘后 16:05 ET · 电话会 16:30（原 10/27，改期）"`）。

### Step 6：强制对账（Reconciliation，不过不算完成）

严格按 [`references/reconciliation.md`](references/reconciliation.md) 执行两层核验：

1. **扫描文件 vs 台账对账**：
   ```bash
   python3 .agents/skills/dalton-earnings-calendar/scripts/calendar_state.py --json diff \
     --scan dalton/research/earnings-scan-$(date +%F).jsonl
   ```
   检查 `missing` 与 `date_mismatch`。
2. **自动任务读回核验**：
   按各档策略与 `check` 返回的 `allowed_stages` 核对该公司应有的自动化任务（Core 默认 `tm3`/`t0`/`tp1`，Watch 默认 `t0`；本轮 `list` 为 0 家时跳过此项）；仅标待确认日期（`pending`）的公司，只核对应建的日期复查任务：
   - 未执行的任务核对 `status` 为 `"active"` 及计划时间（读回 `state.next_run_at` 或顶层 `next_run_at`，带时区偏移的时间先转换到公司所在市场时区如 `America/New_York` 再比对日期与时点，**严禁直接截取字符串前 10 位**）；
   - 已执行的一次性任务（`status` 可为 `"completed"`）核对运行记录；
   - 若读回不可用，只能报告“本地已记录”，严禁报告“对账通过”；
   - 对账未通过的公司及原因逐条进入总结第 2 项“**未落库**”。

### Step 7：发布镜像、关闭唤醒信号、写推送稿并输出总结

在台账写完并通过对账后，**先完成两个收尾动作**——它们都在写推送稿、跑语言审查之前，这样总结里写下的结果不会再变：

1. **发布台账镜像（`dalton_publish_earnings_calendar`）**：调用**服务端工具** `dalton_publish_earnings_calendar`（无参数），把 `Home/dalton/earnings-calendar.json` 发布到服务端镜像（最大 1 MB）。沙箱里连不上后端，不要再跑 `calendar_state.py publish`——该子命令只在宿主机明确配置了后端地址（`--api-url` 或 `DALTON_API_URL` 等）时可用。
   - 确认返回 `ok=true`（含 `entries_count`、`published_at`、`ledger_sha256`）才算发布成功；
   - `ok=false` 时按返回的 `error` 与 `message` 修复后重试一次：`ledger_not_found`＝台账尚未写出（回到 Step 5），`invalid_json` / `invalid_ledger`＝按 message 修文件再发；仍失败就在总结里如实写明“**台账镜像未发布**”及原因，**不得说已发布**；
   - 发布之后再改台账（任何 `mark` / `roll`），必须重新调用本工具，否则完成契约会记为“镜像与当前台账不一致”。
2. **关闭日历唤醒信号（`dalton_resolve_signals`）**：**不论本次刷新是否由 `<dalton_wake>` 信号唤醒，都调用一次**。先算当周 ISO 周（按部署设置的自动任务时区，与 `dalton_check_done` 的判定口径一致，形如 `2026-W44`），然后调用 `dalton_resolve_signals(signal_keys=["weekly:<当周 ISO 周>"], probe="calendar", note="完成本周财报日历核查与议程同步")`；若本轮 `<dalton_wake>` 里还带了其他 `probe="calendar"` 的信号（如 `group_refresh:<日期>`），把这些 signal_key 一并加进同一次调用。
   - 这个调用可以重复：本周没有待关闭的信号时返回 `ok=false`、`resolved_count=0` 且没有 `error` 字段，这是正常结果，在总结里照实写“当周日历信号已关闭或本就不存在”即可，**不要当作失败，也不要原样反复重试**；
   - 返回里带 `error` 时才是调用出了问题：`error` 是 `empty_signal_keys` / `missing_probe`，说明参数写错了，改正后重试一次；其他 `error` 在总结里如实写明“未能关闭信号”及原因，不得说已关闭。

两个收尾动作完成后，再写推送稿并按“收尾门禁”完成两轮语言审查，最后输出总结。总结必须严格按以下 6 项顺序（第 2、3 项永远出现；仅当第 2、3 项均为“无”且其余无异常时可简短收尾）：

1. **新确认**：公司 / 财季 / 发布日期 / BMO·AMC（含发布与电话会时间）/ 官方来源链接
2. **未落库**：对账未通过的公司 + 具体原因（没有写“无”）
3. **解析失败行**：Step 4 捕获的 JSONL 坏行清单（没有写“无”）
4. **改期**：公司 / 旧日期 → 新日期 / 改期原因 / 自动任务原地更新状态
5. **本周已发布、仍待官宣与缺工作区**：本轮 `roll` 移入 `reported` 的公司、仍处于 `pending` 的数量（附带 `date_status: estimated`“待确认”候选日期的公司列表）、缺工作区的 Core 公司、以及**台账镜像与当周信号**的关闭结果（发布是否成功、`resolved_count` 各是多少）
6. **扫描失败的公司**：`status` 为 `"scan_failed"` 的公司及失败原因（没有写“无”）

### 收尾门禁：汇报完成前必须过完成契约（`dalton_check_done`）

- **推送稿两轮语言审查与原样回复**：按 `.agents/skills/dalton-conventions/SKILL.md` §8 将总结推送正文写入 Home 工作区下的 `research/push/<YYYY-MM-DD>-earnings-calendar.md` 并完成两轮 `check_language`，最后回复与该推送稿逐字相同。个人推送卡片按该节要求写作：`## 结论` 一两句话说清「近期有哪些重点公司发布财报、有哪些日期新确认或改期」（不新增原文没有的操作建议），状态按对照表写全，其余代号替换与数字精简一并遵循，公司明细放 `## 要点`，未落库或扫描失败在 `## 来源` 简要交代。
- 向投资经理汇报“完成”前，必须在 Home 调用 `dalton_check_done(workflow="dalton-earnings-calendar", params={"as_of": "<YYYY-MM-DD>"})`。完成前会检查：
  1. 本轮扫描文件 `dalton/research/earnings-scan-<YYYY-MM-DD>.jsonl` 必须已写入且非空（本轮 `list` 为 0 家时，接受脚本写入的 `status` 为 `"empty_scan"` 空扫描结果），每条带日期的记录要么已官方确认（`status` 为 `"confirmed"`），要么标为“待确认”（`status` 为 `"pending"`，且 `confidence` 为 `"estimated"` 或 `notes` 含“待确认”），或属于本期已发布、下季未公布（`status` 为 `"already_reported"`）；
  2. 台账 `dalton/earnings-calendar.json` 中每个带日期的条目要么已官方确认（`status` 为 `"confirmed"` 且 `date_status="confirmed"`），要么标为“待确认”（`status` 为 `"pending"` 且 `date_status="estimated"`），且本轮已调用 `dalton_publish_earnings_calendar` 发布服务端镜像、调用 `dalton_resolve_signals` 关闭本周日历唤醒信号；
  3. 推送稿 `research/push/<YYYY-MM-DD>-earnings-calendar.md` 已完成两轮 `check_language`。
- `done=false` 时按 `missing` 先补齐再查（扫描文件未写入或日期状态未标明、推送稿缺失或语言审查缺轮次、第 2 轮哈希对不上就补跑 `check_language`）；补不了的缺项只能汇报“未完成”并列出缺项与原因，不得汇报“完成”。

---

## 自动任务 JSON 模板

> 推送由 Dalton 通知模块按用户的<!-- DALTON_CAP:channel_feishu -->飞书<!-- DALTON_CAP_ELSE -->通知<!-- /DALTON_CAP -->开关统一处理，自动任务模板中不写 `"delivery"` 字段；公司价格触发任务在自动维护时统一由 `dalton_coverage_tracking(action="enable", source="coverage_finish", ticker=..., workspace_id=...)` 管理（仅在用户明确要求恢复跟踪时 `source` 传 `"user"`）。

### 1. 每周日历维护（`dalton-earnings-calendar.json`，Home 工作区）

```json
{
  "name": "财报日历每周维护",
  "status": "active",
  "trigger_type": "cron",
  "cron_expression": "0 9 * * 6",
  "timezone": "Asia/Shanghai",
  "instruction": "/dalton-earnings-calendar 全名单 —— 按 skill 流程滚动、扫描（只认官方来源，候选日期标待确认）、用 dalton_schedule_automation(action=\"upsert\", ...) 建/改 tm3/t0/tp1 自动任务、用 dalton_watch_event 同步各公司 watch.events、对账；收尾先调用 dalton_publish_earnings_calendar 发布台账镜像，再调用 dalton_resolve_signals(probe=\"calendar\", ...) 关闭本周唤醒信号，然后写推送稿完成两轮 check_language，最后用 dalton_check_done(workflow=\"dalton-earnings-calendar\", ...) 核对通过后汇报完成。",
  "workspace_id": "home",
  "thread": "new"
}
```

### 2. T-3 财报前瞻（`dalton-<t>-earn-<period>-tm3.json`）

```json
{
  "name": "META FY26Q3 财报前瞻（T-3）",
  "status": "active",
  "trigger_type": "once",
  "next_run_at": "2026-10-23T08:00:00-04:00",
  "timezone": "America/New_York",
  "instruction": "/dalton-earnings-preview META FY26Q3 发布日 2026-10-28 AMC（来源：<IR 链接>）。先读 .agents/skills/dalton-earnings-preview/SKILL.md；收尾按 dalton-agenda 三步。",
  "workspace_id": "<META 工作区 id>",
  "thread": "new"
}
```

### 3. T0 财报快讯（`dalton-<t>-earn-<period>-t0.json`）

```json
{
  "name": "META FY26Q3 财报快讯（T0）",
  "status": "active",
  "trigger_type": "once",
  "next_run_at": "2026-10-28T18:35:00-04:00",
  "timezone": "America/New_York",
  "instruction": "/dalton-earnings-flash META FY26Q3 发布时间 2026-10-28 16:05 ET。先读 .agents/skills/dalton-earnings-flash/SKILL.md。前瞻稿与 predictions.json 在 drafts/、research/ 下最新的 preview-FY26Q3。",
  "workspace_id": "<META 工作区 id>",
  "thread": "new"
}
```

### 4. T+1 财报深度链（`dalton-<t>-earn-<period>-tp1.json`）

```json
{
  "name": "META FY26Q3 财报深度链（T+1）",
  "status": "active",
  "trigger_type": "once",
  "next_run_at": "2026-10-29T20:00:00-04:00",
  "timezone": "America/New_York",
  "instruction": "/dalton-earnings-deep META FY26Q3 发布日 2026-10-28。跑 earnings-deep-update workflow（模型：data/models.json 登记的当前版本；前瞻预测：research/ 下 preview-FY26Q3/predictions.json），结束后按 knowledge-revision.json 写知识层。",
  "workspace_id": "<META 工作区 id>",
  "thread": "new"
}
```
