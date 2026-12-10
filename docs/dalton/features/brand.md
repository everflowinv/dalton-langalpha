# 品牌命名规则（Brand）

这页讲清 Dalton 双部署形态下的品牌命名约定、运行期公开配置下发、前端环境变量兜底、i18n 插值规范，以及后端提示词和分享失效页的品牌适配。

## 1. 双形态默认命名契约

系统区分“AI 助手角色”与“产品平台名称”，并按 `src/dalton/profile.py` 确定的部署形态给出默认值：

- **研究助手名**：智能体本身统一自称 **Dalton**。
- **产品平台名**：
  - **独立核心安装（`DALTON_PROFILE=core`）**：默认产品品牌名为中性 **`Dalton`**，管理员可在 **设置 → 团队管理 → 集成凭据**（或环境变量 `BRAND_NAME`）自定义修改，保存即生效。
  - **Everflow 生产部署（`DALTON_PROFILE=everflow`）**：对外统一配置为 **`Everflow`**，展示 Everflow 品牌标识，不出现上游品牌名 `LangAlpha` 或 `Ginlix`。

## 2. 运行期公开配置与前端品牌注入

1. **运行期免登录公开配置（`GET /api/v1/dalton/public-config`）**：
   - 前端 `web/src/main.tsx` 在首次渲染前向后端请求 `/api/v1/dalton/public-config`（响应 `no-store`，3 秒超时），获取 `auth_mode`、`profile`、`brand_name`、`brand_mark`、`bot_name`、`invite_email_domain`、`default_user_locale`、`onboarding_auto_start`、`curated_empty_means_no_models`、`cookie_domain`、`contact_emails`、`privacy_url`（前端与形态相关的默认行为读这些后端下发值；及 `supabase` 模式下的成对公开配置或 `oss` 模式的 `auth_user_id`）。请求失败时，若构建期已注入认证方式则回退构建期 `VITE_*`；若为 Dalton 构建且构建期未设认证模式（`web/src/config/publicConfig.ts:shouldBlockBootOnPublicConfigFailure`），则展示「无法连接服务器」启动错误页并提供重试。
   - 管理员在网页修改 `BRAND_NAME` 后即时生效（`requires_restart="none"`），无需重打前端包。
2. **构建期兜底配置（`web/.env.dalton` 与 `scripts/dalton/build_frontend_prod.sh`）**：
   - Everflow 生产构建通过 `build_frontend_prod.sh` 读取 `web/.env.dalton`（`VITE_BRAND_NAME=Everflow`、`VITE_BRAND_MARK=everflow`）并叠加仓库 `.env` 中的 `VITE_*` 公开配置，输出到 `web/releases/<build-id>/`（默认手工构建输出到 web/dist/）并同步编译 `docs-site/` 静态帮助站点到对应输出目录的 help/。
   - 独立核心版由 `deploy/standalone/Dockerfile.edge` 固定 `VITE_DALTON_PROFILE=core` 与 `VITE_DALTON_UI=true` 构建。
3. **运行时品牌模块（`web/src/config/brand.ts`）**：
   - 导出 `BRAND_NAME`、`BRAND_MARK`、`DALTON_PROFILE`、`isCoreProfileBuild`、`isDaltonBuild` 与 `faviconHref()`，并订阅运行期公开配置更新。`isDaltonBuild` 由 `VITE_DALTON_UI` 控制（缺省时向后兼容 `BRAND_MARK === 'everflow' || isCoreProfileBuild`）。
   - 侧栏“文档 / 更新日志 / 新功能”及支持链接在 Dalton 构建下指向站内 `/help/*`。
4. **HTML 元信息与链接预览（`web/src/lib/dalton/brandIndexHtml.ts` 的 `brandIndexHtmlPlugin`，在 `web/vite.config.js` 注册）**：
   - Vite 插件 `brandIndexHtmlPlugin` 在构建 `index.html` 时按配置注入 `<title>`、品牌图标、`<meta property="og:site_name">`、`<meta property="og:title">` 和 `<meta name="application-name">`。分享链接 `/s/`、`/a/` 的预览标题由 `src/dalton/app/public_og.py` 动态提供（内部档对话分享在所有者仍为内部成员时展示对话标题，其余受限场景回退当前品牌名）。
5. **前端文案插值**：
   - 前端 i18n 文案统一用 `{{brand}}` 占位符，避免在 UI 文案里写死产品名 `LangAlpha` 或 `Ginlix`。

## 3. 后端提示词与分享失效降级页

- **智能体系统提示词（`src/harness/agent/prompts/templates/system.md.j2`）**：
  - 通过 `{# DALTON-HOOK(brand-name) ... #}` 按 `brand_name` 动态渲染：默认中性身份为 `You are Dalton, an investment research agent ...`；当部署配置 `BRAND_NAME=Everflow` 时渲染为 `You are Dalton, Everflow's investment research agent ...`。
- **分享报告失效降级 HTML（`src/server/app/share_pages.py`）**：
  - 浏览器访问已撤回（`404`）或无权（`403`）的分享链接且 `wants_html` 为真时，`unavailable_page` 会按浏览器首选语言返回中英文自包含 HTML 提示页，操作按钮指向当前部署品牌，隐藏上游与内部报错细节。
