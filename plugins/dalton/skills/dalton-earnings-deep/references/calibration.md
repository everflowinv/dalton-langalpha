# 财报后前瞻对账与 Thesis 校准规则（`calibration.md`）

本文件定义 `dalton-earnings-deep`（PS.9 阶段 2）的三项必做任务：**① 前瞻预测逐条对账（`reconcile.md` 与 `reconcile.json`）、② Thesis 支柱财报后校准与反漂移检查（`thesis-calibration.md`）、③ 管理层指引兑现记录更新（`management-delta.md`）**，以及最终汇总生成的 **`knowledge-revision.json`** 规范。

> **正文呈现边界**：前瞻预测对账、论点支柱校准、管理层指引兑现的**逐条表格与明细一律留在内部文件**（`reconcile.md`、`thesis-calibration.md`、`management-delta.md`）中；深度报告正文（`## 投资逻辑的验证`）**对三项各用一两句话写核心结论**（正文用知识层渲染的中文写信号词、状态词与事件五词终判，并交代五种漂移排查结果、对账错因总结与管理层指引可信度，不写 `P1` 等内部编号、英文枚举或内部文件名）。

---

## 一、前瞻预测逐条对账规则（`reconcile.py` → `reconcile.md` + `reconcile.json`）

### 1. 逐条核对与三档判定
读取财报前 T-3 生成的 `predictions.json`，使用 `scripts/reconcile.py` 将每条预测与当季一手披露实际值（或最新官方指引）逐一比对，输出固定列对账表至 `research/<D>-deep-<quarter>/reconcile.md`，同时将错判与部分命中的条数写入 `research/<D>-deep-<quarter>/reconcile.json`（格式为 `{"wrong": <错的条数>, "partial": <部分的条数>}`；若本次财报前无 `predictions.json`，`reconcile.json` 写 `{"wrong": 0, "partial": 0}`）：
`指标（期间｜口径）｜我们的预期｜一致预期｜实际｜对/错/部分｜错因`

每条预测必须明确给出以下三档判定之一，**严禁模棱两可或跳过错判条目**：
- **`对`**：实际结果落在 `our_expectation` 预测区间内（或点预测误差在合理容差内且方向、机制完全吻合）；
- **`部分`**：核心方向判断正确，但幅度超出/不及预期区间，或总量猜对但内部结构（如量价拆分、分部贡献）与预想机制不符；
- **`错`**：实际结果与 `our_expectation` 方向相反或偏离区间，核心驱动机制被证伪。

### 2. 四类错因归类与 `lessons` 提取（强制）
凡判定为 **`错`** 或 **`部分`** 的预测，必须在“错因”栏归入以下四类之一，并写出具体业务原因：
1. **`数据错`**：财报前依赖的高频跟踪、渠道调研或第三方样本存在代表性偏差、口径不一致或时间窗口错位；
2. **`模型错`**：业务量传导到收入/利润率的转化率、经营杠杆、费用刚性、税率或汇兑弹性测算有误；
3. **`判断错`**：对竞争格局、客户需求持续性、新品爬坡速度或管理层资本配置意图的定性判断失误；
4. **`意外事件`**：财报窗口期内发生不可预见的监管处罚、地缘政策突变、一次性诉讼和解或突发供应链中断。

**转化为 `lessons` 候选**：每条“错”或“部分”必须提炼为一条结构化经验教训，包含：
- `lesson`：一句话规律总结；
- `root_cause`：`data_error` / `model_error` / `judgment_error` / `exogenous_shock`；
- `applicable_when`：该教训在未来什么场景下适用；
- `counterexample_or_limit`：什么条件下该规律不成立（避免过度泛化）。

### 3. 连续两个季度同向偏差规则
对照工作区历史对账记录与 `management.md`：
- 若发现在**同一类指标**（例如下季收入指引、核心分部营业利润率）上，管理层指引或我方预测**连续两个季度朝同一方向偏差**（例如实际收入连续两季超越管理层指引中点约 2%–3%），必须将该规律显式写入：
  - `management` 文档的 `guidance_style` / `credibility_notes`（服务端会自动重算 `beat_rate` 与 `median_surprise_pct`）；或
  - `drivers` 文档的对应驱动说明（例如“该公司下季收入指引中点一贯保守约 2%，测算隐含门槛时须加回历史中位 beat”）。

---

## 二、Thesis 财报后校准规则（`thesis-calibration.md`）

对工作区 `thesis.md` 的每个支柱做财报后校准，规则就是本节以下各条。

### 1. 第一步：盈利质量拆解与 EPS 质量触发筛查（防假 Beat）
在将当季业绩作为任何支柱的证据之前，必须先做 **EPS 质量筛查**，逐项检查以下触发条件：1）EPS 超预期幅度显著大于收入或经营利润超预期幅度；2）一致预期口径（GAAP / Non-GAAP）与报告口径不清或不一致；3）有效税率大幅偏离指引或历史常态；4）股票回购缩减分母、外汇顺风、一次性非经营收益或 KPI 定义修改贡献主要超预期。若命中任一项且可量化，须在正文中展开五行经常性 EPS 桥（缺少拆解证据时写明缺项）；**全部未命中时，直接写“未发现实质盈利质量触发项”**。
- **硬约束**：若当季 EPS Beat 完全由低税率、回购或一次性项目贡献，该次 EPS 超预期本身不得用作任何经营性 Thesis 支柱的 `confirming` 证据；各支柱仍按各自对应的经营指标与阈值独立判断。

### 1b. 会计与披露红旗、管理层可信度
- **会计与披露红旗**：出现下列任何一项（新出现或较已登记状态实质恶化），在写入知识层证据台账时：新证据直接按较低 `quality`（`"medium"` 或 `"low"`）入账；重评已有证据条目时遵循台账只追加原则（不原位修改历史条目），追加一条带 `supersedes` 指向原条目 ID（如 `E-YYYYMMDD-NN`）且降低 `quality` 的新条目，并在 `agenda` 里建一条带日期的跟进事项：KPI 定义或披露口径变化、non-GAAP 调整占盈利的比例扩大、收入确认方式变化、应收或存货增长快于收入、现金转化明显偏离报告盈利、资本化费用突增、分部重述、审计师或 CFO 离任、关联交易、反复出现的"一次性"费用。
- **管理层可信度**：管理层的表述只有在量化、与上季说法一致、讲清机制、并坦白说明哪里没做好时才算有分量；含糊的乐观、改了口径的 KPI、选择性披露都不算。校准时写明本季属于哪一种。

### 2. 支柱信号词与状态词（JSON 填闭集枚举，正文写知识层渲染中文）

- **信号词（`signal`，JSON 10 选 1；报告正文写对应中文）**：
  `strongly_confirming`（强力验证）、`confirming`（验证）、`mildly_confirming`（小幅验证）、`neutral`（中性）、`mildly_weakening`（小幅削弱）、`weakening`（削弱）、`strongly_weakening`（严重削弱）、`mixed`（多空交织）、`invalidating`（证伪）、`untested`（尚未检验）
- **支柱状态词（`status`，JSON 8 选 1；报告正文写对应中文，且支柱列写一句话主张内容、不写 `P1` 编号）**：
  - `strengthening`（强化）：证据超越预期路径，且未来路径不变或更优；
  - `intact`（成立）：证据与立项时的预期路径一致；
  - `watch`（观察）：触及预警阈值或证据多空交织（`mixed`），取决于下一个验证点；
  - `impaired`（受损）：该支柱已跌破证伪/破坏阈值，但其他核心支柱仍支撑整体逻辑；
  - `broken`（证伪）：核心主张已被证伪，持有理由消失；
  - `changed`（已变更）：公司实际业务演进已偏离原立项逻辑，需重新立项（`re-underwrite`）；
  - `untested`（待验证）：本季财报未提供检验该支柱的有效经营证据；
  - `retired`（已退役）：已完成历史使命并主动关闭（注明日期与原因）。

### 3. 整体 Thesis 状态对齐规则（反漂移合成）
- **本条只约束 `aggregate_status`（支柱合成状态），不约束 `stance`（方向）和 `conviction`（确信度）**：支柱状态与 `house_view`（本方观点）的方向、确信度属于两个层面；支柱走弱时，`stance` 与 `conviction` 按 `dalton-conventions` §1 的决策推导独立评估（价格可能已跌到赔率转好的位置），不得机械联动下调。
- **合成对齐公式与 `aggregate_override`**：严格遵循 `.agents/skills/dalton-knowledge/SKILL.md` §3.1 的统一优先级与抵消规则，不另起口径。
- **事件五词终判映射**：
  - JSON（`knowledge-revision.json` 与 `verdict`）填 `NO_CHANGE`、`THESIS_STRENGTHENED`、`THESIS_WEAKENED`、`THESIS_BROKEN`、`NEW_THESIS`；研究报告正文只写中文（无变化、强化、削弱、证伪、新论点）；发给 PM 的个人推送卡片正文统一按 `.agents/skills/dalton-conventions/SKILL.md` §8 对照表书写。
  - 凡判 `THESIS_BROKEN` 或核心支柱进入 `impaired` / `broken`，必须触发 PM 升级通知与 `pm_handoffs`。

### 4. 股价反应必须先分解再作旁证
- **严禁拿财报后股价涨跌直接代替基本面信号**（例如股价涨了就说 thesis 强化、股价跌了就说 thesis 削弱）。
- 引用股价变动前，必须先结合 `price_reaction.py` 的相对表现（剔除大盘 `SPY/QQQ` 与板块 ETF beta），将个股超额波动归因于：盈利预测修正（EPS revision）、估值倍数重估、财报前买方持仓拥挤度（若本次对账选定的 `preview_predictions` 所在目录中存在对应财季且时点匹配的前瞻 `positioning.json`，直接读取其流通股与空头基线；缺失或财季不匹配时记为持仓证据缺口）或流动性因素。无法归因的股价异动只能列为待查问题。

### 5. 五种漂移模式（Drift Patterns）强制逐条排查
每次财报后校准必须逐条给出 **`有` / `无`** 判断并附一句解释：
1. **理由变了（The reason changed）**：当前继续看多/看空的理由是否已偏离最初立项时的核心支柱，却未做正式重估？
2. **催化剂洗白（Catalyst laundering）**：原定在本季财报兑现的催化剂未达标，是否被悄悄替换成定性口号而非新的带日期验证点？
3. **估值替代（Valuation substitution）**：当增长或利润率支柱走弱时，是否用“估值已经很便宜/P/E 低”来替原本的成长逻辑辩护？（免责条件：仅凭股价跌入事先登记的买点区间不能自动免责；必须在支柱失效后，于报告正文中重新完成三情景与三层保护分析，并将旧支柱状态改为 `changed`〔已变更〕或 `retired`〔已退役〕，才不算漂移。）
4. **拿期限搪塞（Dismissal by horizon）**：面对连续出现的负面经营数据，是否一味以“短期季度噪音、我们看 3–5 年长期”为由拒绝下调支柱状态？
5. **拿保护当理由（Protection as reason）**：对于原本为博取上行空间而建仓的标的，是否把“账上净现金多/有回购托底”当成了继续持有的主要理由？（回购授权不算托底，只认实际的股本缩减；免责条件同第 3 条。）

---

## 三、管理层指引兑现记录更新（`management-delta.md`）

1. **提取本季兑现数据**：
   - 对每一项上一季给出过官方指引的指标（营收、毛利率、营业利润/EPS 等），记录：`期间、指标、上季指引区间、上季指引中点、本季实际值、相对中点偏差（% 或 bps）、兑现结果（beat / in_line / miss）`。
2. **更新下一季新指引**：
   - 将本次财报新发布的下季/全年指引写入 `guidance_history` 新行（`actual` 留待下季填补）。
3. **校准管理层可信度评价**：
   - 判断管理层发言是否量化、是否与上季口径一致、是否直面问题；若出现悄悄更改 KPI 定义或选择性披露，必须在 `credibility_notes` 中记录并下调相关指引权重。

---

## 四、知识层修订草案结构（`knowledge-revision.json`）

阶段 3 生成的 `research/<D>-deep-<quarter>/knowledge-revision.json` 供启动 skill 的主智能体读取并调用 `knowledge_update` 与 `knowledge_append_verdict`（议程的按 ID 结案、改期与下季新增验证项统一写入顶层 `agenda_ops` 随 `knowledge_append_verdict` 落库，工作流与手动路径共用同一规范）：

```json
{
  "ticker": "META",
  "quarter": "FY26Q3",
  "release_date": "2026-10-28",
  "review_done": true,
  "escalate_to_pm": false,
  "verdict": {
    "verdict": "THESIS_STRENGTHENED",
    "trigger": { "kind": "earnings", "ref": "FY26Q3:tp1" },
    "event": "META FY26Q3 广告展示量与均价双升带动收入超预期，2026 全年 Capex 上修但经营现金流充裕",
    "rationale": "AI 推荐提升转化率带动广告单价同比增长 11%，验证核心支柱 P1 变现效率持续超预期。",
    "progress": "some",
    "next_validation": {
      "what": "核查 FY26Q4 假日季广告 CPM 增速与 2027 年 Capex/总费用初步指引区间",
      "due": "2027-01-29",
      "validation_id": "V-001"
    }
  },
  "agenda_ops": [
    {
      "op": "set",
      "path": "/next_validations/V-001/status",
      "value": "done"
    },
    {
      "op": "append_item",
      "path": "/next_validations",
      "value": {
        "what": "跟踪 FY26Q4 广告均价增速与 2027 费用指引兑现",
        "due": "2027-01-29",
        "expected": "FY26Q4 广告收入同比增速 >=18%，2027 总费用指引符合预期区间",
        "status": "pending",
        "source": "analyst",
        "linked": {
          "pillars": ["P1"]
        }
      }
    }
  ],
  "updates": {
    "thesis": {
      "reason": "FY26Q3 财报后支柱信号与证据台账更新",
      "evidence_refs": ["sec:0001326801-26-xxxx", "ae:doc_12345"],
      "ops": []
    },
    "debate": {
      "reason": "更新 AI 资本开支 ROI 与核心广告增速分歧的本季验证结果",
      "evidence_refs": ["sec:0001326801-26-xxxx"],
      "ops": []
    },
    "drivers": {
      "reason": "写入 FY26Q3 广告展示量、单价、营业利润率与 Capex 实际读数",
      "evidence_refs": ["sec:0001326801-26-xxxx"],
      "ops": []
    },
    "management": {
      "reason": "补填 FY26Q3 指引实际兑现值并登记 FY26Q4 新指引",
      "evidence_refs": ["sec:0001326801-26-xxxx"],
      "ops": []
    },
    "lessons": {
      "reason": "记录本次前瞻预测偏差原因",
      "evidence_refs": ["research/2026-10-28-deep-FY26Q3/reconcile.md"],
      "ops": []
    },
    "models": {
      "reason": "登记财报后更新模型 v02",
      "evidence_refs": ["model/META-model-v02.xlsx"],
      "ops": []
    }
  }
}
```
