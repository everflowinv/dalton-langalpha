#!/usr/bin/env bash
# Check all DALTON-HOOK(<id>) annotations across upstream files against the registered allowlist
# (P0 Appendix A, PK Section 5, P0N.0, P0F.2, G7.1).
#
# Usage:
#   scripts/dalton/check_hooks.sh           # verify no unregistered hooks exist & protected manifests are untouched
#   scripts/dalton/check_hooks.sh --strict  # also require all P0/P0D hooks, additive lock check, and zero UNHOOKED_EDIT
#   scripts/dalton/check_hooks.sh --audit   # audit all upstream file modifications vs upstream merge-base
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_ROOT"

STRICT=0
AUDIT=0
for arg in "$@"; do
  if [[ "$arg" == "--strict" ]]; then
    STRICT=1
  elif [[ "$arg" == "--audit" ]]; then
    AUDIT=1
  fi
done

# Registered hook IDs from P0 Appendix A, PK Section 5, P0N, P0F, and P0G
ALLOWED_HOOKS=(
  # P0 & P0N platform hooks
  "llm-overlay"
  "critical-path-budget"
  "llm-sdk-dispatch"
  "oauth-dispatch"
  "provider-kill-switch"
  "native-compaction-lines"
  "native-oauth-ui"
  "sandbox-port-bind"
  "catalog-cache"
  "router"
  "budget-gate"
  "budget-admission"
  "settings-section"
  "query-keys"
  "pause-links"
  # P0-D data & P1 skills hooks
  "mcp-call-timeout"
  "skills-registry"
  "skills-manifest-lead"
  "skill-autoload"
  "cos-research-depth"
  "tool-guide-research"
  "provenance-declared"
  "provenance-type"
  "web-search-gemini"
  "x-search-openclaw"
  "x-search-direct"
  # PK knowledge, publish & autonomy hooks
  "knowledge-reconcile"
  "knowledge-reconcile-mw"
  "dalton-tools"
  "preflight"
  "precheck-outcome"
  "precheck-skip-reason"
  "precheck-hidden"
  "precheck-label"
  "no-strike"
  "workspace-delete-guard"
  "docs-readme"
  "dalton-nav"
  "publish-card"
  "i18n"
  "brand-name"
  # sync2: upstream 096 rewrites agent_preference in raw SQL without retiring
  # the cached prefs/profile rows; Dalton bumps their cache-shape versions.
  "prefs-cache-shape"
  # Dalton hides getting-started tasks it does not offer (the desktop app
  # download); the checklist count and progress ring follow DEPLOYED_TASKS.
  "onboarding-tasks"
  "dalton-setup"
  "dalton-auth"
  "home-workspace-alias"
  "team-sharing"
  "team-credentials"
  "yfinance-prev-close"
  "data-map"
  "stock-move-upgrade"
  "extended-hours-quotes"
  "market-regime"
  "community-executors"
  "xai-oauth"
  "dalton-patch-tool-calls"
  "fake-ip-allow"
  "coverage-tracking"
  # Personal Watchlist: three-tier confirmation snapshots, checkpoint resume checks, and UI hooks
  "watchlist"
  # LaneC: sector-layer visualization — the sidebar coverage tree, the
  # workspace-row sector/member chips, and the gallery affiliation bar all
  # read the coverage-units listing (lib/dalton/coverage.ts derivation).
  "coverage-tree"
  "workflow-resume"
  "workflow-journal"
  # 提示词第 1 批第 2 轮：审稿派发带 reviewDraft（调用方计算草稿哈希绑定
  # journal），审稿回复缺 1–9 检查项按 invalid_schema 处理（不可 replay）。
  "reviewer-contract"
  "workflow-as-of-default"
  "workflow-subject-kind"
  "workflow-discovered-tools"
  "subagent-model-pin"
  "html-md-canonical"
  # One user-visible-text rule in the main agent's output guidelines and in
  # every subagent prompt (built-in and custom), plus the task-card title and
  # background-notice wording that follows it.
  "user-visible-text"
  # Dense images and tables: crop from the original, transcribe, re-read,
  # and do not rewrite a cell to close a sum. Main agent and every subagent.
  "dense-image-reading"
  # Dispatch briefs, subagent file delivery, and empty-result wording.
  # The checklist renders in lean and detailed. A run that ended is not a
  # finished delivery until the required files have been checked.
  "dispatch-delivery"
  # Prompt compaction: resolve conflicting rules, add stop conditions, and
  # drop examples that restated a rule already stated once.
  "prompt-compaction"
  "hermetic-prebuilt-workflows"
  "market-data-fallback"
  "yfinance-cache"
  "user-defaults"
  "workspace-duplicate-guard"
  "bridge-admin-token"
  "hide-trading"
  "dalton-notify"
  "user-coverage"
  "multi-file-upload" "attachment-native-cap"
  "invite-signup"
  "wiki-ingest"
  "handoff-keep-on-resumable"
  "frontend-release-dir"
  "fallback-reason-log"
  "httpx2-log-level"
  "sandbox-pip-system"
  "subagent-workspace-root"
  "workspace-sharing-settings"
  "composer-drafts"
  "feishu-docs"
  "subagent-caps"
  "global-search"
  "hide-experiments"
  # B7: P0-9 — the conversation-digest delete rides the retained synchronous
  # `aexecute`; a marker here keeps future interface sweeps from missing it.
  "conversation-archive"
  # B8: sandbox image adds poppler-data (Adobe-CNS1 CMaps for Chinese PDFs)
  # and `file` beside upstream's poppler-utils; a Chinese-PDF ingest chain
  # failed online without them. Takes effect when langalpha-sandbox:sync is built.
  "sandbox-pdf-deps"
  # B8 review fix: a restart's bring-up queue re-checks each workspace still
  # lives on its computer (DB read under the folder hold) before restoring,
  # pruning or syncing, so a workspace moved while queued is not written to
  # on the machine it left.
  "bringup-owner-check"
  # #167: provenance rows archive their sources in full, not only when they
  # first appear (provenance.py, responses.py, subagent_archive.py).
  "provenance-full-archive"
  # #167: the event-loop watchdog records thread stacks when it fires, not
  # only the lag number (loop_lag.py).
  "loop-stall-stack"
  # #167: fetch routes a binary response to a file instead of failing to
  # decode it as text (web/inhouse/backend.py).
  "fetch-binary-route"
  # #167: workspaces_create reports whether the new workspace's folder is on
  # disk yet, and creates it on the turn's Home computer when it can
  # (secretary/tools.py).
  "workspace-folder-ready"
  # LaneA/A1: CPU-heavy compute (publish audit phases, whole-page HTML and PDF
  # extraction, large-result provenance prep, incremental token counting) runs
  # in bounded killable subprocesses or off the loop, instead of to_thread
  # calls that still hold the GIL and starve the event loop.
  "heavy-compute-isolation"
  # LaneA/A4: direct calls on subsidiary OAuth clients (WebFetch extraction,
  # compaction fallback summary, server-side LLMService) rebuild the client
  # once on a mid-turn 401 instead of failing until the next turn.
  "oauth-refresh-direct"
  # LaneA/A3: acquiring a workspace errors on the second stop-and-retry entry
  # whatever the computer's state, bounding the acquire/retry cycle that used
  # to recurse forever on a running-workspace/stopped-machine split
  # (computer_manager/_lifecycle.py).
  "acquire-retry-bound"
  # B5: the calling turn's identity (user/workspace/thread) rides a ContextVar
  # into the sandbox job's env and from there onto the researchdata bridge's
  # requests as X-Dalton-* headers (code_execution.py, execution.py,
  # mcp_client_runtime.py; src/dalton/sandbox_caller_identity.py).
  "sandbox-caller-identity"
  # Colleague workspace task dispatch & questioning (d020)
  "colleague-dispatch"
  # Colleague agent access: analyst colleague_workspace, UTF-8 text copy,
  # cross-user read-only routes/LiveFS, outbound guard & capability gate
  "colleague-access"
  # Shared chats replay inline widgets (ShowWidget); a share offers only the
  # widget exports its permissions allow
  "shared-widgets"
  # B5/D1: crawler.browser_concurrency's code default drops 6→2, sized for
  # the 4 GB backend container (~400 MB per stealth browser, ~0.7–0.8 GB for
  # the server process itself; 6 browsers took it to 3.99/4 GB during the
  # pre-market insight tasks). Value only — the concurrency control is
  # upstream's (src/config/tool_settings.py).
  "crawler-browser-ram-cap"
  # B5/D5: a subagent run aborted for a torn event stream (transport_lost)
  # records why the Redis spill failed (exception type and message) where
  # the circuit opens and at the kill, and the failure the parent sees
  # carries the last text the run wrote plus its transcript directory, so
  # finished work is recoverable instead of discarded (task.py,
  # redis_stream.py, subagent.py, outcomes.py, run_executor.py).
  "subagent-spill-recovery"
  # Batch 5/F: yfinance fundamentals statements serialize missing values as
  # JSON null, not the string "N/A" — agent arithmetic on values must not
  # crash on a placeholder string (yf_fundamentals_mcp_server.py).
  "yfinance-null-missing"
  # Batch 5/F: waiting for a background subagent task is done by ending the
  # turn on its completion notification, never by sleep/poll loops
  # (subagent_coordination.md.j2).
  "subagent-no-sleep-poll"
  # R4/15: a delegating agent may not invent search/read caps for a subtask
  # ("最多 3 次检索、只读 4–5 篇") from a remembered quota failure; caps come
  # from the user's ask or a real quota error this run, quoted verbatim
  # (subagent_coordination.md.j2, battery-peers 3c9614a6 case).
  "subagent-no-self-quotas"
  # R4/21: a turn a schedule_wakeup fire started carries a line keeping the
  # reply in the thread user's language; the English wake block was pulling
  # final replies into English on Chinese threads (wording.py, 6288d100 case).
  "wake-reply-language"
  # Backlog A1a: direct upload storage safety — write-access re-verification
  # inside path_write_lock before final pull_direct, computer-scoped space
  # reservation under advisory lock, and explicit 413 when direct_available()
  # is false for files exceeding the relay cap.
  "direct-upload-safety"
  # Backlog A1d fix1: periodic 5-minute background reconciliation loop for
  # non-terminal transcription jobs mounted in FastAPI lifespan (setup.py).
  "transcriptions-reconcile"
  # Backlog 三-2 (2026-10-28): startup logs the effective in-process browser
  # concurrency (crawl value + which channel set it, PDF render cap) — a
  # named PDF_RENDER_CONCURRENCY constant, a source-resolving helper in
  # tool_settings.py, and one lifespan line in setup.py. Log-only.
  "concurrency-startup-log"
  # Two-tier sharing policy: internal/admin members may share threads with
  # organization (referenced workspace files allowed, session-verified on every
  # request with a file-serve-only grant for HTML preview) or public (text-only);
  # external members may create public text-only thread shares, cannot choose
  # organization or create public file share links, and may still stop existing
  # shares (share_links.py, threads/sharing.py, share_access.py, share_files.py,
  # public.py, share_audience.py, member_grants.py, frontend share controls).
  "external-share-guard"
  # P3: per-automation model selector in MoreOptions and explicit null clearing
  # on PATCH /api/v1/automations/{id}.
  "automation-model"
  # Backlog P6a: periodic 3-way browser memory attribution sampler started in
  # the server lifespan (src/server/app/setup.py, src/observability/browser_memory.py).
  "browser-memory-sampler"
  # P7/A6: plugin discovery, manifest, MCP config, and catalog JSON parsing/
  # formatting enforce raw byte, pre-parse string-aware bracket depth, post-
  # parse AST node count, and compact output budgets while isolating inline
  # mcpServers failures (discover.py, mcp.py, manifest.py, marketplace.py;
  # src/dalton/plugin_json_budget.py).
  "plugin-json-budget"
  # P8: wsfiles transfer runtime stamps current time when mtime_ns is None or 0
  # across relay, direct, and restore paths so uploaded/restored entries never
  # land at 1970 (wsfiles_transfer_runtime.py).
  "wsfiles-mtime"
  # Composer image-attachment thumbnails open the shared ImageLightbox for a
  # full-size preview, and the lightbox is a real dialog (focus trap + opener
  # restore) so an open preview cannot send the draft it covers
  # (FilePreviewCard in web/src/components/ui/chat-input.parts.tsx,
  # web/src/pages/ChatAgent/components/ImageLightbox.tsx).
  "composer-attachment-preview"
  # R1-1: a hand-off "completed" report waits for the dispatched analyst
  # thread to be quiescent (no live turn, no open background subagent, no
  # notification turn owed) before posting or offering as a steer
  # (report_back/handoff/executor.py, report_back/steer.py).
  "handoff-report-quiescence"
  # R1-2: the run-teardown tail drain deadline outlives a writer its own
  # run-level clock permits (max of SUBAGENT_TAIL_TIMEOUT and
  # workflow_timeout) instead of discarding the pinned session under live
  # deep workflows at a flat 30 minutes (runs/executor.py).
  "tail-drain-outlives-workflows"
  # <model> baseline block states the server-designated model and distinguishes
  # a resilience fallback on an individual call (envelope/baseline_model.md.j2).
  "model-designated-note"
  # R3a-1: 402 / balance-exhausted refusals and quota 429s whose reset
  # outlasts the backoff budget are not retried and bench the candidate for
  # the rest of the run (error_classification.py, model_resilience.py;
  # provider prose in src/dalton).
  "quota-exhaustion"
  # R3a-2: a Grep pattern that matches every line is refused before any route
  # runs; content collection is bounded at the sandbox wire and the in-memory
  # routes' line count, and the tool's rendered answer at 200k chars
  # (grep.py, files.py, langgraph_store.py, db_json_route.py, composite.py).
  "grep-content-cap"
  # R3a-4: a subagent's usage row reports its task run's own terminal state,
  # not a blanket completed (runs/subagent_usage.py).
  "subagent-usage-status"
  # R5-11 (48h review): the sync probes that enabled servers' wrapper modules
  # still exist in the workspace overlay before skipping the install, forces
  # one re-sync on a gap, warns when it stays missing, and a code run that
  # dies importing tools.<server> is told it is a data-channel outage, not
  # absent data (assets.py, ptc_sandbox.py, execution.py).
  "wrapper-gap-recovery"
  # R5-12 (48h review): the sandbox image installs ffmpeg, which ships the
  # ffprobe the ASR pipeline probes recording duration with
  # (Dockerfile.sandbox).
  "sandbox-ffprobe"
  # P6b: scrapling's browser/stealth tiers delegate to the dedicated crawl
  # service container (docker-compose.dalton.yml `crawler`,
  # src/dalton/crawl_service/) when crawler.browser_service_url is set — the
  # tier hook lives in scrapling_crawler.py (_fetch_via_crawl_service +
  # _tier2/_tier3), the key's getter in tool_settings.py. A service failure
  # fails the tier with no in-process fallback.
  "crawl-service"
  # Notify routing (2026-11): feishu:chat:* group targets, per-target labels,
  # and per-task target routes — bridge chat send via FeishuClient, dispatch
  # route intersection in evaluate_user_notify_eligibility, the /notify/test
  # endpoint, and the automation-list target selector
  # (modelPreferences.ts, AutomationList.tsx).
  "notify-routes"
  # LaneA fix (2026-11-02, thread 2f1387ec): a resume consults the run ledger
  # before trusting a live local writer — a worker_lost orphan is stopped and
  # the resume proceeds through the namespace lock — and the task report-back
  # pipeline rechecks its verdict before each POST so an already-delivered
  # result opens no turn (task_actions.py, report_back/subagent.py).
  "subagent-resume"
  # LaneC: a turn a user sent never ends silently — EmptyToolCallRetryMiddleware
  # also retries a final reply with no visible text (thinking-only/blank) and,
  # after retries stay empty, replaces it with an explicit failure notice;
  # notification/wake turns are exempt unless a user steer reached them, and
  # subagent runs and compaction calls always are
  # (middleware/tool/empty_call_retry.py, transcript/classify.py; 65c4641e case).
  "empty-turn-guard"
  # LaneA fix (2026-11-02, thread ada64139): company-level workflows launch
  # only in the target company's own workspace — a company with a workspace of
  # its own is refused with that workspace's name (switch or delegate from
  # Home, never a relative-path write), one without runs with a note in the
  # launch reply. Logic in src/dalton/workflows/company_routing.py; the seam
  # and the note ride _launch/_run_started_reply here.
  "company-routing"
  # 提示词第 3 批 P-1a（2026-11-02）：verdict 新增 payoff_assessment（论点没变
  # 但赔率变了）——validate 的 changed/reason 组合校验、price_move 推送按
  # payoff_assessment.changed=true 放行并改标题、完成契约的必填与推送稿要求。
  "payoff-assessment"
  # sync3 B5/D16①（上游 #655）：上游 release.py::_sources() 决定静态 prompt 的
  # 发布指纹（部署变化 → 旧线程下一轮 due/rebuild）。Dalton 的 data_map 经
  # loader.py 的 data-map 钩子渲染进 system.md.j2 / tool_guide.md.j2，其渲染
  # 输入（data_map 的 __init__/builder/health/sources.yaml）由此 hook 登记进
  # _sources()。ocb-* broker overlay 已在 OC-5 删除，不再是提示词来源。
  "prompt-release-sources"
  # sync3 B9（上游 #656 电脑 CLI token）的部署级开关
  # dalton.computer_cli_tokens.enabled（默认 false）的三道拦截：cli_tokens.keep()
  # 开头返回 False、CliTokenSweeper.start() 不启动循环且 sweep_once() 在
  # _prune_calls()/claim_due() 之前返回 0、get_principal 的 lac1 分支 401。
  "computer-cli-tokens-off"
  # sync3 B11（上游 #666 artifact 发布/评论）的部署级开关
  # dalton.artifact_publishing.enabled（代码默认 false，生产设 true）的七道
  # 拦截：publish 与 set keep_updated=True 403、bind 403、评论写接口 403、
  # 带 artifact_comment_ids 的发送 409（messaging 构造流式响应之前 + ptc_run
  # 进 CommentSendScope 之前各一道）、keep_updated_after_turn 直接返回、
  # agent 不注册 reply_to_comment。
  "artifact-publishing-off"
  # sync3 B11 带入的 0.6 回滚补丁：DALTON_WORKSPACE_FILE_GC_DISABLED=1 时
  # WorkspaceFileGCService.start() 不启动 sweep（回滚期间旧 GC 不得删掉
  # artifact_version_files 仍引用的对象）。
  "workspace-file-gc-kill"
  # sync3 B11 r4（审查修正）：legacy 首读不再无条件把 keep_updated 写回
  # TRUE——101 迁移已回填过，属主迁移后改成的 False 必须在首读后仍然成立。
  "legacy-keeps-owner-setting"
  # Team Memory toggle: per-workspace and Home user-level switch for conversation_search
  "team-memory-toggle"
  # Provenance batching: replay per-message accumulation and live per-frame flush
  # with single-copy merge (provenanceBatch.ts, replayHistory.ts,
  # processStreamEvent.ts, mainEventHandlers.ts, useChatMessages.ts, runtime.ts).
  "provenance-batch"
  # PW-1: permanent Chinese research judgment and writing rules component gated
  # by research_writing_enabled (default false, enabled in Dalton runtime).
  "research-writing"
  # OC-1 Phase 0 PR 0-1: scheduled data jobs layer foundation (lifespan loop in
  # src/server/app/setup.py and container Python dependencies in pyproject.toml).
  "data-jobs"
  # TEST-FLAKY-1: FilePanel Excel context test waits up to 5 s for the lazily
  # loaded range picker (FilePanel.excelContext.test.tsx).
  "test-flaky-1"
  # TEST-ISOLATION: unit tests keep langchain_openai off real sockets and the team
  # catalog lookup off the database (tests/unit/conftest.py, test_request_lock.py).
  "test-isolation"
  # UI-MODEL-1: the thread composer holds a picked model as pending until the
  # server confirms it, instead of following a stale row reread (useThreadModel.ts).
  "ui-model-pick"
  # Forked replies keep a unique bubble identifier throughout checkpoint loading.
  "fork-message-identifiers"
  # Chat composer large-file multipart uploads (<=200 MiB) stored under chat-uploads/
  # and materialized into sandbox work/uploads/ without inline base64 payloads.
  "chat-large-upload"
  # AU1 Batch 1: company system identity external auth refusal, automation scope
  # classification/backfill, scoped read-only listing, and modification history.
  "company-automations"
  # Nominal subscription token pricing: per-call notional_cost and notional_rates
  # in tracking/core.py and per-attempt per_call_usages in llms/api_call.py so
  # threshold-priced subscription models (e.g. Muse Ember 1.0) evaluate per
  # request while keeping cash and platform cost at zero.
  "notional-pricing"
  # P7: ThreadStatus stop cancels a subagent task on the web cancel path.
  "subagent-cancel"
  # P7: hide harness thinking markers from assistant text before display and replay.
  "thinking-leak"
  # S3 fix: default-off deployment switch for problem reporting & thumb-down forwarding.
  "problem-reports-off"
  # Host data-task Vault secret passthrough, manifest allowlist, plain env, and log scrubbing.
  "host-job-secrets"
  # Keep automation executions open until spawned background commands/subagents
  # and continuation turns finish (with 3h default hard cap) and propagate
  # automation identity to report-back continuation turns.
  "automation-continuation-identity"
  # Settings page reorganization into Personal + Team Management with tier guards
  # and Dalton card rewrites using upstream UI primitives.
  "settings-reorg"
  # Monitors (第 1 轮：平台): Dalton monitor layer over upstream artifacts,
  # admin-only bare publish gate, keep_updated turn hook, data_jobs post-run
  # hook, URL-credential CORS route, page bridge links/grant messages, nav/routes.
  "monitors"
  # AlphaEngine search cache: per-request caller identity across supervisor/bash
  # (mcp_client_runtime.py, supervisor_runtime/{protocol,daemon}.py, bash.py).
  "alphaengine-cache"
  # UI & copy unification outside Settings (Round 1): brand interpolation,
  # analyst-friendly copy, and Quiet Workspace primitives/tokens across ChatAgent,
  # Automations, Dashboard, CommandPalette, and Dalton components.
  "ui-unify"
  # Self-hosted Everflow documentation site (/help) and desktop download hiding.
  "help"
  # Self-service automation report_profile configuration (dalton_report_delivery)
  # and missing-config warnings / prompt guidance.
  "report-delivery"
  # Notification turns without an explicit model inherit the running automation
  # execution's model in messaging.py; automation executor turns persist their
  # actual model onto conversation_threads.llm_model on turn 0 when NULL and
  # thread_strategy == 'new' (skipping fallback turns).
  "automation-thread-model"
  # Codex client version comes from src/dalton/settings.py (newer than the manifest's)
  # so the ChatGPT subscription lists new models (GPT-6.2 needs >= 0.170.0).
  "codex-client-version"
  # Single-call resilience fallback attaches a request-only identity note so the
  # fallback model knows which model this call runs on and which designated model
  # in the frozen <model> baseline it stands in for (main agent and subagent).
  "model-fallback-identity"
  # Firecrawl budget: skip stealth re-escalation after auto, keep 402 credit-exhaustion notice,
  # and support multi-key primary/backup failover with Redis cooldown tracking.
  "firecrawl-budget"
  "chat-attachment-count"
  # Coverage units phase 1 (d041): soft-delete mutex against active unit bind.
  "coverage-units"
  # Automation turns (executor first turn and automation notification turns)
  # fall back to user fallback_models when the primary subscription is
  # unavailable, record the notice in execution result_excerpt/delivery, and
  # release pre-START claimed signals on synchronous executor failed settle.
  "automation-subscription-fallback"
  # Antigravity strict JSON compliance: coerce NaN/+Inf/-Inf via parse_constant
  # on ToolMessage JSON parse and recursively replace non-finite floats with None
  # across request payloads (antigravity/client.py).
  "antigravity-json-nan"
  # Company workspace deduplication before create (REST, manage_workspaces, web modal, CoS prompt).
  "workspace-dedup"
  # Agent-triggered current-thread model switch (switch_thread_model Dalton tool
  # and extracted switch_thread_model service shared with PATCH /threads/{id}).
  "agent-switch-model"
  # Preserve server-written dalton_historical_duplicate_of marker in
  # SERVER_OWNED_CONFIG_KEYS across whole-config replacements (workspace.py).
  "historical-duplicate-marker"
  # Channel phase 2 batch 1: record actual written bytes SHA-256 and verified
  # FileStamp for DM turn deliverables across Write/Edit, run finalization,
  # run_end SSE frame, and /messages/replay.
  "channel-deliverables"
  # Collapse Antigravity model variants into series + reasoning-effort pickers
  # across UI selectors while preserving suffixed model IDs on the wire.
  "antigravity-series"
  # SYNC10 (#831): deployment kill switch for the built-in browser — skips
  # browser_runtime / agent-browser wrapper uploads, browser-quality sync &
  # endpoint, browser_available, and default sandbox image agent-browser install.
  "browser-kill-switch"
  # Background-slot calls default to low reasoning effort (src/server/services/llm/config.py).
  "background-effort-low"
  # Bill completed upstream provider usage even when structured-output parsing fails or a later retry aborts (src/llms/api_call.py).
  "complete-parse-failure-billing"
  # Surface terminal/partial/retrying delivery outcomes on completed executions
  # in execution history, detail, CoS activity, ThreadStatus, and automation state files.
  "execution-delivery-status"
  # Execution history and automation detail last_execution computer-scope filter:
  # include executions when either the automation's workspace or the thread's
  # workspace belongs to computer_id (excluding Home), without duplicating rows.
  "history-computer-scope"
  # Per-automation reasoning_effort field (d042), shared write/snapshot/file paths,
  # executor/continuation/wakeup/fallback inheritance, and MoreOptions effort selector.
  "automation-effort"
  # Team model catalog (d051): versioned DB catalog overlay, turn effective_catalog_snapshot
  # persistence/backfill, catalog variant credential isolation & Fake-IP/HeldTransport egress
  # guard, outermost retire advisory lock ordering, and catalog revision headers.
  "team-model-catalog"
  # Prompt audit v2 & CoS audit v2 wording/copy fixes across upstream templates,
  # backend READMEs, tool descriptions, and langalpha-doc.
  "prompt-audit-text"
  # Chief of Staff settings tools: manage_workspaces update and CoS workspace management prompt guidance.
  "cos-settings-tools"
  # Standalone Core Batch 1a: unified profile resolution (everflow vs core) and
  # on-demand WebSearch registration when a search provider is available.
  "standalone-core"
  # Durable workflow_driver / workflow_driver_run_id markers in subagent_runs.replay_facts
  # and task_run_id on subagent conversation_usages rows so Dalton budget reconciliation
  # drops the conservative floor only when every child's usage is confirmed persisted.
  "budget"
  # Team personal Weixin multi-account: workspace file upload generation & gateway epoch
  # guard before writing to sandbox disk (src/server/app/workspace_files/crud.py).
  "weixin-multi-account"
  # Mobile web P0 fixes: standalone auth scroll, sheet/modal visual-viewport keyboard avoidance,
  # FilePanel touch gesture/z-index/row-menu fixes, InlineWidget mobile bar/fullscreen, and
  # BrowserViewer touch scroll + on-demand keyboard button.
  # Mobile web P1: compact top bar, bottom bar overflow, coarse-pointer Enter, phone More menu, publish/share/settings layouts.
  "mobile-web"
  # Channel sandbox link rewriting: preserve validated ?redirect= deep links across login in App.tsx.
  "channel-links"
  # SYNC13 S2 (#872): deployment kill switch for Drive — refuses enabling Drive
  # while Dalton colleague access or computer_cli_tokens is active (features.py,
  # setup.py), skips DriveTrashSweep, and answers 404 before auth/param validation
  # on drive.py and drive_mount.py when Drive is off.
  "drive-kill-switch"
  # Channel phase 2 batch 2: DM chart_layer snapshot rendering, cross-process pending/ready/failed
  # state persistence across _publish and command_runs.finalize/settle, stale pending cleanup, and
  # replay/run_end snapshot metadata exposure.
  "channel-chart-snapshot"
  # Channel phase 2 batch 2: web deep-link query params (?chart=&layer= and ?widget=) in ChatView.
  "channel-deep-links"
  # Research-host cutover Batch 3b: persistent maintenance admission gate coordinated by
  # PostgreSQL transaction advisory locks across messaging, automations, wakeups,
  # report-back, START before_commit, and subagent_runs.
  "maintenance-gate"
  # BY4 prod audit fix: clear ambient ProjectContext before relayed staging uploads so path
  # folding cannot redirect .wsfiles-relay-* into another workspace, and disable orphan sweep
  # in unlocked _restamp_dirs (src/server/services/persistence/restore.py).
  "by4-relay-staging-guard"
  # Sync plugin-local sec_issuer_map.json beside dalton_sec_mcp_server.py in core sandboxes
  # (manifest hashing, upload batch, and prune allowlist in src/harness/core/sandbox/assets.py).
  "sec-issuer-map"
  # Frontend fix bundle 4 (BU4): the Drive guidance an operator and a user read.
  # langalpha-doc drive.md names the administrator's deployment switch
  # (features.drive.enabled) before the user's own, since the first hides the
  # second while off; and the multipart-cleanup startup warning (setup.py)
  # names MinIO's stale_uploads_expiry beside the lifecycle rule MinIO lacks.
  "drive-guidance"
  # Frontend fix bundle 4 (BA4): closing the New workspace dialog puts focus back
  # on the control that opened it. The click handler hands the dialog its own
  # control (CreateWorkspaceHost.openDialog, AppSidebar, CommandPalette,
  # useLocalSources, WorkspaceGallery and its GalleryActions / GalleryEmptyState
  # prop types), and the dialog ranks that over its two guesses
  # (CreateWorkspaceModal): Safari leaves focus where a click found it, and Voice
  # Control, a virtual cursor and a script's click() give neither.
  "dialog-focus-return"
  # Frontend fix bundle 4 (AE2): a machine that finishes being prepared while
  # Settings is open is announced when its status frame arrives. Settings mounts
  # a page-level ComputersDialogHost with no status fan-out above it (ChatAgent
  # brings its own), and the list polls only a spec change, so the outcome waited
  # for the next list read. The host takes `statusFanout` for that
  # (ComputersDialogHost, Settings.tsx).
  "page-host-status-fanout"
  # BY4: stop-path temporary running-only sandbox attach for session-less workers,
  # plus skipped workspace count in stop result and logs (stop_backup.py, _lifecycle.py,
  # _machine_backup.py, ptc_sandbox.py).
  "stop-backup-attach"
  # BY4: protect .wsfiles-relay-* staging files against concurrent orphan sweeps and
  # ambient ProjectContext path folding (relay_staging_guard.py, restore.py, transfer.py).
  "relay-staging-race"
  # BY4: sandbox-side runtime staged-file flock claim/release in wsfiles_transfer_runtime.py
  # (standalone script copied into sandboxes; cannot import src.dalton).
  "by4-relay-guard"
  # AU1 Public share redaction: strict allow_files=false redaction, controlled media,
  # org-library/activity title & summary scrubbing, and unkeyed OSS loopback gate.
  "share-redaction"
  # HF2: surface-aware safety-refusal exhaustion notice delegated to
  # src/dalton/middleware/refusal_fallback.py (empty_call_retry.py).
  "refusal-handling"
  # workspace-file-storage (Batch 1)
  "company-system-blob-key"
  "backfill-readback-verify"
  "workspace-file-streaming"
  "workspace-file-write-mode"
  "workspace-file-exclusions"
  "workspace-file-download-ticket"
  "storage-private-bucket-urls"
  # Prod Audit 2 Batch 1 (§4): Redis write-timeout diagnostics (InstrumentedAsyncConnection,
  # per-worker client windows, dedicated PG advisory-lock leader sampler, and heavy_task tags).
  "redis-write-diag"
  # Prod Audit 2 Batch 3 (§5, pre-registered in Batch 1): unified deliverable-text contract
  # across checkpoint projection, SSE producer, and channel gateway.
  # Prod-audit-2 Batch 3 (§5 & §6): unified deliverable-text extraction, phase/close_out/continuation
  # propagation, thin retry/SSE control delegates (sse_control.py, near_empty_reply.py), thread output
  # answer/image parity, and web phase-aware collapsed projection.
  "deliverable-text"
  # Modeling v2 P0-a: thin upstream delegates in xlsx insert.py (preserve <calcPr>) and
  # recalc.py (pre-recalc donor cache restore + selective non-error LibreOffice writeback).
  "xlsx-preserve-calcpr"
  "xlsx-recalc-keep-cache"
  # Modeling v2 P0-b: Chief of Staff delegate_to_analyst appends latest user verbatim
  # request when omitted from question, and guides serial per-company modeling dispatch.
  "cos-verbatim-forward"
  # Modeling v2 P0-b: per-workspace exclusive modeling lock at RunWorkflow / WorkflowDriver
  # entry for company-model, earnings-deep-update (with model_path), and full-coverage.
  "modeling-lock"
  # Modeling v2 P0-b: deterministic host-side candidate disk probe (no LLM dispatch),
  # canonical child dispatch error classification, and pre-dispatch subagent quota fallback.
  "modeling-probe"
  "modeling-error-class"
  "subagent-quota-fallback"
  # Personal calendar & mail integrations Batch 1 (r1): START/HTTP/Fork purge gates,
  # FOR SHARE dual-generation writeback fences (replay, search, transcripts), closed-range
  # search guard & truncate/fork clipping, startup purge resume, and callback query redaction.
  "personal-integrations"
  # Deployment credentials Batch 1–4 (incl. Step 4g): setup_settings thin hooks,
  # vault invalidation sync, deployment secret redaction, and bundled plugin
  # deployment_blueprints parsing (core.py, plugins.py).
  "deployment-credentials"
  # Research data source external-readability access control: hide external-unreadable
  # research MCP servers/plugins/data_map rows for external accounts and expose the
  # admin Data Source Access Settings page.
  "research-source-access"
  # Production fix: defer and retry automation capacity failures (WriterGuardUnavailable,
  # quota burst 429, credit-gate 503) in Postgres via wait_reason='capacity_limit' up to 15m,
  # and reset conversation_threads.current_status on pre-START automation failure/exit.
  "automation-capacity-retry"
  # Model picker race small-fixes (R1-1, R1-2, Antigravity effort leakage, thread_model SSE,
  # switch_thread_model atomic effort clear, conditional CAS guards for background auto-saves,
  # mobile MarketView effort clear, queued-send live effort read, preferences cross-tab broadcast).
  "model-picker-races"
  # sync14b: user decisions — widget SSR off by default,
  # and ordinary Drive files retain long history instead of 7-day single-step undo.
  "widget-ssr-off"
  "drive-long-history"
  # Research-host Batch 4: record real dalton_sec / dalton_macro stdio tool call outcomes
  # (success, failure, timeout) across mcp_client_runtime, ProvenanceMiddleware, trace.py,
  # and command settle separately from data-map probes.
  "public-stdio-metrics"
  # Backend image rebuild speedup (lane 126 r7): classic-builder-compatible pnpm/uv/browser
  # layers without BuildKit cache mounts, optional DALTON_PYPI_MIRROR (empty by default =
  # upstream PyPI; when set, installs only hash-verified platform wheels from the mirror with
  # --require-hashes --only-binary :all: and finishes sdist/local editable packages from official
  # PyPI), bounded retries for browser downloads, and .dockerignore exclusions for var/ and
  # web/releases/.
  "backend-build-speed"
  # sync16: browser runtime lock files (#914/#915) are run-time state, kept out of git.
  "browser-runtime-lock"
  # Modeling v2 P1a: read-only workflow attachment injection (attachFiles),
  # zero-tool model reviewer compilation (tools: []), and dynamic cross-family
  # model selection based on the actual modeling subagent effective model.
  "workflow-attach-files"
  "toolless-reviewer"
  "subagent-cross-family-reviewer"
  # Backend drain mode (d066): Postgres-backed drain state read by AutomationScheduler
  # (skip claiming new executions and parked dispatches while draining) and auto-clearing
  # expired drain rows on FastAPI lifespan startup.
  "backend-drain"
  # Subagent actual model display: track last actually-executed model on subagent runs
  # (including pre-dispatch and mid-run fallback), pass through ledger/SSE/workflow frames,
  # and layer minimal hooks onto upstream #923 (useRunModelLook, RunModelPart, SubagentStatusBar,
  # delegatedWork/statusRows) plus DetailPanel and workflow child rows.
  "subagent-actual-model"
  # Lane 152: compile-only preflight line numbers and compact terminal workflow
  # run summaries.
  "workflow-script-preflight"
  "workflow-run-summary"
  # Lane 157: deterministic YAML nesting depth cap on the iterative event scan in
  # user_skills/validate.py so deep frontmatter fails uniformly across recursion limits.
  "frontmatter-depth"
  # Lane 166: keep SSH/local .wsfiles-* staging temp files under root .wsfiles- exclusion
  # prefix (_ssh_transport.py, local_runtime.py) and avoid extra BytesIO copy in Docker
  # _upload_tar (docker.py).
  "channel-attachment-streaming"
  # Lane 168: Automations page UX step 2 — pinned cross-scope Needs attention
  # (including delivery_failed and report/route warnings), delivery-failed dismiss,
  # collapsible Paused subgroup with unified header/group counts, search + running
  # filter, in-group Load more, company row status glyphs, and company-only view switcher.
  "automations-ux"
  # Lane 180: offload short event-loop-blocking sync I/O calls
  # (httpx.AsyncClient SSL/CA init in fmp_client.py, and Path.read_bytes in
  # assets.py, home_handback_transfer.py, transfer.py) via asyncio.to_thread.
  "event-loop-offload"
  # Lane 187 / 195: remote MCP gateway (CapabilityId.MCP_GATEWAY, default off) —
  # local PEM key warmup & sid grant liveness in oauth_resource.py, dmcp_ PAT
  # rejection before OSS local owner in api.py, /mcp + consent query scrubbing
  # in private_query.py, conditional OAuth 2.1 + /mcp mounting & lifespan in
  # setup.py, capability mirror in useCapabilities.ts, /oauth/mcp/consent route
  # in App.tsx, and grant/PAT management cards in IntegrationsPanel.tsx.
  "mcp-gateway"
  # Lane 192: move workspace sharing entry out of ChatView top bar into the
  # sidebar workspace options menu while keeping ThreadGallery unchanged.
  "workspace-share-entry"
  # Lane 201: Antigravity 503 No capacity available / UNAVAILABLE transient
  # backoff retry in place (no model fallback, pre-output only, <= ~60s total,
  # immediate stop on cancel/turn deadline, retry warning logs).
  "antigravity-capacity-retry"
  # Lane 239 (Modeling v2 P1b): ship official gridcraft-cli Linux binaries via
  # toolset_runtime tar_binary unit (units.json, units.py, converge.py).
  "sandbox-gridcraft"
  # Lane 245: member removal ledger access gates across upstream admission
  # (admit_caller before teams_door_open early return, get_user_id_any_state
  # service-token branch, and subsequent Step 1b/2/4 hooks).
  "member-removal"
  # Lane 249 / 252: admin-only company agent task management via Chief of Staff
  # (workspace.py same-connection _name_taken reuse, _commands.py _CARDS,
  # approvals.py snapshot freezing, checkpoint_handler.py explicit resume check,
  # toolApprovalCard.ts DALTON_NOTIFY_APPROVAL_TYPES).
  "company-tasks-cos"
  # Lane 270: expose confirming daily-bar previous_close_date on HK/CN yfinance
  # snapshots (yahoo.py, data_source.py) so HK/CN price-move triggers verify the
  # previous close belongs to the prior trading session.
  "non-us-prev-close-date"
  # Lane 272: record account-ban 403 / exhausted Antigravity capacity 503 and
  # send deduplicated ops alerts when ModelResilienceMiddleware gives up on a candidate.
  "credential-health"
  # Lane 282: substitute real DALTON_DISCORD_HISTORY_MCP_TOKEN into generated MCP
  # client headers (and remote config hash) only for authorized internal/automation owners;
  # unauthorized configs keep the placeholder and the token never enters sandbox env.
  "discord-history-token"
  # Lane 276: ignore unknown keys in bundled plugin extensions["ai.langalpha"]
  # ServerMeta with a debug log instead of rejecting the server during rolling deploys.
  "plugin-meta-tolerant"
  # sync17: ratcheted allowlists for Dalton's intentional layer crossings and
  # contract/catalog/prompt/bundle differences in upstream structural tests.
  "sync17-layers"
  "sync17-contract"
  # Lane 300: honor worksheet column widths (approx px = round(width * 7 + 5), min 16px,
  # default sheet width or 64px) and hidden columns in the web Excel preview viewer, with
  # fixed-layout ellipsis truncation and full text on hover/formula bar.
  "excel-preview-widths"
)

# P0 / P0-D hooks that must exist once P0 & P0-D are complete (--strict mode)
P0_REQUIRED_HOOKS=(
  "llm-overlay"
  "catalog-cache"
  "router"
  "budget-gate"
  "budget-admission"
  "settings-section"
  "query-keys"
  "pause-links"
  "mcp-call-timeout"
  "skills-registry"
  "provenance-declared"
  "provenance-type"
)

is_allowed() {
  local needle="$1"
  for id in "${ALLOWED_HOOKS[@]}"; do
    if [[ "$id" == "$needle" ]]; then
      return 0
    fi
  done
  return 1
}

# Compute upstream merge-base (P0F.2: always compare against upstream/main merge-base or fc0465aab)
if git rev-parse -q --verify MERGE_HEAD >/dev/null 2>&1; then
  MERGE_BASE="$(git merge-base MERGE_HEAD upstream/main 2>/dev/null || git rev-parse MERGE_HEAD)"
else
  MERGE_BASE="$(git merge-base HEAD upstream/main 2>/dev/null || git merge-base HEAD fc0465aab 2>/dev/null || echo 8e0dce94)"
fi
if [[ "$STRICT" -eq 1 ]]; then
  BASE_REF="$MERGE_BASE"
else
  BASE_REF="${DALTON_BASE_REF:-$MERGE_BASE}"
fi

PYTHON_CMD=(".venv/bin/python")
if [[ ! -x ".venv/bin/python" ]]; then
  PYTHON_CMD=("uv" "run" "--no-sync" "python")
fi

if [[ "$AUDIT" -eq 1 ]]; then
  "${PYTHON_CMD[@]}" - "$BASE_REF" <<'PY'
import pathlib, re, subprocess, sys

base_ref = sys.argv[1]
repo = pathlib.Path.cwd()
paths_file = repo / "scripts" / "dalton" / "dalton_paths.txt"
dalton_prefixes = [
    line.strip()
    for line in paths_file.read_text(encoding="utf-8").splitlines()
    if line.strip() and not line.strip().startswith("#")
]

# Exempt pure lock/locale/test-contract files that do not use inline DALTON-HOOK comments
AUDIT_EXEMPT_FILES = {
    # Generated by uv from pyproject.toml, whose Dalton dependency lines carry
    # DALTON-HOOK(data-jobs); a lock file takes no inline markers. Lock it with
    # uv 0.6.17 (`uvx --from "uv==0.6.17" uv lock`) so the upstream format
    # (revision 2, upload_time) is kept and the diff is only Dalton's packages.
    "uv.lock",
    # The fork replaces the whole README (marked once at its top, DALTON-HOOK(docs-readme)),
    # so every edit is Dalton's and a per-hunk marker would only be noise.
    "README.md",
    "tests/unit/mcp_servers/agent_docstring_lock.json",
    "tests/unit/mcp_servers/test_agent_contract.py",
    "tests/unit/mcp_servers/test_entrypoint_imports.py",
    "tests/unit/middleware/skills/test_shared_skill_layer.py",
    "web/src/components/nav/__tests__/useNavItems.test.tsx",
    "web/src/locales/en-US.json",
    "web/src/locales/zh-CN.json",
    # Same class as zh-CN.json: pure locale JSON, no inline markers possible.
    # Dalton's copy here is the "研究总监" wording for the CoS (B8).
    "web/src/locales/intros/zh-CN.json",
    # Pure locale JSON for Mac first-run copy (brand interpolation {{brand}});
    # same class as en-US.json / zh-CN.json.
    "web/src/locales/thisMacFirstRun/en-US.json",
    "web/src/locales/thisMacFirstRun/zh-CN.json",
    # B9 r2: asserts Dalton's OAuth routes win over the upstream {key}
    # wildcard by registration order (setup.py include order); a test file,
    # no inline markers.
    "tests/unit/server/app/test_oauth_route_precedence.py",
    # Generated by scripts/utils/export_market_data_tools.py from the hooked
    # price_data_mcp_server.py (extended_hours); JSON carries no inline markers.
    "mcp_servers/contract/market_data.tools.json",
    # Recorded render artifact; JSON carries no inline markers. Re-recorded
    # once in sync2 B11 for the extended-hours-quotes stamp spacing only,
    # after a full diff proved that was the sole delta (see the
    # DALTON-HOOK(extended-hours-quotes) note in test_provider_isolation.py).
    "tests/unit/llms/golden/thread_render.json",
    # sync2 B15: the request lock regenerated wholesale for Dalton (48 models),
    # per the regeneration contract in test_request_lock.py. JSON carries no
    # inline markers; every class of delta vs upstream is provenance-mapped in
    # .agy/sync2/request_lock_diff.md (all to registered Dalton hooks; no
    # unexplained diffs), and the UUID placeholders come from the
    # DALTON-HOOK(xai-oauth) normalization in the test module.
    "tests/unit/llms/request_lock.json",
    # sync12 (#863): upstream split deferred copy into locales/<ns>/{en-US,zh-CN}.json.
    # JSON carries no inline markers; Dalton keys and copy overrides live in these 10 namespaces.
    "web/src/locales/automation/en-US.json",
    "web/src/locales/automation/zh-CN.json",
    "web/src/packs/finance/locales/customDashboard/en-US.json",
    "web/src/packs/finance/locales/customDashboard/zh-CN.json",
    "web/src/packs/finance/locales/dashboard/en-US.json",
    "web/src/packs/finance/locales/dashboard/zh-CN.json",
    "web/src/locales/filePanel/en-US.json",
    "web/src/locales/filePanel/zh-CN.json",
    "web/src/packs/finance/locales/marketView/en-US.json",
    "web/src/packs/finance/locales/marketView/zh-CN.json",
    "web/src/locales/plugins/en-US.json",
    "web/src/locales/plugins/zh-CN.json",
    "web/src/locales/publish/en-US.json",
    "web/src/locales/publish/zh-CN.json",
    "web/src/locales/settings/en-US.json",
    "web/src/locales/settings/zh-CN.json",
    "web/src/locales/setup/en-US.json",
    "web/src/locales/setup/zh-CN.json",
    "web/src/locales/toolArtifact/en-US.json",
    "web/src/locales/toolArtifact/zh-CN.json",
    # Lane 239 (Modeling v2 P1b): pure JSON toolset table carrying the pinned
    # gridcraft-cli tar_binary unit (paired with DALTON-HOOK(sandbox-gridcraft)
    # in units.py and converge.py).
    "src/harness/core/sandbox/toolset_runtime/units.json",
    # Lane 260 (Deployment credentials Step 4g): pure JSON bundled plugin manifests
    # declaring deployment_blueprints (paired with DALTON-HOOK(deployment-credentials)
    # in src/harness/config/core.py and src/harness/config/plugins.py).
    "plugins/langalpha_market_data/plugin.json",
    "plugins/firecrawl/plugin.json",
}

def is_dalton_owned(rel: str) -> bool:
    for p in dalton_prefixes:
        if rel == p or rel.startswith(p):
            return True
    return False

out = subprocess.check_output(
    ["git", "diff", "--name-status", base_ref], text=True
).splitlines()

new_in_upstream = []
unhooked_edits = []
hooked_edits = []

for row in out:
    if not row.strip():
        continue
    parts = row.split("\t")
    status = parts[0]
    rel = parts[-1]
    if is_dalton_owned(rel) or rel in AUDIT_EXEMPT_FILES:
        continue
    if status.startswith("A"):
        new_in_upstream.append(rel)
        continue
    if status.startswith("M"):
        file_path = repo / rel
        if not file_path.exists():
            continue
        lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
        diff_text = subprocess.check_output(
            ["git", "diff", "-U0", base_ref, "--", rel], text=True
        )
        hunk_starts = []
        for dline in diff_text.splitlines():
            m = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", dline)
            if m:
                start = int(m.group(1))
                count = int(m.group(2) or "1")
                if count > 0:
                    hunk_starts.append((start, start + count - 1))
        file_unhooked = []
        for s, e in hunk_starts:
            win_s = max(1, s - 25)
            win_e = min(len(lines), e + 25)
            window = "\n".join(lines[win_s - 1 : win_e])
            if "DALTON-HOOK" not in window:
                file_unhooked.append(f"L{s}-L{e}")
        if file_unhooked:
            unhooked_edits.append((rel, file_unhooked))
        else:
            hooked_edits.append(rel)

print(f"=== DALTON HOOK AUDIT (base={base_ref[:10]}) ===")
print(f"NEW_IN_UPSTREAM_DIR ({len(new_in_upstream)}):")
for f in new_in_upstream:
    print(f"  NEW_IN_UPSTREAM_DIR: {f}")
print(f"UNHOOKED_EDIT ({len(unhooked_edits)}):")
for f, ranges in unhooked_edits:
    print(f"  UNHOOKED_EDIT: {f} ({', '.join(ranges)})")
print(f"HOOKED_EDIT ({len(hooked_edits)}):")
for f in hooked_edits:
    print(f"  HOOKED_EDIT: {f}")
if new_in_upstream or unhooked_edits:
    sys.exit(2)
PY
  AUDIT_RC=$?
  if [[ "$STRICT" -eq 0 ]]; then
    exit 0
  elif [[ "$AUDIT_RC" -ne 0 ]]; then
    echo "ERROR (--strict --audit): Found NEW_IN_UPSTREAM_DIR or UNHOOKED_EDIT" >&2
    exit 1
  fi
fi

# Find all DALTON-HOOK(<id>) or DALTON-HOOK: markers outside docs/dalton and scripts/dalton/check_hooks.sh
MATCHES="$(git grep -n "DALTON-HOOK(" -- ':!docs/dalton/**' ':!scripts/dalton/check_hooks.sh' || true)"

echo "=== Registered DALTON-HOOK occurrences ==="
if [[ -z "$MATCHES" ]]; then
  echo "(none yet)"
else
  echo "$MATCHES"
fi

ERRORS=0
FOUND_IDS=()

while IFS= read -r line; do
  [[ -z "$line" ]] && continue
  if [[ "$line" =~ DALTON-HOOK\(([a-z0-9-]+)\) ]]; then
    hook_id="${BASH_REMATCH[1]}"
    FOUND_IDS+=("$hook_id")
    if ! is_allowed "$hook_id"; then
      echo "ERROR: Unregistered DALTON-HOOK($hook_id) found: $line" >&2
      ERRORS=$((ERRORS + 1))
    fi
  else
    echo "ERROR: Malformed DALTON-HOOK marker (expected DALTON-HOOK(<id>)): $line" >&2
    ERRORS=$((ERRORS + 1))
  fi
done <<< "$MATCHES"

if [[ "$STRICT" -eq 1 ]]; then
  for req in "${P0_REQUIRED_HOOKS[@]}"; do
    found=0
    for f in "${FOUND_IDS[@]:-}"; do
      if [[ "$f" == "$req" ]]; then
        found=1
        break
      fi
    done
    if [[ "$found" -eq 0 ]]; then
      echo "ERROR (--strict): Required P0 hook DALTON-HOOK($req) is missing" >&2
      ERRORS=$((ERRORS + 1))
    fi
  done
fi

# Verify protected upstream config files are untouched vs base ref
if git rev-parse --verify "$BASE_REF" >/dev/null 2>&1; then
  UNTOUCHED_FILES=("src/llms/manifest/models.json" "src/llms/manifest/providers.json" "agent_config.yaml" "config.yaml")
  for uf in "${UNTOUCHED_FILES[@]}"; do
    if ! git diff --quiet "$BASE_REF" -- "$uf"; then
      echo "ERROR: Upstream file $uf was modified relative to $BASE_REF (must use overlay instead)" >&2
      ERRORS=$((ERRORS + 1))
    fi
  done

  # P0F.2 #3: Verify agent_docstring_lock.json is additive-only vs BASE_REF (except pinned sha256 hook keys) and only adds dalton_* keys
  if ! "${PYTHON_CMD[@]}" - "$BASE_REF" <<'PY'
import hashlib, json, subprocess, sys
base_ref = sys.argv[1]
base_json = json.loads(subprocess.check_output(["git", "show", f"{base_ref}:tests/unit/mcp_servers/agent_docstring_lock.json"], text=True))
cur_json = json.loads(open("tests/unit/mcp_servers/agent_docstring_lock.json", encoding="utf-8").read())
pinned_modified_sha256 = {
    "direct:get_daily_prices": "8ac5caef9f4daf0aaeba4243dd3523871fe4d1b5887004580b510a7d5c026098",
    "direct:get_quote": "3048022c2ebe1b63286a638dcfb09da38f4510fb24b3006b840c8a1a54ca93cd",
    # sync4 S4: upstream #694/#698 docstrings plus Dalton extended_hours
    "mcp:price_data:get_asset_data": "cf937d4670546aecb251949c1ce56bd1b7a284817d57558607fcdd36c5fd70dc",
    "mcp:price_data:get_stock_data": "21e82fce6d7fc091ec3beb45d9f6eb9cadd5a4be9f30f51e010e0e0722e30f83",
    # Prod-fix batch 2 (FMP 402): routes US statements to researchdata SEC
    # first and names the yfinance fallback source. sync4 S6: plus upstream
    # #715 fallback_from in Returns.
    "mcp:fundamentals:get_financial_statements": "ecbfe36be43cf746cca5061b49e2a4fbcb3752b86cdaac71fb40c2811e2122cc",
    # sync4 S4: upstream #694/#698 docstrings plus Dalton extended_hours
    "mcp:yf_price:get_multiple_stocks_history": "819253765db263f4e6cd7f78aa65a0d37f9d1cb6637f80baa00eed7dd9803288",
    "mcp:yf_price:get_stock_history": "969375a1cada68c0c684590a88b330e70b0b4cf55228be7d6ef8d3f6d0b40625",
}
errors = []
for k, expected_sha in pinned_modified_sha256.items():
    if k not in cur_json:
        errors.append(f"Missing pinned key {k} from agent_docstring_lock.json")
    else:
        cur_sha = hashlib.sha256(
            json.dumps(cur_json[k], sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        if cur_sha != expected_sha:
            errors.append(
                f"Pinned key {k} in agent_docstring_lock.json has sha256={cur_sha}, "
                f"expected {expected_sha}"
            )
for k, v in base_json.items():
    if k in pinned_modified_sha256:
        continue
    if k not in cur_json:
        errors.append(f"Removed upstream key {k} from agent_docstring_lock.json")
    elif cur_json[k] != v:
        errors.append(f"Modified upstream key {k} in agent_docstring_lock.json")
for k in cur_json:
    if k not in base_json and not (k.startswith("dalton_") or k.startswith("mcp:dalton_")):
        errors.append(f"Added non-dalton key {k} to agent_docstring_lock.json")
if errors:
    for e in errors:
        print("ERROR:", e, file=sys.stderr)
    sys.exit(1)
PY
  then
    ERRORS=$((ERRORS + 1))
  fi
fi

if [[ "$ERRORS" -gt 0 ]]; then
  echo "FAILED: $ERRORS hook check error(s)." >&2
  exit 1
fi

echo "OK: DALTON-HOOK check passed."
