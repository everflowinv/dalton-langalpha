---
name: dalton-portfolio-diagnosis
description: "对照用户投资画像体检个人持仓组合：诊断集中度、行业/地区/资产敞口、现金与币种结构、波动率/贝塔/回撤匹配度，并给出后续建议。"
command: dalton-portfolio-diagnosis
depends_on_skills: [dalton-conventions]
supersedes_upstream: [portfolio-diagnosis]
---

# Portfolio Diagnosis

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.

A one-minute read of what the user holds, measured against what they told you they want. Every finding carries a number and what that number is compared with. No lecture and no trade calls.

## 1. Inputs

- `.agents/user/profile/portfolio.json`: the holdings. When this turn already read it, use that copy.
- `.agents/user/profile/preference.json`: the user's structured Dalton profile (`risk_preference.risk_level`, `risk_preference.risk_tolerance`, `investment_preference.markets` / `approaches` / `styles` / `horizon` / `sectors` / `analysis_focus`, and `agent_preference`). With no risk level at all, report the risk numbers without a fit verdict.
- No holdings: say the diagnosis needs them and ask for a few positions as ticker and quantity (or portfolio weights).

### 截图输入

持仓来自截图或图片表格时，按下面在工作区文件中保存和核对；禁止为了凑市值或合计去改读数。

- 原始读数和计算字段分开保存。原始读数是标的、数量、价格、金额（或市值）、合计和单位；权重、希腊值和其他计算字段另存，不写回原始读数。
- 数量、价格、金额（或市值）及合计分别复读。转录文件中每个单元格或每行标“已复读一致”“尚未复核”或“无法辨认”。
- 加总或比例对不上时，只记录异常清单并写明差额。禁止反向修改数量、价格、金额（或市值）及合计去消除差额。
- 跨日数量变化必须与用户申报或交易记录对应。对不上就列入异常清单，不改写任何一天的数量。
- 作为子代理向父代理返回结果时，附上异常清单，以及数量、价格、金额（或市值）里影响结论的关键变更；直接向用户输出诊断时，在 Data 行用自然语言说明差额与无法辨认项，不展示内部核对状态标签。

## 2. Compute, in one `execute_code` call

```python
from tools.yf_price import get_multiple_stocks_history   # 1y daily bars, many symbols
from tools.yf_fundamentals import get_company_info       # sector, country, quoteType, category, currency
from tools.price_data import get_stock_data, get_asset_data  # fallback bars; crypto and forex
```

- **Prices**: one `get_multiple_stocks_history(symbols, period="1y")` holding every position, the benchmark, and any currency pairs, with crypto as `BTC-USD` and pairs as `HKDUSD=X`. It keys results by canonical symbol (`600519.SH`, `HKD-USD`), not always your spelling. Retry what lands in `errors` with `get_stock_data`, or `get_asset_data("BTCUSD", "crypto")` and `get_asset_data("HKDUSD", "forex")`. When a server is missing from `<mcp-servers>`, use the other.
- **Benchmark**: the one for the market holding the most weight. US `SPY`, Hong Kong `2800.HK`, mainland China `510300.SH`, Japan `1306.T`, Europe `EXSA.DE`.
- **Base currency**: the currency most of the value is in. Convert every other series at the pair's daily close, forward-filled, inverting the reverse pair when the direct one fails.
- **Value and weights**: for share-count rows (`quantity > 0`), use quantity times the latest close. For weight-only rows stored per `dalton-onboarding` (`quantity: 0` with user-confirmed weight recorded in `notes`), read the confirmed weight from `notes`: when the entire portfolio is weight-only, normalize those weights and replay concentration, exposure, and risk directly on them; when share-count rows and weight-only rows are mixed and cannot be placed on one common value base, disclose coverage explicitly in `Data` and compute aggregate metrics only over the verifiable slice. Cash counts toward the total.
- **Concentration**: the largest position's weight, the top five's combined weight, and effective N (1 / Σw² over invested positions). A broad index ETF is diversified on its own, so judge single-name risk without it.
- **Exposure**:
  - Sector: from `sector`, or for an ETF its `category`.
  - Region: from the listing. No suffix is `us`, `.HK` is `hk`, `.SH`/`.SZ` is `cn`, `.T` is `jp`, European exchanges are `eu`. Note it when a holding lists in one market and does business mainly in another.
  - Asset class: from `instrument_type`.
  - Compare each with the user's stated `investment_preference.markets` and `sectors`: report the weight outside them, and any stated market/sector with zero exposure.
- **Cash share**, and the **currency mix** when more than one currency is held.
- **Risk**: replay today's weights over the past year on the benchmark's trading days, forward-filling a holding across its own market's holidays. From that series, take annualized volatility (daily standard deviation × √252), beta to the benchmark, and the one-year maximum drawdown. Holdings with under 60 days of history stay out of the risk figures.

Print only the figures the findings need, never the series. Save them, with the as-of date and the gaps, to `research/portfolio-diagnosis/<YYYY-MM-DD>.json`. When an earlier run is there, lead with what changed since.

## 3. Judge the fit

Rough bands, not rules:

| Risk level | Annualized volatility | Drawdown it can sit through |
|---|---|---|
| conservative | under 10% | about 10% |
| moderate | 10 to 15% | about 20% |
| growth | 15 to 22% | about 30% |
| aggressive | over 22% | 40% or more |

Read drawdown as the larger of the one-year figure and twice the volatility, since one calm year understates a bad one.

Worth a finding: a position over about 20% (a broad index ETF aside); effective N under about 8; one sector over about 40%; more than about 10% outside the stated markets or asset classes; volatility or drawdown past the band; beta far from 1 without the profile asking for it; cash over about 20%. When Investing styles includes `income`, add the weighted dividend yield.

## 4. Write it

Deliver in Chinese by default per `.agents/skills/dalton-conventions/SKILL.md` (matching the user's language if they write in English). Follow the Dalton PM boundary (`dalton-conventions/references/risk-reward.md` §5): provide objective diagnosis and research follow-ups only, leaving final sizing and trading decisions to the user / PM. Keep the summary concise and scannable (at most one small table):

- **结论（Headline）**：一句话点出当前组合最核心的发现及关键数字。
- **关键诊断（Findings）**：3–5 条要点，最重要的放前面；每条带具体数字以及对照基准（用户风险偏好、基准指数或上表区间）；组合健康之处可简短写明。
- **数据口径（Data）**：一行写明报价截至日期、基准指数、计价币种，以及未纳入风险计算的标的与原因（缺行情、历史不足 60 个交易日等）。
- **建议下一步（Next）**：提出 2–3 项具体的研究后续任务（结合用户 `investment_preference` 的风格、方法与持有周期，例如压力测试核心重仓股或筛选低相关性对冲标的）；用户选中哪项再作为新研究任务执行。
