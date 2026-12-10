# Dalton 开发与运维文档目录

这个目录面向维护 Dalton 的工程师和开发智能体，汇总当前代码库的真实结构、双形态部署边界、运维入口和开发约束（面向分析师的 Everflow 产品手册源码在 `docs-site/`，经生产构建输出到版本目录的 help/ 并通过 `/help/` 对外提供）。想看系统全貌先读架构文档，做上线变更或查告警看运维手册，提代码或同步上游前对照开发规范。

## 核心文档

- [ARCHITECTURE.md](./ARCHITECTURE.md)：讲清 Dalton 双形态（Everflow / 独立核心版）与能力注册表、与上游 LangAlpha 的叠加关系、每个 `src/dalton/*` 子包职责、独立研究宿主与连接器拆分后的请求与数据流、Dalton 数据库表与 `d001`–`d079` 迁移链路、宿主机 `launchd` 服务入口和外部依赖。
- [OPERATIONS.md](./OPERATIONS.md)：讲清容器构建启停、生产部署（`deploy_main.sh`，含远程构建、后端有界排空、前端版本目录原子切换、渠道网关发布与部署前增量物理备份）、`.env` 与 `deployment_settings` 凭据生效规则、宿主机 `launchd` 常驻服务运维、异地备份与增量物理备份、Tailscale Funnel 对外入口及故障排查。
- [DEVELOPMENT.md](./DEVELOPMENT.md)：讲清上游同步流程、双形态与分离原则、`DALTON-HOOK` 叠加层规则、`pr_baseline.sh` 基线测试、前端首屏体积预算（`515 KiB`）与按需文案命名空间、品牌运行期公开配置、迁移编号规则（当前头节点 `d079`）和代码审查红线。
- [blueprint.md](./blueprint.md)：2026-10-18 立项产品蓝图，顶部附「现状对照」节，标出各目标的落地、调整和退役状态。

## 功能专题（`features/`）

### 部署形态、权限、凭据与模型治理

- [standalone-core.md](./features/standalone-core.md)：独立核心版本设计方案——`everflow` / `core` 双形态、能力注册表、本地多用户认证、单模型发布、HTTPS 入口与干净发行包。
- [deployment-credentials.md](./features/deployment-credentials.md)：部署级凭据与配置网页化——`deployment_settings` 加密存储与审计、分批开放字段目录、能力开关与环境变量全量清单。
- [external-member-permissions.md](./features/external-member-permissions.md)：外部成员权限统一与收敛——多认证模式下的服务端守卫、前端统一调用者身份及权限边界。
- [external-onboarding.md](./features/external-onboarding.md)：新用户注册引导全链路——邀请兑换、本地账号与 Supabase 引导、Everflow 5 档精选模型评分与核心版工具调用探测、自动任务备用链。
- [team-model-catalog.md](./features/team-model-catalog.md)：团队模型目录——管理员网页增改、隐藏、退役与回滚模型，价格来源标注与运行快照校验。
- [antigravity-effort-picker.md](./features/antigravity-effort-picker.md)：Antigravity 系列合并与思考强度——界面按系列折叠、系列默认强度集中配置、定时任务思考强度（`d042`）与 Opus 回填脚本、厂商级额度冷却及周报按系列汇总。
- [settings.md](./features/settings.md)：设置页结构与权限边界——个人设置与团队管理双分组、`minTier` 与能力门控、历史路由重映射及只读/管理员专属卡片说明。
- [brand.md](./features/brand.md)：品牌规则——双形态默认品牌（`Dalton` / `Everflow`）、运行期公开配置下发、前后端注入与分享失效页适配。

### 研究数据源、连接器与知识协作

- [researchdata-connectors.md](./features/researchdata-connectors.md)：研究数据桥按职责拆分为独立连接器——独立研究宿主（`:8951`）、独立转写服务（`:8965`）、开源插件与扩展插件通用接入点及宿主机连接器切换边界。
- [alphaengine-cache.md](./features/alphaengine-cache.md)：AlphaEngine 检索缓存与额度管理——双独立额度核算、团队级 v4 缓存键、单家公司一次检索与同词重搜软提醒、按页计额规则、熔断、7 天旧缓存兜底与用量日志分析。
- [colleague-agent-access.md](./features/colleague-agent-access.md)：同事共享权限对工作区分析师生效——跨工作区读取与安全复制、受限轮次只读保护与自动外发待确认守卫。
- [google-workspace-official.md](./features/google-workspace-official.md)：个人日历与邮箱接入——个人 OAuth 底座、私密会话门禁、Google Workspace 官方接口迁移与飞书个人日历/邮箱通道。
- [share-redaction.md](./features/share-redaction.md)：公开分享脱敏与两档分享——公开可见纯文字脱敏、内部可见带文件受控访问与链接预览标题规则。
- [workspace-file-storage.md](./features/workspace-file-storage.md)：工作区文件镜像改存对象存储——主桶迁移、一致性备份与浏览器外链收口。
- [openclaw-retirement.md](./features/openclaw-retirement.md)：OpenClaw 退役现状——已完成的迁移映射、现行唯一运行时路径，以及沿用历史命名的在用组件说明。

### 财务建模、研报核验与关注列表

- [modeling-skill.md](./features/modeling-skill.md)：公司财务建模技能（`dalton-model`）——基金格式手册、公式驱动预测规则、独立建模后对照一致预期与版本链保存。
- [modeling-v2.md](./features/modeling-v2.md)：公司财务建模 v2——默认格式模板、`openpyxl` 结构/样式编辑与 `gridcraft` 优先写值、LibreOffice 复算与 `gridcraft` 第二引擎交叉核验（须 LibreOffice 复算正常、`gridcraft` 实际核验且差异未截断才标双引擎，否则记单引擎）、统一 `company-model` 工作流与一手财报数字核验闭环。
- [check-draft-model-first.md](./features/check-draft-model-first.md)：草稿数字核验改为模型优先判断——写稿参考核验策略与模型默认路由。
- [watchlist.md](./features/watchlist.md)：统一个人关注列表——核心 / 跟踪 / 雷达三档模型、各档监控策略与财报日历开关、估值对比列、自定义列与视图预设。

### 自动化、渠道、监控面板与运维基础设施

- [automations.md](./features/automations.md)：自动化与报告投递——公司/个人自动化权限与版本历史、`REPORT_PROFILES` 报告白名单、`automation_report` 提交、订阅失败自动回退、执行历史投递状态聚合与确定性失败告警机制。
- [automations-page-ux.md](./features/automations-page-ux.md)：自动化页交互与布局改版——「需要处理」置顶常驻、搜索与详情页推送配置。
- [unattended-cash-fallback.md](./features/unattended-cash-fallback.md)：无人值守回合的现金模型保底——订阅全部冷却时改用首个可用按量 API 模型及个人/公司每日上限。
- [cos-settings-tools.md](./features/cos-settings-tools.md)：研究总监（Chief of Staff）设置类工具——自动化执行快照、工作区创建/改名/归档栅栏与确认卡片。
- [cos-delivery-confirmation.md](./features/cos-delivery-confirmation.md)：研究总监外发配置服务端确认方案（`d057`）。
- [channel-phase2.md](./features/channel-phase2.md)：消息渠道第二阶段——群聊 `@机器人` 开话题、私聊自动附产出文件与系统图表快照、处理中状态反馈、渠道订阅冷却自动换模与交互动作令牌（`d053`/`d054`/`d058`/`d069`）。
- [channel-attachment-limits.md](./features/channel-attachment-limits.md)：渠道附件大小上限按平台放宽与全链路流式传输。
- [weixin-multi-account.md](./features/weixin-multi-account.md)：团队个人微信多账号（「每人扫自己的码」）架构与部署级租约设计（`d049`）。
- [weixin-gateway-contract.md](./features/weixin-gateway-contract.md)：个人微信多账号——渠道网关与后端内部接口契约。
- [data-jobs.md](./features/data-jobs.md)：确定性数据任务层——`manifest.yaml` 契约、容器/宿主机双执行器（含宿主机运行产物投递读取）、内存准入保护和完成后触发面板自动发布。
- [monitors.md](./features/monitors.md)：监控面板平台——四档可见权限、`MONITOR_DATA_JOB_REGISTRY` 绑定、发布前候选核验（`d061`）、实时数据内部写入与短时签名授权（grant），以及 `DALTON_ARTIFACT_PUBLISHING_ENABLED` 发布总开关。
- [monitor-feeds.md](./features/monitor-feeds.md)：本机看板迁入与采集守护进程——美股/CN 板块轮动、A 股盘中监测、港股动量三个采集源、交易时段控制和限流节流策略。
- [sentiment-dashboard.md](./features/sentiment-dashboard.md)：市场情绪看板拆分——6 个全公司可见面板与共享静态资源的生成方式，以及 `seed_openclaw_data.sh` 数据资产安装机制。
- [deploy-rolling.md](./features/deploy-rolling.md)：生产部署平稳化——远程构建、前端版本目录原子切换、后端有界排空（`d066`）与镜像瘦身。
- [pg-incremental-backup.md](./features/pg-incremental-backup.md)：PostgreSQL 18 增量物理备份与恢复指南（每周全量 + 每日增量 + 部署前快速增量）。
- [prod-audit-2.md](./features/prod-audit-2.md)：生产审计第二批整改方案与验收记录。

## 设计方案（`design/`）

- [member-tiers-198.md](./design/member-tiers-198.md)：成员档位（管理员 / 内部成员 / 外部成员）统一迁入数据库与网页成员管理页设计（`d073`）。

## 专项部署指南（`dev-guide/`）

> 注：原团队对话归档部署说明（dev-guide/CONVERSATION-ARCHIVE.md）随归档转为截至 2026-11-18 的只读历史卡片（见 [ARCHITECTURE.md](./ARCHITECTURE.md) §2.4 / §4）已退役删除。

- [STANDALONE-DEPLOY.md](./dev-guide/STANDALONE-DEPLOY.md)：Dalton 独立核心版 Linux 部署、HTTPS 模式、本地认证、备份恢复与平滑升级手册。
- [AUTH-DEPLOY.md](./dev-guide/AUTH-DEPLOY.md)：Supabase 登录接入、数据库成员名册、首位管理员 CLI 授权、团队共享凭据和邀请注册部署说明。
- [PUBLIC-DEPLOY.md](./dev-guide/PUBLIC-DEPLOY.md)：Tailscale Funnel 与 Caddy 反向代理的公网暴露边界和安全校验清单。
- [AUDIO-STORAGE.md](./dev-guide/AUDIO-STORAGE.md)：语音转写（ASR）专用 MinIO 对象存储及聊天大文件上传持久化配置。
- [SETTINGS-REGISTRY.md](./dev-guide/SETTINGS-REGISTRY.md)：用户可调设置与写入接口在 `src/dalton/settings_registry.yaml` 中的登记规范。

## 版本说明与归档

- [release-notes/2026-12-07.md](./release-notes/2026-12-07.md)：Everflow 1.2 发布说明（历史版本同目录含 `2026-11-22.md`、`2026-11-19.md`、`2026-10-28.md`、`2026-10-26.md`）。
- [archive/README.md](./archive/README.md)：早期开发简报、审查清单、多轮审计和试运行过程文档归档（只读参考，不再更新）。

## 其他目录 README

- [config/dalton/README.md](../../config/dalton/README.md)：标准化公司覆盖名单 `coverage.yaml` 的维护与生成说明。
- [scripts/dalton/ops/README.md](../../scripts/dalton/ops/README.md)：GitHub 配置加密备份和 Google Drive 流式加密备份运维手册。
- [scripts/dalton/ops/prod/README.md](../../scripts/dalton/ops/prod/README.md)：Everflow 生产部署与专项运维操作手册索引。
- [plugins/dalton_sec/README.md](../../plugins/dalton_sec/README.md)：公开美股 SEC EDGAR XBRL 财报 MCP 插件（`dalton_sec` stdio 服务，Apache-2.0）。
- [plugins/dalton_macro/README.md](../../plugins/dalton_macro/README.md)：公开宏观数据（FRED 与美国财政部）MCP 插件（`dalton_macro` stdio 服务）。
- [plugins/dalton_company_wiki/README.md](../../plugins/dalton_company_wiki/README.md)：公司 Wiki 检索 MCP 插件（`dalton_company_wiki`，连开源研究宿主）。
- [plugins/dalton_research_all/README.md](../../plugins/dalton_research_all/README.md)：跨研究库联合检索 MCP 插件（`dalton_research_all`）。
- [plugins/dalton_data/README.md](../../plugins/dalton_data/README.md)：历史投研桥接 MCP 插件（`researchdata` HTTP 桥接）。
- [integrations/dalton-channel-gateway/README.md](../../integrations/dalton-channel-gateway/README.md)：多渠道接入网关（飞书、Discord、微信）与原生命令菜单注册说明。
