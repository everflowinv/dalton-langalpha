# sync17 第 5 步：钩子逐个核对审计表

对照基准：主分支 `49fe4fd60`（sync17 合并提交 `0e828c4ef` 的一父，对应 `origin/dalton/main`）；上游合并基点：`8794746cb1`。

分类说明：
- **A**：上游已删除该文件或功能（例如备忘录并入 Drive，Drive 开关在第 6 步处理，本步不补）。
- **B**：上游已有等价实现，或我们的改动已以别的形式落在本分支新位置（不补，表中写明等价位置）。
- **C**：合并/搬家过程中丢失，已按原钩子名补回新位置并跑通定向测试。

## 一、待核对钩子清单（14 个钩子名）

| 钩子名 | 主分支位置 | 本分支位置 | A/B/C | 说明 |
|---|---|---|---|---|
| `brand-name` | `web/src/components/Sidebar/SidebarCorner.tsx:5-6` | `web/src/components/Sidebar/SidebarCorner.tsx:5` | B | 上游改由 `web/src/config/brandAssets` 提供 `logoOnDark`/`logoOnLight`，其余 8 处 `brand-name` 钩子（runtime 品牌名与 `EverflowMark`）均已保留。 |
| `brand-name` | `web/src/i18n.ts:96` | `web/src/i18n.ts:104` | B | 上游原生支持 `interpolation.defaultVariables: { brand: BRAND_NAME }`；运行时更新 `setI18nBrandName` 仍保留在 `web/src/i18n.ts:145-156`。 |
| `brand-name` | `web/src/locales/__tests__/keys.test.ts:109,224` | `web/src/locales/__tests__/keys.test.ts:112,216` | B | 上游原生引入 `FILLED = new Set(Object.keys(i18n.options.interpolation?.defaultVariables ?? {}))` 放行默认插值变量 `brand`。 |
| `brand-name` | `web/src/pages/ChatAgent/components/chatView/mainAgent.ts:1,9` | `web/src/pages/ChatAgent/components/chatView/mainAgent.ts:1,9` | B | 上游原生导入并使用 `BRAND_NAME`（由 `web/src/config/brand.ts` 提供兼容）。 |
| `brand-name` | `web/src/pages/Legal/Legal.tsx:2,18` | `web/src/pages/Legal/Legal.tsx:1,18,22,99` | B | 上游原生导入并使用 `BRAND_NAME`。 |
| `brand-name` | `web/src/pages/Login/LoginPage.tsx:276` | `web/src/pages/Login/LoginPage.tsx:280` | B | 上游原生渲染 `{BRAND_NAME}`；`BrandMark` 切换等 3 处钩子已保留。 |
| `brand-name` | `web/src/pages/Onboarding/engine/introScenes/shareParts.tsx:7,435` | `web/src/pages/Onboarding/engine/introScenes/shareParts.tsx:1,435` | B | 上游原生导入并使用 `BRAND_NAME`。 |
| `brand-name` | `web/src/pages/Setup/mac/ThisMacPairing.tsx:9,76` | `web/src/pages/Setup/mac/ThisMacPairing.tsx:7,76` | B | 上游原生导入并使用 `BRAND_NAME`。 |
| `brand-name` | `web/src/pages/SharedChat/SharedChatView.tsx:4,875,1007` | `web/src/pages/SharedChat/SharedChatView.tsx:1,874,1006` | B | 上游原生导入并使用 `BRAND_NAME`。 |
| `brand-name` | `web/src/pages/SharedChat/ShareTopBar.tsx:4,17` | `web/src/pages/SharedChat/ShareTopBar.tsx:1,17` | B | 上游原生导入并使用 `BRAND_NAME`。 |
| `brand-name` | `web/src/vite-env.d.ts:20` | `web/src/vite-env.d.ts:20` | B | 上游原生声明 `VITE_BRAND_NAME`；`VITE_BRAND_MARK` 钩子保留在 `web/src/vite-env.d.ts:21`。 |
| `multi-file-upload` | `web/src/pages/ChatAgent/components/MemoPanel.tsx`（10 处） | 已删除 | A | 上游已将备忘录退役并并入 Drive，文件删除；本步不补。 |
| `multi-file-upload` | `web/src/pages/ChatAgent/components/__tests__/MemoPanel.test.tsx`（7 处） | 已删除 | A | 随 `MemoPanel.tsx` 一并删除；本步不补。 |
| `ui-unify` | `web/src/lib/desktopNotifications/notifications.ts:8,67` | `web/src/lib/desktopNotifications/notifications.ts:7,67` | B | 上游原生使用 `BRAND_NAME` 作为 `FALLBACK_TITLE`。 |
| `ui-unify` | `web/src/pages/ChatAgent/components/computerParts.tsx:189` | `web/src/pages/ChatAgent/components/computerParts.tsx:189` | B | 上游原生在 fallback 文案中使用 `{{brand}}` 插值。 |
| `ui-unify` | `web/src/pages/ChatAgent/components/providerUi.ts:218` | `web/src/pages/ChatAgent/components/providerUi.ts:218` | B | 上游原生在 fallback 文案中使用 `{{brand}}` 插值。 |
| `ui-unify` | `web/src/pages/ChatAgent/components/ReinstallDialog.tsx:96` | `web/src/pages/ChatAgent/components/ReinstallDialog.tsx:96` | B | 上游原生在 fallback 文案中使用 `{{brand}}` 插值。 |
| `ui-unify` | `web/src/pages/ChatAgent/components/remoteControlSetup.tsx:36,143` | `web/src/pages/ChatAgent/components/remoteControlSetup.tsx:36,142` | B | 上游原生在两处 fallback 文案中使用 `{{brand}}` 插值；其余 2 处钩子仍保留在 `:76,:110`。 |
| `ui-unify` | `web/src/pages/ChatAgent/components/RemoveComputerDialog.tsx:173,258` | `web/src/pages/ChatAgent/components/RemoveComputerDialog.tsx:173,257,261` | B | 上游原生在 fallback 文案中使用 `{{brand}}` 插值。 |
| `ui-unify` | `web/src/pages/ChatAgent/components/sshSetup.tsx:246` | `web/src/pages/ChatAgent/components/sshSetup.tsx:246` | B | 上游原生在 fallback 文案中使用 `{{brand}}` 插值。 |
| `ui-unify` | `web/src/pages/ChatAgent/components/startFailure.ts:104` | `web/src/pages/ChatAgent/components/startFailure.ts:104` | B | 上游原生在 fallback 文案中使用 `{{brand}}` 插值。 |
| `team-sharing` | `src/server/services/history/replay/__init__.py:160,193,276,305` | `src/server/services/history/replay/pages.py:160,193,276,305` | B | 上游将主体拆入 `pages.py`，4 处 `persist` 只读投影钩子已完整搬迁至 `pages.py`。 |
| `team-sharing` | `web/src/pages/ChatAgent/components/FilePanel.tsx:695,752,1359` | 已删除（其余 12 处保留） | A | 减少的 3 处均为备忘录（`useWorkspaceMemoIndex` / `add-to-memo` / `memoState`）的同事只读拦截；备忘录已随上游退役，其余 12 处（含 `teamReadOnly`、Drive 与 Preview 拦截）均完整保留。 |
| `team-sharing` | `web/src/pages/ChatAgent/components/filePanel/StoreTab.tsx:28,36,56` | `web/src/pages/ChatAgent/components/filePanel/StoreTab.tsx:16-17` | A | 上游移除 `kind === 'memo'` 分支与 `MemoPanel`，减少的 3 处均为备忘录分支拦截；`:16-17` 保留 `teamReadOnly` 可选 prop 类型。 |
| `team-sharing` | `web/src/pages/ChatAgent/components/filePanel/usePanelTarget.ts:131` | `web/src/pages/ChatAgent/components/filePanel/usePanelTarget.ts:22,71,95` | A | 上游移除 `case 'memo'` 分支；`preview` 与 `drive` 的 `teamReadOnly` 拦截仍保留。 |
| `team-sharing` | `web/src/pages/ChatAgent/components/FilePanelMemo.tsx:45` | 已删除 | A | 上游随备忘录退役删除该文件；本步不补。 |
| `handoff-report-quiescence` | `src/server/database/runs/outbox.py:390,459,580,602,1018,1061,1383,1978` | `src/server/database/runs/outbox.py:276,344,476,496,692-706,783,815,1001`；`src/server/database/runs/notification_parking.py:33,195` | B | 上游自身在所有重试上限 SQL 处引入 `_spent_sql(...)` 并将 `defer_claimed_job`/`park_for_computer` 拆到 `notification_parking.py`（同样调用 `_spent_sql`）；本分支 `outbox.py:685-775` 已保留 `_spent_sql` 扣除 `reschedules`、`effective_attempts` 与 `reschedule_claimed_job`。 |
| `hide-trading` | `src/server/app/setup.py:1063` | `src/packs/finance/pack.py:190` | B | `OrderReconciler` 后台任务随金融功能搬入 `finance` pack，钩子已搬迁至 `src/packs/finance/pack.py:190` 阻止启动。 |
| `hide-trading` | `src/tools/wakeups/models.py:20,22,101` | `src/tools/wakeups/models.py:77-108`；`src/tools/wakeups/tool.py:150-163` | B | 上游将 `trigger_model(kinds)` / `args_model(kinds)` 参数化；`build_schedule_wakeup_tool` 在 `include_orders=False`（默认）时从 `offered` 过滤掉 `"order"` 并动态生成不含 `order`/`OrderTarget` 的 schema。 |
| `hide-trading` | `src/tools/wakeups/tool.py:41,59,82` | `src/tools/wakeups/tool.py:109-163` | B | 同上，上游参数化后不再需要静态 `_ToolInputNoTrading` 等变体，`:109-163` 保留的 2 处钩子等价覆盖默认 `watch_elsewhere=False` 与过滤 `"order"`。 |
| `hide-trading` | `src/tools/wakeups/wording.py:32,50,64` | `src/tools/wakeups/wording.py:37-51,94-97`；`src/tools/wakeups/tool.py:155-161` | B | 上游将 `schedule_wakeup_doc(kinds)` / `trigger_model_doc(kinds)` / `trigger_fields(kinds)` 参数化，不再需要 `*_NO_TRADING` 静态常量；`tool.py` 传入不含 `"order"` 的 `offered` 生成等价文案。 |
| `hide-trading` | `web/src/components/Main/Main.tsx:44,67,96,117,189` | `web/src/components/Main/Main.tsx:96-97,181,187-189` | B | 上游将 `Orders` 页移入 `finance` pack 的 `PACK_ROUTES`；`Main.tsx` 现有 3 处钩子已覆盖不预热 `orders` chunk、`/orders` 重定向 `/dashboard`、不挂载 `orders` pack 路由。 |
| `hide-trading` | `web/src/components/nav/useNavItems.ts:14` | `web/src/packs/finance/slots/shell.tsx:4,18-21`（及 `web/src/packs/__tests__/serverPacksGates.test.tsx:69-74`） | **C** | 上游把 `useOrdersVisible()` 调用从 `useNavItems.ts` 搬进 `web/src/packs/finance/slots/shell.tsx` 的 `useFinanceGates()`，合入后导致启用 `finance` pack 时每次渲染导航/菜单都会发 `/api/v1/orders` 与 `/api/v1/mcp/brokerages` 请求并可能开放 `go-orders` 命令。已按 `DALTON-HOOK(hide-trading)` 在 `web/src/packs/finance/slots/shell.tsx` 补回（不调用 `useOrdersVisible()`，固定返回 `{ orders: false }`），并更新 `serverPacksGates.test.tsx` 锁定不发单/券商请求行为。 |
| `dalton-nav` | `web/src/components/Main/Main.tsx:81,196` | `web/src/components/Main/Main.tsx:60-70,197`；`web/src/lib/appRoutes.ts:78-122`；`web/src/packs/finance/slots/shell.tsx:75` | B | 上游改由 `turnAwayPathFor` 读取 pack 声明的 `opening`（`finance` pack 声明 `opening: '/dashboard'`），`FeatureRoute` 与 `*` 兜底路由等价跳转 `/dashboard`（在无 `finance` pack 或当前已在 `/dashboard` 时退回 `/chat` 避免循环）。 |
| `dalton-nav` | `web/src/components/nav/navItems.ts:22,27,29` | `web/src/packs/finance/slots/shell.tsx:58-65`；`web/src/components/nav/navItems.ts:44-56`；`web/src/components/nav/useNavItems.ts:46` | B | 上游将 `/dashboard` 与 `/market` 移入 `finance` pack 的 `nav` 槽位经 `mergeSlot` 合入 `NAV_ITEMS`；`/dashboard` 默认展示，`/market` 仍由 `useNavItems.ts:46` 按 `marketEnabled` 控制。 |
| `dalton-nav` | `web/src/components/nav/useNavItems.ts:23` | `web/src/components/nav/useNavItems.ts:40,46`；`web/src/packs/finance/slots/shell.tsx:58-61` | B | 上游移除 `dashboard` feature flag 门控后无需 `item.requires === 'dashboard'` 特判，`/market` 能力开关与其余 3 处 `dalton-nav` 钩子已保留。 |
| `help` | `web/src/pages/Settings/panels/modelAccess/ClaudeCodeSheet.tsx:534` | `web/src/pages/Settings/panels/modelAccess/ClaudeCodeSheet.tsx:540,549` | B | 上游原生支持 `DESKTOP_DOWNLOAD_URL` 为 `null` 时省略 Mac 下载行/按钮（`web/src/config/supportLinks.ts:60` 仍将其设为 `null`）。 |
| `help` | `web/src/pages/Setup/mac/MacHandoffStep.tsx:94,128` | `web/src/pages/Setup/mac/MacHandoffStep.tsx:94,127` | B | 上游原生支持 `DESKTOP_DOWNLOAD_URL` 为 `null` 时早退且不渲染下载按钮（且 Dalton 构建在 `:39-40` 已整页重定向）。 |
| `help` | `web/src/pages/Setup/steps/UseStep.tsx:289` | `web/src/pages/Setup/steps/UseStep.tsx:286,290` | B | 上游原生判空 `DESKTOP_DOWNLOAD_URL`，且 `:284-286` 已保留 `!isDaltonBuild` 隐藏上游托管推广块。 |
| `skills-registry` | `src/server/handlers/chat/ptc_run.py:681` | `src/server/handlers/chat/agent_run.py:684` | B | 文件重命名为 `agent_run.py`，钩子完整保留。 |
| `skills-registry` | `tests/unit/ptc_agent/agent/middleware/compaction/test_summary_message.py:140` | `tests/unit/harness/agent/middleware/compaction/test_summary_message.py:139-161` | B | 上游将该单测样本从金融技能 `dcf-model` 改为基础技能 `docx`，不再受 `DALTON_CAP_UPSTREAM_RESEARCH_SKILLS` 能力门控影响，无需环境变量覆盖。 |
| `skills-registry` | `tests/unit/ptc_agent/agent/prompts/test_market_watch_prompt.py:11` | `tests/unit/harness/agent/prompts/test_market_watch_prompt.py:10,24` | B | 上游自身已引入 `import pytest`；`autouse` fixture 启用能力的钩子保留在 `:24`。 |
| `skills-registry` | `tests/unit/middleware/skills/test_market_watch_skill.py:3` | `tests/unit/middleware/skills/test_market_watch_skill.py:3,23` | B | 上游自身已引入 `import pytest`；`autouse` fixture 启用能力的钩子保留在 `:23`。 |
| `mobile-web` | `web/src/pages/ChatAgent/components/chatView/TranscriptStatus.tsx:5,10,184,189,214` | `web/src/pages/ChatAgent/components/chatView/ComposerStatusBar.tsx:26-30,81-145` | B | 上游从 `TranscriptStatus.tsx` 移除 `WorkspaceStartingLine`（及原 `HoverCard`），改由 `ComposerStatusBar.tsx` 的 `ComputerButton` 承载工作区启动提示，且上游原生使用点击式 `Popover` + `.tap-target` 样式。同步更新 `web/src/pages/ChatAgent/components/__tests__/MobileP2ReadingAndWechat.test.tsx` 改测 `ComposerStatusBar`。 |
| `test-isolation` | `tests/unit/utils/storage/test_s3_compatible.py:34` | `tests/unit/utils/storage/test_s3_compatible.py:32-44` | B | 上游新增 `autouse` fixture `_modules_as_found()`，在用例前后快照并还原 `s3_client`/`s3_compatible` 模块字典，等价替代原 `_restore_s3_modules_after_test`；其余 3 处钩子与恢复断言用例均保留并通过。 |
| `mcp-call-timeout` | `src/ptc_agent/core/sandbox/mcp_client_runtime.py:188,222,2390,2394` | `src/harness/core/sandbox/mcp_client_runtime.py:195,229-257,2428,2432` | B | 上游原生新增 `_ServerCfg.call_budget` 与 `_call_budget(...)` 并统一传给 `_client_for` 和 `deadline`；本分支 3 处 `mcp-call-timeout` 钩子已将 `entry.get("call_timeout_s")` 接入 `_call_budget(...)`。 |
| `company-system-blob-key` | `src/server/services/memo_binary_storage.py:86` | 已删除 | A | 上游随备忘录退役删除该文件；本步不补。 |
| `attachment-native-cap` | `src/ptc_agent/agent/agent.py:26` | `src/harness/agent/middleware/file_operations/image_fit.py`、`multimodal_strip.py`、`compaction/*` 等 | B | 主分支 `agent.py:26` 仅为历史残留注释（紧邻上游 `AnthropicPromptCachingMiddleware` 导入，无任何自有代码）；`attachment-native-cap` 全部实现均在 `image_fit.py`、`multimodal_strip.py`、`compaction/*`、`thinking_binding.py`、`attachments.py`、`multimodal_context.py` 中完整保留。 |

> 顺手确认的标记数增加/搬家条目：`PageLoading.tsx`（2→3）、`wizard.tsx`（2→3）、`replay/pages.py`（0→4）、`handoffModel.test.ts`（3→4）、`src/packs/finance/pack.py`（0→1）、`mcp_brokerages.py`（3→4）、`claude_code/test_agent.py`（1→2）、`test_after_model_order.py`（0→1）、`test_policy_user_connectors_gates.py`（3→4）、`test_unserved_connectors.py`（0→1）、`navItems.ts`（`hide-trading` 1→2）、`agent_run.py`（0→1）、`CommandPaletteProvider.tsx`（3→4）、`FilePanel.tsx`（`mobile-web` 17→18）均已核实为原钩子随搬家/适配新增的显式标注，无丢失行为。

## 二、`units.json` 升级与 `_SHIPPED` 核对（必改项 3）

- `src/harness/core/sandbox/toolset_runtime/units.json`：`revision` 从 `2` 升至 `3`（生产环境机器已消费旧 `revision: 2` 摘要 `e8d9b3f9bf0b0d00`，而本次合入将上游 `chrome-policy` 的 `PrintingEnabled: false` 与我们的 `gridcraft-cli` 合并进表，必须升级版本号才能触发收敛）。
- `tests/unit/core/sandbox/test_toolset_runtime.py`：`_SHIPPED` 恢复 `2: "e8d9b3f9bf0b0d00"`，并新增 `3: "a3304ca9d6fc706b"`；`scripts/gen_toolset_pins.py --check` 通过。

## 三、跨人只读现状说明（必改项 4）

- 核对位置：`src/harness/agent/filesystem_routes.py:229-247` 与 `src/server/agent_files/routes.py:41-90`。
- **结论：保持现状（事后设置 `_cross_user_read_only = True`），不改为由 `routes.py` 构造时显式传参。**
- 原因：
  1. `src/server/agent_files/routes.py:file_routes(build: RouteBuild)` 是 `AgentPart.file_routes` 回调，其唯一入参 `RouteBuild`（`src/harness/agent/parts.py:150-164`）受上游 pack 契约 `src/packs/CONTRACT.txt:148-153` 与 `tests/unit/packs/test_contract_catalog.py` 锁定，仅包含 `gates / user_id / call / sandbox / sandbox_root` 五个字段，无只读布尔字段。
  2. 虽然 `DbJsonRoute.__init__` 本身接受 `cross_user_read_only: bool = False`，但 `file_routes(build)` 不能仅从 `build.call.caller_user_id != build.user_id` 推导该标志：
     - 当 `is_dalton_sharing_auth_enabled()` 关闭时，`LivefsTree._build`（`src/server/services/livefs/tree.py:296-326`）有意传入 `workspace_owner_id=None` 同时保留 `call=self._context`（其 `caller_user_id != owner_user_id`），并要求 `cross_user_read_only` 为 `False`（由 `tests/unit/dalton/test_colleague_agent_access.py:4838-4857` 锁定）。
     - 当 `LivefsTree._build` 触发缺失 `CallContext` 的活跃跨人回退保护（`force_ro=True`）时，`build.call.caller_user_id` 为 `None` 但 `is_cross_user=True`，仍要求 `cross_user_read_only` 为 `True`。
  3. 因此在不改动上游 `RouteBuild` 契约的前提下，`filesystem_routes.py:244-247` 依据 `is_cross_user` 统一给 `part_routes` 设 `_cross_user_read_only = True` 是最小且不破坏契约的实现。
