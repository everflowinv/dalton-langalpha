---
name: dalton-knowledge
description: "维护覆盖公司或行业工作区的结构化知识层（公司/行业画像、核心论点、多空焦点、经营驱动、经验教训、研究议程、模型登记与判断日志）并保持读写一致。需要查阅既有认知或通过受控工具更新知识文档时使用；按需读写，轻量快速。"
depends_on_skills: [dalton-conventions, dalton-idea-generation]
---

# Dalton 知识层维护（Knowledge Layer）

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.

每家覆盖公司对应一个工作区（文件夹名 = ticker，如 `META`）；每个覆盖行业/主题/产业链对应一个绑定 sector 覆盖单元的工作区（见 §1b）。人读的中文 Markdown 放在工作区根目录，机器读的真值 JSON 放在 `data/` 下并写入 Postgres `dalton_knowledge_versions` 版本表。

## 1. 工作区文件地图

| 路径 | 角色 | 写入方式 |
|---|---|---|
| `agent.md` | 公司目标、一句话判断与文件索引；`<!-- dalton:summary:start ... -->` 至 `<!-- dalton:summary:end -->` 为服务端托管块 | 托管块由 `knowledge_update` 自动刷新；自由区可用 `Edit` 维护 |
| `thesis.md` / `data/thesis.json` | 核心支柱（3–5 条）、confirm/warn/break 阈值、只追加证据台账、`market_view`（市场观点与预期观察）、`house_view`（方向、确信度、行动分类、限制变量、买点价带、改判条件）、`underwriting`（三情景赔率卡与三层保护）与正式版本；v2 结构化写入完整样例见 `references/structured-write-example.md`；为不熟悉的行业设支柱和跟踪指标时，先看 `references/sector-signals.md` 里各行业的领先指标和预警信号 | `knowledge_update(doc="thesis", ...)`（先 `dry_run=True` 看赔率摘要，再正式写） |
| `debate.md` / `data/debate.json` | 当前 Top Debates（分歧变量、多方、空方、最强反驳、我方判断、改判条件） | `knowledge_update(doc="debate", ...)` |
| `drivers.md` / `data/drivers.json` | 关键业务驱动、领先指标最新读数、EPS/倍数敏感度 | `knowledge_update(doc="drivers", ...)` |
| `management.md` / `data/management.json` | 管理层团队、指引风格（Beat 率/中位 Surprise 由服务端计算）、指引对实际历史 | `knowledge_update(doc="management", ...)` |
| `lessons.md` / `data/lessons.json` | 经验教训与来源纪律（含适用条件、反例；只可 `retract` 撤回，不可删除） | `knowledge_update(doc="lessons", ...)` |
| `agenda.md` / `data/agenda.json` | 待解研究问题、近期验证点、催化剂日历（非官方来源日期标 `estimated`/待确认）、唤醒条件 | `knowledge_update(doc="agenda", ...)` |
| `data/company.json` | 公司基本资料、覆盖层级（core/watch）、覆盖阶段、同业与基准 ETF（各层级默认建模规则见 `.agents/skills/dalton-conventions/references/analyst-levels.md` §3） | `knowledge_update(doc="company", ...)` |
| `data/models.json` | `model/<TICKER>-model-v<NN>.xlsx` 版本登记与关键输出单元格 | `knowledge_update(doc="models", ...)` |
| `verdicts.md` | 最近 60 条事件五词结论日志（全量在 `dalton_verdicts` 表） | `knowledge_append_verdict(...)` |

### 模型登记的可选字段（公司与行业工作区通用）

`data/models.json` 每个版本记录除 `id`、`path`、`created_at`、`reason` 外，可按需填写下列字段。字段都可省略，旧记录照常有效；完整样例见 `references/structured-write-example.md` 第 1 节。

- **关键输出 `key_outputs[]`** 每项可加：
  - `kind`（位置 `models.versions[].key_outputs[].kind`）：`output` 表示结果类数字，如收入、经营利润、稀释 EPS、每股价值；`driver` 表示驱动假设，如增速、利润率、资本开支。不写时按结果类读。
  - `basis`：口径，如 GAAP（通用会计准则）、Non-GAAP（非通用会计准则）、公司披露、估算。
  - `shared_id`：共用输出 id，只用小写字母、数字、下划线，如 equity_value。其他模型引用这个数时用它定位。
- **`actuals_through`**：模型已填入实际财报的截止期间 `{period, period_end, source}`（`period` 必填，`period_end` 和 `source` 可省略）；登记时间看同一版本的 `created_at`。
- **`shared_inputs[]`**：本模型引用的其他模型共用输出。每项只有 `name` 和 `ref` 必填，其余按需填写：
  - `ref`：跨知识引用。`workspace_id` 填拥有方工作区 ID（目标已登记覆盖单元时可补 `unit_id`）；`doc_key` 填 models；`version_no` 填拥有方模型登记的知识版本号（`knowledge_read(doc="models")` 返回的版本号，与模型文件名里的 vNN 是两回事）；`entry_id` 填拥有方的 `shared_id`；`relation` 填 `assumes` 表示直接沿用，填 `derived_from` 表示换算后采用。
  - `cell`：本模型里放这个数的输入格。
  - `owner_label`：报告里显示的拥有方代码与模型文件版本，如 ABC v03。
  - `owner_value`、`unit`、`period`：引用时拥有方的取值、单位与期间；对账项（带 `pair_id`）的 `unit` 和 `period` 填换算后的单位和期间（与 `own_value` 对应）。
  - `own_value`：本模型实际取值。
  - `adopted`：`true` 表示采用拥有方的假设，按 `derived_from` 换算后继续采用也算 `true`；`false` 表示本模型另取了独立假设值，理由写在 `note`。
  - `note`：换算口径，或另取独立值（`adopted` 为 `false`）的理由，一句话。
  - 对账对字段（可选）：`pair_id`（小写字母、数字、下划线，同一条经济关系的各项共用同一编号；对账项填换算后的 `own_value`、`unit` 和 `period`）、`side`（位置 `models.versions[].shared_inputs[].side`：`a` 或 `b`，标出属于对账对哪一侧；仅两项时可省略）、`tolerance`（容许差额，与 `own_value` 同单位，大于等于 0；省略时按较大一侧的 0.5% 计）。
- **关联议程**：写入模型共用假设的待复核问题时，`agenda.open_questions[].origin` 填 `model`（拥有方模型改版后，本模型复核是否继续采用）。
- **`prior_forecast_check`**：业绩更新时的事后对账，核对上一版模型对刚披露期间的预测与实际值，结构为 `{period, prior_version, items[]}`（三项均必填，`prior_version` 填上一版本的 id，如 v1）。`items[]` 每项必填 `name`、`forecast`（上一版预测）、`actual`；按需填写 `consensus`（财报前一致预期）、`unit`，以及 `closer`（位置 `models.versions[].prior_forecast_check.items[].closer`）：`house` 表示本方模型更接近实际，`consensus` 表示一致预期更接近，`tie` 表示一样接近。

## 1b. 行业工作区（sector profile，P1）

启用 `colleague_sharing` 的部署向内部成员和管理员开放覆盖单元；工作区绑定了 **active 的 sector 覆盖单元**时，知识层切换为**行业 profile**，否则一律按公司处理（§1 的公司文件地图）。判定特征：`knowledge_read(doc="sector")` 可读，写 `management`/`company` 会被工具拒绝并说明"行业覆盖单元（sector profile）"。

| 路径 | 角色 | 与公司的差异 |
|---|---|---|
| `sector.md` / `data/sector.json` | 单元画像：定义、研究边界、地区/市场范围、产业链、wiki 标识、研究时区、覆盖阶段、**成员公司清单** | 替代 `company.json`；字段速查见 `.agents/skills/dalton-init-sector/references/sector-fields.md` |
| `thesis.md` / `data/thesis.json` | 行业核心假设、周期位置、预期差、确认/证伪阈值、只追加证据台账 | 结构与不变量同公司；**不强制公司目标价等公司专属字段**（`house_view.target` 不写，首期不做行业 House View） |
| `drivers.md` / `data/drivers.json` | 行业供需/量价/产能/资本开支驱动与指标读数 | 行业指标看板从 drivers 生成，不另建指标账本 |
| `debate` / `lessons` / `agenda` / `models` / `verdicts.md` | 同公司 | 行业议程用宏观/政策/数据发布语义；结论沿用五词结论 |
| ~~`management.md` / `data/management.json`~~ | 公司专属，**行业工作区不创建**（调用即被拒） | — |
| ~~`data/company.json`~~ | 公司专属，**行业工作区不创建**（调用即被拒） | — |

成员清单维护规则：

- **唯一权威来源是 `data/sector.json` 的 `members`**（P2 的行业—公司关联表 `dalton_sector_members` 是它在同一事务内的查询投影）；不要在别处另抄一份名单。
- 成员只登记 `name`（必填）、可选 `ticker` / `unit_id` / `note` / `scope`（关联范围，如"只计 AI 加速卡收入"）/ `reason`（为什么关联）/ `valid_until`（有效期）与 `workspace_created`；**登记成员不自动创建公司工作区**——由 Home 决定是否建，建好后把该成员 `workspace_created` 改为 true。一家公司可以出现在多个行业的成员清单里（各关系可标不同 scope），但公司知识和自动化只有一套。
- **不得给行业编 ticker**：`ticker` 只用于确有证券代码的成员公司；行业单元本身永远没有 ticker，也不会被证券类跟踪/探针当成公司（身份由覆盖单元注册表决定，不是名字）。
- 初始化一个行业工作区用 `.agents/skills/dalton-init-sector/`。

### 跨知识引用（行业层 P2，可选字段）

`thesis` 的支柱和证据条目可带 `knowledge_refs` 数组，每项指向另一覆盖单元/工作区某个知识版本里的条目：`{unit_id?, workspace_id, doc_key, version_no, entry_id, relation}`，`relation` ∈ `supports` / `contradicts` / `assumes` / `derived_from`（目标未登记覆盖单元时省略 `unit_id`）。引用是带版本的稳定锚点：被引方后续改版不改动已写的引用。规则：

- **公司采用行业假设**：在公司 thesis 对应支柱的 `knowledge_refs` 记 `relation=assumes`（指向行业 thesis 的支柱 `P<n>` 与当时版本）。行业支柱改版后，本公司 agenda 会自动收到一条"待复核"（origin=sector）——**采纳与否由公司分析师显式决定**，采纳时更新该 `knowledge_refs` 指向新版本，不采纳则记录理由；待复核项不会自动改公司论点。
- **公司证据与行业观点矛盾**：在该证据的 `knowledge_refs` 记 `relation=contradicts`（指向行业条目）。行业 agenda 会收到一条"更新候选"（origin=company）；行业分析师核验代表性与适用范围后自行决定是否更新行业结论。
- **行业引用公司证据**：行业 thesis 证据可记 `relation=supports` / `derived_from` 指向公司证据条目；多家公司引用同一份协会数据不算多份独立证据，口径与期间照实拆。
- 同一事件只联动一次（按 源工作区+文档+版本+条目+关系 去重）；联动只在有权限的目标上发生（同一所有者或已有共享授权）。


## 2. 按需读取顺序

1. **回答 PM 问题**：先读 `thesis.md` 和 `debate.md`，再按需读 `drivers.md` 和 `verdicts.md`。
2. **事件或预检唤醒**：先读 `agenda.md`，再读唤醒原因关联的支柱与驱动。
3. **撰写正式报告**：先读 `thesis.md`、`debate.md`、`management.md` 及 `model/` 当前版本。

## 3. 硬性不变量与支柱合成规范（1–4 条违反时工具拒写，3.1 节为共享方法论规范）

1. **证据台账只追加（`append_only_violation`）**：`thesis.evidence` 的已有条目必须原样保留在原位置；更正旧证据时，用 `append` 新增一条并填 `supersedes: "E-YYYYMMDD-NN"`。
2. **正式版本只经发布写入（`official_is_publish_only`）**：`thesis.official` 代表 PM 批准的正式 House View 快照，只能由 `publish_report(..., updates_thesis=True)` 写入，工具路径一律禁止修改。
3. **目标价与模型证据引用（`target_needs_model_cell` / `model_needs_model_cell` / `model_tier_1_forbidden`）**：已填写 `thesis.underwriting`（三情景赔率卡）时，`house_view.target` 可不带 `model_ref`（仅提示警告，快速覆盖与无模型阶段直接用 `underwriting.states[].calc` 的 `method="eps_pe"` 或指向计算类证据的 `method="reference"`）；未填写 `underwriting` 而直接写 `house_view.target` 时，必须包含 `model_ref: {"kind": "model_cell", "path": "model/<TICKER>-model-v<NN>.xlsx", "cell": "Model!F42"}`，且该模型文件已登记在 `data/models.json` 的 `versions` 中；`source.type="model"` 的证据同样必须引用 `source.ref.kind="model_cell"`（含 `path` 与 `Sheet!Cell`），且默认 tier 为 2–3，**禁止标 tier 1**。
4. **写证据必填 `figures`，且 `source.ref` 指向一手文件或 `prov`**：写入 `thesis.evidence` 的每条证据都必须填写 `figures` 数组——将该条证据 `fact` 中的每个事实数字逐项拆出，每项必填 `metric`（中英文指标名称，如 `"广告收入"`、`"Family DAP 同比增速"`）、`value`（数值）、`unit`（仅限枚举值 `"USD"` / `"USD_mn"` / `"USD_bn"` / `"HKD"` / `"HKD_mn"` / `"HKD_bn"` / `"CNY"` / `"CNY_mn"` / `"CNY_bn"` / `"CNY_100mn"` / `"pct"` / `"bp"` / `"x"` / `"count"` / `"count_mn"` / `"per_share"` / `"other"`，百分比填 `"pct"` 而非 `"%"`）、`period`（如 `"3Q26"`、`"FY2026"`、`"1H26"`、`"LTM"`、`"NTM"`、`"spot"`）、`label`（仅限六值枚举 `"reported"` / `"company_guidance"` / `"consensus"` / `"estimate"` / `"assumption"` / `"research_judgement"`，中文指标名放进 `metric`），供 `check_draft` / `publish_report` 通过 `evidence:E-YYYYMMDD-NN` 做结构化数字核验；`source.ref` 必须指向一手文件或 `prov` 记录（如 `source.ref.kind="filing"`、`"provenance"`、`"model_cell"`、`"url"` 或 `research/` 下的支线取证笔记），严禁指向本次的报告初稿或草稿（`drafts/...`）。同时按实际掌握情况补填证据对比字段：`prior_expectation`（我方此前预期）、`market_expectation`（市场预期，含 `text` 与取数日期 `vintage`）、`interpretation`（一句话解读）、`impact`（对支柱或模型的影响）与 `follow_up`（后续跟进动作）。
### 3.1 支柱规范、状态八词、合成对齐与授权状态（共享方法论规则，所有改写 `thesis.pillars` 的技能共用）

- **每条支柱必须可证伪**：写清可观测的验证指标以及确认、预警、证伪三条量化阈值，避免写成无法检验的口号。
- **支柱状态八词（`status`）**：`strengthening`（强化）、`intact`（成立）、`watch`（观察）、`impaired`（受损）、`broken`（证伪）、`changed`（逻辑转向）、`untested`（待验证）、`retired`（退役）。
- **合成状态（`aggregate_status`）对齐规则**（由核心支柱 `priority="core"` 决定；校验器当前在核心支柱为 `impaired` / `broken` 而 `aggregate_status` 仍为 `strengthening` / `intact` 且未填 `aggregate_override` 时输出警告、不拒写，研究口径统一按以下四级优先级从高到低判定）：
  1. 任一核心支柱为 `broken` → `aggregate_status` 设为 `broken`；
  2. 否则任一核心支柱为 `changed` → 设为 `changed`；
  3. 否则 ≥2 条核心支柱为 `impaired` → 设为 `impaired`；
  4. 否则仅 1 条核心支柱为 `impaired` → 最高为 `watch`，除非在 `aggregate_override` 中写出有明确量化证据支撑的抵消理由。
- **授权状态（`provenance`）三值**：`inherited`（沿用历史研究或旧论点迁移）、`draft`（分析师草拟，尚未经 PM 批准）、`approved`（已由 PM 批准成为正式观点）。`provenance` 只记录是否获批，与证据质量（`quality`）相互独立。

## 4. `knowledge_update` 操作语言（Ops）示例

调用前先调用 `knowledge_read(doc=...)`，取返回的 `latest_version_no` 作为 `base_version`（返回 `null`＝库里没有该文档，就传 `null`）；**不猜、不复用旧值，也不要去读 `data/<doc>.json` 找版本号（那个文件里没有版本号）**。对于 `thesis`（含 `underwriting` 赔率卡）或批量更新草案，**必须先传 `dry_run=True` 查看赔率计算摘要与校验结果**（不保存版本、不渲染文件；当 `doc="thesis"` 且含 `underwriting` 时，工具会直接返回赔率计算摘要，含三情景价格区间、达标终值、两行测试权重所需概率、全部权重组合是否都过最低回报要求、最不利情景相对基准股价的不利变动幅度、估值倍数变动占目标回报比例与基准股价是否过期；`knowledge_read(doc="thesis")` 也会在 `underwriting_summary` 字段返回同一份摘要），核对 `breakeven_verdict` 与 `conviction` 上限无误后再传 `dry_run=False` 正式提交。注意：**一旦往 `thesis` 写任何一个 v2 字段（`market_view`、`underwriting` 或 `house_view` 的 `actionability` / `horizon_months` / `binding_constraint` / `flip_conditions`），整份 `thesis` 就会按 v2 规则校验，必须把 `market_view`、`house_view`、`underwriting` 的必填字段一次写齐**；完整字段路径、枚举值与过检 JSON 样例统一见 `references/structured-write-example.md`。**不要用"试一次看报什么错"来探测 schema**（2026-10-30 复盘：NOW 给 `lessons` 根级多传 `as_of` 被拒、GOOGL 直接改 append-only 记录后又猜版本号、DASH 一次 16 条校验错误）：每个 doc 的根级字段是封闭集合（`additionalProperties=false`），校验错误里的 `Expected structure` 就是 schema，按它改，不要换字段名再猜；只追加的记录（如 `thesis.evidence`）不能原地修改，更正走 `append` + `supersedes`。所有列表元素按 `id` 寻址；新增元素省略 `id` 时由服务端自动分配（如 `P1`、`E-20261018-01`、`D1`、`K1`、`G-001`、`L-001`、`Q-001`、`V-001`）。

```json
[
  {
    "op": "append",
    "path": "/evidence",
    "value": {
      "period": "3Q26",
      "source": {
        "type": "filing",
        "identity": "META 3Q26 10-Q",
        "tier": 1,
        "ref": {"kind": "filing", "form": "10-Q", "accession": "0001326801-26-000045"}
      },
      "fact": "3Q26 广告收入达 594 亿美元，Family DAP 同比增长 6%，广告展示量 +10%，平均单价 +11%",
      "figures": [
        {"metric": "广告收入", "value": 59.4, "unit": "USD_bn", "period": "3Q26", "label": "reported"},
        {"metric": "Family DAP 同比增速", "value": 6.0, "unit": "pct", "period": "3Q26", "label": "reported"},
        {"metric": "广告展示量同比增速", "value": 10.0, "unit": "pct", "period": "3Q26", "label": "reported"},
        {"metric": "广告平均单价同比增速", "value": 11.0, "unit": "pct", "period": "3Q26", "label": "reported"}
      ],
      "pillar_ids": ["P1"],
      "signal": "confirming",
      "quality": "high"
    }
  },
  {
    "op": "set",
    "path": "/pillars/P2/status",
    "value": "watch"
  },
  {
    "op": "set",
    "path": "/house_view",
    "value": {
      "stance": "long",
      "conviction": "medium",
      "summary": "广告核心变现稳健，但 FY26 Capex 上沿压制短期自由现金流倍数",
      "variant_perception": "市场过度线性外推折旧压力，忽视推荐模型带来的广告单价提升",
      "target": {
        "value": 680.0,
        "currency": "USD",
        "method": "FY26E 24x P/E",
        "model_ref": {
          "kind": "model_cell",
          "path": "model/META-model-v01.xlsx",
          "cell": "Valuation!F18"
        }
      },
      "updated_at": "2026-10-18T12:00:00Z"
    }
  }
]
```

其他常用操作：
- **补填历史指引实际值**：`{"op": "set", "path": "/guidance_history/G-001/actual", "value": {"value": 51.2, "unit": "USD_bn", "reported_at": "2026-10-30", "ref": {"kind": "evidence", "evidence_id": "E-20261030-01"}}}` 及 `{"op": "set", "path": "/guidance_history/G-001/outcome", "value": "above_high"}`。
- **支柱退役**：`{"op": "retire", "path": "/pillars/P4", "value": {"reason": "业务分部已重组，并入 P1"}}`。
- **撤回经验教训**：`{"op": "retract", "path": "/lessons/L-002", "value": {"reason": "后续两个季度反例证明该规律不再适用"}}`。

## 5. 事件五词结论（`knowledge_append_verdict`）

每次查看新证据（财报、公告、异动、卖方新观点、专家访谈）的研究会话结束时，必须调用 `knowledge_append_verdict` 记录五词结论之一，并明确下一项验证点（`next_validation`）：

| 正式词形（写入 JSON） | 中文显示 | 适用情形 |
|---|---|---|
| `NO_CHANGE` | 无变化 | 噪音或已被价格/现有预期充分反映，支柱与预期差不变 |
| `THESIS_STRENGTHENED` | 强化 | 核心支柱得到 1–3 级证据验证，确认阈值命中 |
| `THESIS_WEAKENED` | 削弱 | 支柱出现预警信号或偏离预期路径，但尚未触发证伪阈值 |
| `THESIS_BROKEN` | 证伪 | 触发核心支柱 `break` 阈值，必须同步修订支柱状态与 House View |
| `NEW_THESIS` | 新论点 | 业务驱动或分歧框架发生结构性变化，立新支柱或新 Debate |

## 6. 直接修改提示的合入与来源纪律

- **处理直接修改提示**：若 `agent.md` 托管块提示 `⚠ data/<doc>.json 被直接修改` 或 `ℹ <doc>.md 被直接修改`，先读对应的 `history/<doc>/...-edited.md` 或 `data/<doc>.json`，用 `knowledge_update` 将有效修改正式合入，消除告警。
- **来源层级（Tier 1–6）与 `source.type` 枚举**：
  - Tier 1：`filing`（监管财报：10-K/10-Q/8-K/20-F）
  - Tier 2：`company_release`（公司官方公告/新闻稿/IR 演示文稿）、`transcript`（电话会/业绩会转写<!-- DALTON_CAP:alphaengine -->，包括 AlphaEngine ASR 稿<!-- /DALTON_CAP -->；若为卖方回访转写可记 tier 3）
  - Tier 3：`broker_report`（署名卖方研报）、`consensus`（一致预期，如 Yahoo Finance / Visible Alpha / 彭博一致预期，直接记 `consensus` 而不必硬塞进 `broker_report`）
  - Tier 4：`official_data`（官方/行业协会统计）
  - Tier 5：`expert`（专家访谈，**只写身份如"前 Meta 广告产品总监"，严禁写个人姓名**）、`internal_note`（团队内部对话或纪要，默认 tier 5，视引述内容可记 3–5）、`market_color`（市场预期观察，如 <!-- DALTON_CAP:sales_notes|tmtb -->sales color / TMTB / 买方 bogey<!-- DALTON_CAP_ELSE -->卖方市场点评 / 买方 bogey<!-- /DALTON_CAP -->，默认 tier 5，用于回答"市场在交易什么"，不可单独支撑核心支柱的经营事实）
  - Tier 6：`news`（新闻报道，仅作线索）
  - 特殊类型：`model`（本方模型推导，默认 tier 2–3，**必须引用模型单元格 `source.ref.kind="model_cell"` 且禁止标 tier 1**）、`legacy_thesis`（历史迁移论点，旧数据兼容，tier 3–5）。
- **严谨表述**：本轮未取到某项数据，只能写"本轮未取得"，严禁推断为"公司未披露"。
