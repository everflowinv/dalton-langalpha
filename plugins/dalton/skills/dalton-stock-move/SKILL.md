---
name: dalton-stock-move
description: "解释某只股票一段时间内的大幅涨跌：先量化分解、读 thesis / debate 并冻结竞争解释，再查一手公告、新闻、同业与卖方，最后查社媒，给出对投资逻辑的含义与五词结论。用户想知道股票为什么涨跌时使用，不要求先有覆盖工作区。"
command: dalton-stock-move
depends_on_skills: [dalton-conventions, dalton-model]
---

# Dalton 股价异动归因（`dalton-stock-move`）

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.
公司认知按 `.agents/skills/dalton-knowledge/SKILL.md` 的读序读（`agent.md` 托管块 → `thesis.md` → `debate.md` → 按需 `drivers.md`、`management.md`、`verdicts.md`、`agenda.md`）；收尾按 `.agents/skills/dalton-agenda/SKILL.md` 的三步。

在聊天里回答“为什么涨跌”时，**同样按下方第 0–3 步顺序排查**（量化脚本 `scripts/move_quant.py` 几秒即可出结果，盘前/盘后加 `--session pre|post`），但不写工作区研究文件和知识层，结尾说明可以交给分析员在公司工作区做正式归因入库；在公司工作区里做正式归因时走完整流程（第 0–7 步）。

## 目标与原则

股价异动时，**第 0 步必须先量化分解并定位知识层**：跑 `move_quant.py`（对比同组中位数、板块 ETF 与指数期货，分清是板块/宏观 beta、个股 alpha 还是两者兼有，以及放量程度），同时读工作区 `thesis.md` / `debate.md`，**冻结 2–3 个竞争解释，各写一个可证伪点**（出现什么证据就排除它），防止被第一条新闻锚定；**第 1 步锁定事件窗口（历史问题禁止搜今天）并查一手公告（Filing / 公司公告）；第 2 步查新闻、同业联动与卖方研报<!-- DALTON_CAP:alphaengine|sales_notes|tmtb|guidepoint|research_all --> / 销售台点评（sales color）（<!-- DALTON_CAP:alphaengine -->AlphaEngine<!-- /DALTON_CAP --><!-- DALTON_CAP:alphaengine,sales_notes|alphaengine,tmtb|alphaengine,guidepoint --> / <!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->Sales Notes<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb|sales_notes,guidepoint --> / <!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->TMTB<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,guidepoint --> / <!-- /DALTON_CAP --><!-- DALTON_CAP:guidepoint -->Guidepoint<!-- /DALTON_CAP --><!-- DALTON_CAP:!alphaengine,!sales_notes,!tmtb,!guidepoint,research_all -->内部研究库<!-- /DALTON_CAP -->）<!-- DALTON_CAP_ELSE -->及公开机构点评<!-- /DALTON_CAP -->；第 3 步查社媒（X / 雪球，只作辅助）**，最后给出归因判断、对本公司 thesis/debate 的含义、收尾三问与事件五词结论。

- **硬性门槛**：量化脚本 `move_quant.py` 必须成功且 `data_ok=true` 才能下结论；若最新日线/盘外分钟线未出或数据缺失，立即停止归因并写明原因，严禁凭训练记忆补全。
- **全部定性线索带出处**：每条新闻、社媒讨论、filing、卖方观点、专家访谈必须带日期、链接或 `doc_id`，且核对发布时间在检索窗口内。
- **价格触发自动任务的不打扰原则（Beta No-Push Rule）**：当由价格触发自动任务（`dalton-<t>-move-up.json` / `dalton-<t>-move-down.json`）唤醒，且量化判定为 `sector_beta`、同时新闻/X/公告/卖方确认无个股层面事件时，只用 `knowledge_append_verdict` 写一条 `NO_CHANGE`（`progress="none"`，仍必填 `payoff_assessment`），**不向 PM 推送通知**——唯一例外是收尾三问判定赔率变了（`payoff_assessment.changed=true`，典型如板块普跌使股价越过三情景或买点价带）：此时按下方第 7 步写入推送稿、完成两轮 `check_language`，并以推送稿全文作为最后回复。

---

## 盘前 / 盘后 / 盘中异动的取证方法与去 Beta 方法

当用户询问“盘前为什么跌/涨”、“盘后为什么异动”或“今天盘中为什么跳水”时，在第 0 步完成量化分解、读 thesis / debate 并冻结竞争解释后，按以下取证方法推进（作为调查方法，而非机械死板的单步路由）：

1. **量化问题所指时段的涨跌（盘外分钟线）**：
   - 运行 `move_quant.py analyze --ticker {TICKER} --session pre|post|regular`（或在工具调用中开启 `extended_hours=True` 获取含盘前盘后的 1m/5m/30m 分钟线），准确量化**问题所指时段**（如盘前 `04:00–09:30 ET` 相对前一日正股收盘、盘后 `16:00–20:00 ET` 相对当日正股收盘）的涨跌幅与成交量。
   - 同步对照**同组中位数**、**板块 ETF**（如 `QQQ`、`SMH`、`XLK`）以及**指数期货**（`NQ=F`、`ES=F`、`YM=F`、`RTY=F`）在同一时段的涨跌。若不支持盘外分钟线的市场/标的（如港股、A 股或纯指数），按脚本退回提示改用常规时段或对应期货/ETF 代理。
2. **对齐隔夜宏观与跨资产 30 分钟时间线**：
   - 拉取原油（`BZ=F`、`CL=F`）、黄金（`GC=F`）、10 年期美债收益率（`^TNX`）、美元指数（`DX-Y.NYB`）、波动率（`^VIX`）及指数期货（`NQ=F`、`ES=F`）的隔夜/盘内 30 分钟线（`interval="30min", extended_hours=True`）。
   - 将目标股票盘前/盘后/盘中拐点与上述跨资产走势按 30 分钟时间线对齐：排查是否在地缘冲突推升油价、美债收益率跳升、或纳指期货急挫的同一时刻同步异动。
3. **排查同组大公司前一晚盘后财报与公告**：
   - 盘前或开盘异动高频源于**同组龙头前一晚盘后（AMC）或当日盘前（BMO）发布的财报、指引或资本开支口径**（例如 META 盘后财报影响 GOOGL/SNAP/PINS 次日盘前）。必须核查同组核心公司前晚至当日的 8-K / 财报新闻稿与盘后股价表现。
<!-- DALTON_CAP:sales_notes|tmtb|research_all -->4. **完整精读当天的收盘总结与交易台评论（<!-- DALTON_CAP:tmtb -->TMTB<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,sales_notes --> / <!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->Sales Notes<!-- /DALTON_CAP --><!-- DALTON_CAP:!tmtb,!sales_notes,research_all -->跨库研究连接器<!-- /DALTON_CAP -->）**：
   - 先用 <!-- DALTON_CAP:tmtb -->`dalton_tmtb.search(query=..., start=..., end=...)`<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,sales_notes --> 与 <!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->`dalton_sales_notes.search(query=..., start=..., end=...)`<!-- /DALTON_CAP --><!-- DALTON_CAP:!tmtb,!sales_notes,research_all -->`dalton_research_all.search(query=..., start=..., end=...)`<!-- /DALTON_CAP --> 搜索当日与前一日的科技/宏观收盘总结及交易台晨报/晚报；
   - **命中后必须调用 <!-- DALTON_CAP:tmtb -->`dalton_tmtb.read(document=...)`<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,sales_notes --> 或 <!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->`dalton_sales_notes.read(document=...)`<!-- /DALTON_CAP --><!-- DALTON_CAP:!tmtb,!sales_notes,research_all -->`dalton_research_all.read(document=...)`<!-- /DALTON_CAP --> 读取全文**，绝不能只看搜索列表的标题或片段摘要。<!-- DALTON_CAP_ELSE -->4. **精读当日市场收盘总结与主流机构点评**：
   - 使用 `WebSearch` 与 `WebFetch` 检索当日与前一日主流财经媒体与券商公开的收盘综述、行业点评及目标价/评级变动报道；
   - **命中关键报道后必须调用 `WebFetch` 读取正文**，绝不能只看搜索列表的标题或片段摘要。<!-- /DALTON_CAP -->
5. **去 Beta 与持续性检验方法（参照中国消费周报口径）**：
   - **先除各自市场基准再取同组中位数**：当同组包含跨市场标的（或需剥离大盘指数影响）时，先用每只股票收益除以各自所属市场基准（`(1 + r_stock) / (1 + r_MarketBench) - 1`，如美股对 `SPY`/`QQQ`、港股对恒指/恒科、A 股对沪深 300）得到去市场 beta 后的相对收益，再取同组中位数；
   - **检查是否单一驱动**：对比去 beta 前后的同组离散度与方向一致性，判断异动是由单一宏观/行业因子统一下杀，还是由公司个体事件驱动；
   - **持续性看 4 周与 13 周**：除当前异动窗口外，同步拉取 `4w`（约 1 个月）与 `13w`（约 1 个季度）的去 beta 累计超额表现，判断本次异动是短期情绪冲击/均值回归，还是 4 周与 13 周持续强弱趋势的延续。

---

## 执行流程（第 0–7 步）

### 第 0 步：先量化分解，读 thesis / debate，冻结竞争解释

任何异动归因都从这里开始，先定量、后定性，防止被第一条新闻锚定：

1. **量化分解（必须成功）**：
   - 按 `.agents/skills/dalton-stock-move/references/peer-groups.md` 的优先级解析同组（peer group）和板块 ETF（优先读 `../Home/dalton/coverage.yaml`），运行统一量化脚本：

```bash
python3 .agents/skills/dalton-stock-move/scripts/move_quant.py analyze \
  --ticker {TICKER} \
  --window "{WINDOW}" \
  --session {SESSION} \
  --coverage ../Home/dalton/coverage.yaml \
  --json
```

（`--session` 默认为 `regular`；盘前异动传 `--session pre`，盘后异动传 `--session post`。若用户指定了对比同组、ETF 或指数期货，可追加 `--peers A,B,C`、`--etf XLK`、`--futures NQ=F,ES=F`。）

   - 检查返回的 JSON：
     - `ok` 必须为 `true`，且 `data_ok` 必须为 `true`。若最新一根日线尚未生成导致 `data_ok: false`，**立即停止归因**，向用户说明“最新交易日行情尚未就绪，暂不下归因结论”（运行日志记录 `data_ok=false`，面向用户或 PM 的正文不写字段名）。
     - 记录核心量化指标：未复权收盘价 `close`、复权计算的区间涨跌幅 `change_pct`、逐日明细 `daily[]`（每行含逐日基准收益 `benchmark_pct`；无同组公司时 `peer_median_pct` 为 `null`）、当日成交量对前 20 日均量倍数 `volume_vs_adtv`、同组各成员涨跌 `peers[]` 与实际参与计算的成员 `peers_used[]`、同组来源 `peer_source`（`explicit` / `coverage` / `default_map` / `none`）、同组中位数 `peer_median`、板块 ETF 涨跌 `etf_change`、超额收益 `alpha_vs_peers` 与 `alpha_vs_sector`（盘前 / 盘后另有 `alpha_vs_futures`）、60 日日超额标准差 `sigma_60d_pct`、单日 `day_z`、窗口 `window_z`，以及分类判定 `assessment`（`sector_beta` / `stock_specific` / `mixed`；报告正文与对话回复统一写中文“板块共振 / 个股驱动 / 两者兼具”，不出现 `sector_beta` 等脚本判定值）；输出末尾的 `computed_at` 是本次计算的 ISO 时间，引用指标时用它核对输出版本。
     - **盘中成交量**：`session_complete`（当日交易时段是否已收盘）为 `false` 时，`volume_vs_adtv` 的含义是「截至当前的累计成交量占日均量比例」，并带已开盘分钟数 `session_elapsed_minutes`、全天交易分钟数 `session_length_minutes` 和时段进度 `session_progress`。盘中不得直接拿 `volume_vs_adtv` 单独判断缩量或放量，必须改看同进度比较值 `volume_comparison.scaled_vs_adtv`：当 `volume_comparison.basis == "same_time"`（与历史同一时刻累计均量对比）时，直接引用该比值；当 `volume_comparison.basis == "session_progress_scaled"`（缺少历史分时数据，按时段进度线性折算）时，正文引用该比值必须写明「按盘中时段进度折算」。美股的 `session_length_minutes` 用当天实际收盘时间（提前收市日短于常规全日）。港股与 A 股没有交易所半日市日历，输出 `session_calendar` 为 `regular_only`，说明中写「未识别半日市，提前收市日的折算值偏高」。收盘后（`session_complete` 为 `true`）`volume_vs_adtv` 仍是全日成交量相对前 20 日均量倍数。
     - **按 `benchmark` 写准对比基准**：`benchmark == "peers"` 时才是同组口径；`benchmark == "sector_etf"`（无同组公司，`peers` 为空、`peer_median` 与 `alpha_vs_peers` 为 `null`）时只能写“**相对板块 ETF**”；`benchmark == "futures"`（盘前 / 盘后且板块 ETF 数据缺失）时只能写“**相对指数期货**”；都不能写成“相对同组”或“对同组超额”，也不要和手算的同组数字混用。两类时段输出的指标不同：**日线窗口（`--session regular`）**按所选基准统一计算 `sigma_60d_pct`、`day_z`、`window_z` 与 `assessment`；**盘前 / 盘后（`--session pre|post`）**不输出 `sigma_60d_pct`、`day_z`、`window_z`，只按所选基准的超额收益（`alpha_vs_peers` / `alpha_vs_sector` / `alpha_vs_futures`）判定 `assessment`。
     - **更换同组后必须重跑**：用 `--peers A,B,C` 指定新同组后重新运行脚本，超额收益、`sigma_60d_pct`、`day_z`、`window_z` 与 `assessment` 一律采用**新输出的全部数字**；不要把新同组的手算超额和旧输出的 σ、z 值拼在一起用，两者基准不同，不可比。
2. **读公司知识层**：按 `.agents/skills/dalton-knowledge/SKILL.md` 的读序读取本工作区的 `agent.md` 托管块、`thesis.md`、`debate.md`（及按需 `drivers.md`、`verdicts.md`、`agenda.md`），明确当前支柱与关键 debate 的确认 / 警告 / 证伪阈值，后续判断异动是否触及这些阈值。
   - **看本方模型**（在公司工作区做正式归因时）：运行 `python3 .agents/skills/dalton-model/scripts/model_status.py --workspace-dir . --latest-disclosed <最新已披露季度>`，按 `.agents/skills/dalton-model/SKILL.md`「运行开头看模型是否落后」安排；第 6 步用当前版本的数字判断预期是否变了。
   - **大盘普跌/普涨防重**：若当天由价格触发唤醒，先读本工作区 `verdicts.md`（及必要时查兄弟工作区当日结论）看今天是否已有同类宏观/板块归因；若有则直接引用宏观背景，聚焦排查本公司有无独立个股事件。
3. **冻结 2–3 个竞争解释**：结合量化结果与知识层，写下 2–3 个竞争解释（如：板块 / 宏观 beta、公司个别事件、资金面 / 仓位挤压、数据或流动性因素），**每个解释各写一个可证伪点**（“出现 / 不出现什么证据就排除它”）。第 1–3 步的检索按这些解释逐一取证；竞争解释的逐条核验记在内部底稿，报告正文只写主要归因以及会改变结论的竞争解释。

### 第 1 步：锁定事件窗口，查一手公告

**先锁窗口再检索**：明确异动日或区间，确定量化时间窗口（`--window`）、事件新闻/X 窗口 `[NEWS_START, NEWS_END]`（事件日前一天到事件日，或区间起点前 1 天到终点）与扩展定性检索窗口 `[SEARCH_START, SEARCH_END]`（向前延伸 2–3 天以覆盖前一日盘后公告、周末事件或跨时区研报）。**用户问的是历史单日或历史区间时，禁止先搜今天的新闻**——直接按事件窗口检索，防止把检索日的新进展错当成异动原因：

| 用户说法 | `move_quant.py --window` | 新闻/X 窗口 `[NEWS_START, NEWS_END]` | 扩展定性窗口 `[SEARCH_START, SEARCH_END]`（Filing / 卖方 / 历史区间） |
|---|---|---|---|
| “今天” / “today” / 价格触发 | `1d` | `TODAY - 1d` 至 `TODAY` | 过去 2–3 天（`end - 2d` 至 `end`） |
| “昨天” / 指定单日 `YYYY-MM-DD` | `1d --end YYYY-MM-DD` | `end - 1d` 至 `end` | 该日前 2 天至该日 |
| “这周” / “上周” | `1w` | 窗口起点前 1 天至终点 | 窗口起点前 2 天至窗口终点 |
| “这个月” | `1m` | 窗口起点前 1 天至终点 | 窗口起点前 3 天至窗口终点 |
| “最近”（未指明） | `1w` | 窗口起点前 1 天至终点 | 过去 2 周 |
| 指定区间 `YYYY-MM-DD to YYYY-MM-DD` | `YYYY-MM-DD to YYYY-MM-DD` | 起点前 1 天至终点 | 起点前 2 天至终点 |

锁定窗口后，排查一手基本面公告与交易所披露：
- **美股本土公司**：调用 `dalton_sec.list_filings(ticker=TICKER, forms="8-K,10-Q,10-K,S-3ASR,424B2,424B5,4,SC 13D,SC 13G", limit=10, as_of=SEARCH_END)`（`forms` 为逗号分隔字符串，无 `since`/`until` 参数，用 `as_of` 指定截止日，返回后按 `filing_date` 过滤 `[SEARCH_START, SEARCH_END]` 窗口内的公告）。
- **在美上市外国私人发行人（ADR）**：`forms` 额外包含 `,6-K,20-F`。
<!-- DALTON_CAP:batch4_connectors -->- 若有新 filing，用 `dalton_sec`（如 `dalton_sec.read_filing_item(ticker=TICKER, form="8-K", item="2.02")`、`dalton_sec.list_eight_k_events(ticker=TICKER)`）或 `get_sec_filing` 读取对应 Item / 附件正文（如 8-K EX-99.1），列出 filing 类型、提交日期、Item 号、accession 与链接。
<!-- DALTON_CAP:cn_hk -->- **港股与 A 股公司（`dalton_cnhk`）**：
  1. **法定公告检索（`dalton_cnhk.filings`）**：在 PTC 中调用 `dalton_cnhk.filings(ticker=CODE_5_OR_6, start=SEARCH_START, end=min(SEARCH_END, TODAY), limit=20)`（`end` 不得晚于当天 `TODAY`，否则整次调用失败；港股传 5 位零填充纯数字如 `"00700"`，A 股传 6 位纯数字如 `"600519"`，不带 `.HK`/`.SS`/`.SZ` 后缀），调取巨潮资讯（cninfo）公告标题、日期、类别与 `pdf_link` 原文链接；查不到，或者需要仅英文版的公告时，再用 `WebSearch(query=f"site:hkexnews.hk {TICKER}", start_date=SEARCH_START, end_date=SEARCH_END)`。
  2. **场内资金流、两融、龙虎榜、回购与 AH 溢价核查（`dalton_cnhk.ask`）**：每次调用只查**单一意图**（严禁把多个意图拼成一条 query）：资金流类查询必须带上具体异动日/窗口日期（例如 `dalton_cnhk.ask(query="宁德时代 300750 2026-10-21 主力资金净流入和成交额", limit=20)`）；两融（`query=f"{code_or_name} {event_date} 两融"`）、龙虎榜（`query=f"{code_or_name} {event_date} 龙虎榜"`）、回购（`query=f"{code_or_name} 回购"`）、AH 溢价（`query="AH溢价"`）各自单独调用一条 `ask`。必须检查返回的 `summary` 与实际来源：若东财接口失败回退至同花顺当日即时口径，成稿必须标明口径，拿不到指定历史日数据则如实写明缺口，不得把即时/最新值当作窗口内历史日终数。若涉及财务数字，平台返回表仅作二手初值线索，核心财务数字必须回法定公告原文核实；回报计算须核对复权、分红、拆股与交易/报表币种（完整细则见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §12）。<!-- DALTON_CAP_ELSE -->- **港股与 A 股公司**：通过 `WebSearch` 与 `WebFetch` 检索港交所披露易（`site:hkexnews.hk`）、巨潮资讯网及公司 IR 官网在 `[SEARCH_START, SEARCH_END]` 窗口内的法定公告原文（含业绩、回购、股东增减持、重大合同及监管披露），结合公开行情与资金面报道核查成交量与资金流向变化；核心财务数字必须回法定公告原文核实，回报计算须核对复权、分红、拆股与交易/报表币种（完整细则见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §12）。<!-- /DALTON_CAP -->
<!-- DALTON_CAP_ELSE -->- 若有新 filing，用 <!-- DALTON_CAP:researchdata_bridge -->`researchdata.finance(route="sec", ...)`（如 `finance(route="sec", operation="read-item", ticker=TICKER, form="8-K", item="2.02")`、`finance(route="sec", operation="eight-k", ticker=TICKER)`）或 <!-- /DALTON_CAP -->`get_sec_filing` 读取对应 Item / 附件正文（如 8-K EX-99.1），列出 filing 类型、提交日期、Item 号、accession 与链接。
<!-- DALTON_CAP:researchdata_bridge -->- **港股与 A 股公司（`route="cn-hk"`）**：
  1. **法定公告检索（`operation="filings"`）**：在 PTC 中调用 `researchdata.finance(route="cn-hk", operation="filings", ticker=CODE_5_OR_6, start=SEARCH_START, end=min(SEARCH_END, TODAY), limit=20)`（`end` 不得晚于当天 `TODAY`，否则整次调用失败；港股传 5 位零填充纯数字如 `"00700"`，A 股传 6 位纯数字如 `"600519"`，不带 `.HK`/`.SS`/`.SZ` 后缀），调取巨潮资讯（cninfo）公告标题、日期、类别与 `pdf_link` 原文链接；查不到，或者需要仅英文版的公告时，再用 `WebSearch(query=f"site:hkexnews.hk {TICKER}", start_date=SEARCH_START, end_date=SEARCH_END)`。
  2. **场内资金流、两融、龙虎榜、回购与 AH 溢价核查（`operation="ask"`）**：每次调用只查**单一意图**（严禁把多个意图拼成一条 query）：资金流类查询必须带上具体异动日/窗口日期（例如 `researchdata.finance(route="cn-hk", operation="ask", query="宁德时代 300750 2026-10-21 主力资金净流入和成交额", limit=20)`）；两融（`query=f"{code_or_name} {event_date} 两融"`）、龙虎榜（`query=f"{code_or_name} {event_date} 龙虎榜"`）、回购（`query=f"{code_or_name} 回购"`）、AH 溢价（`query="AH溢价"`）各自单独调用一条 `ask`。必须检查返回的 `summary` 与实际来源：若东财接口失败回退至同花顺当日即时口径，成稿必须标明口径，拿不到指定历史日数据则如实写明缺口，不得把即时/最新值当作窗口内历史日终数。若涉及财务数字，平台返回表仅作二手初值线索，核心财务数字必须回法定公告原文核实；回报计算须核对复权、分红、拆股与交易/报表币种（完整细则见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §12）。<!-- DALTON_CAP_ELSE -->- **港股与 A 股公司**：通过 `WebSearch` 与 `WebFetch` 检索港交所披露易（`site:hkexnews.hk`）、巨潮资讯网及公司 IR 官网在 `[SEARCH_START, SEARCH_END]` 窗口内的法定公告原文（含业绩、回购、股东增减持、重大合同及监管披露），结合公开行情与资金面报道核查成交量与资金流向变化；核心财务数字必须回法定公告原文核实，回报计算须核对复权、分红、拆股与交易/报表币种（完整细则见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §12）。<!-- /DALTON_CAP -->
<!-- /DALTON_CAP -->- 若窗口内无新公告，明确写“窗口内无新 filing / 公告”。

### 第 2 步：新闻、同业与卖方研报 / 销售台点评（sales color）

1. **最新新闻检索（`WebSearch`，日期范围传入事件窗口 `[NEWS_START, NEWS_END]`）**：
   调用直连工具 `WebSearch`（定义见 `src/dalton/web_search/gemini_grounding.py`）：
   ```python
   WebSearch(
       query=f"{TICKER} {COMPANY_NAME} stock move news",
       start_date=NEWS_START,
       end_date=NEWS_END,
       topic="news",
   )
   ```
   （“今天”的异动即 `TODAY - 1d` 至 `TODAY`。）
   - `start_date` 和 `end_date` 仅作搜索优先日期提示，不是严格过滤；须逐条核对原网页或视频的实际发布日期是否在窗口内，剔除窗口外的旧闻。
   - 每条保留的新闻必须附上标题、来源媒体、发布日期、原始链接，并标明是**一手报道**（公司新闻稿、路透/彭博首发、监管原文）还是**二手转载**。

2. **市场状态与同业联动**：
<!-- DALTON_CAP:batch4_connectors -->   - <!-- DALTON_CAP:data_jobs -->**读市场状态快照（`dalton_market_regime`）**：在沙箱中调用 `dalton_market_regime.snapshot()` 读取最新市场状态（美股顶部/底部框架 `stage` 与 `summary`、`put_hedge` 提醒、动量 `momentum.reading`、A 股/港股/亚洲读数及 `as_of` 日期），把当前所处的市场阶段与情绪/拥挤度读数写进“大盘/板块 beta”的判断依据；若返回 `stale=true`，必须在归因中显式注明数据滞后及 `as_of` / `warnings` 说明。**历史异动归因只能用事件时点附近的市场状态快照**（当时的读数或报告记录）；拿不到就把“当时市场状态”列为缺口，**当前快照只能另列为“当前背景”，不得用来解释历史异动**。<!-- /DALTON_CAP -->
<!-- DALTON_CAP_ELSE -->   - **读市场状态快照（`market-regime`）**：在沙箱中调用 `macro(route="market-regime", operation="snapshot")` 读取最新市场状态（美股顶部/底部框架 `stage` 与 `summary`、`put_hedge` 提醒、动量 `momentum.reading`、A 股/港股/亚洲读数及 `as_of` 日期），把当前所处的市场阶段与情绪/拥挤度读数写进“大盘/板块 beta”的判断依据；若返回 `stale=true`，必须在归因中显式注明数据滞后及 `as_of` / `warnings` 说明。**历史异动归因只能用事件时点附近的市场状态快照**（当时的读数或报告记录）；拿不到就把“当时市场状态”列为缺口，**当前快照只能另列为“当前背景”，不得用来解释历史异动**。
<!-- /DALTON_CAP -->   - **排查同组同行财报与公告联动**：按上文“盘前 / 盘后 / 盘中异动的取证方法与去 Beta 方法”第 3 点核查同组核心公司前晚至当日的财报/8-K 与股价联动。

<!-- DALTON_CAP:alphaengine|sales_notes|tmtb|guidepoint|research_all -->3. **卖方观点、专家访谈与内部研究库**（通过 PTC，在沙箱代码中调用对应研究连接器）：
<!-- DALTON_CAP:batch4_connectors -->   1. <!-- DALTON_CAP:alphaengine -->**AlphaEngine 卖方研报、点评与机构会议**：
      卖方研报/点评/纪要可传 `params={"document_categories": ["sell_side_report", "sell_side_comment", "foreign_report", "meeting_minutes"], "sort": "relevance"}`，本机构录制会议必须拆成独立调用 `params={"meeting_scope": "institution", "sort": "relevance"}`（`institution_meetings` / `personal_meetings` 不能与卖方研报等非会议分类混在同一调用里，否则触发 `E_SCOPE_CONFLICT`）；若需细粒度 `type_ids`，必须显式调 `dalton_alphaengine.list_filters(params={"filter_type": "document_types", "document_code": "summary"})`（无参 `list_filters()` 只返回友好 `categories`，不返回 `type_ids`）：
      ```python
      dalton_alphaengine.search_library(
          query=f"{COMPANY_NAME} {TICKER}",
          start=SEARCH_START,
          end=SEARCH_END,
          limit=20,
          params={
              "document_categories": ["sell_side_report", "sell_side_comment", "foreign_report", "meeting_minutes"],
              "sort": "relevance",
          },
      )
      dalton_alphaengine.search_library(
          query=f"{COMPANY_NAME} {TICKER}",
          start=SEARCH_START,
          end=SEARCH_END,
          limit=20,
          params={
              "meeting_scope": "institution",
              "sort": "relevance",
          },
      )
      ```
      对解释本次异动最相关的研报或会议纪要调用 `dalton_alphaengine.get_document(params={"doc_id": DOC_ID, "content_field": "auto", "offset": 0, "max_chars": 30000})` 读取正文（`DOC_ID` 原样保留完整字符串含 `_inst_` 后缀；`content_field` 仅接受 `"auto"|"original_text"|"content"|"digest"|"digest_cn"|"main_point"|"question_answer"`，若所选字段为空且返回 `available_content_fields`，改读 `original_text`、`digest` 或 `question_answer`，按 `next_offset` 续读直到 `complete=true` 或 `next_offset` 为空）。<!-- /DALTON_CAP -->
   2. <!-- DALTON_CAP:sales_notes|tmtb|research_all -->**<!-- DALTON_CAP:sales_notes -->卖方销售邮件<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb -->与<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb --> TMTB<!-- /DALTON_CAP --><!-- DALTON_CAP:!sales_notes,!tmtb,research_all -->跨库研究连接器<!-- /DALTON_CAP -->**：
      同一时间窗口检索 <!-- DALTON_CAP:sales_notes -->`dalton_sales_notes.search(query=f"{COMPANY_NAME} {TICKER}", start=SEARCH_START, end=SEARCH_END, limit=10)`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb --> 与 <!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`dalton_tmtb.search(query=f"{COMPANY_NAME} {TICKER}", start=SEARCH_START, end=SEARCH_END, limit=10)`<!-- /DALTON_CAP --><!-- DALTON_CAP:!sales_notes,!tmtb,research_all -->`dalton_research_all.search(query=f"{COMPANY_NAME} {TICKER}", ticker=TICKER, start=SEARCH_START, end=SEARCH_END, limit=10)`<!-- /DALTON_CAP -->，提取买方持仓、买方预期（whisper）、资金流或大行销售台（desk）点评；**搜索命中后必须用 <!-- DALTON_CAP:tmtb -->`dalton_tmtb.read(document=DOC_ID)`<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,sales_notes --> 或 <!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->`dalton_sales_notes.read(document=DOC_ID)`<!-- /DALTON_CAP --><!-- DALTON_CAP:!tmtb,!sales_notes,research_all -->`dalton_research_all.read(document=DOC_ID)`<!-- /DALTON_CAP --> 完整读取正文，以正文全文为判断依据**。<!-- /DALTON_CAP -->
<!-- DALTON_CAP_ELSE -->   1. <!-- DALTON_CAP:alphaengine -->**AlphaEngine 卖方研报、点评与机构会议**：
      卖方研报/点评/纪要可传 `params={"document_categories": ["sell_side_report", "sell_side_comment", "foreign_report", "meeting_minutes"], "sort": "relevance"}`，本机构录制会议必须拆成独立调用 `params={"meeting_scope": "institution", "sort": "relevance"}`（`institution_meetings` / `personal_meetings` 不能与卖方研报等非会议分类混在同一调用里，否则触发 `E_SCOPE_CONFLICT`）；若需细粒度 `type_ids`，必须显式调 `research(route="alphaengine", operation="list_filters", params={"filter_type": "document_types", "document_code": "summary"})`（无参 `list_filters()` 只返回友好 `categories`，不返回 `type_ids`）：
      ```python
      research(
          route="alphaengine",
          operation="search_library",
          query=f"{COMPANY_NAME} {TICKER}",
          start=SEARCH_START,
          end=SEARCH_END,
          limit=20,
          params={
              "document_categories": ["sell_side_report", "sell_side_comment", "foreign_report", "meeting_minutes"],
              "sort": "relevance",
          },
      )
      research(
          route="alphaengine",
          operation="search_library",
          query=f"{COMPANY_NAME} {TICKER}",
          start=SEARCH_START,
          end=SEARCH_END,
          limit=20,
          params={
              "meeting_scope": "institution",
              "sort": "relevance",
          },
      )
      ```
      对解释本次异动最相关的研报或会议纪要调用 `research(route="alphaengine", operation="get_document", params={"doc_id": DOC_ID, "content_field": "auto", "offset": 0, "max_chars": 30000})` 读取正文（`DOC_ID` 原样保留完整字符串含 `_inst_` 后缀；`content_field` 仅接受 `"auto"|"original_text"|"content"|"digest"|"digest_cn"|"main_point"|"question_answer"`，若所选字段为空且返回 `available_content_fields`，改读 `original_text`、`digest` 或 `question_answer`，按 `next_offset` 续读直到 `complete=true` 或 `next_offset` 为空）。<!-- /DALTON_CAP -->
   2. <!-- DALTON_CAP:sales_notes|tmtb|research_all -->**<!-- DALTON_CAP:sales_notes -->卖方销售邮件<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb -->与<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb --> TMTB<!-- /DALTON_CAP --><!-- DALTON_CAP:!sales_notes,!tmtb,research_all -->跨库研究连接器<!-- /DALTON_CAP -->**：
      同一时间窗口检索 <!-- DALTON_CAP:sales_notes -->`dalton_sales_notes.search(query=f"{COMPANY_NAME} {TICKER}", start=SEARCH_START, end=SEARCH_END, limit=10)`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb --> 与 <!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`dalton_tmtb.search(query=f"{COMPANY_NAME} {TICKER}", start=SEARCH_START, end=SEARCH_END, limit=10)`<!-- /DALTON_CAP --><!-- DALTON_CAP:!sales_notes,!tmtb,research_all -->`dalton_research_all.search(query=f"{COMPANY_NAME} {TICKER}", ticker=TICKER, start=SEARCH_START, end=SEARCH_END, limit=10)`<!-- /DALTON_CAP -->，提取买方持仓、买方预期（whisper）、资金流或大行销售台（desk）点评；**搜索命中后必须用 <!-- DALTON_CAP:tmtb -->`dalton_tmtb.read(document=DOC_ID)`<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,sales_notes --> 或 <!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->`dalton_sales_notes.read(document=DOC_ID)`<!-- /DALTON_CAP --><!-- DALTON_CAP:!tmtb,!sales_notes,research_all -->`dalton_research_all.read(document=DOC_ID)`<!-- /DALTON_CAP --> 完整读取正文，以正文全文为判断依据**。<!-- /DALTON_CAP -->
<!-- /DALTON_CAP -->   3. <!-- DALTON_CAP:guidepoint -->**Guidepoint 专家访谈与一线反馈**：
      同一时间窗口检索 `dalton_guidepoint.search_library(query=f"{COMPANY_NAME} {TICKER}", start=SEARCH_START, end=SEARCH_END, limit=10)`<!-- DALTON_CAP:research_all -->（或用 `dalton_research_all.search(query=f"{COMPANY_NAME} {TICKER}", ticker=TICKER, start=SEARCH_START, end=SEARCH_END, limit=10)` 一次跨库检索本地库<!-- DALTON_CAP:alphaengine -->、AlphaEngine<!-- /DALTON_CAP --> 与 Guidepoint）<!-- /DALTON_CAP -->，核查供应链、渠道、客户或竞品的一线变化；写作前先读 `.agents/skills/dalton-conventions/SKILL.md` §5 与 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §11 并按其执行，满足专家署名合规、原文词数上限与单一来源标注要求。<!-- /DALTON_CAP -->
   4. **身份与状态纪律**：<!-- DALTON_CAP_ELSE -->3. **公开卖方观点与机构点评**：
   1. **公开卖方研报与评级变动**：使用 `WebSearch`（限定 `start_date=SEARCH_START, end_date=SEARCH_END`）与 `WebFetch` 检索主流券商与外资行针对本次异动的点评、评级与目标价调整、盈利预测修正及产业链一线反馈，并读取关键报道全文，不得只凭标题或摘要下判断。
   2. **身份与状态纪律**：<!-- /DALTON_CAP -->
      - 列出机构、日期、作者与标题，提炼评级/目标价变化与核心论点；来源标注与文档编号位置、卖方身份写法及空结果与渠道失败的披露位置，写作前先读 `.agents/skills/dalton-conventions/references/writing.md` §2 第 2、5 条与 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §3、§7 并按其执行（检索正常无新增写“窗口内无新研报”，渠道失败按缺口规则如实披露）。

### 第 3 步：社媒与社区讨论（最后辅助）

1. **X（推特）讨论检索（`x_search`<!-- DALTON_CAP:researchdata_bridge --> 及 PTC `x-timeline`<!-- /DALTON_CAP -->，限定事件窗口 `[NEWS_START, NEWS_END]`）**：
<!-- DALTON_CAP:batch4_connectors -->   调用直连工具 `x_search`（定义见 `src/dalton/web_search/x_search_direct.py`）：
   ```python
   x_search(
       query=f"{TICKER} OR {COMPANY_NAME}",
       from_date=NEWS_START,
       to_date=NEWS_END,
       handles=HANDLES,
   )
   ```<!-- DALTON_CAP:community_sources -->
   或在 PTC 沙箱中调用 `dalton_community.x_timeline`：
   ```python
   dalton_community.x_timeline(
       operation="search",
       query=f"{TICKER} {COMPANY_NAME}",
       since=NEWS_START,
       until=NEWS_END,
       count=20,
   )
   ```<!-- /DALTON_CAP -->
   - 只保留有实质内容的帖子（管理层/官方账号表态、具体业务数据拆解、行业上下游交叉验证、知名机构/基本面投资人分析、突发事件一线反应），过滤纯情绪宣泄与 meme。
<!-- DALTON_CAP_ELSE -->   调用直连工具 `x_search`（定义见 `src/dalton/web_search/x_search_direct.py`）：
   ```python
   x_search(
       query=f"{TICKER} OR {COMPANY_NAME}",
       from_date=NEWS_START,
       to_date=NEWS_END,
       handles=HANDLES,
   )
   ```<!-- DALTON_CAP:researchdata_bridge -->
   或在 PTC 沙箱中调用 `researchdata.community` 的 `x-timeline` 路由（定义见 `scripts/dalton/researchdata_bridge.py`）：
   ```python
   community(
       route="x-timeline",
       operation="search",
       query=f"{TICKER} {COMPANY_NAME}",
       since=NEWS_START,
       until=NEWS_END,
       count=20,
   )
   ```<!-- /DALTON_CAP -->
   - 只保留有实质内容的帖子（管理层/官方账号表态、具体业务数据拆解、行业上下游交叉验证、知名机构/基本面投资人分析、突发事件一线反应），过滤纯情绪宣泄与 meme。
<!-- /DALTON_CAP -->   - 附上作者 handle、帖子链接（及发帖时间，如有），明确区分**有信息量的专业观点（informed opinion）**与**散户情绪**。
<!-- DALTON_CAP:batch4_connectors -->   - 若目标公司为港股、A 股或中概股，<!-- DALTON_CAP:community_sources -->同步调用 `dalton_community.xueqiu(operation="posts", ticker=CODE, pages=2)`（港股传 5 位代码如 `"00700"`、`"06181"`，A 股传 `"SH600519"` / `"SZ300750"`；如需全文或评论可追加 `operation="post"` / `"comments"`）拉取异动日前后的讨论流，<!-- DALTON_CAP_ELSE -->同步通过 `WebSearch` 检索雪球及中文投资社区在异动日前后的深度讨论帖，<!-- /DALTON_CAP -->区分中文 KOL 深度拆解与散户情绪，且只引用带原帖链接（`url`）和发帖时间（`created_at`）的帖子。
<!-- DALTON_CAP_ELSE -->   - 若目标公司为港股、A 股或中概股，<!-- DALTON_CAP:researchdata_bridge -->同步调用 `researchdata.community(route="xueqiu", operation="posts", ticker=CODE, pages=2)`（港股传 5 位代码如 `"00700"`、`"06181"`，A 股传 `"SH600519"` / `"SZ300750"`；如需全文或评论可追加 `operation="post"` / `"comments"`）拉取异动日前后的讨论流，<!-- DALTON_CAP_ELSE -->同步通过 `WebSearch` 检索雪球及中文投资社区在异动日前后的深度讨论帖，<!-- /DALTON_CAP -->区分中文 KOL 深度拆解与散户情绪，且只引用带原帖链接（`url`）和发帖时间（`created_at`）的帖子。
<!-- /DALTON_CAP -->2. **社媒纪律**：社媒与社区讨论只能作辅助线索，必须在报告中明确标为“市场传闻 / 未经证实”，不得与一手公告、权威新闻、卖方研报等硬证据混为一谈；`x_search` 的综合摘要可能编造事实（例：把未发布的财报说成已发布），只能当线索，结论只引用有链接的具体帖子，并用公告、新闻或研究库核实。

### 第 4 步：跨资产时间线、去 Beta 持续性检验与历史窗口补检

1. **跨资产时间线与去 Beta 持续性检验**：当需要进一步拆解盘内拐点或多周持续性时，按上文“盘前 / 盘后 / 盘中异动的取证方法与去 Beta 方法”第 1、2、5 点完成盘外分钟线对比、隔夜宏观 30 分钟时间线对齐及去市场基准后的 `4w`、`13w` 持续性检验。
2. **历史单日与多日窗口的新闻/X 补检**：若分析对象为历史单日（“昨天”或指定某一天 `YYYY-MM-DD`，事件窗口 `NEWS_START = end - 1d` 至 `NEWS_END = end`）或多日区间（如 `1w`、`1m`，事件窗口 `NEWS_START` 至 `NEWS_END` 为区间起点前 1 天至终点），核对第 2、3 步的检索确实按事件窗口（而非检索当日）执行；有遗漏时必须用 `WebSearch(query=f"{TICKER} {COMPANY_NAME} news", start_date=NEWS_START, end_date=NEWS_END, topic="news")` 与 `x_search(query=f"{TICKER} OR {COMPANY_NAME}", from_date=NEWS_START, to_date=NEWS_END, handles=HANDLES)` 按事件窗口补搜新闻与 X。

### 第 5 步：并行组织原则

- 定性检索互相独立，但**顺序上必须先完成第 0 步的量化分解与竞争解释冻结，再按第 1 步一手公告 → 第 2 步新闻 / 同业 / 卖方 → 第 3 步社媒的次序推进**：
  - 单只股票异动归因通常由主智能体直接调用工具完成，上下文最紧凑、开销最低；
  - 若涉及复杂事件或多只股票深度下钻，可派 2–4 个 `dalton-evidence` 子智能体并行取证（各自写 `research/<D>-stock-move/` 下的取证分片文件，主智能体汇总）。

### 第 6 步：综合归因与对 Thesis 的含义

1. 结合第 0 步已读的 `thesis.md`、`debate.md`（及按需 `drivers.md`、`verdicts.md`），综合第 0–4 步证据，回答：
   - **主要驱动**：个股事件 / 板块共振 / 宏观与利率 / 资金面与仓位挤压 / 原因暂缺，并给出催化剂主次排序；
   - **主要归因与关键竞争解释**：第 0 步冻结的 2–3 个竞争解释逐条核验记在内部底稿；报告正文写主要归因，以及会改变结论的竞争解释（不逐条罗列已排除的无关解释）；
   - **对 thesis 的含义**：这次异动背后的事实是否触及某个核心支柱（确认/警告/证伪阈值）或某条关键 debate？当前市场定价是对还是错（过度反应 / 反应不足 / 合理反映了基本面变化）？
   - **收尾三问（报告正文必答，并把第三问的结论写进 `verdict` 的 `payoff_assessment` 字段）**：经营变了吗？预期变了吗？赔率变了吗？——分别回答事件是否改变经营事实、是否改变市场预期（当前定价水平），以及是否改变当前价格下的赔率。赔率比较的**基准是上一份带日期、锚价和期限的报告里的三情景价带与所需胜率**。没有这份历史基准时，正文写「尚未评估」，不得写成赔率没变，也不得声称已经比较出了变化。有基准且预期收益或所需胜率发生变化时，正文列出变动前后的数值与差额（例如预期收益从 +17.3% 到 +21.8%，差额 +4.5 个百分点；所需熊市权重从约 34% 到约 24%，差额约 -10 个百分点）。若仅因股价在原价带内波动产生差额、未触发下列五种情形之一，则 `changed` 仍填 `false`、`reason` 仍填 `"none"`。是否推送仍按第 7 步规则判定。除「尚未评估」外，赔率变好、变差或没变都要写明方向与依据。
     - `payoff_assessment` 的填法（完整细则见 `.agents/skills/dalton-conventions/references/event-verdicts.md` §5）：尚未评估填 `{"comparable": false, "changed": false, "reason": "none"}`；比过之后赔率没变填 `{"changed": false, "reason": "none"}`（有差额就带上 `expected_return_delta` 与 `required_probability_delta`）；赔率变了填 `{"changed": true, "reason": "<枚举值>"}`，`reason` 按本次赔率变化的主因从以下五个枚举值中选一个：
       - `"price_crossed_band"`：**我们的三情景（`Bear`（悲观）/ `Base`（基准）/ `Bull`（乐观））估值假设未改**，单纯股价涨跌越过了上一版三情景价带端点（如跌破 `Bear` 下沿、涨穿 `Base` / `Bull` 上沿）或进入了事先设定的买点价带。
       - `"scenario_revised"`：本次事件带来新基本面证据，**我们重算并调整了三情景的 EPS（每股收益）或估值倍数假设**，使三情景目标价带本身上移或下移。
       - `"expectations_migrated"`：**我们的三情景假设未改**，但 **Street consensus（卖方一致预期）或买方 bogey（买方预期门槛）明显上移或下移**，改变了当前价格隐含的预期差与所需胜率。
       - `"catalyst_expired"`：此前支撑该笔投资的催化剂已兑现、落空或过期，未来 1–2 个季度进入催化剂真空期。
       - `"protection_failed"`：三层下行保护（生存层融资/现金流、价值层实际股本缩减/资产托底、路径层借券/逼空）中的任一条件失效，扩大了下行风险敞口。
     - **论点与赔率分开如实填写**：论点没变但赔率变了时，`verdict` 仍填 `"NO_CHANGE"`、`payoff_assessment.changed` 填 `true`——既不得为了触发推送而把 `verdict` 改写成 `"THESIS_STRENGTHENED"` / `"THESIS_WEAKENED"` 等，也不得为了与 `"NO_CHANGE"` 表面一致而把已变化的赔率写成 `"changed": false`。
   - **线性还是切换（报告正文必答）**：这次是沿着旧叙事线性演进，还是叙事 / 倍数 regime（市场给这类资产的定价规则）可能在切换？答"可能在切换"时，必须点名是**哪一个触发器**（哪份披露、哪个数字、哪类持仓变化）、**指向哪个方向**（升级 / 降级），以及**需要什么证据来确认**；写作前先读 `.agents/skills/dalton-conventions/references/nonlinear.md` 并按其执行。
   - **事件结论五词**：`verdict.verdict` JSON 字段从 `NO_CHANGE`（无变化）、`THESIS_STRENGTHENED`（强化）、`THESIS_WEAKENED`（削弱）、`THESIS_BROKEN`（证伪）、`NEW_THESIS`（新论点）中选定一个；归因笔记中文短标签、个人推送卡片用词及正文可读性规范，写作前先读 `.agents/skills/dalton-conventions/references/event-verdicts.md` §1、`.agents/skills/dalton-conventions/SKILL.md` §8 与 `.agents/skills/dalton-conventions/references/writing.md` §2 并按其执行。
   - **下一项验证**：接下来观察什么指标或事件、什么时间见分晓。
2. **说“证据不足 / 原因暂缺”之前的必查清单校验**：
   - 在给出“证据不足”或“原因暂缺”之前，必须在内部逐项对照必查清单核对相关来源是否查全：①第 0 步量化分解与竞争解释是否每条都有判定；②一手公告与 Filing（第 1 步）；③事件窗口内的新闻、同业联动与市场状态快照（第 2 步）；④<!-- DALTON_CAP:sales_notes|tmtb|research_all --><!-- DALTON_CAP:tmtb -->TMTB（`dalton_tmtb.read`）<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,sales_notes -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->Sales Notes（`dalton_sales_notes.read`）<!-- /DALTON_CAP --><!-- DALTON_CAP:!tmtb,!sales_notes,research_all -->跨库研究连接器（`dalton_research_all.read`）<!-- /DALTON_CAP -->全文与卖方/专家<!-- DALTON_CAP_ELSE -->公开卖方点评与机构报道全文<!-- /DALTON_CAP -->（第 2 步）；⑤社媒与社区讨论 X / 雪球（第 3 步）；⑥目标时段盘外分钟线、隔夜宏观 `BZ=F`/`CL=F`/`^TNX`/`DX-Y.NYB`/`^VIX` 30 分钟时间线及同组/ETF/期货 `NQ=F`、`ES=F` 对比（第 0、4 步）。只要有任一相关来源尚未核查，先补查该来源，查完后再下“证据不足”结论；数据缺口与取数失败的披露位置，写作前先读 `.agents/skills/dalton-conventions/references/writing.md` §2 第 5 条并按其执行。
3. 按 `.agents/skills/dalton-stock-move/templates/stock-move.md` 写入 `research/<异动日 YYYY-MM-DD>-stock-move.md`。对话里（非推送轮次的回复）只给**结论、关键证据、行动变化和报告位置**（需要向 PM 推送的价格触发轮次仍按第 7 步以推送稿全文作为最后回复）；正文和对话回复按 `.agents/skills/dalton-conventions/references/writing.md` §2 执行（统一写“板块共振”“个股驱动”“两者兼具”）。

### 第 7 步：收尾三步与推送规则

0. **收尾前自检**：若拟定结论包含“证据不足 / 原因暂缺”，先在内部核对未查的相关来源并补齐取证，确无结果后再按 `.agents/skills/dalton-conventions/references/writing.md` §2 第 5 条披露关键缺口与补查动作。
1. **写入事件结论**：调用 `knowledge_append_verdict(verdict=VERDICT, agenda_ops=AGENDA_OPS)`：
   - `verdict.verdict`：五词正式枚举（如 `"NO_CHANGE"`、`"THESIS_STRENGTHENED"` 等）；
   - `verdict.payoff_assessment`：**必填**，按第 6 步 `payoff_assessment` 的填法写入。
   - `verdict.trigger.kind`：`"price_move"`（若由价格触发唤醒，`trigger.ref` 填入触发任务名或信号 id）；
   - `verdict.next_validation`：必填 `what` 与 `due`；
   - `verdict.progress`：有新实质证据或进展填 `"some"`（若彻底解答待验证问题填 `"resolved"`），纯板块 beta 无新事件填 `"none"`。
   - `agenda_ops`：把下一项验证写入议程（或更新已有验证项）。
2. **更新知识层**：
   - 若某条 debate 的倾向或证据因本次事件发生证实/证伪，或某个驱动变量有新读数，调用 `knowledge_update(doc="debate", ops=OPS, reason=REASON)`（`doc` 可为 `"debate"` | `"drivers"` | `"thesis"`）更新。
3. **价格触发推送纪律（只看最终 `verdict` 与 `payoff_assessment`，归因分类不影响）**：
   - 先确定上面第 1 点写入的最终五词 `verdict` 与 `payoff_assessment.changed`：
   - **若最终 `verdict` 为 `NO_CHANGE` 且 `payoff_assessment.changed` 不是 `true`**：**不向 PM 推送消息**，也不写推送稿、不跑语言审查（无论归因分类是 `sector_beta`、`stock_specific` 还是 `mixed`）。
   - **若最终 `verdict` 为 `NO_CHANGE` 但 `payoff_assessment.changed=true`，或最终 `verdict` 不是 `NO_CHANGE`**：均须向 PM 推送。写作前先读 `.agents/skills/dalton-conventions/SKILL.md` §8 并按其执行（个人推送卡片写作要求与用词对照表；`NO_CHANGE` 且赔率变化时在 `## 结论` 写明「维持原看法」及具体主因），将本轮推送正文写入 `research/push/<异动日 YYYY-MM-DD>-stock-move.md`（同日上涨、下跌各跑一次时，后一次重写该文件并重新审两轮），完成两轮 `check_language`，最后回复与该推送稿逐字相同。

### 收尾门禁：汇报完成前必须过完成契约（`dalton_check_done`）

- 向 PM 汇报“完成”（或静默 beta 轮次记 `NO_CHANGE` 收尾）前，必须调用 `dalton_check_done(workflow="dalton-stock-move", params={"ticker": ..., "as_of": "<异动日 YYYY-MM-DD>"})`（`as_of` 传本次异动发生的那一天——美东交易日，与归因笔记 `research/<异动日 YYYY-MM-DD>-stock-move.md` 的日期一致；新近度按本轮运行开始时间核对）。
- 契约要求：`research/<异动日>-stock-move.md` 归因笔记、本轮 `trigger.kind="price_move"` 且带 `payoff_assessment` 的 `verdict`（工具会在保存时拒绝缺 `payoff_assessment` 的 `price_move` 结论，漏存时按报错补上字段重试；契约只看本轮最新一条）；`verdict` 不是 `NO_CHANGE` 时，`thesis`/`debate`/`drivers`/`management` 至少一份须有本轮 `knowledge_update` 写入的新版本；`verdict` 不是 `NO_CHANGE`、或虽是 `NO_CHANGE` 但 `payoff_assessment.changed=true` 时，本轮写入的 `research/push/<异动日>-stock-move.md` 须完成两轮 `check_language`。
- `done=false` 时按 `missing` 先补齐再查（归因笔记缺失就补写、`verdict` 未写或缺少 `payoff_assessment` 就按第 6 步填法调用 `knowledge_append_verdict` **再追加一条**带 `payoff_assessment` 的 `verdict`、非 `NO_CHANGE` 却没有知识更新就对受影响的文档 `knowledge_update`、需要推送稿（非 `NO_CHANGE`，或 `NO_CHANGE` 但 `payoff_assessment.changed=true`）而推送稿未在本轮重写或缺语言审查轮次就补写并跑 `check_language`）；补不了的缺项只能汇报“未完成”并列出缺项与原因，不得汇报“完成”。

---

## 附：开启与管理 Core 价格触发及跨工作区自动任务

- **开启标准价格触发与跟踪套件**：研究总监从 Home 为覆盖公司启用价格异动触发（`dalton-<t>-move-up` / `dalton-<t>-move-down`）及持续跟踪任务时，直接调用 `dalton_coverage_tracking(action="enable", workspace_id=..., ticker=...)`。
- **研究总监从 Home 跨工作区调度自定义自动任务**：调用 `dalton_schedule_automation(action="upsert", workspace_id=..., name=..., instruction=..., trigger_type=..., ...)`（严禁从沙箱直接调需要用户登录态的后端 REST 接口，也不跨工作区直接写文件）。
- **分析师在本公司工作区内生成或修改自动任务**：可直接运行 `make_price_triggers.py` 或写 `.agents/user/automations/`（常设授权，写入后检查工具返回不含 `NOT SAVED`）：

```bash
python3 .agents/skills/dalton-stock-move/scripts/make_price_triggers.py \
  --coverage ../Home/dalton/coverage.yaml \
  --tier Core \
  --out-dir .agents/user/automations
```
