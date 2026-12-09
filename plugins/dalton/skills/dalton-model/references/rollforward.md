# 在原模型上滚动维护

起点原模型按 `.agents/skills/dalton-model/SKILL.md` 确定；原模型文件保持只读，所有修改统一经由 `model_edit.py` 在 `model/` 下的新版本路径完成（单公司如 `model/PDD-model-v03.xlsx`，多公司行业整本沿用原文件名递增版本或日期）。

## 步骤

**1. 提取基线指纹并读懂原模型**
- 运行 `python3 .agents/skills/dalton-model/scripts/model_fingerprint.py <原模型路径> --ticker <TICKER> --out <R>/model_dump/<TICKER>-fingerprint.json`，提取工作表顺序、期间轴、财年截止月、语义优先的行项类型映射、冻结窗格、样式画像、既有外链与插件格。
- 检查起点健康度：确认原模型预测期保持公式链、冻结窗格正常；遇到原模型本身已被整本重写损坏的情况时，及时告警并回退至上一未损坏版本。
- 梳理目标公司工作表的驱动公式、跨表引用与三表勾稽关系；多公司行业整本中只改目标公司所属工作表与变更记录，其余公司工作表保持原状。

**2. 补实际值（新披露的季度：先用自动填充，拿不准的行按待定清单手工补）**
- **2a. 自动填充预填（可选辅助）**：有披露文件时优先尝试；缺少披露文件、任一步失败、尚无已确认映射或用户指定手工填数时，直接跳过并进入下方 **2b**，全程自动衔接。
  1. **备齐披露文件**：将当期一手披露文件（定期报告、业绩新闻稿或公告）存入 `data/filings/<TICKER>/<期间>/`，或复用工作区 `work/uploads/`、`data/filings/` 中已有的披露文件。若上传文件仅有 PDF〔便携式文档格式〕，先转为保留表格结构的 Markdown 或 HTML 存入 `data/filings/<TICKER>/<期间>/`，或在下方 `snapshot` 命令中用 `--table <文件路径>` 显式传入<!-- DALTON_CAP:cn_hk,batch4_connectors -->；港股与 A 股法定公告原文可额外调用 `dalton_cnhk.filings` 获取并存盘（只用公告原文）<!-- DALTON_CAP_ELSE --><!-- DALTON_CAP:cn_hk,researchdata_bridge -->；港股与 A 股法定公告原文可额外通过研究数据连接器的 `finance` 工具（`route="cn-hk"`、`operation="filings"`）获取并存盘（只用公告原文）<!-- /DALTON_CAP --><!-- /DALTON_CAP -->。
  2. **生成快照、对行项、出预填计划**（三条纯本地命令，均只读模型）：
     - `python3 .agents/skills/dalton-model/scripts/model_actuals_autofill.py snapshot --workspace-dir . --ticker <TICKER> --period <期间> --input-dir data/filings/<TICKER>/<期间>`（整理披露快照到 `data/actuals/<TICKER>/<期间>.snapshot.json`；若转换后的 Markdown/HTML 表格在别处，追加 `--table <文件路径>`）；
     - `python3 .agents/skills/dalton-model/scripts/model_actuals_autofill.py map --workspace-dir . --ticker <TICKER> --model <原模型路径> --fingerprint <R>/model_dump/<TICKER>-fingerprint.json --snapshots data/actuals/<TICKER>/ --report <R>/model_dump/actuals-mapping-report.md`（生成或复核 `data/actuals/<TICKER>/mapping.json` 并推断工作表金额单位；读过财报后能确定的待定行可改为 `confirmed` 并写一句依据，拿不准的保持原状）；
     - `python3 .agents/skills/dalton-model/scripts/model_actuals_autofill.py plan --workspace-dir . --ticker <TICKER> --model <原模型路径> --fingerprint <R>/model_dump/<TICKER>-fingerprint.json --periods <期间> --out <R>/model_dump/actuals_plan.json --report <R>/model_dump/actuals-fill-report.md`（按模型单位与百分比存法换算、按流量规则拆单季并写明出处，输出预填计划与填充报告）。
  3. **将预填计划写入临时预填稿**：执行 `python3 .agents/skills/dalton-model/scripts/model_edit.py apply --baseline <原模型路径> --ticker <TICKER> --plan <R>/model_dump/actuals_plan.json --out <R>/model_dump/actuals_prefill.xlsx --workspace-dir . --fingerprint <R>/model_dump/<TICKER>-fingerprint.json --coord-map-out <R>/model_dump/actuals_prefill_coord_map.json --expected-baseline-sha256 <原模型64位SHA-256> --mode update --staging --skip-recalc`（仅作中间文件，保留 `model/` 版本号与发布回执给最终候选），再对预填稿提取指纹：`python3 .agents/skills/dalton-model/scripts/model_fingerprint.py <R>/model_dump/actuals_prefill.xlsx --ticker <TICKER> --out <R>/model_dump/<TICKER>-prefill-fingerprint.json`。随后在第 3 步走「有预填稿」分支增量落盘到 `<新版本路径>`；若本步任一命令失败，丢弃临时文件，在第 3 步走「无预填或预填失败」分支从 `<原模型路径>` 落盘。
- **2b. 补齐剩余实际值、反算驱动假设与记录变更（有预填稿时按待定清单补缺，无预填稿时全部手工补数）**：
  - 将新披露季度的列头去掉预测后缀（例如 `3Q26E` 改为 `3Q26`）；参照前几个历史季度直接填数的明细行（各收入分项、成本、费用、KPI〔关键经营指标〕），通过 `model_edit.py` 将该季原预测公式替换为公司披露的实际值（套历史实际值格式），编辑器自动登记至 `coord_map.json` 的 `rollover_actual_cells` 以在检查时自动放行。
  - 该季原有的驱动假设行（浅米黄底的增速、take rate〔货币化率〕等）改为由当季实际金额反算的衍生比率公式（斜体、无底色、无边框）；需留存对比时，把原假设值记入最右备注列。
  - **保留全部小计、合计、比率、跨表引用与勾稽公式**：收入合计保持 `=SUM(...)`，毛利率保持公式，跨表引用保持引用。
  - 公司只披露累计数（半年、前三季、全年）时，单季流量按累计数差分计算（如 `Q4 = 全年 − 前三季`），在最右备注列注明「披露衍生值（如 `FY − 9M`）」及两期财报出处；单季 EPS（每股收益）、加权平均稀释股数、去重用户数按各自定义取得或重新计算。
  - 未披露的细分项填入估算值（套历史估算格式，最右备注列写明来源），或留空并在最右备注列写明原因。
  - 实际值与上一版预测差距大的重要项目，在变更记录（`README & Changelog` 或原表既有 `Change Log` 工作表）写一句原因；若公司发布历史重述，保留新旧两套数字并注明重述出处；若公司改变调整后（Non-GAAP/Non-IFRS）口径的定义，当作一条重要研究发现写入变更记录与回复摘要；填充报告「披露了但模型没有对应行」里的实质项一并写入变更记录的未入表实质信息清单。
  - 指引记录：补上本次新披露的实际值与兑现情况，并把本季业绩新闻稿或业绩会给出的新指引各记一行。

**3. 扩展预测期与受控原地编辑**
- 期间跨度：季度预测逐季覆盖至下一完整财年 `Q4`（如当前 `FY26` 覆盖至 `4Q27E`），年度预测覆盖至下下财年（至少 3 个完整财年，如 `2026E–2028E`），单向向后扩展并完整保留存量历史列。
- 新增季度列按公式用途选参照列：同比驱动参照去年同季列，环比驱动参照上一季列；新增季度使某年成为季度汇总年度列时，该年金额改写为季度汇总公式、比率用本年度分子分母重算，驱动假设移到对应季度列。
- 缺上年同季基数时同比行留空；需要环比就另起一行驱动。
- 分部口径在年中重述的过渡财年，集团合并层年度流量格用横向汇总公式（如 `=SUM(AW15:AZ15)`，引用同一行的四个实际季度合并格）；新旧分部重叠对账行（Reconciliation，新旧口径差异调节行）在旧分部停止预测的后续季度留空。
- 无季度拆分的远期年度列及新增远期年度列，直接在年度列放驱动假设（套驱动假设格式）。
- 新增季度和已有季度之间隔着只有年度的年份时，先把中间年份按指标性质拆成季度（流量四季之和等于原年度、余额按季滚存对齐年末、日均量按天数加权、利润率与 take rate 由各季金额算出并保留季节性），再向后扩展，并在回复中说明。
- 顺延已有 CAGR（复合年增长率）列、估值页（Valuation、SOTP〔分部加总估值〕）的目标年份与预测列引用，以及末尾扩列后的横向 `SUM` 与条件格式区间。
- 全部扩列与改格操作写入编辑计划 JSON，先运行 `python3 .agents/skills/dalton-model/scripts/model_edit.py next-path --workspace-dir . --ticker <TICKER> --baseline <原模型路径>` 绑定 `<新版本路径>`，再按第 2 步是否产出预填稿分两支落盘（均保持 `<calcPr>` 扩列、母本缓存原子恢复与 LibreOffice 临时副本复算写回）：
  - **有预填稿（以预填稿为起点增量落盘）**：以预填稿 `<R>/model_dump/actuals_prefill.xlsx` 为 `--baseline`、合并 `<R>/model_dump/actuals_prefill_coord_map.json` 落盘到 `<新版本路径>`：`python3 .agents/skills/dalton-model/scripts/model_edit.py apply --baseline <R>/model_dump/actuals_prefill.xlsx --ticker <TICKER> --plan <edit_plan.json> --out <新版本路径> --workspace-dir . --fingerprint <R>/model_dump/<TICKER>-prefill-fingerprint.json --prior-coord-map <R>/model_dump/actuals_prefill_coord_map.json --coord-map-out <R>/model_dump/coord_map.json --mode update`。同一轮内还需在 `<新版本路径>` 上补改时，以 `<新版本路径>` 同时作为 `--baseline` 与 `--out`，并加 `--in-place --prior-coord-map <R>/model_dump/coord_map.json --expected-baseline-sha256 <当前候选64位SHA-256>` 原地增量叠加。
  - **交付前收尾（手工独立调用时可选）**：最终模型落盘后，可运行 `python3 .agents/skills/dalton-model/scripts/model_actuals_autofill.py reconcile-pending --workspace-dir . --ticker <TICKER> --model <新版本路径> --coord-map <R>/model_dump/coord_map.json` 一次性同步 `mapping.json` 的待定格，并可选运行只读合计行核对 `python3 .agents/skills/dalton-model/scripts/model_actuals_autofill.py verify --workspace-dir . --ticker <TICKER> --model <新版本路径> --periods <期间> --report <R>/model_dump/actuals-fill-report.md`（工作流会在交付前自动执行这两步，异常时跳过并继续交付）。
  - **无预填或预填失败（照常规首次落盘）**：直接以 `<原模型路径>` 为 `--baseline` 执行：`python3 .agents/skills/dalton-model/scripts/model_edit.py apply --baseline <原模型路径> --ticker <TICKER> --plan <edit_plan.json> --out <新版本路径> --workspace-dir . --fingerprint <R>/model_dump/<TICKER>-fingerprint.json --coord-map-out <R>/model_dump/coord_map.json --expected-baseline-sha256 <原模型64位SHA-256> --mode update`。

**4. 调整预测与外部依赖处理**
- 发现原模型预测期金额格为常数时：能按拆解区恢复计算关系的改写为公式；属管理层直接金额指引的，单设输入格（套驱动假设格式、最右备注列写来源）并由预测行公式引用，在变更记录写明。
- 外部终端插件（Capital IQ `_xll.ciqfunctions...`、Bloomberg `BQL`/`BDH`）与既有外部工作簿链接：
  - 影响本轮核心预测结果的，在独立输入格填入带来源和日期的数值，原格用公式引用该输入格；
  - 其余不涉及本轮目标预测的外链与插件格，由 `model_edit.py` 与 `recalc.py` 的母本缓存保护机制原样保留原始缓存值，避免错误值覆盖。
- 同一工作簿内的跨表引用和命名区域照常保留。

**5. 对照一致预期与本轮范围检查**
- 先独立完成本方预测，再按 `.agents/skills/dalton-model/references/sanity-check.md` 运行 `model_consensus.py write-snapshot` 与 `model_consensus.py diff` 生成 `<R>/model_dump/consensus-diff.md/.json`；超阈值项拆源复核一次并补充理由。
- 运行 `python3 .agents/skills/dalton-model/scripts/model_check.py check --workspace . --ticker <TICKER> --research-dir <R> --candidate <新版本路径> --baseline <原模型路径> --fingerprint <fingerprint.json> --coord-map <R>/model_dump/coord_map.json --workflow company-model --mode update --fix-round 0`（消费工作流手动运行时将 `--workflow` 设为对应工作流名，如 `full-coverage` 或 `earnings-deep-update`；从多公司整本拆出单家时在首查与复查命令末尾均补充 `--extract-single`；首查与各轮复查的 `--baseline`、`--fingerprint` 始终指向起点原模型及其初次指纹），检查仅针对本轮改动范围做判定：
  - 仅「本轮可修」条目交回修改，最多两轮；定点修改（以及第 5 步超阈值一致预期返工）必须以当前候选 `<新版本路径>` 为基础增量叠加，不可把增量计划重新应用到 `<原模型路径>`：先运行 `python3 .agents/skills/dalton-model/scripts/model_fingerprint.py <新版本路径> --ticker <TICKER> --out <R>/model_dump/<TICKER>-fix<N>-fingerprint.json` 对当前候选重提指纹，再执行 `python3 .agents/skills/dalton-model/scripts/model_edit.py apply --baseline <新版本路径> --ticker <TICKER> --plan <fix_plan.json> --out <新版本路径> --in-place --workspace-dir . --fingerprint <R>/model_dump/<TICKER>-fix<N>-fingerprint.json --prior-coord-map <R>/model_dump/coord_map.json --coord-map-out <R>/model_dump/coord_map.json --expected-baseline-sha256 <当前候选64位SHA-256> --mode update` 合并坐标映射并保留前序写入的实际值与扩列，每轮修改后按最新哈希重跑 `python3 .agents/skills/dalton-model/scripts/model_consensus.py diff --model <新版本路径> --ticker <TICKER> --research-dir <R> --consensus <consensus_items.json>` 刷新 `consensus-diff.md/.json`，再用与首查同一组完整参数执行复查（将 `--fix-round` 递增为 `1` 或 `2`，拆出单家时继续保留 `--extract-single`）：`python3 .agents/skills/dalton-model/scripts/model_check.py check --workspace . --ticker <TICKER> --research-dir <R> --candidate <新版本路径> --baseline <原模型路径> --fingerprint <fingerprint.json> --coord-map <R>/model_dump/coord_map.json --workflow company-model --mode update --fix-round <1|2>`（若检查或复算异常，运行 `python3 .agents/skills/dalton-model/scripts/model_check.py write-ledger --workspace . --ticker <TICKER> --research-dir <R> --candidate <新版本路径> --baseline <原模型路径> --kind modeling --failed-stages <失败阶段列表，如 check,consensus> --workflow company-model --mode update` 补写降级账本）；
  - 基线遗留、缺证据与不适用条目如实记入报告备查；
  - 扩展条件格式（`<extLst>` / `x14`）变动在检查报告末尾如实提示。

**6. 记录与交付**
- 在 `README & Changelog`（或原 `Change Log`）写明版本号、日期、基线文件、补充的实际值、新增期间、修改的驱动假设及理由、结构调整与一致预期差异理由，并附**「本轮拿到但未写入模型的实质信息」清单**（仅列影响判断的新信息点，说明未入表原因如缺少对应行/需补假设/需结构重建及下次跟进动作）。
- 可运行 `python3 .agents/skills/dalton-model/scripts/model_actuals_autofill.py status --workspace-dir . --ticker <TICKER> --model <新版本路径>` 获取 `actuals_through`（加上 `"source": "autofill"` 或 `"manual"`）；若 `status` 报错、无输出或返回为空则省略 `actuals_through`，照常按 `.agents/skills/dalton-model/SKILL.md` 完成 `knowledge_update(doc="models")` 登记与 `dalton_check_done` 核对；使用自动填充时，在回复的「关键数字变更摘要」中加 2–3 行，写明自动填充的期间、写入格数（含差分格数）、填充报告路径与待定清单，直接列出并继续交付。

## 注意

- 保持原模型全部工作表及相对顺序稳定；确需调整顺序时，先核查跨表区间公式影响并在变更记录写明。
- 任务范围内可确认的原模型计算错误（如合计漏行）在新版本修正并说明影响范围；任务范围外的工作表或原作者定义保持原状，记录发现并请用户确认。
