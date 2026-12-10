# 设置页结构与权限边界（Settings）

这页讲清设置页的导航分组结构、按用户层级（`minTier`）与部署能力（`useCapabilities()`）的页面准入控制、历史路由兼容重映射，以及只读和管理员专属卡片的权限边界。

## 1. 两大导航分组与分段列表

`web/src/pages/Settings/sections.ts` 把所有设置页签收拢成**个人设置**和**团队管理**两大分组（`GROUPS`，具体可见分组随成员档位与已启用能力动态裁剪）；上游的 `trading` 与 `experiments` 占位永久隐藏，Dalton 构建下 `computers` 与 `server` 同样隐藏：

| 分组 | Section ID | 界面名称与内容 | 准入与能力门控条件 |
|---|---|---|---|
| **个人设置（Personal）** | `account` | **个人资料**：头像、姓名、邮箱、本地密码修改（`LocalPasswordChangeSection`，`local` 认证下）、退出登录 | 所有登录用户 |
| | `preferences` | **投资画像**：投资偏好问答与重置 | 所有登录用户 |
| | `general` | **通用与外观**：语言、时区、主题、字号、顶部页面标签、卡片样式、使用引导（及桌面端专属选项） | 所有登录用户 |
| | `chat` | **对话与助手**：对话展示/滚动/工具布局、输出格式、自动交接审批、研究总监协同共享（`DaltonCosSharingCard`，受 `colleague_sharing` 能力控制）与 Home 团队记忆个人开关（`DaltonHomeTeamMemoryCard`，受 `conversation_archive` 能力控制） | 所有登录用户（部分卡片按能力与权限显隐） |
| | `model` | **模型**：个人默认模型、常用模型、备用列表，以及折叠块「高级：账户默认值与按模型设置」（`ModelAccessSection`）；数据核验、文字审校等后台任务使用系统默认模型 | 所有登录用户（团队共享模式下凭据读写受限） |
| | `budget` | **用量与预算**：每日美元预算限额与当前消费水位（`DaltonBudgetPanel` / `DaltonBudgetCard`） | 所有登录用户 |
| | `integrations` | **消息与渠道**：个人日历与邮箱连接（`PersonalIntegrationsCard`，受个人日历/邮箱能力控制）、远程 MCP 授权与个人访问令牌（`DaltonMcpGrantsCard` / `DaltonMcpPatsCard`，受 `mcp_gateway` 控制）、个人推送总开关与目标（`DaltonNotifyTargetsCard`）、飞书/Discord 账号绑定（`DaltonChannelBindingsCard`）、我的微信扫码连接（`DaltonWeixinBindCard`） | 上一级分组在 `channel_gateway`、任一渠道、个人连接器能力开启或存在历史连接时显示（仅单开 `mcp_gateway` 且上述均关闭时该分组隐藏） |
| | `coverage` | **覆盖结构**：各档监控策略（`DaltonTierPolicyCard`，Everflow 与核心安装均常驻，含核心/跟踪/雷达监控节奏与「加入财报日历」开关）、赔率门槛（`DaltonMandateCard`，常驻）与团队覆盖结构管理（`DaltonCoverageCard`，受 `colleague_sharing` 与 `coverageUnitsEnabled` 控制） | 所有登录用户 |
| **团队管理（Team Management）** | `teamModels` | **模型与供应商**：团队模型目录（`TeamModelCatalogCard`，在线新增/编辑/隐藏/退役/回滚及价格来源管理）、团队共享模型接入（`ModelAccessSection`）、供应商状态（`ProviderStatusCard`）、原生模型目录同步（`NativeModelsCard`，受 `native_oauth_sync` 控制） | `minTier: 'admin'` |
| | `teamMembers` | **成员与权限**：成员与权限档位（`DaltonMembersCard`，仅 `admin` 可见并在线改档）、成员邀请与外部访问（`DaltonInvitesCard`，管理员可发三档邀请）、飞书文档访问范围（`FeishuReadScopesCard`，仅 `admin` 且开启 `feishu_docs` 时可见） | `minTier: 'internal'` 且 `daltonAuthOnly: true`（`external` 和单人 `oss` 不可见） |
| | `teamChannels` | **团队渠道与运维**：运维通知接收位置（`DaltonOpsNotifyTargetsCard`，`admin`）、团队微信渠道管理（`DaltonWeixinBotCard`，`admin`）、飞书团队群绑定（`DaltonFeishuGroupsCard`）、Discord 频道（`DaltonDiscordChannelsCard`，`admin`）、自动巡检与团队公共任务只读看板（`DaltonSystemJobsCard`） | `minTier: 'internal'` 且至少开启一项渠道或 `data_jobs` 能力 |
| | `dataSourceAccess` | **数据源访问**：按已加载研究数据源（含扩展插件）逐项设置是否向外部成员开放（`DaltonDataSourceAccessPanel`）；保存后更新后端策略并尝试通知研究宿主刷新，通知未达时由宿主按缓存过期自动刷新（默认 TTL 10 秒） | `minTier: 'admin'`（非托管平台模式） |
| | `deploymentCredentials` | **集成凭据**：部署级加密凭据、连接器能力开关（Google 日历/Gmail/飞书日历/飞书邮箱）、搜索/Firecrawl 密钥池、沙箱、品牌与时区、渠道机器人凭据及兜底模型/向量嵌入/Whisper 参数（`DaltonDeploymentCredentialsPanel`） | `minTier: 'admin'`（单人 `oss` 下展示静态提示，非托管平台模式） |

## 2. 路由兼容映射与越权回退

- **历史路由与锚点兼容**：`LEGACY_SECTIONS` 和 `LEGACY_ANCHORS`（`web/src/pages/Settings/sections.ts`）把旧版 `?tab=` 参数（如 `appearance`、`desktop`、`agent`、`artifacts`、`plan`、`dalton`、`models`、`team-models`、`team-members`、`team-channels`、`deployment-credentials`、`data-source-access` 等）和 `#hash` 锚点无缝重映射到新分组的对应 section 和子卡片位置，确保老引导链接正常跳转。
- **越权深链防御**：低权限成员或外部账号直接访问高权限深链（如 `?tab=teamModels`、`?tab=deploymentCredentials` 或未开启能力对应的分组）时，`web/src/pages/Settings/Settings.tsx` 会自动拦住并跳回 `?tab=account`，同时弹出无权限提示条，不渲染受限面板 DOM。

## 3. 只读卡片与受限控件清单

为了防止多个入口同时改状态打架、守住团队管理边界，下面这些卡片刻意设成只读，或只对高权限角色开放编辑：

| 卡片 / 组件 | 所在位置 | 约束策略与原因 |
|---|---|---|
| `DaltonSystemJobsCard` | `teamChannels`（`DaltonTeamOpsPanel`） | **严格只读**，集中展示系统任务运行态和上次结果摘要；启停与重跑全部收口到 Automations 入口。其中 `host` 和 `ops` 作用域任务仅对 `admin` 展示（前后端双重裁剪）。 |
| `TeamModelCatalogCard` / `ProviderStatusCard` / `NativeModelsCard` | `teamModels`（`DaltonTeamModelsPanel`） | **仅 `admin` 可见和操作**；`NativeModelsCard` 仅在 `native_oauth_sync` 开启时显示，同步、下线等按钮在 `!isAdmin` 时强制禁用。 |
| `DaltonMembersCard` | `teamMembers`（`DaltonTeamMembersPanel`） | **仅 `admin` 可见**，调用 `GET /api/v1/dalton/members` 与 `PATCH /api/v1/dalton/members/{user_id}` 仅认交互式管理员网页会话，调整档位时受末位管理员与凭据持有人保护（409）。 |
| `DaltonDataSourceAccessPanel` / `DaltonDeploymentCredentialsPanel` | `dataSourceAccess` / `deploymentCredentials` | **仅 `admin` 可见和操作**；服务器 `.env` 已配置的部署凭据在页面自动标为「由服务器环境变量提供（只读）」，不可在网页覆盖。 |
| `DaltonOpsNotifyTargetsCard` / `DaltonWeixinBotCard` / `DaltonDiscordChannelsCard` | `teamChannels`（`DaltonTeamOpsPanel`） | **仅 `admin` 可见和操作**，并受对应渠道与网关能力开关门控；`DaltonFeishuGroupsCard` 对 `internal`/`admin` 可见。 |
| `DaltonCosSharingCard` & `DaltonHomeTeamMemoryCard` | `chat`（`ChatPanel`） | 按后端下发的权限标志与能力开关控制显隐与可编辑态：`!canEdit` 时只显示只读状态，禁用修改开关。 |
| `DaltonBudgetCard` | `budget`（`DaltonBudgetPanel`） | 成员在这里设置本人的每日预算、单任务默认上限和现金保底上限。「公司自动任务现金上限」和「新成员默认日预算」由管理员在网页登录状态下保存（`PUT /api/v1/dalton/budget` 写这两项时认交互式管理员网页会话，每次实时核对管理员身份）。没单独设每日预算的成员沿用团队的新成员默认日预算，管理员调整后立即跟着变；只改单任务上限或现金上限时，每日预算继续沿用团队默认。成员自己设了每日预算后按本人设置执行。 |
| `FeishuReadScopesCard` | `teamMembers`（`DaltonTeamMembersPanel`） | 仅 `admin` 且开启 `feishu_docs` 能力时可见并管理飞书知识库/文档读取范围授权。 |
