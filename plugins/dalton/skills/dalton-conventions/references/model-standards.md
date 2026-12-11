# 财务模型期间、分层与镜头标准（Model Standards）

## 1. 期间标准（Period Coverage Standards）

所有 Dalton 财务模型（`<TICKER>-model-v<NN>.xlsx`）必须满足以下期间跨度要求：
- **年度历史（Annual Actuals）**：至少从 **FY2018A** 起连续覆盖至最近完整财年（若公司上市较晚，则从招股书最早完整财年起）。
- **单季历史（Quarterly Actuals）**：至少从 **2024Q1A** 起连续覆盖至最近已披露季度。
- **年度预测（Annual Forecasts）**：从第一个尚未完整披露的财年起，连续覆盖 **3 个完整预测财年**（以建模检查脚本为准）。例：最新实际季度为 2026Q3A 时，年度预测列覆盖 FY26E、FY27E、FY28E；最新完整年报为 FY26A 时，年度预测列覆盖 FY27E、FY28E、FY29E。
- **季度预测（Quarterly Forecasts）**：向前滚动预测至少覆盖至**次年 Q4**（如当前在 2026 年内，季度预测须逐季覆盖至 2027Q4E）。
- **单向扩展原则**：随着新财报披露，模型的历史与预测覆盖期**只能向后扩展，严禁缩短或删除早期历史列**。

---

## 2. 一手 Filing 硬编码与单元格级来源台账

<!-- DALTON_CAP:batch4_connectors -->- **历史实际数（Actuals）只取一手监管 Filing**：美股取 SEC 10-K / 10-Q / 20-F（经 `dalton_sec.get_company_facts` 或 `dalton_sec.list_filings`），港股/A 股取法定年报/季报/业绩公告。严禁直接把卖方模型里的历史数抄入底表。
<!-- DALTON_CAP_ELSE -->- **历史实际数（Actuals）只取一手监管 Filing**：美股取 SEC 10-K / 10-Q / 20-F（经 `dalton_sec.get_company_facts`<!-- DALTON_CAP:researchdata_bridge -->、`dalton_sec.list_filings` 或 `researchdata.finance(route="sec")`<!-- DALTON_CAP_ELSE --> 或 `dalton_sec.list_filings`<!-- /DALTON_CAP -->），港股/A 股取法定年报/季报/业绩公告。严禁直接把卖方模型里的历史数抄入底表。
<!-- /DALTON_CAP -->- **单元格级来源台账（Provenance Ledger）**：每个历史硬编码区域必须配套记录或可追溯至以下 6 项元数据：
  1. **法定文件与 Accession**（如 `10-K (0001326801-26-000012)`）
  2. **报告期间与财年结束日**（如 `FY2025 (ended 2025-12-31)`）
  3. **报表名与页码 / Note 编号**（如 `Consolidated Statements of Income, p.68`）
  4. **SEC 归档 URL**
  5. **原始披露单位**（如 `$ in millions`）
  6. **会计准则与口径**（`GAAP` / `IFRS` / `Non-GAAP Reconciled`）

---

## 3. 累计期间拆单季规则（Derived Quarterly Actuals）

- 当公司仅在季报/半年报/年报中披露累计期间（YTD：6M / H1、9M、FY）而未直接列出单季（3M ended）数字时，单季历史值必须通过算术差分推导：
  - `Q2 = H1 (6M) − Q1`
  - `Q3 = 9M − H1 (6M)`
  - `Q4 = FY − 9M`（或 `FY − Q1 − Q2 − Q3`）
- 此类推导值在模型台账与正文中统一标记为 **`Derived filing actual`**（并注明被减项各自的 Accession），不得伪装成直接披露的单季行。

---

## 4. 模型五层分类与证据标签映射

模型中的每一行数据必须归入以下五层之一，按用途对应 `references/evidence-and-sources.md` §1.1 的底稿证据标签（模型分层与底稿标签均非知识层 `figures.label` 枚举；入库 `figures.label` 须按 §1.1 末列转换）：

| 模型分层（Model Layer） | 定义与纪律 | 对应底稿证据标签 |
|---|---|---|
| **1. Filing Actual（一手披露值）** | 法定财报底表或附注直接披露的原始数字 | `fact` |
| **2. Derived Filing Actual（披露衍生值）** | 由一手披露数纯算术推导的值（如 `FY−9M` 单季值、同比增速、毛利率、`FCF = CFO − Capex`） | 纯算术底稿填 `fact`（入库 `figures.label` 填 `estimate` 并附计算式与一手来源）；含口径调整填 `model-derived` |
| **3. Imputed / Residual（推算与分摊值）** | 用披露总数减去已知分部得出的残差，或按某种比例分摊的估算值。**严禁把残差或按比例分摊的数冒充公司直接披露数！** | `model-derived` |
| **4. Explicit Assumption（显式预测假设）** | 分析师在预测期设定的核心驱动参数（如增速、Take rate、费用率、税率） | `assumption` / `judgement` |
| **5. Scenario Output（情景输出）** | 在 Bull / Base / Bear 情景下由公式联动算出的预测期财务结果与估值 | `model-derived` |

---

## 5. 空值纪律（Blank vs Zero Rule）

- **假设或历史未披露项为空时一律留空（Blank / `null`），严禁填 `0`**：
  - 在 Excel 与 JSON 台账中，`0` 代表"公司实际发生了 0 元"或"分析师显式预测该项为 0%"；
  - 尚未披露的细项或不适用的假设必须留空（或标 `N/A`），避免拉低均值、扭曲同比增速或触发除零错误掩盖。

---

## 6. 模型修订日志与事后对账（Model Revision & Post-Earnings Reconciliation）

- **每次修改模型版本（`vNN -> vNN+1`）必须记录三项**：
  1. **旧值（Old Value）** vs **新值（New Value）**（含关键假设与 FY/Q 收入、利润、EPS 变化幅度）；
  2. **修改原因（Reason & Evidence）**（哪条新披露或新证据触发了修改，绝不允许"因为卖方一致预期变了所以跟着改"）；
  3. **受影响的 Thesis 支柱或 Debate 编号**（如 `P1`、`D2`）。
- **事后对账（Actual vs Forecast Reconciliation）**：每季财报披露后，必须对比实际数与我们财报前模型的预测数；当实际数推翻原预测（误差超阈值或方向相反）时，必须在模型修订日志与 `lessons.md` 中写一条对账归因记录。

---

## 7. 四大财务镜头（Financial Lenses）标准定义

在深度覆盖与模型分析中，统一使用以下四组买方财务镜头（自动化计算由 `dalton-financial-lenses` 技能负责，此处定义口径）：

### 7.1 净现金（Net Cash）双口径
- **狭义净现金（Strict Net Cash）**：`现金及现金等价物 + 短期定期存款/短期国债 (Short-term investments / Marketable securities) − 总有息债务（短期借款 + 一年内到期长期负债 + 长期借款 + 融资租赁负债）`。
- **广义净现金（Broad Net Cash）**：在狭义口径基础上，加上可随时变现的长期理财/非受限可出售金融资产，并扣除受限现金（Restricted Cash）及明确定性的准债务项（须逐项列明细）。计算净现金相当于市值的比例（Net Cash / Market Cap）与剔除净现金市盈率（Ex-Cash P/E）。

### 7.2 隐蔽资产（Hidden Assets）
- 识别未合并报表但具重大价值的股权投资（Equity Method / Cost Method Investments，按公允市值或最新融资估值折算）、超额土地/不动产、净经营亏损递延抵税（NOL 税务盾）或亏损业务分部（通过分部加总估值 SOTP 还原核心主业真实盈利）。

### 7.3 股东回报三层次（Shareholder Return R1 / R2 / R3）
- **R1（现金分红率 Dividend Yield）**：`年度现金股息总额 / 当前市值`。
- **R2（总股东现金回报率 Total Cash Yield）**：`(年度现金股息 + 年度回购注销金额) / 当前市值`。
- **R3（净股东回报率 Net Shareholder Yield，扣除 SBC 稀释）**：`(年度现金股息 + 年度股票回购总额 − 年度股份支付费用 SBC) / 当前市值`（或用期末稀释总股本 YoY 真实缩减率验证回购是否仅用于抵消员工期权稀释）。

### 7.4 盈利质量（Earnings Quality）
- **Sloan Ratio（应计比率）**：`(Net Income − CFO − CFI) / Average Total Assets`（CFO 为经营性现金流，CFI 为投资性现金流；绝对值超过 ±10% 需警惕应计利润操纵或激进资本化）。
- **现金流转化率（Cash Conversion）**：`CFO / Net Income` 与 `FCF / Non-GAAP Net Income`（FCF 为自由现金流；连续多年显著低于 80% 必须追查原因）。
- **营运资金周期（CCC）**：`DSO（应收账款周转天数）+ DIO（存货周转天数）− DPO（应付账款周转天数）` 的边际变化趋势（警惕塞渠道导致的 DSO 异常拉长）。

---

## 8. 期间命名、单位与市场数据口径（与 `dalton_sec` 对齐）

- **期间键命名与财年对齐**：季度和财年标签照抄公司的报告事件名称（如 1 月底结账的公司 2 月发的财报为 `Q4 FY2026`，不按自然月推算），年度统一写 `FY2024`、`FY2025`（或 `FY24A`、`FY26E`），季度按公司财年写 `2025Q1`（正文可写 `1Q25`），非自然年结账时在表头注明财年截止月（如 `FY26 ends June 2026`）。跨公司比较前先对齐到日历季度，混用不同财季截止日时在列头标明。
- **LTM / NTM 与具名财年倍数口径**：估值倍数必须显式标注属于以下三类中的哪一类，严禁混算或混标：
  - **LTM（过去十二个月）**：按每家公司各自最近四个已披露季度之和计算，并逐家记录所用四个季度；
  - **NTM（未来十二个月）**：用于跨公司横向可比与估值历史序列，按未来四个季度卖方一致预期均值之和计算，不足四个季度时标 `n/a`（不按更短期间年化），逐家记录所用四个季度；
  - **具名财年远期倍数（如本财年 / 下一财年、`FY26E` / `FY27E`）**：用于单公司财报快讯/深评、卖方预测修正前后对比或盈利模型估值表，显式标明财年名称与 GAAP/Adjusted 口径。
- **比较收益统一基准日**：跨标的比较收益率（YTD 年初至今、1 年、90 日、30 日等）时，所有代码统一取共同存在的第一个交易日作为共同基准日，并在结果旁写明起止日期；上市较晚的代码将整张表的起点向后移，不单独设基准日。
- **比率变化与利润率成对口径**：利润率、收益率、份额、税率、增速本身的变化一律用 **bp（基点）** 或 **百分点** 表示（如"利润率上升 120bp 至 24.0%"，不写"利润率上升 12%"）；利润率固定分子（毛利、EBITDA、EBIT、营业利润、净利润、FCF）与分母（总收入、净收入等）且全表一致，使用调整后（Non-GAAP/Non-IFRS）口径时至少给一次从报告口径到调整口径的桥接。
- **缺上年同期与分母异常**：缺少上年同期数据时直接写"同比不可得"并移出图表，不估算基期补格子；分母为零或为负时不报百分比变化，直接写绝对变动额或状态变化（如"由亏转盈"）。
- **单位一致性**：同一张表内金额单位统一（美股大盘股通常统一为 `USD Millions` 或 `USD Billions`，每股指标为 `USD / share`，股数为 `Millions` 或 `Billions`）；跨表对数时注意 SBC、D&A 往往只在现金流量表完整披露，分部收入从附注提取时须核对是否含分部间抵销（Intersegment Eliminations）。

---

## 9. 本方数字与来源标注

报告、卡片和数据包里写盈利预测、估值等数字时，统一按本节标注来源。

- **读数入口**：本方数字统一取自工作区模型登记 `data/models.json` 当前版本的关键输出（`key_outputs`）。脚本只读文件，无论有没有模型都正常返回，按输出的中文提示句（`hints`）继续写报告：
  - 运行命令：`python3 .agents/skills/dalton-model/scripts/model_status.py --workspace-dir .`。常用参数：`--latest-disclosed <期间>`（如 `3Q26`）写明最新已披露季度（判断模型是否落后以此为准）；`--consensus data/consensus/<文件名>_items.json` 限定只采用由这份一致预期比对文件生成的差异报告；`--md` 输出可直接贴进数据包的几行文字。
  - 返回字段：有没有模型（`has_model`）、当前版本与登记日期、实际值已到的期间（`actuals_through`）、是否落后于最新已披露季度（`lagging`：`true` / `false` / `unknown`）、本方关键数字（`house`）与关键驱动（`drivers`）、与一致预期的差异（`vs_consensus`，原样带出 `model_consensus.py diff` 为当前模型文件生成的差异报告，含阈值结论、逐项来源与已登记理由；需要对照一致预期而此项为 `unknown` 时，按 `.agents/skills/dalton-model/references/sanity-check.md` §2 先运行 `model_consensus.py diff`）、模型待办（`todos`）和中文提示句（`hints`）。
  - 补充取数：需要关键输出以外的数字时，打开模型取单元格，并在文末引用里写明单元格。
- **四种来源的写法**（数字为占位）：

| 来源 | 报告里的写法 |
|---|---|
| 本方模型 | 「本方模型 v02（实际值到 3Q26，11-05 登记）：FY2027 EPS（每股收益）X 美元」 |
| 一致预期 | 「一致预期（<来源>，12-08 读取）：FY2027 EPS Y 美元，较 7 日前 +0.18%，7 日内 3 家下调」 |
| 一致预期倒推 | 「按一致预期倒推：FY2027 隐含总费用 Z 亿美元」 |
| 本轮估算 | 「本轮估算（尚未写进模型）：……」 |

- **有模型**：本方模型与一致预期并列写；差异超过 `.agents/skills/dalton-model/references/sanity-check.md` §3 阈值的写一句理由，模型对照表已登记理由时直接引用同一句。
- **模型落后**：照常引用，标注里带上实际值期间和登记日期，例如「本方模型 v02（实际值到 2Q26，3Q26 实际值待更新，11-05 登记）」。
- **没有模型**：写一行「本方模型：尚未建立，本节数字来自一致预期」，其余照常产出。
- 模型文件名和单元格坐标写在文末引用；正文写版本号和日期。
- **跨模型共用假设与对账**：引用其他公司模型的数字或做跨模型对账时，在正文标明拥有方模型版本与差异原因，登记方式、核对脚本（`model_shared.py`）与五种报告句式见 `.agents/skills/dalton-model/SKILL.md`「共用假设（跨模型引用）」与「对账模型」小节。

### 9.1 判断与模型关键驱动挂钩

1. 每条投资论点支柱或核心分歧，写明它对应模型里的哪个关键驱动，以及本方取值、市场隐含取值（一致预期或一致预期倒推）、该驱动每变动一个单位对下一财年 EPS 的影响。
2. 改倾向或置信度时，先回答：这次变化改了哪个驱动的取值？
   - 改了：按 `.agents/skills/dalton-model/SKILL.md` 修改模型的驱动假设格，报告写「驱动 A 由 a1 调到 a2，FY2027 EPS 由 x1 到 x2」；时间不够时在议程留一条以「【模型】」开头的模型待办，报告中按「本轮估算（尚未写进模型）」标注变动后的影响。
   - 没改：写一句原因，例如「新信息影响的是兑现概率，驱动取值维持」。
3. 置信度的依据写成：本方驱动取值与市场隐含取值相差多少，证据把这个差距验证到了哪一步。
