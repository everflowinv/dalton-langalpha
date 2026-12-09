# Everflow 生产财报日历切流手册（`legacy_gws` → `official_mcp`）

本手册把 [OPERATIONS.md](../../../../docs/dalton/OPERATIONS.md) §8 的切流、回退和断开后清理整理成可以逐步照做的清单。设计见 [google-workspace-official.md](../../../../docs/dalton/features/google-workspace-official.md)。最晚切流日 **2027-01-15**；财报 `legacy_gws` 分支在 **2027-01-31** 前下线。

每一步按「做什么 → 命令 → 看到什么算通过」写。命令都在生产 checkout 根目录执行。探针脚本 `scripts/dalton/ops/gws_migration_probe.py` 的 `prod-readonly-check` 和 `drain` 不增删任何日程，可以随时重复跑；`prod-readonly-check` 走正常的 OAuth 刷新路径，可能更新属主连接的状态和令牌（例如 Google 返回 `invalid_grant` 时把连接置为 `needs_reauth`）。它输出里的 `"readonly": true` 表示不增删日程；OAuth 刷新仍可能更新令牌与连接状态。

**切流前置条件**：OPERATIONS.md §8.2 的阶段 A（隔离测试栈断开与人工清理演练）和阶段 B3（隔离测试栈官方通道技能自检与受控干跑）已经做完并通过，阶段 B2（写入往返签核，命令、通过标准与残留样本处理见 OPERATIONS.md §8.2 阶段 B2）已通过。三项都通过后再按本手册切流。

## 0. 通用准备

1. **加载环境变量**（每个新终端执行一次；探针从这些变量读取属主、自动化 ID、数据库和研究桥地址）：

   ```bash
   set -a && source .env && set +a
   PG_CONTAINER="${WAIT_BACKEND_IDLE_POSTGRES_CONTAINER:-dalton-langalpha-postgres-1}"
   ```

   - 通过：`echo "${DALTON_TRACKER_CALENDAR_OWNER_ID:+owner_set} ${DALTON_TRACKER_CALENDAR_AUTOMATION_ID:+automation_set}"` 输出 `owner_set automation_set`。
2. **确认哪个宿主进程在服务财报日历**：研究桥（`:8960`，`~/.config/dalton/researchdata-bridge.env`，LaunchAgent `com.dalton.researchdata-bridge`）或研究宿主（`:8951`，`~/.config/dalton/research-host.env`，LaunchAgent `com.dalton.research-host`）。两份文件都可能写有 `DALTON_GCAL_BACKEND`。

   ```bash
   grep -H '^DALTON_GCAL_BACKEND=' ~/.config/dalton/research-host.env ~/.config/dalton/researchdata-bridge.env
   ```

   - 通过：记下每个出现该变量的文件；第 3 节切换和第 5 节回退时这些文件一起改。探针输出的 `bridge_gcal_backend` 是宿主侧的最终判据。

## 1. 预演：切流用到的每个命令先跑一遍

切流前一天在正常运行状态下（生产仍为 `legacy_gws`）逐条执行。这一节不增删日程。

1. **探针（官方通道 + 回退通道健康）**

   ```bash
   .venv/bin/python scripts/dalton/ops/gws_migration_probe.py prod-readonly-check \
     --require-write --check-legacy-health
   ```

   - 通过：退出码 `0`；`ok: true`；`connection_status: "connected"`；`bridge_gcal_backend: "legacy_gws"`；`checks` 里 `bridge_precheck`、`owner_read_scope`、`health_check`、`list_events_400d_est_edt`、`owner_write_authorized`、`legacy_gws_health_check` 都是 `passed`。记下输出里的 `auth_epoch`（当前授权代次）。
   - 退出码 `1`：看失败那一项的 `reason`，按提示处理后重跑。`owner_connection` 失败或 `connection_status` 不是 `connected` 时按第 4 节处理。
2. **排空命令（立即返回当前在途数）**

   ```bash
   .venv/bin/python scripts/dalton/ops/gws_migration_probe.py drain \
     --target calendar --wait-seconds 0
   ```

   - 通过：输出 `command: "drain"`、`target: "calendar"` 和 `running_count`。周扫没在跑时退出码 `0`、`drained: true`；周扫正在跑时退出码 `2`、`drained: false`，预演里两种都算通过。命令以 Python 异常退出时，先修好数据库连接配置再继续。
3. **回退自检命令**

   ```bash
   .venv/bin/python scripts/dalton/ops/gws_migration_probe.py prod-readonly-check --legacy-only
   ```

   - 通过：退出码 `0`；`ok: true`；`bridge_gcal_backend: "legacy_gws"`；`legacy_gws_health_check.ok: true`。
4. **财报工作区技能自检（在财报工作区所在电脑上执行）**

   ```bash
   python3 .agents/skills/dalton-richard-earnings/scripts/richard_earnings.py \
     --workspace-dir <工作区根目录> --json self-test --expect-backend legacy_gws
   ```

   - 通过：`ok: true`、`calendar_only: true`、`calendar_ok: true`、`backend: "legacy_gws"`、`backend_matched: true`。
5. **后端容器当前生效值**

   ```bash
   docker exec dalton-langalpha-backend-1 printenv DALTON_GCAL_BACKEND
   ```

   - 通过：输出 `legacy_gws`。

## 2. 确认旧路径周扫已结案

切流放在两次周六周扫之间。切换前确认旧路径最近一次周六计划的周扫已经结案、没有在途任务。

1. **暂停周扫**：管理员在网页「自动化」面板暂停财报周扫自动化（`DALTON_TRACKER_CALENDAR_AUTOMATION_ID` 指向的那条）。网页不可用时按 OPERATIONS.md §8.3 第 1 步，先读 `config_version`，再带 `expected_config_version` 调 `POST /api/v1/automations/<自动化 ID>/pause`。
   - 通过：接口返回 `status: "paused"`，以接口为准。暂停时仍有 pending / running 执行的，面板先显示「运行中」，排空结束后才显示「已暂停」。
2. **取最近一次周六计划的执行**（按自动化自己的时区取周六、整点计划时刻，手动补跑不会混进来）：

   ```bash
   docker exec "${PG_CONTAINER}" psql -U postgres -d postgres -c "
   SELECT e.automation_execution_id, e.status, e.scheduled_at, e.started_at, e.completed_at,
          (e.scheduled_at AT TIME ZONE a.timezone)::date AS local_date,
          (e.scheduled_at AT TIME ZONE 'America/New_York')::date AS et_date,
          left(e.error_message, 120) AS error
   FROM automation_executions e
   JOIN automations a ON a.automation_id = e.automation_id
   WHERE e.automation_id = '${DALTON_TRACKER_CALENDAR_AUTOMATION_ID}'::uuid
     AND EXTRACT(DOW FROM e.scheduled_at AT TIME ZONE a.timezone) = 6
     AND EXTRACT(MINUTE FROM e.scheduled_at AT TIME ZONE a.timezone) = 0
     AND EXTRACT(SECOND FROM e.scheduled_at AT TIME ZONE a.timezone) = 0
   ORDER BY e.scheduled_at DESC
   LIMIT 1;"
   ```

   - 通过：这一行是最近一个周六，`status` 为 `completed` 或 `skipped`（两者都算已结案）。`failed` / `timeout` 时先查清原因，修好后再继续；`pending` / `waiting` / `running` 时先做第 4 步排空，排空后回到本步重查。
3. **核对这次执行的产物**（`status = 'completed'` 时做；在财报工作区）：打开 `<工作区根目录>/state/richard-earnings/scans/<上一步的 et_date>/apply.json`。

   - 通过：文件存在，`ok: true`，`errors` 为空数组。`ok: false` 或 `errors` 非空时，按里面的错误先处理（必要时恢复周扫补跑一次、等它结案、再暂停），再继续。
4. **排空在途执行**：

   ```bash
   .venv/bin/python scripts/dalton/ops/gws_migration_probe.py drain \
     --target calendar --wait-seconds 600
   ```

   - 通过：退出码 `0`，`drained: true`，`automation_executions_idle` 为 `passed`（pending/waiting/running 合计 0）。
   - 退出码 `2`：仍有未结案的执行。保持暂停，等它结案后重跑本命令。退出码 `1` 或 Python 异常：配置或数据库读不到，修好后重跑。
   - 排空成功后回到第 2、3 步，重新查那一轮周六执行的最终状态和对应 apply.json，两步都通过才进入第 3 节。在途数归零只说明没有执行在跑，不说明那一轮成功。

## 3. 切流

第 2 节全部通过（排空后已回到第 2、3 步复查）才进入本节。

1. **改后端变量并重建后端**：仓库 `.env` 里设 `DALTON_GCAL_BACKEND=official_mcp`，然后：

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.dalton.yml up -d --no-deps --force-recreate backend
   curl -fsS http://127.0.0.1:8000/health
   docker exec dalton-langalpha-backend-1 printenv DALTON_GCAL_BACKEND
   ```

   - 通过：`/health` 返回成功，`printenv` 输出 `official_mcp`。
2. **改宿主变量并重启宿主进程**：在第 0 节第 2 步记下的每个文件里设 `DALTON_GCAL_BACKEND=official_mcp`，重启对应进程：

   ```bash
   launchctl kickstart -k "gui/$(id -u)/com.dalton.researchdata-bridge"
   launchctl kickstart -k "gui/$(id -u)/com.dalton.research-host"   # 仅当 research-host.env 写有该变量
   bash scripts/dalton/check_bridge.sh
   ```

   - 通过：`check_bridge.sh` 退出码 `0`。
3. **探针核验官方通道**：

   ```bash
   .venv/bin/python scripts/dalton/ops/gws_migration_probe.py prod-readonly-check --require-write
   ```

   - 通过：退出码 `0`、`ok: true`、`bridge_gcal_backend: "official_mcp"`、`connection_status: "connected"`。`bridge_gcal_backend` 仍是 `legacy_gws` 时，回到第 2 步检查改的文件和重启的进程。
4. **技能自检走官方通道**（财报工作区）：

   ```bash
   python3 .agents/skills/dalton-richard-earnings/scripts/richard_earnings.py \
     --workspace-dir <工作区根目录> --json self-test --expect-backend official_mcp
   ```

   - 通过：`ok: true`、`calendar_ok: true`、`backend: "official_mcp"`、`backend_matched: true`。第 3、4 步任一未通过，保持暂停并执行第 5 节回退。
5. **恢复周扫，盯切流后第一次周六正常运行**：生产上不另做受控干跑（干跑必须在目标自动化同一次运行里执行，手动触发会走完整写入流程）。管理员在「自动化」面板点「恢复」；网页不可用时按 OPERATIONS.md §8.3 第 1 步的写法（把 `/pause` 换成 `/resume`），先读最新 `config_version`，再带 `expected_config_version` 调 `POST /api/v1/automations/<自动化 ID>/resume`。

   - 恢复后的通过：面板显示「已排期」（接口返回 `status: "active"`）。
   - 下一个周六运行时，面板显示「运行中」；结束后用第 2 节第 2 步的查询和第 3 步的 apply.json 核对。
   - 通过：该次执行 `status = 'completed'`，apply.json 为 `ok: true` 且 `errors` 为空；后端日志里没有 `elicitation_required`、`tracker_calendar_write_scope_missing`、`needs_reauth`、`not_authorized`。
   - 任一项不符：立即暂停周扫，执行第 5 节回退。
6. **观察期**：按 OPERATIONS.md §8.4 观察 14 天，至少覆盖两次周六实跑。每个周六后重复第 5 步的核对。

## 4. Google 撤权的两条路径

两条路径的顺序都是：**先暂停并排空 → 再清理 → 后重新连接**。暂停和排空用第 2 节第 1、4 步。

### 4.1 授权用户在 Google 账号里撤权（本系统侧未断开）

- **现象**：下次刷新令牌时 Google 返回 `invalid_grant`，连接状态变成 `needs_reauth`（设置页显示「需重新授权」），个人对话保留，清理账本不新增记录。周扫失败卡片写着「……财报日期周扫失败：日历自检没有通过」（原文见技能说明的「失败文案」）。
- **确认命令**：

  ```bash
  .venv/bin/python scripts/dalton/ops/gws_migration_probe.py prod-readonly-check --require-write
  ```

  - 判定：退出码 `1`；`connection_status: "needs_reauth"`；`health_check` 为 `failed`，`reason` 写明「属主连接状态为 needs_reauth……请属主在设置页重新连接后重跑」。探针在检查失败后重新读取连接状态，这次运行里刚被置为 `needs_reauth` 的也会如实显示。
- **处理**：这条路径不新增账本，没有待清理的旧日程。
  1. 授权用户在「设置 → 个人设置 → 消息与渠道 → 个人日历与邮箱连接（Google 日历）」点「重新授权」，勾选「额外授予财报日历写入权限」，确认「专用财报子日历 ID」仍是生产子日历（不是就重新填并保存）。
  2. 重跑上面的确认命令。通过：退出码 `0`、`connection_status: "connected"`。记下输出里的 `auth_epoch`。
  3. 跑第 3 节第 4 步的技能自检，通过后恢复周扫。
- 授权用户决定不再使用时，在同一页面点「断开」，之后按 4.2 处理。

### 4.2 在本系统断开（默认同时在 Google 远端撤权）

- **现象**：授权用户点「断开并在 Google 撤销授权（推荐）」后，连接行被删除，个人对话按规则清理；清理账本 `dalton_integration_purge_ledger` 新增一行，`tracker_reconcile_needed = TRUE`，并记下断开时绑定的子日历。远端撤权异步进行：`remote_revoke_status` 从 `pending` 变为 `succeeded`，失败时为 `failed_retryable` 并自动重试。子日历上的财报日程和工作区里的事件引用保持原样，等人工清理（4.3）。
- **确认命令**：

  ```bash
  .venv/bin/python scripts/dalton/ops/gws_migration_probe.py prod-readonly-check
  docker exec "${PG_CONTAINER}" psql -U postgres -d postgres -c "
  SELECT purge_id, trigger_reason, auth_epoch_upto, local_purge_status,
         remote_revoke_status, tracker_reconcile_needed, disconnected_at
  FROM dalton_integration_purge_ledger
  WHERE user_id = '${DALTON_TRACKER_CALENDAR_OWNER_ID}'
    AND provider = 'google' AND (service IS NULL OR service = 'calendar')
  ORDER BY disconnected_at DESC LIMIT 5;"
  ```

  - 判定：探针 `owner_connection` 为 `failed`（提示连接行已删除）；属主的最新一行 `local_purge_status = 'completed'`、`tracker_reconcile_needed = t`。
- **远端撤权没成功时**：`remote_revoke_status = 'failed_retryable'` 会自动重试；授权用户也可以在同一设置页的待处理记录上点「重试远端撤销」。通过：该行变为 `succeeded`（换号或重新授权后变为 `superseded` 也算结束）。
- **处理**：保持周扫暂停，先按 4.3 清理旧日程，清理完成后再由授权用户重新连接、授写入权限、绑定子日历，跑第 3 节第 3、4 步，通过后恢复周扫。

### 4.3 清理旧日程：只删旧代次期间由本系统创建的事件

日历事件本身不带授权代次，周扫还会认领日历上已有的同名日程并沿用其 ID。所以删除候选只取「能证明在这笔账本那一代期间由本系统新建」的事件；证据不足的一律保留，记入待人工确认清单。

1. **确定这一代的时间窗和子日历**：

   ```bash
   docker exec "${PG_CONTAINER}" psql -U postgres -d postgres -c "
   SELECT purge_id, oauth_client_id, provider_account_id, auth_epoch_upto, disconnected_at,
          purged_max_turn_by_thread->'_tracker_context'->>'tracker_calendar_id' AS tracker_calendar_id
   FROM dalton_integration_purge_ledger
   WHERE user_id = '${DALTON_TRACKER_CALENDAR_OWNER_ID}'
     AND provider = 'google' AND (service IS NULL OR service = 'calendar')
   ORDER BY disconnected_at;"
   docker exec "${PG_CONTAINER}" psql -U postgres -d postgres -c "
   SELECT status, auth_epoch, authorized_at, preferences->>'tracker_calendar_id' AS tracker_calendar_id
   FROM dalton_user_integrations
   WHERE user_id = '${DALTON_TRACKER_CALENDAR_OWNER_ID}' AND provider = 'google' AND service = 'calendar';"
   ```

   - 这笔账本的时间窗：
     - 结束 = 这笔的 `disconnected_at`。
     - 开始 = 以下最晚的一个：生产切到 `official_mcp` 的日期；同一属主上一笔账本的 `disconnected_at`。切流前的日程由旧路径 `legacy_gws` 写入，不属于任何授权代次，不在本次清理范围。
   - 子日历 = 这笔的 `tracker_calendar_id`。为空且没有别的可核实记录时，这笔先不处理，保留待办。
   - 当前连接（第二条查询）：有返回行时，说明已经重新连接，新一代从它的 `authorized_at` 开始，其后写入的事件全部保留。
   - 通过：得到一个明确的时间窗和子日历。
2. **列出删除候选**（财报工作区）。逐个事件 ID 同时满足以下各条才进入候选：
   - 出现在时间窗内某个 `scans/<美东日期>/apply.json` 的 `applied[].event_id` 里，且该 apply.json 的 `ok` 为 `true`；
   - 没有出现在时间窗开始之前任何 apply.json 的 `event_id` 或 `old_event_id` 里（出现过说明是沿用的旧日程）；
   - 没有出现在任何 apply.json 的 `old_event_id` 里（被替换或沿用的记录来源不清）；
   - 没有出现在当前 `<工作区根目录>/state/richard-earnings/watchlist.json` 的 `calendar_event_id` 或 `pending_delete_event_ids` 里。

   不满足的 ID 进入「待人工确认」清单，本轮全部保留。已知由 `ok: false` 运行新建的事件 ID（出现在某个 `ok: false` 的 apply.json 里）一律进「待人工确认」，后续成功的 apply.json 里再出现同一 ID 也保留。
   - 通过：得到「删除候选」和「待人工确认」两份清单。
3. **在 Google 日历网页上逐条核对并删除候选**：打开第 1 步确定的子日历，候选里同时满足以下两条的才删：标题形如 `<名称> (<代码>) Earnings — ...`；描述含受管标记（`Created by Dalton earnings tracker`、`Scanned ` 或 `扫描日期：`）。对不上的移入「待人工确认」。普通个人日程全部保留。
   - 通过：登记一份「已核对并删除」的事件 ID 列表。
4. **移除工作区里对应的引用**：先备份时间窗内用到的 apply.json，再只删掉第 3 步列表里的事件 ID 引用，股票名单和其他引用保持原样。若工作区已同步至数据库 `workspace_files`，同步更新对应文件快照。
   - 通过：`grep` 第 3 步列表里的每个 ID，在时间窗内的 `<工作区根目录>/state/richard-earnings/scans/*/apply.json` 里都查不到。
5. **按单笔结案**（影响行数不是 1 时整个事务回滚）：

   ```bash
   docker exec -i "${PG_CONTAINER}" psql -U postgres -d postgres -v ON_ERROR_STOP=1 <<'SQL'
   BEGIN;
   DO $$
   DECLARE n integer;
   BEGIN
     UPDATE dalton_integration_purge_ledger
     SET tracker_reconcile_needed = FALSE
     WHERE purge_id = '<目标 purge_id>'::uuid
       AND user_id = '<属主 user_id>'
       AND tracker_reconcile_needed IS TRUE;
     GET DIAGNOSTICS n = ROW_COUNT;
     IF n <> 1 THEN
       RAISE EXCEPTION 'expected 1 row, got %', n;
     END IF;
   END $$;
   COMMIT;
   SQL
   ```

   - 通过：输出 `DO` 和 `COMMIT`。输出 `ERROR: expected 1 row` 时事务已回滚，核对 `purge_id` 和属主后重试。
6. **重新连接并恢复**：按 4.2「处理」的后半段执行。「待人工确认」清单交给授权用户逐条确认。

## 5. 回退（`official_mcp` → `legacy_gws`）

观察期内第 3 节第 5 步的核对不符、或第 3 节第 3/4 步不通过时回退。回退按「先宿主、后后端」的顺序。

1. **暂停并排空**：同第 2 节第 1、4 步。通过：`drain` 退出码 `0`。
2. **宿主切回**：第 0 节第 2 步记下的文件里设 `DALTON_GCAL_BACKEND=legacy_gws`，然后：

   ```bash
   launchctl kickstart -k "gui/$(id -u)/com.dalton.researchdata-bridge"
   launchctl kickstart -k "gui/$(id -u)/com.dalton.research-host"   # 仅当 research-host.env 写有该变量
   bash scripts/dalton/check_bridge.sh
   ```

   - 通过：`check_bridge.sh` 退出码 `0`。
3. **后端切回**：仓库 `.env` 里设 `DALTON_GCAL_BACKEND=legacy_gws`，然后：

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.dalton.yml up -d --no-deps --force-recreate backend
   curl -fsS http://127.0.0.1:8000/health
   docker exec dalton-langalpha-backend-1 printenv DALTON_GCAL_BACKEND
   ```

   - 通过：`/health` 返回成功，`printenv` 输出 `legacy_gws`。
4. **回退自检**：

   ```bash
   .venv/bin/python scripts/dalton/ops/gws_migration_probe.py prod-readonly-check --legacy-only
   python3 .agents/skills/dalton-richard-earnings/scripts/richard_earnings.py \
     --workspace-dir <工作区根目录> --json self-test --expect-backend legacy_gws
   ```

   - 通过：两条都退出码 `0`；探针输出 `bridge_gcal_backend: "legacy_gws"`；自检输出 `calendar_ok: true`、`backend: "legacy_gws"`、`backend_matched: true`。
5. **恢复周扫**：管理员在「自动化」面板点「恢复」；网页不可用时调 `POST /api/v1/automations/<自动化 ID>/resume`（带最新 `expected_config_version`，写法同 OPERATIONS.md §8.3 第 1 步，把 `/pause` 换成 `/resume`）。通过：面板显示「已排期」，下个周六的执行为 `completed`（用第 2 节第 2、3 步核对）。
6. **记录时间线**：`legacy_gws` 最晚保留到 **2027-01-24**（预案 A 兜底）和 **2027-01-31**（下线截止）。回退后按 OPERATIONS.md §8.2 第 5 项决定预案 A。

## 需要补

- 按授权代次列出子日历上受管日程的只读命令。现在 §4.3 第 2、3 步靠工作区记录加 Google 日历网页人工核对。
- `drain` 只报告在途数，不报告最近一次周扫的结局。现在 §2 第 2 步用 SQL 补上。
