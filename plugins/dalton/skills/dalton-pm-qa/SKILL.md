---
name: dalton-pm-qa
description: "基于覆盖公司既有知识层并按需补查实时数据，围绕五项核心要素（结论、依据、与现有观点关系、改判条件、下一步，可合并成段）回答关于已覆盖公司的日常提问并同步判断日志。用户针对已覆盖公司追问观点、假设或边际变化时使用；快速或几分钟内完成。"
command: pm-qa
depends_on_skills: [dalton-conventions]
---

# 投资经理日常互动问答（Q&A）

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.
公司认知按 `.agents/skills/dalton-knowledge/SKILL.md` 的读序读（`agent.md` 托管块 → `thesis.md` → `debate.md` → 按需 `drivers.md`、`management.md`、`verdicts.md`、`agenda.md`）；收尾按 `.agents/skills/dalton-agenda/SKILL.md` 的三步。

## 1. 第一步：先读知识层（Knowledge Layer First）

回答投资经理任何关于覆盖公司或行业的问题前，**必须先读知识层**，确保回答与投资团队已沉淀的观点（House View）前后一致：
1. `agent.md` 受管区块（当前 thesis 状态与速览）
2. `thesis.md`（核心论点、支柱状态与三档阈值）
3. `debate.md`（核心多空焦点与我们站在哪一边）
4. 按问题需要读取：`drivers.md`（关键经营驱动变量与 House vs Street 对比）、`management.md`（管理层画像与指引记录）、`verdicts.md`（近 14 天事件结论）
5. `published/INDEX.md`（近期已发布的深度报告与模型位置）与 `agenda.md`（当前开放问题与验证计划）

回答中引用本方模型数字时，写明这些数字所属的模型版本与实际值期间。引用的是当前模型、而已读材料里缺少这两项时，再对该公司的工作区运行 `python3 .agents/skills/dalton-model/scripts/model_status.py --workspace-dir <该公司工作区> --md` 取得。引用的是较早版本的材料时，标明那个版本；也可以改用当前版本的数字并标明当前版本。模型落后或没有模型时，在「依据」里说明。

---

## 2. 第二步：按问题类型分流（3-Way Triage）

### 类型 (a)：现有知识层可直接回答
- **场景**：询问我们对某公司的核心逻辑、某条支柱的证伪阈值、管理层评价、模型中的关键假设、或近期某次财报/公告的既有结论。
- **动作**：直接基于知识层作答，说明依据哪一天更新的既有研究，必要时给出报告链接或来源引用。知识文件名、知识文件版本号和模型单元格位置不在正文出现，仅用于知识层写入及文末 ## 引用。

### 类型 (b)：需要最新实时信息
- **场景**：询问“今天股价为什么大跌/大涨”、“刚出的 8-K/季报怎么看”、“最近一周卖方一致预期有没有动”或某个最新行业新闻的影响。
- **动作**：
  1. 先查 `verdicts.md` 今天是否已有自动监控（如 `dalton-thesis-delta`、`dalton-filing-review`）生成的结论；
  2. 若无，按问题性质立即调用对应快速技能或定向查询：
     - 股价异动 → 按 `/dalton-stock-move` 跑 `move_quant.py` 并检索异动原因；
     - 刚披露季报 → 按 `/dalton-earnings-flash` 快速比对指引与一致预期；
     - 多空焦点快评 → 按 `/bullbear` 快速模式拆解；
<!-- DALTON_CAP:batch4_connectors -->     - 单项数据核实 → 调用<!-- DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai|guidepoint|alphaengine|estimates|cn_hk|community_sources|data_jobs -->独立研究连接器（<!-- DALTON_CAP:company_wiki -->`dalton_company_wiki`<!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki,guidepoint|company_wiki,sales_notes|company_wiki,tmtb|company_wiki,funda_ai|company_wiki,alphaengine -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:guidepoint -->`dalton_guidepoint`<!-- /DALTON_CAP --><!-- DALTON_CAP:guidepoint,sales_notes|guidepoint,tmtb|guidepoint,funda_ai|guidepoint,alphaengine -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->`dalton_sales_notes`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb|sales_notes,funda_ai|sales_notes,alphaengine -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`dalton_tmtb`<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,funda_ai|tmtb,alphaengine -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->`dalton_funda_ai`<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai,alphaengine -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:alphaengine -->`dalton_alphaengine`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes|tmtb|funda_ai|guidepoint -->、`dalton_research_all`<!-- /DALTON_CAP --><!-- DALTON_CAP:estimates -->、`dalton_estimates`<!-- /DALTON_CAP --><!-- DALTON_CAP:cn_hk -->、`dalton_cnhk`<!-- /DALTON_CAP --><!-- DALTON_CAP:data_jobs -->、`dalton_market_regime`<!-- /DALTON_CAP --><!-- DALTON_CAP:community_sources -->、`dalton_community`<!-- /DALTON_CAP -->）、<!-- /DALTON_CAP -->`dalton_sec`、`dalton_macro`、`fundamentals`、`yf_price` / `yf_fundamentals` 或 `WebSearch` 定向拉取一手数据。<!-- DALTON_CAP:wechat_mp -->可按需补充检索公众号文章库（`dalton_wechat_mp`），引用与来源口径见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md`。<!-- /DALTON_CAP -->
<!-- DALTON_CAP_ELSE -->     - 单项数据核实 → 调用<!-- DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai|guidepoint -->独立研究连接器（<!-- DALTON_CAP:company_wiki -->`dalton_company_wiki`<!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki,guidepoint|company_wiki,sales_notes|company_wiki,tmtb|company_wiki,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:guidepoint -->`dalton_guidepoint`<!-- /DALTON_CAP --><!-- DALTON_CAP:guidepoint,sales_notes|guidepoint,tmtb|guidepoint,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->`dalton_sales_notes`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb|sales_notes,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`dalton_tmtb`<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->`dalton_funda_ai`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes|tmtb|funda_ai|guidepoint -->、`dalton_research_all`<!-- /DALTON_CAP -->）、<!-- /DALTON_CAP --><!-- DALTON_CAP:researchdata_bridge -->`researchdata`（`finance` / `research` / `macro` / `community`）<!-- DALTON_CAP_ELSE -->`dalton_sec`、`fundamentals`、`yf_price` / `yf_fundamentals` 或 `WebSearch`<!-- /DALTON_CAP -->定向拉取一手数据。<!-- DALTON_CAP:wechat_mp -->可按需补充检索公众号文章库（`dalton_wechat_mp`），引用与来源口径见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md`。<!-- /DALTON_CAP -->
<!-- /DALTON_CAP -->
### 类型 (c)：需要全新深度研究
- **场景**：投资经理问及知识层尚未覆盖的新竞争对手、新技改路线、未建模的新业务分部、或跨行业专题。
- **动作**：
  1. 先基于现有知识层给出**初步判断、已知事实边界与核心未知项**（绝不不懂装懂）；
  2. 明确向投资经理提议启动 `/topic-research`（或 `/bullbear`、`/dalton-earnings-deep`），说明拟拆解的核心问题；
  3. 若投资经理同意立即深挖则启动对应工作流；若暂不深挖，通过 `agenda_ops` 将该问题记入 `agenda.md` 的 `open_questions`（标记 `origin="pm"`）。

---

## 3. 第三步：五项回答要素（可合并成段，不必各自单列）

对投资经理的实质性研究问答对照 [templates/pm-qa.md](templates/pm-qa.md) 覆盖以下五项检查要素——**五项是检查要素，可以按问题复杂度合并成段，不必每题机械拆成五个独立小节**：

1. **直接回答**：第一句话直接亮明立场与量化结论（“是/否/强化/削弱 + 核心数字”），不铺垫背景。
2. **依据**：清晰区分 **【既有研究定论】**（说明来自既有研究论点、关键驱动假设或本方财务模型，正文不写文件名或模型单元格坐标）与 **【本次新查证据】**（标明具体来源、日期与六类证据标签：`事实` / `公司表态` / `一致预期` / `模型推导` / `判断` / `假设`）。
3. **和现有观点的关系**：用一句话写清这件事对当前哪条核心支柱、哪个分歧焦点或哪个驱动变量构成影响，在正文里用中文事件五词（“无变化 / 强化 / 削弱 / 证伪 / 新论点”）表述结论（英文枚举 `THESIS_STRENGTHENED` / `THESIS_WEAKENED` / `THESIS_BROKEN` / `NO_CHANGE` / `NEW_THESIS` 仅用于写入 `verdict` JSON，不在回复正文中出现）。
4. **不确定性与改判条件（按需填写，无变化时不重抄）**：**只有会改变本题答案或行动的未知项才写**（没有这类未知项时直接省略，不要为了凑齐栏目硬写“目前缺乏数据”）；**沿用的改判条件在本轮没有变化时不重抄**，只写决定本次回答或行动的那一个关键条件（或一句话注明沿用既有验证阈值）。
5. **下一步**：用自然语言列出已完成或待执行的跟进动作（如：已记入跟踪议程；或建议启动专题深挖；或无需调整既有判断——不在回复正文中拼写内部工具名或文件名；无新增动作时可与直接回答或现有观点关系合并收束）。

---

## 4. 第四步：收盘三步（Closing Discipline）

1. **引入新证据或改变判断时（必写 Verdict + Agenda）**：
   - 只要回答过程中查询并采纳了新证据、修正了驱动变量、或触发了支柱状态变化，必须在回答结尾调用：
     - `knowledge_append_verdict`（`trigger.kind="pm_question"`，写明事件五词结论与摘要）；
     - 若需同步更新 `thesis` / `drivers` / `debate`，调用 `knowledge_update`；
     - 将投资经理的关切点或衍生出的待验证问题通过 `agenda_ops` 写入 `agenda`（`open_questions`，`origin="pm"`）。
2. **仅复述解释既有知识层时（不写 Verdict）**：
   - 若本次仅向投资经理解释或引用知识层已有结论、未引入任何新外部证据且观点无变化，**不要调用 `knowledge_append_verdict`**（保持 `verdicts.md` 信噪比）；
   - 但若投资经理的提问指出了新的研究方向或优先级调整，仍应通过 `agenda_ops` 更新 `agenda.md`（`origin="pm"`）。

---

## 5. Home（研究总监）路由规则

当投资经理在 **Home 工作区**向研究总监提问时：
1. **单公司已有结论查询**：直接只读读取 `../<TICKER>/` 下的 `thesis.md`、`debate.md`、`drivers.md`、`verdicts.md` 作答，说明依据哪一天更新的既有研究，必要时给出报告链接。知识文件名、知识文件版本号和模型单元格位置不在正文出现，仅用于知识层写入及文末 ## 引用。
2. **跨公司横向对比 / 组合层面提问**：先调用 `dalton_coverage_board` 获取全覆盖面板，再按需读取相关公司的知识层文件做横向对比表。
3. **需要单公司新分析或更新知识层**：先基于现有知识层给出初步回答，随后调用 `delegate_to_analyst` 将深挖任务或知识层修改提案派发给对应 `<TICKER>` 分析师工作区，并在【下一步】中告知投资经理已交办。
4. **投资经理下达研究优先级变更**：调用 `dalton_agenda_note` 写入对应公司的议程。
5. **边界红线**：严禁在 Home 直接做单公司重型深度检索或直接跨目录修改 `../<TICKER>/data/*.json`。

---

## 6. 四条硬性禁令（Prohibitions）

1. **严禁不读知识层直接靠搜索或通用记忆作答**：导致前后口径矛盾是严重失职。
2. **严禁把卖方一致预期（Street Consensus）当成投资团队观点（House View）**：必须明确区分“卖方普遍预期 X，但我们认为 Y”。
3. **严禁只罗列正反两面事实而不给明确立场**：“一方面…另一方面…”而无倾向性判断对投资经理毫无价值。
4. **公司观点不写入 Memory（长期记忆）**：Memory 保存用户明确表达的长期偏好、工作方式和资源位置。Dalton 公司观点、模型假设及事件判断写入公司知识层（`knowledge_update` / `knowledge_append_verdict`）；任务进度和临时分析写入任务记录（checkpoint note）。
