---
name: dalton-bullbear-tracker
description: "无人值守的公司日常多空跟踪（按 config/<TICKER>.json 支持任意已配置公司）：读工作底稿和本轮材料，判断重要变化；有重要变化时生成卡片，并在接收方确认发送后本地提交（commit）；无重要变化时本地提交并静默。"
report_profiles_provider: "src.dalton.bullbear_tickers:bullbear_report_profiles"
report_profile_inference: ticker
unsupported_ticker_explainer: "src.dalton.bullbear_tickers:explain_unsupported_bullbear_ticker"
shared_helper_scripts: [scripts/md_to_report_cards.py]
helper_report_profiles: [market-alert-ta-screen]
report_profile_labels: {market-alert-ta-screen: {zh-CN: "技术面异动筛选", en-US: "Technical Alert Screen"}}
depends_on_skills: [dalton-thesis-delta, dalton-conventions, dalton-model]
requires_capabilities: [fund_automations]
---

# 公司日常多空跟踪（`dalton-bullbear-tracker`）

无人值守。不提问，不创建子任务，20 分钟内结束。股票代码（ticker）从任务指令取得；凡已在技能目录 `config/<TICKER>.json`（含 `ticker` 与 `card` 样式）配置并有对应规则文件的公司均受支持。每轮先执行第 1 节 `state.py open-runs`，优先处理可补发、核对状态或已完成发送可直接本地提交（commit）的已有运行（恢复步骤不需要读取规则文件）。仅当需要研究已有运行或开始新采集时，再先读 [共用规则](references/common-rules.md)（始终适用），并运行下方 `state.py rules-path`（或直接取 `collect` 返回的 `rules_path` 字段）取得校验后的公司规则路径并读取。脚本会校验工作区路径与符号链接，按「工作区 `research/tracker/rules.md` 优先、技能目录 `references/<ticker小写>-rules.md` 其次」解析，不要自行判断或直接打开未经脚本校验的 `rules.md`。研究判断、工作底稿章节和卡片写法以这两份规则为准。

```bash
python3 .agents/skills/dalton-bullbear-tracker/scripts/state.py rules-path \
  --ticker <TICKER> \
  --workspace-dir <workspace>
```

工作底稿只有 `research/tracker/thesis.md`。导入档案 `research/tracker/imported-<ticker小写>/thesis.md` 只读。工作区根目录的财报 `thesis.md` 和 `data/thesis.json` 保持原样。工作底稿不存在时，说明导入尚未完成，停止本轮；不要改用财报底稿继续研究。

接收方配置在任务的 `metadata.report_profile` 里，配置名（profile）是 `<ticker小写>-tracker`。卡片和工具参数都不写接收方或目标地址。

下面的命令使用沙箱里的技能目录 `.agents/skills/dalton-bullbear-tracker/scripts/`。本轮上下文如果给出了该技能目录的绝对路径，就用那个目录下的同名脚本。采集只用这个目录里的 `collect.py`。每条命令都带 `--ticker <TICKER>`。

## 1. 先恢复未完成的运行

本轮开始时记下时间，第 3 节按共用规则「模型要不要动」判断时从这个时间算本轮用时（从第 3 节恢复的运行同样从本轮开始算）。读工作底稿，确认文件存在。然后列出尚未写入 `research/tracker/updates.log` 的运行：

```bash
python3 .agents/skills/dalton-bullbear-tracker/scripts/state.py open-runs \
  --ticker <TICKER> \
  --workspace-dir <workspace>
```

返回按执行优先级排序的未完成列表 `runs`（已写入 `updates.log` 的运行不在其中），每条都带有 `action`（`commit_local` / `check_status` / `research`）。由于 `open-runs` 不查询服务端，工作区内已有非符号链接 `card.json`（及未写入日志的 `failure_text`）一律标为 `check_status`，并附带 `content_kind`（`cards` 或 `failure_text`），组内按 `run_id` 从新到旧排序。

**首次提交规则（同一次执行只允许新保存一份报告，避免触发 `execution_batch_conflict`（同一次执行批次冲突））：**
- 用原有 `report_run_id` 重发已登记报告，或服务端未保存报告的提交（如提交前直接返回 `card_invalid`（卡片校验未通过）、`card_limit_exceeded`（卡片超过字节或元素上限）），均不计入首次提交额度。
- 本次执行若已保存原报告，新生成的重生成报告（`-rebuild`）留到下一轮再提交。
- 一旦本轮首次保存过一份新报告（含首次保存重生成报告（`-rebuild`）），本轮立即结束，不再继续研究或采集。
- 若任意一条记录为**状态未知**，本轮跳过所有首次提交（含重生成报告（`-rebuild`）的新提交）、研究与采集，仅完成已登记记录的重发或本地提交后结束。

**严格按以下第 1 至 5 步执行：**

1. 处理所有 `action == "commit_local"`（`material` 为 `no`）：逐条按「## 6. 提交」本地提交（`commit --material no`），可连续处理多条。
2. 查询所有 `action == "check_status"` 的服务端状态：对列表中**每一条**都调用 `automation_report(action="status", report_run_id=...)` 查询服务端状态（若该条记录已带 `rebuild_report_run_id`（重生成卡片用的新报告标识），查询这个新标识；否则查询原 `report_run_id`）——**全部查完并分类后再进入第 3、4 步，先分类再首次提交**。
   - 只有返回 `ok` 为 `true` 时才算查到结果：`found` 为 `true` 记为**已登记**，`found` 为 `false` 记为**未登记**；返回错误（如 `report_unavailable` 或缺少 `found` 字段）时再查一次，仍查不到则记为**状态未知**。
   - 若出现任意一条**状态未知**，按上方首次提交规则，仅完成第 3 步中不涉及首次提交的操作后立即结束本轮。
3. 逐条处理所有**已登记**（`ok` 为 `true` 且 `found` 为 `true`）的 `check_status` 记录，数量不限：
   - `content_kind` 为 `cards`（详见下方「卡片文件已经存在时」与「卡片格式或内容被拒时的恢复」）：已确认送达的保留原卡片字节，按「## 6. 提交」本地提交（`commit --material yes`，使用原 `run_id`）；仍为 `pending`、`unknown` 或 `failed` 的用当前有效的报告标识与对应卡片重新提交（`submit`）并用 `status` 核查，确认送达后再本地提交。重发仍失败时，按下方「卡片格式或内容被拒时的恢复」区分明确卡片拒收与可重试失败；若触发新的重生成报告（`-rebuild`）提交，严格遵守上方首次提交规则。
   - `content_kind` 为 `failure_text`（详见下方「`failure_text` 恢复说明」与「## 7. 采集失败」）：**绝不读取 `card.json`，绝不执行 `commit --material yes`**；已确认送达的只用 `state.py save-review --send-status sent --content-kind failure_text` 更新本地发送状态，未送达的用原 `report_run_id` 重新提交失败文本，`submit` 的返回（或随后 `status` 的返回）满足确认条件即为送达，再更新 `send_status`，仍未送达则保留原状。
4. 处理**未登记**（`ok` 为 `true` 且 `found` 为 `false`）的 `check_status` 记录：按上方首次提交规则，仅当本轮尚未首次保存过新报告且没有**状态未知**记录时，取 `run_id` **最新的一条**首次提交，其余留给下一轮：
   - `cards`：读取对应卡片文件（已有 `rebuild_card_json`（重生成卡片路径）时读重生成卡片，否则读 `card_json`），用当前有效的报告标识提交（`submit`）。先看 `submit` 返回：若直接返回下方「卡片格式或内容被拒时的恢复」定义的明确拒收证据，不必再查 `status`，直接按该节处理；仅当 `submit` 未给出明确送达或拒收结果时，再用 `status` 核查。确认送达后按「## 6. 提交」本地提交（`commit --material yes`，使用原 `run_id`）；核查后仍未送达时按该节处理。
   - `failure_text`：绝不读取 `card.json`，按「## 7. 采集失败」用原 `report_run_id` 提交 `failure_text`，`submit` 的返回（或随后 `status` 的返回）满足确认条件即为送达；确认送达后只更新 `send_status` 为 `sent`，不执行 `commit --material yes`。
   - **首次提交完成后立即结束本轮，不进入第 5 步。**
5. 仅当满足上方首次提交规则（本轮未首次保存新报告、无**状态未知**、无**未登记**记录），且第 1、3 步的运行均已处理完成（没有仍未确认送达或核查异常的阻塞运行）时，才继续下一步：
   - 若存在 `action == "research"` 记录，选 `run_id` 最新的一条进入研究；
   - 若没有 `action == "research"` 记录（包括 `runs` 为空），进入「## 2. 采集」。
   （若仍有阻塞运行未处理完成，直接结束本轮，留给下一轮。）

选中的一条 `research_pending`（待研究）为 `true` 时，采集已经完成，还没有评审恢复记录（`review.json`）。先读 [共用规则](references/common-rules.md) 并按上方 `state.py rules-path` 读取公司规则，再沿用该条的 `run_id` 和 `packet_json`，从第 3 节继续读数据包并做研究。不要编造 `material`（是否有重要变化），不要调用报告工具，也不要把它当成已经确认发送。

已有 `review.json` 时，沿用原来的 `run_id` 和 `report_run_id`；若记录里已有 `rebuild_report_run_id`，送达查询与确认都比对这个新标识，本地提交（`commit`）仍使用原来的 `run_id`。

`review.json` 可以先记下 `card_json`（卡片相对路径），再构造卡片。恢复时先看这个相对路径是不是工作区内的普通文件。文件还不存在，或该路径是符号链接时，继续这一轮的研究和卡片构造，沿用同一个 `run_id` 和 `report_run_id`。不要读取这张还不存在的卡片，也不要提交报告（submit）。

`material` 为 `no`：不调用报告工具，直接按第 6 节本地提交（`commit --material no`）。

### `failure_text` 恢复说明

`review.json` 的 `content_kind` 为 `failure_text` 时，**绝不读取 `card.json`**，也不要本地提交（`commit --material yes`）。这条记录可以没有 `packet.json`；没有数据包时不要补造。确认送达的条件：返回里的 `report_run_id` 必须与 `review.json` 完全一致，`content_kind` 明确为 `failure_text`，且 `ok` 为 `true`、`delivery_confirmed` 为 `true`、`status` 为 `sent`。确认送达后，只把 `review.json` 的 `send_status` 更新为 `sent`（`seen.json` 保持原状）；此时该记录不再阻挡后续研究或采集，但也不表示原研究轮已完成。尚未确认送达时，用同一个 `report_run_id` 重新提交（`submit`）一次失败文本，`submit` 的返回满足上述条件即为送达，不必再查 `status`；标识不一致或缺字段时保持原状，不更新为 `sent`。

### 卡片文件已经存在时

卡片文件已经存在（`content_kind` 为 `cards`）时，保持原卡片文件字节。结合第 2 步 `automation_report` `status` 的查询结果，按 `review.json` 重新提交或本地提交：

- 卡片文件已在，但这一份报告的 `delivery_confirmed` 不为 `true`，或 `status` 为 `pending`、`unknown`、`failed`：保留数据包、工作底稿和原卡片字节，用当前有效的报告标识（已有 `rebuild_report_run_id` 时用它，否则用 `report_run_id`）和对应卡片重新提交（`submit`）一次，并用 `status` 核查。
- 接受卡片确认的条件：返回里的 `report_run_id` 必须与当前有效的报告标识完全一致，`content_kind` 明确为 `cards`，且 `ok` 为 `true`、`delivery_confirmed` 为 `true`、`status` 为 `sent`。满足后保留原卡片字节并本地提交（`commit --material yes`）；缺 `report_run_id`、标识不一致或 `content_kind` 不是 `cards` 时，保持原状，留待下一轮核查，`seen.json` 不变。
- 本地把 `send_status` 记为 `sent`，但尚未取得上述同一份报告的确认结果时，只调用 `status`，暂缓本地提交。
- 工具返回的 `code` 为 `not_automation_run`：本次是手动运行。保持本地文件原状，最终回复说明本次不是自动化运行并结束本轮，不附卡片正文。

### 卡片格式或内容被拒时的恢复

重发原卡片仍失败时，仅依据 `status`（或 `submit`）返回里已有的错误字段（`results` 中各目标的 `platform_error_code`（平台错误码）、`error_message`（错误原文）、`error_code`（错误码）以及顶层错误字段）区分两类失败。判断时**先看 `platform_error_code` 和 `error_message` 原文，再看 `error_code` 中的 `unavailable`**（服务暂不可用；网关会把飞书 `200621` 归类为 `unavailable`，并在平台错误码或错误原文里保留详情）：

- **明确的卡片格式或内容被拒（永久被拒）**：仅当所有未送达目标都出现以下明确拒收证据之一时生效：`card_invalid`（卡片校验未通过）、`card_limit_exceeded`（卡片超过字节或元素上限）、飞书错误码 `200621`，或错误原文包含 `parse card json err`（卡片 JSON 解析错误）。
- **可重试失败**：除上述明确拒收证据外的其余情况一律按可重试处理，包括网络超时、连接失败、只有 `unavailable`、缺少错误详情、`invalid_request`（请求无效）、单独的 `http_400`、`230001`（权限不足）、`pending`、`unknown`、`delivery_uncertain`（投递结果不确定）、`http_429`、`http_5xx` 等。遇到可重试失败时保持原状，留给下一轮继续重试。

确认属于明确的卡片格式或内容被拒后，按以下顺序处理：

1. 若尚未重生成过卡片（`review.json` 里没有 `rebuild_report_run_id`）：用当前渲染器从本轮已保存的 `research/tracker/<run_id>/card.md` 重新生成一份卡片到新文件 `research/tracker/<run_id>/card-rebuild.json`（保留原 `card.json` 字节），并以新报告标识 `<原report_run_id>-rebuild` 登记：
   ```bash
   python3 .agents/skills/dalton-bullbear-tracker/scripts/render_card.py \
     --ticker <TICKER> \
     --workspace-dir <workspace> \
     --run-id <run_id> \
     --file research/tracker/<run_id>/card.md \
     --output research/tracker/<run_id>/card-rebuild.json

   python3 .agents/skills/dalton-bullbear-tracker/scripts/state.py save-review \
     --ticker <TICKER> \
     --workspace-dir <workspace> \
     --run-id <run_id> \
     --material yes \
     --summary "<一句话>" \
     --report-run-id <原report_run_id> \
     --card-json research/tracker/<run_id>/card.json \
     --send-status pending \
     --content-kind cards \
     --rebuild-report-run-id <原report_run_id>-rebuild \
     --rebuild-card-json research/tracker/<run_id>/card-rebuild.json
   ```
   按第 1 节「首次提交规则」提交新卡片：
   - 若本轮已保存原报告、存在状态未知记录，或提交返回 `execution_batch_conflict`，保留 `rebuild_report_run_id` 与新卡片文件，留给下一轮首次提交。
   - 否则读出 `card-rebuild.json`（单个对象包成列表 `[CARD]`，数组直接传入），调用 `automation_report(action="submit", report_run_id="<原report_run_id>-rebuild", material="yes", cards=...)`。
   - `submit` 直接返回明确拒收证据时，不必再查 `status`，直接按第 2 条处理；未给出明确送达或拒收结果时再用 `status` 核查。
   - 确认送达后，把 `send_status` 更新为 `sent`，用原 `run_id` 执行 `commit --material yes` 并结束本轮；核查后再次返回明确拒收证据按第 2 条处理，其余未送达情况按第 3 条处理。
2. 仅当重生成后的新卡片**再次返回上述明确拒收证据**，或缺少 `card.md` / 渲染器报错导致**无法重新生成**时：本地记录未送达说明（`send_status=failed`，命令参数 `--send-status failed --send-error "<原因>"`），随后按 `material=yes`、使用原 `run_id` 正常执行「## 6. 提交」（`collect.py commit --material yes`），让这一轮正常结束并写入 `updates.log`，保证后续每天的采集继续推进：
   ```bash
   python3 .agents/skills/dalton-bullbear-tracker/scripts/state.py save-review \
     --ticker <TICKER> \
     --workspace-dir <workspace> \
     --run-id <run_id> \
     --material yes \
     --summary "<一句话>" \
     --report-run-id <原report_run_id> \
     --card-json research/tracker/<run_id>/card.json \
     --send-status failed \
     --send-error "<卡片被拒原因>" \
     --content-kind cards
   ```
3. 重生成后的新卡片若属于可重试失败（未返回明确拒收证据），保留原状，下一轮继续查询并重试 `<原report_run_id>-rebuild`。

已确认送达的 `failure_text` 不恢复成卡片，也不本地提交。按上述第 1 至 5 步及首次提交规则处理完毕后进入后续研究或采集，或直接结束本轮。

## 2. 采集

```bash
python3 .agents/skills/dalton-bullbear-tracker/scripts/collect.py collect \
  --ticker <TICKER> \
  --workspace-dir <workspace> \
  --run-id <YYYYMMDD-HHMM>
```

常规运行省略 `--since`，采集程序会自动读取本任务的进度决定起止日期；需要手动回补特定起始日时再传入 `--since <YYYY-MM-DD>`。`--run-id` 用美东时间 `YYYYMMDD-HHMM`。记下返回的 `run_id`、相对路径 `packet_json` 和 `packet_md`。运行目录是 `research/tracker/<run_id>/`。

完整数据包已存在时，采集程序会恢复该数据包。恢复结果不是失败，不要再采集一次。采集失败可以重试一次。两次都失败时，不要本地提交（commit），`seen.json` 保持原状，按第 7 节发失败报告并结束。

## 3. 读材料并判断

按研究规则读完工作底稿、`packet.md` 和其中的摘录文件（excerpts）。执行数据包里的固定网页查询，用 WebSearch 和 WebFetch。即使内部研究材料没有新增，也要完成新闻、X 和待核实线索。核查写到 `research/tracker/<run_id>/news.md`，保留标题、来源、日期、URL 和检索/原文状态。页面打不开就换来源；仍只有一个来源时写清归属。

AlphaEngine 先看摘要，全文篇数和停止条件按本公司规则，`doc_id` 保持完整。SEC 新公告核对 8-K 条目号（item）、99.1 新闻稿附件和本公司规则里的 10-Q 关键词。X 帖子先判断作者身份，再更新专家记录、观点池和待核实线索。

用编辑工具修改工作底稿里有变化的章节。然后按共用规则「模型要不要动」判断要不要改模型。本轮顺序是：恢复与采集 → 读材料与判断 → 需要时定点修改本方模型 → 判断 `material` → 按第 4、5 节本地提交或写卡片，20 分钟内结束。

保存本轮评审恢复记录（`review.json`）。记录只含运行标识、判断、工作底稿路径和哈希、卡片路径和发送状态，不写凭据、工具完整返回或第二份正文。有重要变化时，可以先记下即将写入的卡片路径，再构造卡片。

```bash
python3 .agents/skills/dalton-bullbear-tracker/scripts/state.py save-review \
  --ticker <TICKER> \
  --workspace-dir <workspace> \
  --run-id <run_id> \
  --material yes \
  --summary "<一句话>" \
  --report-run-id <run_id> \
  --card-json research/tracker/<run_id>/card.json \
  --send-status pending \
  --content-kind cards
```

`material` 为 `no` 时用 `--material no --send-status not_required`，可以不传 `--card-json`。工作底稿哈希由脚本按 `research/tracker/thesis.md` 计算。

同一条 `review.json` 再次保存时，`run_id`、`report_run_id`、已写下的 `card_json` 和已写下的 `content_kind` 保持不变。可以更新 `send_status`，或在卡片格式被拒恢复时补充记录一次 `--rebuild-report-run-id`、`--rebuild-card-json` 和 `--send-error`（未送达原因）。传入另一份原 `report_run_id` 或另一张原卡片路径时，命令失败，原文件字节不变。这样改发送状态不会换成另一份报告。

本轮新作者用以下命令写入账号池，最多新增 3 位：

```bash
python3 .agents/skills/dalton-bullbear-tracker/scripts/state.py x-pool add \
  --ticker <TICKER> \
  --workspace-dir <workspace> \
  --run-id <run_id> \
  --handle <handle> \
  --tickers <TICKER> \
  --reason "<身份与依据>"

python3 .agents/skills/dalton-bullbear-tracker/scripts/state.py x-pool remove \
  --ticker <TICKER> \
  --workspace-dir <workspace> \
  --run-id <run_id> \
  --handle <handle> \
  --reason "<移出原因>"
```

没有 `run_id` 或没有 `packet.json` 时不要改账号池。

## 4. 无重要变化

不调用报告工具。`material=no` 不会形成发送确认，不要等投递。第 3 节保存恢复记录时已经把 `send_status` 记为 `not_required`。确认这一点后，按第 6 节本地提交（`commit --material no`）。最终回复只写 `NO_REPLY`。

## 5. 有重要变化

按研究规则写 `research/tracker/<run_id>/card.md`。构造卡片：

```bash
python3 .agents/skills/dalton-bullbear-tracker/scripts/render_card.py \
  --ticker <TICKER> \
  --workspace-dir <workspace> \
  --run-id <run_id> \
  --file research/tracker/<run_id>/card.md \
  --output research/tracker/<run_id>/card.json
```

脚本只写卡片文件，不联网。正文超过 3,000 字、含图片或表格时会拒绝且不截断。同一运行已有卡片时，只有内容一致才复用；内容不同则保留原字节。已保存或已发送的卡片不要改写。

读出 `card.json`，得到一个对象 `CARD`。直接调用 `automation_report` 工具，不要从 Python 脚本导入，也不要用 Bash 调用这个工具：

```python
automation_report(action="submit", report_run_id=RUN_ID,
                  material="yes", cards=[CARD])
automation_report(action="status", report_run_id=RUN_ID)
```

`config` 以及用户、工作区、线程、运行和自动化身份由服务器注入，调用时不传。`cards` 是只含这一张卡片的列表。

返回是 JSON 字符串。只有返回里的 `report_run_id` 与当前有效的报告标识（有 `rebuild_report_run_id` 时比对它，否则比对 `review.json` 的 `report_run_id`）完全一致，`content_kind` 明确为 `cards`，并且 `ok` 为 `true`、`delivery_confirmed` 为 `true`、`status` 为 `sent`，才可以按原 `run_id` 本地提交（`commit --material yes`）。缺字段或标识不一致时保持原状，留待下一轮核查，`seen.json` 不变。`ok` 或 `created` 只说明报告已保存。`status` 只读取，不发送。

同一 `report_run_id` 的已保存正文保持不变。不同正文返回 `report_conflict`。同一次执行只有一份报告。卡片已经保存后，保持 `cards` 类型，不用 `failure_text` 替代。若 `submit` 在保存前直接返回 `card_invalid` 或 `card_limit_exceeded`，服务端未保存报告（不计入「首次提交」额度），直接依据本次 `submit` 返回按第 1 节「卡片格式或内容被拒时的恢复」处理，不必再查 `status`。其余发送未确认情况，用当前有效的报告标识和对应 `cards` 再提交报告（submit），并复查 `status`；若复查后未返回第 1 节定义的明确拒收证据，保留数据包、工作底稿和原卡片，下一轮先恢复；若返回明确拒收证据，按第 1 节「卡片格式或内容被拒时的恢复」与「首次提交规则」处理（本次执行若已保存原报告，重生成报告（`-rebuild`）留到下一轮再提交）。

报告已经 `sent` 时，只复查 `status`，保留原卡片。全部接收方确认后，用同一个原 `run_id`、原 `report_run_id` 和原 `card_json` 把 `review.json` 的 `send_status` 更新为 `sent`，`content_kind` 仍为 `cards`，再用原 `run_id` 本地提交（commit）。最终回复只写 `NO_REPLY`，不重复卡片正文。

## 6. 提交

`seen.json` 只在本地提交（commit）成功时更新。

```bash
python3 .agents/skills/dalton-bullbear-tracker/scripts/collect.py commit \
  --ticker <TICKER> \
  --workspace-dir <workspace> \
  --run-id <run_id> \
  --material yes \
  --summary "<一句话>"
```

无重要变化时把 `yes` 换成 `no`。summary 用工作底稿变更记录里的那一句。

## 7. 采集失败

两次采集都失败，或采集还没有写出 `packet.json` 时，不要本地提交，不要补造 `packet.json`。若本轮**没有**保存或首次提交过其他报告，先写下失败恢复记录，再提交（`submit`）失败报告，`cards` 省略：

```bash
python3 .agents/skills/dalton-bullbear-tracker/scripts/state.py save-review \
  --ticker <TICKER> \
  --workspace-dir <workspace> \
  --run-id <RUN_ID> \
  --material yes \
  --summary "<一句话>" \
  --report-run-id <RUN_ID> \
  --send-status pending \
  --content-kind failure_text
```

这里的 `--material yes` 只标记失败报告，不授权本地提交（`commit --material yes`）。失败文本里的股票代码用本轮 `<TICKER>`：

```python
automation_report(
    action="submit",
    report_run_id=RUN_ID,
    material="yes",
    failure_text="<TICKER> 跟踪本轮采集失败：原因，下一轮自动重试",
)
```

`RUN_ID` 用已经产生的 `run_id`；采集还没有 `run_id` 时，用当天美东日期组成稳定标识 `<ticker小写>-collect-YYYYMMDD`。失败文本的确认要求返回里的 `report_run_id` 与这条记录完全一致，并且 `content_kind` 明确为 `failure_text`。对上之后，用同一个 `run_id`、`report_run_id` 和 `--content-kind failure_text` 把 `send_status` 写成 `sent`。这不表示本轮研究已经处理完成，不要因此本地提交（`commit --material yes`），`seen.json` 保持原状。标识不一致或缺字段时保持原状。失败文本已确认发出后，最终回复只写 `NO_REPLY`。失败文本未能保存时，最终回复只留这一行失败说明，不附卡片正文。工具返回的 `code` 为 `not_automation_run` 时，按第 1 节处理，不要把 `status` 字段当成这个结果。

## 8. 通用 Markdown 转卡片工具

配置了 `metadata.report_profile` 且直接通过 `automation_report` 提交正文卡片的自动化任务，可用同目录的 `md_to_report_cards.py` 将任意 Markdown 文件转为合法的飞书卡片 2.0（Card Schema 2.0）JSON 数组：

```bash
python3 .agents/skills/dalton-bullbear-tracker/scripts/md_to_report_cards.py \
  <报告.md> --title-from-first-line --out <cards.json>
```

脚本复用本目录 `render_card.py` 的共享分卡渲染器，按飞书硬上限（每卡 30,720 字节、200 元素、5 个表格）自动分卡，移除本地图片路径与 `IMG:` 标记并在末卡末尾注明「图表见 Dalton」。传 `--title "<标题>"` 可覆盖首行标题，省略 `--out` 时直接向标准输出打印卡片数组；使用 `--out` 时读取输出文件并把解析后的数组直接传给 `automation_report(action="submit", ..., cards=<数组>)`。
