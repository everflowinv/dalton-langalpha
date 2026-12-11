# META 跟踪研究与写作规则

每轮先读 `references/common-rules.md`，再读本文件。共用的工作底稿、新闻线索、X、待核实线索、卡片章节和语言步骤在共用规则里。下面是 Meta Platforms 专属的数字、期间和停止条件。

导入档案是 `research/tracker/imported-meta/thesis.md`，保持原字节。

## 每轮必读的材料

### 第 3 条（AlphaEngine）

AlphaEngine 新文档先看摘要。只挑带新数字的，最多 3 篇读全文。新数字包括盈利预测、费用、资本开支（capex）、评级、目标价、Muse（Meta 的 AI 模型）数据、买方调查。返回额度或 `E_DESKTOP` 时停止读全文，只用摘要，并在本轮更新里注明。除这两类以外，别的错误码不作为停止读全文的条件。

### 第 4 条（SEC 新公告）

<!-- DALTON_CAP:batch4_connectors -->- 8-K 先看条目号（item），`dalton_sec.list_eight_k_events(ticker="META", limit=2)`。
- 财报 8-K 用 `dalton_sec.get_filing_attachments(ticker="META", form="8-K")` 列出最新一份的附件，再读 99.1 新闻稿。
<!-- DALTON_CAP_ELSE -->- 8-K 先看条目号（item），`finance(route="sec", operation="eight-k", ticker="META", limit=2)`。
- 财报 8-K 用 `finance(route="sec", operation="attachments", ticker="META", form="8-K")` 列出最新一份的附件，再读 99.1 新闻稿。
<!-- /DALTON_CAP -->- 融资文件 S-3ASR、424B2、424B5、FWP 同样读附件，记下金额、品种和利率。META 不设专门的 10-Q 检索词表。

### 第 7 条（专家访谈）

专家访谈和管理层交流按 2026-10-15 已确认的合规范围使用，包括自称 Meta 在职人员的专家。例子：「10/08 自称 Meta 超级智能实验室人员的专家」。财报出来后，把专家关于费用、资本开支（capex）、Muse 的说法逐条对一遍，更新「专家来源可靠性」。

## 新闻与 X

本轮两条固定网页查询，以数据包里的记录为准，就是这两条：

- `Meta Platforms analyst estimates price target downgrade upgrade`
- `Meta Platforms Muse capex financing regulation news`

账号池里，同时覆盖多家时可以写 `META,GOOGL` 这类股票代码，适用范围保留 META 或 ALL。

## 是否重要

满足任一条就是 `material=yes`。共用的多空分歧（Debate）、买方仓位、催化剂、X 和股价条款在共用规则里。Meta 专属的几条是：

- 一致预期：数据包自动触发项里有下一财年每股收益（EPS）、收入或平均目标价的阈值触发。自动阈值见共用规则。或者主流券商改评级、目标价调整 10% 以上、改 2027 每股收益（EPS）、费用或资本开支（capex）预测，且改动幅度或理由是观点池里没有的。主流券商包括 GS、MS、JPM、BofA、Citi、UBS、Barclays、Jefferies、Evercore、Bernstein、Wells Fargo、Deutsche Bank、Piper、Wedbush。
- 公司事实：财报、指引、8-K、融资（股权、可转债、大额债券）、管理层对资本开支（capex）、费用、Muse 的新表态、向谷歌采购 TPU 合同变化、重大法律或监管进展（金额 10 亿美元以上，或改变时间表）。
- 关键经营指标（KPI）越过工作底稿里写的阈值，包括 Muse 日活跃用户（DAU）、千次展示成本（CPM）、融资利率。

财报每股收益（EPS）先分清和解计提是否计入，再写超没超。

### 财报特别轮

下列数字是原底稿里这一轮财报要对照的比较值，保留期间和来源，不要改写成永久的当前数值：

- 实际收入和每股收益（EPS）对一致预期（Q3 收入 633.4 亿、每股收益（EPS）6.01，注意一致每股收益混有计入与不计入和解计提两种口径）和指引。
- Q4 收入指引对一致预期 737 亿，以及买方 720 亿至 750 亿。
- 2027 费用增速剔除法律计提后，对 25% 和 30% 两档。
- 2026 和 2027 资本开支（capex）、Muse 数字、融资。
- 然后给出盈利预测的修正方向。

## 盈利预测怎么拆

Meta 财年即日历年。数据包里 `0y` 是 2026 年，`+1y` 是 2027 年。判断盈利预测修正时看 2027 年的每股收益（EPS）、费用和资本开支（capex）。收入、费用和资本开支（capex）、一次性项目分三层写。和解计提、法律计提和其他一次性项目先分项，再判断经营面。没有变化就写「一致预期未动」。

一致预期倒推沿用的常数是：稀释后股本 2.56 十亿股（约 25.6 亿股），税率 0.16，其他收入 `0y` 与 `+1y` 都是 0。来源是 2Q26 8-K 附件 99.1：净利润 158.48 亿美元、稀释每股收益（EPS）6.18 美元，有效税率 16%；经营利润 187.75 亿与税前 187.56 亿几乎相等，其他收入按 0。这些常数有上述来源；财报特别轮的比较数字仍按上一节的原底稿期间使用，不互相覆盖。

## 卡片正文

股票代码直接写 META。

卡片里每条多空分歧（Debate）第一次出现时带上一句分歧，例如 `D2（Muse 能不能变现）`。
