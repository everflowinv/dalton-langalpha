# Core 公司周度五源检索规范（`core-five-sources.md`）

在 `weekly-coverage-review` 的“Core 逐家”阶段，每家 Core 公司由一个独立的 `dalton-evidence` 子智能体负责，**严格遵守“一次只查一家公司”的纪律**，绝不把多家公司混入同一个检索 query。

---

## 一、检索时间窗口

- 设周度量化的起点收盘日为 `base`（上周同一交易日），终点收盘日为 `end`（最近一个完整交易日）。
- 定性检索窗口统一前后各放宽 1 天：**`start = base - 1 天`，`end = end + 1 天`**，以防漏掉盘后公告与跨时区发布的研报。

---

## 二、五类必查来源（Core Five Sources）

<!-- DALTON_CAP:alphaengine -->### 1. AlphaEngine（卖方研报、卖方点评、会议纪要、本机构会议、新闻公告）
<!-- DALTON_CAP:batch4_connectors -->通过 PTC 直接使用友好分类 `params.document_categories`（或显式调用 `dalton_alphaengine.list_filters(params={"filter_type": "document_types", "document_code": "summary"})` 查询细粒度 `type_ids`——注意无参 `list_filters()` 只返回友好 `categories`，不返回 `type_ids`），再调用 `dalton_alphaengine.search_library(...)`，每家公司执行以下独立检索（输出中须明确注明**“首屏 / 限定检索”**，不得声称全量穷尽）：
<!-- DALTON_CAP_ELSE -->通过 PTC 直接使用友好分类 `params.document_categories`（或显式调用 `researchdata.research(route="alphaengine", operation="list_filters", params={"filter_type": "document_types", "document_code": "summary"})` 查询细粒度 `type_ids`——注意无参 `list_filters()` 只返回友好 `categories`，不返回 `type_ids`），再调用 `researchdata.research(route="alphaengine", operation="search_library", ...)`，每家公司执行以下独立检索（输出中须明确注明**“首屏 / 限定检索”**，不得声称全量穷尽）：
<!-- /DALTON_CAP -->1. **研报与纪要类**：
   - `params={"document_categories": ["sell_side_report", "sell_side_comment", "foreign_report", "meeting_minutes"], "sort": "relevance"}`（或对应 `type_ids`）
   - `start: base - 1d`，`end: end + 1d`，`query`: 公司主名（美股用英文名/ticker，中概用中文名）。
2. **本周本机构会议（`meeting_scope="institution"` 独立检索）**：
<!-- DALTON_CAP:batch4_connectors -->   - 单独调用 `dalton_alphaengine.search_library(query=..., start=base_minus_1d, end=end_plus_1d, params={"meeting_scope": "institution", "sort": "relevance", "limit": 20})`（若无关键词浏览本周本机构全部最新会议，则不传 `query` 并用 `params={"meeting_scope": "institution", "sort": "newest", "limit": 20}`）；
<!-- DALTON_CAP_ELSE -->   - 单独调用 `researchdata.research(route="alphaengine", operation="search_library", query=..., start=base_minus_1d, end=end_plus_1d, params={"meeting_scope": "institution", "sort": "relevance", "limit": 20})`（若无关键词浏览本周本机构全部最新会议，则不传 `query` 并用 `params={"meeting_scope": "institution", "sort": "newest", "limit": 20}`）；
<!-- /DALTON_CAP -->   - 输出时注明**“首屏 / 限定检索”**，并保留完整字符串 `doc_id`（含 `_inst_` 后缀）。
3. **新闻与公告类**：
   - `params={"document_categories": ["news", "announcement"], "sort": "relevance"}`（或对应 `type_ids`）
   - 参数同上。
4. **跨语言补查与配额纪律**：
   - 当某类相关结果少于 3 条时，换用另一种语言的公司名补查 1 次；
   - 挑出解释本周股价或基本面变化最关键的文档调 `get_document` 读取正文；
   - **配额保护**：若接口返回“无查看权限或额度已达上限”或 `E_DESKTOP_NOT_RUNNING`，**立即停止重试**，在输出文件及“口径与缺口”中如实写明**“AlphaEngine 额度用尽 / 未登录，未覆盖”**，**严禁写成“本周无更新”**。<!-- DALTON_CAP_ELSE -->### 1. 公开卖方观点、评级变动与会议纪要
- 使用 `WebSearch`（带窗口 `start_date = base - 1d`、`end_date = end + 1d`）与 `web_fetch` 检索主流券商与外资行本周发布的评级调整、目标价变动、盈利预测修正及公开业绩会/行业会议纪要。
- 挑出解释本周股价或基本面变化最关键的 2–3 篇报道或公告原文精读正文，不凭标题或简短摘要下结论。<!-- /DALTON_CAP -->

<!-- DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai|research_all -->### 2. 研究库（<!-- DALTON_CAP:sales_notes -->`dalton_sales_notes`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb|sales_notes,funda_ai|sales_notes,company_wiki -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`dalton_tmtb`<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,funda_ai|tmtb,company_wiki -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->`dalton_funda_ai`<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai,company_wiki -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki -->`dalton_company_wiki`<!-- /DALTON_CAP --><!-- DALTON_CAP:!sales_notes,!tmtb,!funda_ai,!company_wiki,research_all -->`dalton_research_all`<!-- /DALTON_CAP -->）
通过 PTC 分别调用对应连接器<!-- DALTON_CAP:research_all -->，或用 `dalton_research_all.search` 跨库检索<!-- /DALTON_CAP -->：
<!-- DALTON_CAP:sales_notes|tmtb|funda_ai|research_all -->- **<!-- DALTON_CAP:sales_notes -->卖方销售邮件（`dalton_sales_notes`）<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb|sales_notes,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`dalton_tmtb`<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->`dalton_funda_ai`<!-- /DALTON_CAP --><!-- DALTON_CAP:!sales_notes,!tmtb,!funda_ai,research_all -->跨库研究连接器（`dalton_research_all`）<!-- /DALTON_CAP -->**：
  - 使用公司别名（`aliases`）在窗口内按关键词/语义调用对应连接器的 `search`（如 <!-- DALTON_CAP:sales_notes -->`dalton_sales_notes.search(query=..., start=..., end=...)`<!-- /DALTON_CAP --><!-- DALTON_CAP:!sales_notes,tmtb -->`dalton_tmtb.search(query=..., start=..., end=...)`<!-- /DALTON_CAP --><!-- DALTON_CAP:!sales_notes,!tmtb,funda_ai -->`dalton_funda_ai.search(query=..., start=..., end=...)`<!-- /DALTON_CAP --><!-- DALTON_CAP:!sales_notes,!tmtb,!funda_ai,research_all -->`dalton_research_all.search(query=..., start=..., end=...)`<!-- /DALTON_CAP -->），再调用对应连接器的 `read`<!-- DALTON_CAP:research_all -->（或 `dalton_research_all.read(document=...)`）<!-- /DALTON_CAP -->读取命中文档并按大小写精确复核提及本公司的段落；
  - **别名过宽拆分规则**：若某家公司别名较泛导致单次检索返回条数达到请求上限 `limit`（可能存在截断），按各个别名分开检索。
<!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki -->- **公司 Wiki（`dalton_company_wiki`，只读）**：
  - 调用 `dalton_company_wiki.list(params={"indexed_since": base, "company": TICKER})` 列出窗口内新入库的文档：归在本公司目录下的全部用 `dalton_company_wiki.read(document=...)` 读取；行业级文档中命中本公司别名 ≥ 2 次的读取。<!-- /DALTON_CAP --><!-- DALTON_CAP_ELSE -->### 2. 工作区知识层与历史观点对照
- 查阅当前公司工作区知识层（`../<TICKER>/thesis.md`、`debate.md`、`verdicts.md`、`data/consensus/`）与近期研究底稿，核对本周新信号相对既有论点与一致预期快照的边际变化。<!-- /DALTON_CAP -->

### 3. 公开新闻与法定公告（`WebSearch` / `sec`<!-- DALTON_CAP:researchdata_bridge --> / `cn-hk`<!-- /DALTON_CAP -->）
1. 执行 1 次带显式日期范围（`start_date = base - 1d`、`end_date = end + 1d`）的常规新闻检索；
<!-- DALTON_CAP:batch4_connectors -->2. 对 `screen.json` 中该公司出现**放量（量比 ≥ 2.0x）或单日明显偏离同组（|日超额| ≥ 3pp 或 |z| ≥ 2）**的每个异常交易日，额外执行 1 次定向检索：`"{公司名/TICKER} stock {YYYY-MM-DD} why"`。
<!-- DALTON_CAP:cn_hk -->3. **港股与 A 股必加 `dalton_cnhk` 深度检索（公告 + 资金面/交易结构）**：
   - **一手公告核查（`dalton_cnhk.filings`）**：调用 `dalton_cnhk.filings(ticker=code_5_or_6, start=base_minus_1d, end=min(end_plus_1d, TODAY), limit=20)`（`filings` 的 `end` 不得晚于当天 `TODAY`，否则整次调用失败；港股传 5 位零填充纯数字如 `"00700"`，A 股传 6 位纯数字如 `"600519"`，不带 `.HK`/`.SS`/`.SZ` 后缀），检索窗口内巨潮资讯（cninfo）发布的业绩、回购、股东增减持、重大合同或监管公告及 `pdf_link`；查不到，或者需要仅英文版的公告时，再用 `WebSearch` 查 `site:hkexnews.hk`。
   - **资金流、两融、龙虎榜、股东/回购与 AH 溢价（`dalton_cnhk.ask`）**：每次调用只查**单一意图**（不要把多个意图拼成一条 query）：资金流类查询必须带具体异动日或窗口日期（如 `query="宁德时代 300750 2026-10-21 主力资金净流入和成交额"`）；两融（`query=f"{code_or_name} {event_date} 两融"`）、龙虎榜（`query=f"{code_or_name} {event_date} 龙虎榜"`）、大宗交易（`query=f"{code_or_name} {event_date} 大宗交易"`）、回购（`query=f"{code_or_name} 回购"`）、分红（`query=f"{code_or_name} 分红"`）、AH 溢价（`query="AH溢价"`）各自单独调用一条 `ask`。必须检查返回的 `summary` 与实际来源：若东财接口失败回退到同花顺当日即时口径，成稿必须标明口径；拿不到指定历史日的数据就写明缺口，不得把即时/最新值当作窗口内日终数。若涉及财务报表数字，平台数据仅作二手初值线索，核心数字必须回法定公告原文核实；核对周度与区间回报时须核实复权口径（A 股默认前复权 `qfq`、港股默认不复权，跨源回退核查 `plan.source`）、分红、拆股与币种。<!-- DALTON_CAP_ELSE -->3. **港股与 A 股法定公告与交易面检索**：
   - 使用 `WebSearch` 与 `web_fetch` 检索港交所披露易（`site:hkexnews.hk`）、巨潮资讯网及公司 IR 官网在 `[base - 1d, end + 1d]` 窗口内的业绩、回购、股东增减持、重大合同与监管公告原文；核心财务数字必须回法定公告原文核实，核对周度与区间回报时须核实复权口径、分红、拆股与币种。<!-- /DALTON_CAP -->
<!-- DALTON_CAP_ELSE -->2. 对 `screen.json` 中该公司出现**放量（量比 ≥ 2.0x）或单日明显偏离同组（|日超额| ≥ 3pp 或 |z| ≥ 2）**的每个异常交易日，额外执行 1 次定向检索：`"{公司名/TICKER} stock {YYYY-MM-DD} why"`。
<!-- DALTON_CAP:researchdata_bridge -->3. **港股与 A 股必加 `cn-hk` 深度检索（公告 + 资金面/交易结构）**：
   - **一手公告核查（`operation="filings"`）**：调用 `researchdata.finance(route="cn-hk", operation="filings", ticker=code_5_or_6, start=base_minus_1d, end=min(end_plus_1d, TODAY), limit=20)`（`filings` 的 `end` 不得晚于当天 `TODAY`，否则整次调用失败；港股传 5 位零填充纯数字如 `"00700"`，A 股传 6 位纯数字如 `"600519"`，不带 `.HK`/`.SS`/`.SZ` 后缀），检索窗口内巨潮资讯（cninfo）发布的业绩、回购、股东增减持、重大合同或监管公告及 `pdf_link`；查不到，或者需要仅英文版的公告时，再用 `WebSearch` 查 `site:hkexnews.hk`。
   - **资金流、两融、龙虎榜、股东/回购与 AH 溢价（`operation="ask"`）**：每次调用只查**单一意图**（不要把多个意图拼成一条 query）：资金流类查询必须带具体异动日或窗口日期（如 `query="宁德时代 300750 2026-10-21 主力资金净流入和成交额"`）；两融（`query=f"{code_or_name} {event_date} 两融"`）、龙虎榜（`query=f"{code_or_name} {event_date} 龙虎榜"`）、大宗交易（`query=f"{code_or_name} {event_date} 大宗交易"`）、回购（`query=f"{code_or_name} 回购"`）、分红（`query=f"{code_or_name} 分红"`）、AH 溢价（`query="AH溢价"`）各自单独调用一条 `ask`。必须检查返回的 `summary` 与实际来源：若东财接口失败回退到同花顺当日即时口径，成稿必须标明口径；拿不到指定历史日的数据就写明缺口，不得把即时/最新值当作窗口内日终数。若涉及财务报表数字，平台数据仅作二手初值线索，核心数字必须回法定公告原文核实；核对周度与区间回报时须核实复权口径（A 股默认前复权 `qfq`、港股默认不复权，跨源回退核查 `plan.source`）、分红、拆股与币种。<!-- DALTON_CAP_ELSE -->3. **港股与 A 股法定公告与交易面检索**：
   - 使用 `WebSearch` 与 `web_fetch` 检索港交所披露易（`site:hkexnews.hk`）、巨潮资讯网及公司 IR 官网在 `[base - 1d, end + 1d]` 窗口内的业绩、回购、股东增减持、重大合同与监管公告原文；核心财务数字必须回法定公告原文核实，核对周度与区间回报时须核实复权口径、分红、拆股与币种。<!-- /DALTON_CAP -->
<!-- /DALTON_CAP -->
### 4. 社交媒体 X
- 检索带 `since:{base}` 的帖子，优先按浏览量与点赞数排序阅读；
- 只采纳有实质数据或基本面拆解的观点，且**必须能与行情走势或其他独立来源相互印证；对不上的内容直接弃用并在文末说明**。

<!-- DALTON_CAP:batch4_connectors -->### 5. 雪球讨论<!-- DALTON_CAP:community_sources -->（`dalton_community.xueqiu`）<!-- /DALTON_CAP -->
- 对港股、A 股、中概股及中文社区关注度高的核心标的，<!-- DALTON_CAP:community_sources -->调用 `dalton_community.xueqiu(operation="posts", ticker=..., pages=2)`（港股传 5 位代码如 `"00700"`、`"06181"`，A 股传 `"SH600519"` / `"SZ300750"`）或 `dalton_community.xueqiu(operation="search", query=f"{公司名/TICKER}", pages=1)` 获取窗口内讨论；对高价值长帖调用 `operation="post"` 读取全文；<!-- DALTON_CAP_ELSE -->使用 `WebSearch` 与 `web_fetch` 检索雪球及中文投资社区在窗口内的深度分析帖与财报拆解，并读取高价值长帖正文；<!-- /DALTON_CAP -->
<!-- DALTON_CAP_ELSE -->### 5. 雪球讨论<!-- DALTON_CAP:researchdata_bridge -->（`community(route="xueqiu")`）<!-- /DALTON_CAP -->
- 对港股、A 股、中概股及中文社区关注度高的核心标的，<!-- DALTON_CAP:researchdata_bridge -->调用 `researchdata.community(route="xueqiu", operation="posts", ticker=..., pages=2)`（港股传 5 位代码如 `"00700"`、`"06181"`，A 股传 `"SH600519"` / `"SZ300750"`）或 `researchdata.community(route="xueqiu", operation="search", query=f"{公司名/TICKER}", pages=1)` 获取窗口内讨论；对高价值长帖调用 `operation="post"` 读取全文；<!-- DALTON_CAP_ELSE -->使用 `WebSearch` 与 `web_fetch` 检索雪球及中文投资社区在窗口内的深度分析帖与财报拆解，并读取高价值长帖正文；<!-- /DALTON_CAP -->
<!-- /DALTON_CAP -->- 区分中文 KOL 基本面分析与散户情绪，只引用带发帖日期（`created_at`）和原帖链接（`url`）的帖子，且必须能与公告、行情或其他独立来源相互印证。
<!-- DALTON_CAP:wechat_mp -->
### 可选来源：公众号文章库（`dalton_wechat_mp`，按需补充）
- 完成上述原有来源检索后，可调用 `dalton_wechat_mp.search` / `dalton_wechat_mp.read` 补充检索，引用与来源口径见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md`。
<!-- /DALTON_CAP -->
---

## 三、每家 Core 公司必须回答的七个问题（输出至 `core-<TICKER>.md`）

子智能体在完成五源检索后，必须先读取该公司工作区的 `../<TICKER>/thesis.md`、`../<TICKER>/debate.md` 以及本周 `../<TICKER>/verdicts.md`，并在 `Home/dalton/research/weekly-<end>/core-<TICKER>.md` 中完整回答：

1. **窗口涨跌与同组对比**：本周复权涨跌幅、同组中位数、超额收益（pp）与窗口 z 值（来自 `screen.json`）；
2. **异常交易日定位**：哪一天出现了放量或相对同组明显背离；
3. **事件还原**：异常日当天及本周发生了什么具体事件（附一手公告、新闻<!-- DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai -->或研究库<!-- DALTON_CAP_ELSE -->或公开机构点评<!-- /DALTON_CAP -->来源）；
4. **卖方观点汇总**：本周发布研报/点评的机构、日期、评级、目标价变动与核心论点；
5. **归因判断（含 EPS vs 倍数分解）**：结合 `attribution.json` 中的 EPS 预期贡献（pp）与估值倍数贡献（pp），说明本周是盈利驱动、估值驱动、两者兼有还是相抵，以及背后的业务逻辑；
6. **对 Thesis 与 Debate 的影响**：结合该公司本周 `verdicts.md` 已记录的结论与本次新发现，评估对哪个支柱或 debate 有什么影响，给出本周综合事件五词，并判断是否具备升级为本周 `call_candidate` 的潜力；
7. **下一个检查点（Next Validation）**：接下来重点验证的指标、事件与具体日期。

---

## 四、知识层修改提案（`proposals/<TICKER>.json`）

子智能体在 Home 运行，不直接修改 `../<TICKER>/data/*.json`。凡有需要写入公司知识层的内容（包括将本周 EPS vs 倍数归因写入 `drivers` 的股价驱动记录、更新 `debate` 倾向或新增验证项），写入 `Home/dalton/research/weekly-<end>/proposals/<TICKER>.json`：

```json
{
  "ticker": "META",
  "week_end": "2026-10-30",
  "proposed_verdict": "THESIS_STRENGTHENED",
  "summary": "一句话总结本周对知识层的修订建议",
  "updates": [
    {
      "doc": "drivers",
      "reason": "写入 2026-10-30 周度 EPS 修正 vs 估值倍数归因记录",
      "payload": {
        "window": "2026-10-23 to 2026-10-30",
        "price_change_pct": 4.5,
        "eps_contrib_pp": 3.8,
        "pe_contrib_pp": 0.6,
        "driver": "盈利驱动"
      }
    }
  ]
}
```
