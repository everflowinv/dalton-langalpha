# 外部新用户注册引导全链路盘点与 Dalton 适配方案

本文档记录 Dalton（Everflow 生产形态与独立核心安装形态）中**外部新成员**（External Member，`tier = "external"`，通过邀请链接注册）与**内部新成员**（Internal Member，`tier = "internal"` / `"admin"`）首次登录到正常提问的完整引导链路与实现规则。

> **状态说明**：已完成双形态品牌与运行期公开配置、团队共享凭据首登路由裁剪、Everflow 5 档精选模型与独立核心版通用工具调用探测（BYOK）、本地账号首个管理员自举（`AdminBootstrapStep`）与三档邀请兑换，以及向导中 Claude Code / Mac 配对 / 积分（credits）文案与分支的过滤。

---

## 一、外部新用户注册到可用全链路流程

在 **Everflow 生产形态**（`DALTON_PROFILE=everflow`、`DALTON_AUTH_MODE=supabase`）下，外部成员与内部成员均可使用团队共享凭据；在 **独立核心安装形态**（`DALTON_PROFILE=core`、`DALTON_AUTH_MODE=local`）下，未认证访客在系统未初始化时进入 `/setup/admin`（`web/src/pages/Setup/AdminBootstrapStep.tsx`）凭自举令牌创建首位管理员，后续管理员可签发 `admin` / `internal` / `external` 三档一次性邀请链接并在单事务内完成本地建号与赋权；模型配置环节通过 `src/dalton/llm/tool_probe.py` 对所选模型做工具调用探测，支持任意已接通且支持工具调用的 BYOK 模型或自定义网关完成引导（后台模型无推荐时默认跟随主模型），也可由部署方通过环境变量/网页凭据配置全局默认模型实现开箱即用。Everflow 生产形态首次登录的完整代码走向如下：

```
/invite#<token> (InviteRedeemPage)
  └─ 注册成功 & 自动登录 ─→ /dashboard (AuthenticatedShell)
        └─ useOnboardingRoute + onboardingRoute / shellTarget
              ├─ 新号 (hasAnswers=false) ─→ /setup/use (UseStep)
              │     ├─ [团队开启共享且成员有可用模型] ─→ 保存 models='langalpha_models', runs_on='cloud'
              │     │                                      └─ /setup ─→ nextSetupStep='default' ─→ /setup/default (DefaultStep)
              │     │                                            └─ 预选 neon-high + hydrogen-low ─→ 保存并完成 ─→ /welcome (DaltonOnboardingRedirect) ─→ /chat/t/__default__
              │     ├─ [团队开启共享但无可用模型] ─→ 显示「团队暂未配置推荐的模型，请联系管理员」+「重试」，禁用继续与完成保存
              │     └─ [团队共享关闭] ─→ 显示个人连接选项 (subscription_or_key) ─→ /setup/model ─→ /setup/connect ─→ /setup/default ─→ /welcome
              ├─ 旧进度恢复 (hasAnswers=true & 未完成)
              │     ├─ [团队模型可用 + subscription_or_key / claude_code] ─→ 统一按 langalpha_models 处理 ─→ /setup/default（不循环）
              │     └─ [setup_on='mac_pending'] ─→ 在 Dalton 下转回浏览器流程，允许 DefaultStep 继续并完成
              └─ 已完成或跳过 ─→ /welcome (DaltonOnboardingRedirect)
                                  └─ 创建/定位 Home 工作区 ─→ /chat/t/__default__ (dalton-onboarding)
```

### 1.1 关键路由与组件说明

| 阶段 / 路由 | 核心实现位置 | 实际行为与 Dalton 规则 |
|---|---|---|
| **0. 邀请兑换页**<br>`/invite#<token>` | `web/src/lib/dalton/InviteRedeemPage.tsx`<br>`src/dalton/invites.py` | 从 URL fragment 读取邀请令牌，展示邮箱与角色提示，设置用户名和密码完成创建账号并自动登录跳转 `/dashboard`；使用 `BrandMark` 与 `BRAND_NAME`。 |
| **1. 根壳路由门禁**<br>`AuthenticatedShell` / `/setup` | `web/src/hooks/useOnboardingRoute.ts`<br>`web/src/pages/Setup/answers/gate.ts`<br>`web/src/pages/Setup/answers/setupSteps.ts`<br>`web/src/pages/Setup/answers/useSetupFacts.ts`<br>`web/src/pages/Setup/answers/flow.tsx` | `useSetupFacts` 通过统一的 `useDaltonTeamModels()` 判断成员是否**实际拥有可用团队模型**。Dalton 构建下：`shellTarget` 不再跳转到 `/setup/mac`、`/setup/this-mac` 或 `/setup/continue`；旧进度 `setup_on='mac_pending'` 在 `onboardingRoute`、`flow.tsx` 与 `DefaultStep` 中均按 `'browser'` 处理；团队模型可用时，`effectiveModelsAnswer()` 将旧进度 `subscription_or_key` / `claude_code` 统一视作 `langalpha_models`，确保 `nextSetupStep`、`ModelStep`、`DefaultStep` 判断一致且无跳转循环。 |
| **2. 使用方式问答**<br>`/setup/use` | `web/src/pages/Setup/steps/UseStep.tsx`<br>`web/src/pages/Setup/answers/useTeamModels.ts` | - 团队共享开启且成员实际可用模型非空：隐藏个人订阅/API Key 与 Claude Code 选项，直接显示「团队已配置好模型」，默认选中云端运行环境（若后端提供 SSH 则折叠于「高级」下），点击继续写入 `models: 'langalpha_models', runs_on: 'cloud'` 并直接进入 `/setup/default`。<br>- 团队共享开启但可用模型为空：显示「团队暂未配置推荐的模型，请联系管理员」并提供「重试」按钮，禁用继续按钮，阻止进入或完成设置。<br>- 团队共享关闭：仅展示个人连接（`subscription_or_key`）和允许的运行环境。 |
| **3. 计算机与 Mac 路由拦截**<br>`/setup/computer`、`/setup/mac`、`/setup/this-mac`、`/setup/continue`、`/setup/claude-code` | `web/src/pages/Setup/SetupWizard.tsx`<br>`web/src/pages/Setup/steps/ComputerStep.tsx` | `SetupWizard` 在 Dalton 下将 `/setup/mac`、`/setup/this-mac`、`/setup/continue`、`/setup/claude-code` 直接重定向回 `/setup`。`ComputerStep` 默认展示托管云端计算并支持切换为 `runs_on: 'cloud'` 后跳 `/setup`（由门禁决定下一步），隐藏 Mac 配对入口（SSH 仅在服务端提供时折叠于「高级」）。 |
| **4. 模型连接与旧版入口**<br>`/setup/model`、`/setup/method`、`/setup/provider`、`/setup/models` | `web/src/pages/Setup/steps/ModelStep.tsx`<br>`web/src/pages/Setup/steps/MethodStep.tsx`<br>`web/src/pages/Setup/steps/ProviderStep.tsx`<br>`web/src/pages/Setup/steps/ModelPickStep.tsx`<br>`web/src/components/modelAccess/useModelPicker.ts` | - `ModelStep` 使用同一个 `useDaltonTeamModels()`：团队模型可用时直接跳 `/setup/default`；团队共享开启但无可用模型且当前用户不可管理凭据时，提示联系管理员并提供「重试」（不跳回 `/setup/default`，避免循环）；点击「重试」强制刷新最新模型列表。<br>- `MethodStep` 在 Dalton 下隐藏 Claude Code 推荐文案（使用 `setup.methodOAuthDescDalton`）；`ProviderStep` 不展示 Claude Code 入口。<br>- 旧版入口（`/setup/models`、`/setup/defaults`、`/setup/ready`）过滤掉 `claude-code` 与 `credits` 模型，不得选中或保存，同时保留「重试」与管理员入口。 |
| **5. 默认模型选择**<br>`/setup/default`（及旧版 `/setup/defaults`、`/setup/ready`） | `web/src/pages/Setup/steps/DefaultStep.tsx`<br>`web/src/pages/Setup/answers/defaultChoices.ts`<br>`web/src/config/daltonSetup.ts`<br>`web/src/pages/Setup/steps/DefaultsStep.tsx`<br>`web/src/pages/Setup/steps/DoneStep.tsx` | - 通过 `filterDaltonProviderModels`、`filterDaltonPayers` 与 `isDaltonAllowedModel` 过滤所有需要 `credits` 或 `claude-code` 的模型与部署默认后台模型（包括后台模型的「自动」选项与高级路由模型，不得选中/保存）。<br>- 按固定顺序展示 5 档精选候选模型（`DALTON_SETUP_CANDIDATES`，仅展示当前成员可用的项，无思考强度选择器）：`Gemini 4 Neon`（智能 4 / 速度 4 / 说人话 5）、`Gemini 4 Carbon`（5 / 3 / 5）、`Claude Opus 5.5`（优先官方订阅，回退 Antigravity 中档；5 / 3 / 4）、`GPT-6.3 Astra`（5 / 2 / 3）、`GPT-6.2 Sol`（4 / 3 / 3）。智能（`intelligence`）与速度（`speed`）参与 Neon 不可用时的兜底推荐，“说人话”（`plain_language`，未评分模型不显示该项）仅用于卡片展示；评分来自 `src/dalton/llm/native_overlay.json` 覆盖层。<br>- 主对话模型默认推荐 `DALTON_DEFAULT_SERIES` 对应的 `gemini-4-neon-high-oauth`，后台模型默认推荐低推理强度的 `gemini-4-hydrogen-low-oauth`。<br>- 未保存个人备用列表且引导页未在“自定义”中动过备用列表的用户不写入 `fallback_models`（在“自定义”里改过又改回原样也算没动，其他未触碰的高级设置同样原样保留），在**自动任务**订阅失败时依次使用 `agent_config.dalton.yaml` 的 6 项默认备用模型链：`gemini-4-neon-high-oauth` → `claude-opus-5-5-oauth` → `gpt-6.2-sol-oauth` → `grok-4.7-oauth` → `muse-wonder-1.0-oauth` → `deepseek-flash`（对话中订阅主模型失败不自动切换；DeepSeek 按现有 key 规则取用：开启团队共享时用符合条件的团队 key，未共享时用符合条件的个人 key，均无可用时用服务器 key，放最后）。<br>- 当 5 档精选模型均不可用时：`held = true` 且 `setUp()` 拒绝保存完成；若团队共享已开启，展示「团队暂未配置推荐的模型，请联系管理员」并提供强制刷新列表的「重试」按钮。<br>- `setup_on='mac_pending'` 状态下「继续」按钮保持可点。 |
| **6. 欢迎页、首次访谈与页面导览**<br>`/welcome` → `/chat/t/__default__` | `web/src/App.tsx`<br>`web/src/pages/Onboarding/dalton/interview.tsx`<br>`web/src/pages/Onboarding/registry/index.ts`<br>`web/src/pages/Onboarding/registry/pageIntros.ts` | - Dalton 下 `/welcome` 渲染 `DaltonOnboardingRedirect`，自动定位 Home 工作区并进入 `/chat/t/__default__` 发起 `dalton-onboarding` 首次访谈（无券商/交易步骤）。<br>- `DEPLOYED_TASKS` 隐藏 `desktopApp`、`remoteControl` 与 `integrations`；`DEPLOYED_INTROS` 通过 `hideInDalton` 隐藏工作区导览中「通过远程控制添加 Mac」的步骤（`workspace`）。 |

---

## 二、外部与内部成员首登权限与模型能力对比

| 对比维度 | 外部新成员（`external`） | 内部新成员（`internal` / `admin`） | 相关位置 |
|---|---|---|---|
| **1. 注册与登录入口** | 通过内部成员或管理员发送的一次性邀请链接 `/invite#<token>` 注册后自动登录（`local` 模式下在单事务内创建本地账号与角色）。 | 在 `/login` 通过数据库成员名册（Supabase 或本地账号）登录；成员档位与邀请统一在 **设置 → 团队管理 → 成员与权限** 管理。 | `web/src/lib/dalton/InviteRedeemPage.tsx`<br>`src/dalton/auth/` |
| **2. 团队共享凭据使用** | 团队共享开启且已配好可用模型时，**可直接共享使用团队凭据**并跳过连接账户步骤，直接进入默认模型选择；无可用模型时阻止完成设置并提示联系管理员。 | 同样直接使用团队共享凭据（若 `admin` 已配置可用模型则跳过连接；若未配置可由 `admin` 前往 **设置 → 团队管理 → 模型与供应商** 配置）。 | `web/src/pages/Setup/answers/useTeamModels.ts`<br>`web/src/pages/Setup/steps/UseStep.tsx` |
| **3. 推荐默认模型** | Everflow 形态默认主模型 `gemini-4-neon-high-oauth`，后台模型 `gemini-4-hydrogen-low-oauth`；独立核心形态（`resolveDaltonSetupModels`）在精选候选中至少有一项已确认支持工具调用（`tool_calling === true`）时展示精选列表，否则展示所有已接通且未被判定不支持的模型（已确认项排前、未验证项排后，自动推荐仅从已确认项选取）；均隐藏 `credits` 与 `claude-code` 模型。 | 同左。 | `web/src/config/daltonSetup.ts`<br>`web/src/pages/Setup/answers/defaultChoices.ts` |
| **4. 设置页可见 Tab** | 仅可见**个人设置**，隐藏团队管理模块。 | 可见**团队管理**标签页；仅 `admin` 可见并管理团队模型凭据（`teamModels`）、成员档位（`DaltonMembersCard`）、数据源访问（`dataSourceAccess`）与集成凭据（`deploymentCredentials`）。 | `web/src/pages/Settings/sections.ts`<br>[settings.md](./settings.md) |

---

## 三、本地存储键名与机器路径保留说明（不改）

为避免已有用户的引导进度、草稿与桌面状态丢失，以及保持目录结构兼容，以下键名与路径名刻意保留原值，不做品牌替换：
- 浏览器 `localStorage` 进度镜像键：`langalpha-onboarding-v${ONBOARDING_PREFS_VERSION}`（`web/src/pages/Onboarding/mirror.ts:18`）
- 浏览器 `localStorage` 欢迎流草稿键：`langalpha-welcome-draft:`（`web/src/packs/finance/welcome/draft.ts:33`）
- 跳过向导标记：`langalpha_setup_exited`（按账号隔离的会话存储；旧键名 `ginlix_setup_exited` 在首次读取时迁移，`web/src/hooks/useSetupGate.ts`）
- 远程主机/容器运行时目录文本：`~/.langalpha`（如 `computer.alsoDeleteFilesHint`、`computer.filesRuntimeKept`）
