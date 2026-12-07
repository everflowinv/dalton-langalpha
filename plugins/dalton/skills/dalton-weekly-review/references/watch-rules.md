# Watch 公司命中规则与定向检索规范（`watch-rules.md`）

覆盖名单中层级为 `Watch` 的公司（约 78 家）采用“先全量量化筛选、仅对命中异动的公司做定向检索”的纪律，把算力与配额集中在真正发生变化的标的上。

---

## 一、Watch 异动命中规则（`screen_movers.py` 原样标准）

对每家 Watch 公司计算窗口复权收益、同组中位数（含同组内未覆盖的 peer 公司及 `EXTRA_PEERS` 基准 ETF）、60 日历史日超额标准差 $\sigma$（有效样本 > 20）及前 20 日均量（ADTV）。满足以下任一条件即标记为命中（`flagged`）：

1. **窗口超额命中（Window Flag）**：
   - 相对同组中位数的窗口超额收益绝对值 **$\ge 6.0$ 个百分点**（`abs(window_excess) >= 0.06`）；或
   - 窗口超额 z 值绝对值 **$\ge 2.0$ 倍标准差**（`abs(window_z) >= 2.0`，其中 $\text{window\_z} = \text{window\_excess} / (\sigma \cdot \sqrt{n})$）。
2. **单日超额命中（Day Flag）**：
   - 窗口内任一交易日相对同组日收益中位数的日超额绝对值 **$\ge 5.0$ 个百分点**（`abs(day_excess) >= 0.05`）；或
   - 单日超额 z 值绝对值 **$\ge 3.0$ 倍标准差**（`abs(day_z) >= 3.0`）。
3. **单日量能命中（Volume Flag）**：
   - 窗口内任一交易日成交量相对窗口前 20 日均量（ADTV）的倍数 **$\ge 2.5$ 倍**（`vol_ratio >= 2.5`）。

### 合并与降噪规则
- **仅量能命中而价格无异动**：若某只 Watch 股票仅触发 `vol_ratio >= 2.5`，但窗口超额和单日超额均平淡，或同一宏观/行业事件（如同一份行业监管新规、同一龙头财报）带动同组内一串 Watch 公司同时命中，**按一个事件合并撰写**，不必逐家展開长篇分析。
- **未命中的 Watch 公司**：不做任何定性检索，直接在周会稿第五节“未命中的 Watch”表格中列出一行（`公司 | 本周涨跌 | 对同组 | 状态="未检索"`）。

---

## 二、命中 Watch 公司的检索顺序（低成本优先）

对命中的 Watch 公司，子智能体按以下固定顺序由轻到重检索：

<!-- DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai|research_all -->- **优先：研究库（零外部配额消耗）**：
  - 先查已启用的研究连接器（<!-- DALTON_CAP:sales_notes -->`dalton_sales_notes`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb|sales_notes,funda_ai|sales_notes,company_wiki -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`dalton_tmtb`<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,funda_ai|tmtb,company_wiki -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->`dalton_funda_ai`<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai,company_wiki -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki -->`dalton_company_wiki`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,research_all|tmtb,research_all|funda_ai,research_all|company_wiki,research_all -->，或 `dalton_research_all.search`<!-- /DALTON_CAP --><!-- DALTON_CAP:!sales_notes,!tmtb,!funda_ai,!company_wiki,research_all -->`dalton_research_all.search`<!-- /DALTON_CAP -->）在本周窗口内提及该公司的段落。<!-- DALTON_CAP:sales_notes|tmtb -->许多二线标的的异动在<!-- DALTON_CAP:sales_notes -->卖方销售台（sales desk）日报<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb -->或<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb --> TMTB <!-- /DALTON_CAP -->中已有现成的一句话解释。<!-- /DALTON_CAP -->
<!-- /DALTON_CAP -->- **异常交易日定向公告与新闻检索**：
  - 针对 `flags` 中标出的异常交易日，调用 `WebSearch`（带 `start_date`/`end_date`）检索 `"{公司名/TICKER} stock {异常日} why"`，结合 `dalton_sec` 核查美股新公告，定位业绩、指引或大行评级动作。
<!-- DALTON_CAP:batch4_connectors -->  - 若命中的 Watch 公司为**港股或 A 股标的**，<!-- DALTON_CAP:cn_hk -->同步调用 `dalton_cnhk.filings(ticker=code_5_or_6, start=base_minus_1d, end=min(end_plus_1d, TODAY), limit=20)`（`end` 不得晚于当天 `TODAY`）检索巨潮法定公告（查不到，或者需要仅英文版的公告时，再用 `WebSearch` 查 `site:hkexnews.hk`），并按单一意图、带具体异常交易日分别调用 `dalton_cnhk.ask(...)` 核查异动日资金流（如 `query="宁德时代 300750 2026-10-21 主力资金净流入和成交额"`）、龙虎榜（`query=f"{code_or_name} {异常日} 龙虎榜"`）、两融（`query=f"{code_or_name} {异常日} 两融"`）、回购（`query=f"{code_or_name} 回购"`）或 AH 溢价（`query="AH溢价"`）变化（不把多个意图拼入同一条 `ask`；读取返回 `summary` 与来源，若回退至同花顺即时口径须标明，拿不到历史日数据则写明缺口；平台财务表仅作初值，核心财务数字回公告核实）。<!-- DALTON_CAP_ELSE -->同步通过 `WebSearch` 与 `web_fetch` 检索港交所披露易（`site:hkexnews.hk`）、巨潮资讯网及公司 IR 官网的法定公告原文（核心财务数字回公告核实）。<!-- /DALTON_CAP -->
<!-- DALTON_CAP_ELSE -->  - 若命中的 Watch 公司为**港股或 A 股标的**，<!-- DALTON_CAP:researchdata_bridge -->同步调用 `researchdata.finance(route="cn-hk", operation="filings", ticker=code_5_or_6, start=base_minus_1d, end=min(end_plus_1d, TODAY), limit=20)`（`end` 不得晚于当天 `TODAY`）检索巨潮法定公告（查不到，或者需要仅英文版的公告时，再用 `WebSearch` 查 `site:hkexnews.hk`），并按单一意图、带具体异常交易日分别调用 `researchdata.finance(route="cn-hk", operation="ask", ...)` 核查异动日资金流（如 `query="宁德时代 300750 2026-10-21 主力资金净流入和成交额"`）、龙虎榜（`query=f"{code_or_name} {异常日} 龙虎榜"`）、两融（`query=f"{code_or_name} {异常日} 两融"`）、回购（`query=f"{code_or_name} 回购"`）或 AH 溢价（`query="AH溢价"`）变化（不把多个意图拼入同一条 `ask`；读取返回 `summary` 与来源，若回退至同花顺即时口径须标明，拿不到历史日数据则写明缺口；平台财务表仅作初值，核心财务数字回公告核实）。<!-- DALTON_CAP_ELSE -->同步通过 `WebSearch` 与 `web_fetch` 检索港交所披露易（`site:hkexnews.hk`）、巨潮资讯网及公司 IR 官网的法定公告原文（核心财务数字回公告核实）。<!-- /DALTON_CAP -->
<!-- /DALTON_CAP -->- **社交媒体 X（按需补充）**：
  - 若前两步仍未完全解释异动，通过 `x_search` 检索 X 上的基本面讨论线索（必须与价格时间线吻合）。
<!-- DALTON_CAP:alphaengine -->- **AlphaEngine 卖方研报（严格受控，排在全部 Core 完成之后）**：
  - **先后顺序**：必须在全部 Core 公司的 AlphaEngine 检索完成之后才可调用；
  - **触发条件（仅满足其一时才查，且每家最多 1 次 `search_library`）**：
    1. 前面几步仍无法解释本次异动；
    2. 窗口相对同组超额超过 **$\pm 10.0$ 个百分点**；
    3. 异常日当天确实发生了**财报发布、业绩指引更新或主流券商评级调整**，需要读取卖方解读。
  - 若遇到 AlphaEngine 配额耗尽或未登录，立即停止并在“口径与缺口”中注明。<!-- DALTON_CAP_ELSE -->- **公开卖方点评深读（按需补充）**：
  - 对前面几步仍未解释、窗口相对同组超额超过 **$\pm 10.0$ 个百分点**，或发生**财报发布、业绩指引更新、主流券商评级调整**的标的，调用 `WebSearch` 与 `web_fetch` 精读公开机构点评全文。<!-- /DALTON_CAP --><!-- DALTON_CAP:wechat_mp -->
- **公众号文章库（`dalton_wechat_mp`，按需补充）**：完成上述原有来源检索后，可调用 `dalton_wechat_mp.search` 补充检索异动线索，引用与来源口径见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md`。<!-- /DALTON_CAP -->

---

## 三、输出与排版规则

1. **按事件类别分组撰写（周会稿第四节“Watch 异动”）**：
   - 将命中的 Watch 公司按驱动事件归类：**财报与指引**、**卖方评级变动**、**行业政策与监管**、**并购与资本运作**、**宏观与资金面挤压**；
   - 同一事件带动的多家 Watch 公司合并为一段阐述。
2. **持仓 Watch 优先置顶规则（周会稿第五节“未命中的 Watch”）**：
   - 覆盖名单中带持仓标记（`held: true`，如 Live Position 中的 Watch 标的）的公司，若本周命中则在第四节标明“（持仓）”；
   - **即使本周未命中异动筛选，持仓 Watch 公司也必须排在第五节“未命中的 Watch”表格的最前面**，完整展示其本周涨跌幅与相对同组超额表现。
