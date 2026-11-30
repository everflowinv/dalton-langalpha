# Everflow 生产第 4 批研究连接器停机手动切换、一级回滚与转发退出手册

本手册面向生产值班负责人，指导在维护时段内完成 Everflow 宿主机第 4 批研究连接器的停机手动切换，将 AlphaEngine 写入权与第 4 批连接器（`dalton_alphaengine`、`dalton_office`、`dalton_estimates`、`dalton_cnhk`、`dalton_market_regime`、`dalton_community`）迁移至独立研究宿主服务 `com.dalton.research-host`（监听 `127.0.0.1:8951`），同时将旧研究数据桥 `com.dalton.researchdata-bridge`（监听 `127.0.0.1:8960`）切入 `forward_migrated` 观察态（保留 `discord-history` 本地服务、18 条已迁移路由转发以及两条管理入库转发），并在连续 14 个自然日观察达标后执行 `discord_only` 转发退出。异常或中断时通过固定恢复目录中的一级回滚脚本退回第 3b 批稳态（`b3b_steady`）。

---

## 第 0 章：术语、状态表与前置条件可执行核对清单

### 0.1 术语说明

- **LaunchAgent（macOS 用户级守护进程配置）**：由系统 `launchd`（macOS 后台服务管理器）托管的宿主机后台服务，配置文件为 **plist**（属性列表配置文件），位于 `~/Library/LaunchAgents/`。
- **bootout / bootstrap（卸载 / 加载服务）**：`launchctl`（`launchd` 命令行管理工具）用于停止卸载服务与重新加载启动服务的子命令。
- **Docker Compose（容器编排工具）**：用于管理后端 `backend` 与网关 `edge` 等容器生命周期的命令行工具；编排文件列表由 `preflight.py compose-args` 统一解析。
- **MCP（Model Context Protocol，模型上下文协议）**：沙箱与宿主机研究服务之间调用检索工具的标准通信协议，请求采用 **JSON-RPC**（基于 JSON 的远程过程调用协议）。
- **OAuth（开放授权协议）**：Guidepoint 上游接口使用的访问令牌与刷新令牌认证机制；**TTL**（Time To Live，剩余有效时长）指访问令牌距过期的剩余秒数。
- **WAL（Write-Ahead Logging，预写式日志）**：**SQLite**（嵌入式关系型数据库）的并发日志模式，由 `.sqlite3`、`.sqlite3-wal` 与 `.sqlite3-shm` 组成；切换交接前需通过 `PRAGMA wal_checkpoint(TRUNCATE)` 将日志合并落盘并确认 `busy == 0`。
- **SHA-256（256 位安全散列算法摘要）**：快照、恢复清单与定时任务双字段迁移存档中用于逐项校验完整性的 64 位十六进制指纹。
- **UTC（协调世界时）**：每日用量账本与快照时间戳采用的标准时区；纽约时间冬令时为 **EST**（Eastern Standard Time，UTC-5），夏令时为 **EDT**（Eastern Daylight Time，UTC-4）。
- **CSV（Comma-Separated Values，逗号分隔值文本）**：周频宿主任务生成的结构化表格数据文件格式。
- **UUID（通用唯一识别码）**：工作区与定时任务在数据库中的唯一标识。
- **dry-run（只读演练模式）**：仅执行校验并打印计划步骤，保持磁盘文件与运行服务原样。
- **SQL（Structured Query Language，结构化查询语言）**：用于只读查询生产 **PostgreSQL**（关系型数据库）排程与执行记录的查询语言。
- **准入闸门**：位于仓库 `var/dalton/maintenance-admission.json` 的持久化维护状态文件；落闸后后端对新发起对话、自动化与知识入库统一返回 **HTTP**（超文本传输协议）`503`。

### 0.2 切流三态与服务归属表

仓库根 `.env` 中的 `DALTON_BATCH4_CONNECTORS_ENABLED` 与 `DALTON_BRIDGE_MCP_MODE` 共同决定后端、`:8951` 与 `:8960` 的一致行为：

| 状态名 | `DALTON_BATCH4_CONNECTORS_ENABLED` | `DALTON_BRIDGE_MCP_MODE` | `:8951` 职责 | `:8960` 职责 |
|---|---|---|---|---|
| `b3b_steady`（切换前 / 回滚落点） | `false` | `full` | 持 `.guidepoint.owner.lock` 服务第 3b 批连接器；AlphaEngine 处于待命态 | 持 `.alphaengine.owner.lock` 服务第 4 批路由与 `discord-history`，转发第 3b 批 7 个 `/mcp` 路由及两条入库口 |
| `b4_forwarding`（切换当晚与 14 天观察期） | `true` | `forward_migrated` | 双持 Guidepoint 与 AlphaEngine 排他锁，服务全部宿主机连接器与 `gcal` 内部回调 | 释放 AlphaEngine 锁；`/mcp` 进入转发态 / 本地 `discord-history` / 结构化拒绝三态，原样保留旧桥 Wiki 与卖方纪要两条管理入库转发 |
| `b4_discord_only`（14 天观察达标后终态） | `true` | `discord_only` | 与 `b4_forwarding` 保持一致 | `/mcp` 仅暴露并放行 `discord-history`（其余 MCP 路由返回 `bridge_mcp_discord_only`），两条旧入库口返回 HTTP `410` 与 `route_migrated` |

### 0.3 一级回滚边界与双锁机制说明

- **一级回滚边界**：第 4 批切换启动后，唯一回滚路径为 `B4 → b3b_steady`（由 `rollback_batch4_connectors.sh` 执行），精确回到第 3b 批稳态；原有 `:8943` 代理回退路径随之退役。14 天观察期内保持 `<SNAP_B4_DIR>` 与 `web/releases/.pinned-releases/` 下对应前端版本原位只读留存。
- **批次指针**：`var/dalton/cutover-snapshots/research-host/baseline-snapshot.json` 记录当前稳态 `active_batch`、可用回滚快照 `rollback_snapshot_dir` 与进行中的转移 `pending_transition`。首次变更系统状态之前先完成 `b4_pre` 快照登记与 `pending_transition` 写入；全部验收通过后再更新 `active_batch`。
- **双锁协同**：`.guidepoint.owner.lock` 由 `:8951` 持续持有（切换与回滚中按 `TTL <= 60s` 受控刷新后交接）；`.alphaengine.owner.lock` 切换前由 `:8960` 持有、切换后由 `:8951` 持有，并在原持锁进程仍在线时通过 `/admin/alphaengine/prepare-handoff` 完成停接单、后台写线程排空、五字段同步、封存及 `wal_checkpoint(TRUNCATE)` 后再卸载进程。

### 0.4 前置条件可执行核对清单

进入切换窗口前，在仓库根目录 `<repo>` 逐项执行以下只读核对（先设定本次观察的周六起止时间变量 `SAT_WINDOW_START` 与 `SAT_WINDOW_END`，采用带时区 ISO-8601 格式，例如 `2026-11-28T08:30:00+08:00` 至 `2026-11-29T00:00:00+08:00`）：

1. **确认第 3b 批调用方迁移（Lane 123）、短观察采样版与 AI Finance `prepare-probe` 探针版代码均已上线，并核对运行态版本与 `launchd` 状态**：

```bash
SAT_WINDOW_START="<观察周六起始时间，例如 2026-11-28T08:30:00+08:00>"
SAT_WINDOW_END="<观察周六结束时间，例如 2026-11-29T00:00:00+08:00>"
T_CUTOVER_ISO="<第3b批切换完成UTC时间，例如 2026-11-28T15:31:00+00:00>"
PG_CONTAINER="${WAIT_BACKEND_IDLE_POSTGRES_CONTAINER:-dalton-langalpha-postgres-1}"

git rev-parse HEAD && git log -1 --oneline
launchctl print "gui/$(id -u)/com.dalton.research-host" | grep -E 'state =|last exit code =|pid ='
launchctl print "gui/$(id -u)/com.dalton.alphaengine-mcp" | grep -E 'state =|last exit code =|pid ='
launchctl print "gui/$(id -u)/com.dalton.researchdata-bridge" | grep -E 'state =|last exit code =|pid ='
curl -fsS http://127.0.0.1:8951/healthz | .venv/bin/python -c 'import json,sys; d=json.load(sys.stdin); print("rh:", d.get("ok"), "boot_id:", bool(d.get("boot_id")), "has_route_metrics:", isinstance(d.get("route_metrics"), dict))'
curl -fsS -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' http://127.0.0.1:8950/mcp | .venv/bin/python -c 'import json,sys; d=json.load(sys.stdin); tools={t["name"]:t for t in d.get("result",{}).get("tools",[]) if isinstance(t,dict)}; props=((tools.get("auth_status") or {}).get("inputSchema") or {}).get("properties") or {}; print("ae8950_read_only:", "read_only" in props)'
curl -fsS http://127.0.0.1:8960/healthz | .venv/bin/python -c 'import json,sys; d=json.load(sys.stdin); print("bridge:", d.get("ok"), "boot_id:", bool(d.get("boot_id")), "persisted:", d.get("forwarding_metrics_persisted"), "has_fwd_maps:", isinstance(d.get("legacy_forwarded_calls_by_route"), dict))'
```

   - **通过条件**：当前生产仓库 `HEAD` 包含第 3b 批调用方迁移（Lane 123）、短观察采样器、AlphaEngine `:8950` 只读 `auth_status(read_only=true)` 及 `:8960/internal/ai-finance/prepare-probe` 端点（第 1.5 节预检会先以只读 `tools/list` 核验 `:8950` 支持 `read_only`，再实调 `:8960` 探针确认返回 HTTP `200` 与 `transport_target == "legacy_bridge_8960"`）；`com.dalton.research-host`（`:8951`）、`com.dalton.alphaengine-mcp`（`:8950`）与 `com.dalton.researchdata-bridge`（`:8960`）均处于 `state = running` 且 `last exit code = 0`；`:8950/mcp` 返回 `ae8950_read_only: True`（日常 `deploy_main.sh --bridge` 在检测到 `com.dalton.alphaengine-mcp` 已加载时会自动重启并验活；如需单独重启可执行 `launchctl kickstart -k "gui/$(id -u)/com.dalton.alphaengine-mcp"`）；`:8951/healthz` 与 `:8960/healthz` 均返回 `ok: True`、非空 `boot_id`、结构化计数映射与 `forwarding_metrics_persisted: True`。

2. **确认必验周频排程在生产数据库中处于启用状态**（核对 `automations` 与 `dalton_data_task_defs` 表的启用、暂停、排程表达式、时区与工作目录）：

```bash
docker exec "${PG_CONTAINER}" psql -U postgres -d postgres -c "
SELECT name, status, cron_expression, timezone
FROM automations
WHERE deleted_at IS NULL
  AND (
    name IN ('dalton-earnings-calendar', 'dalton-director-weekly')
    OR name LIKE 'dalton-%-delta'
  )
ORDER BY name;
"
docker exec "${PG_CONTAINER}" psql -U postgres -d postgres -c "
SELECT job_key, task_code, enabled, paused_by_user, cron_expr, timezone, workdir
FROM dalton_data_task_defs
WHERE job_key IN ('weekly-token-usage', 'gs-pb-weekly-rundown')
ORDER BY job_key;
"
```

   - **通过条件**：`dalton-earnings-calendar`（`0 9 * * 6 Asia/Shanghai`）、`dalton-director-weekly`（`0 10 * * 6 Asia/Shanghai`）以及关注公司与行业 `dalton-*-delta`（`0 11 * * 6 Asia/Shanghai`）均为 `status = 'active'`；生产 `dalton_data_task_defs` 中 `T61`（`weekly-token-usage`，`0 12 * * 6 Asia/Hong_Kong`）与 `T58`（`gs-pb-weekly-rundown`，`0 9 * * 6 America/New_York`）均满足 `enabled = true` 且 `paused_by_user = false`。

3. **按排程槽位查询观察周六窗口的 `automation_executions` 与 `dalton_data_task_runs`（`trigger_source = 'cron'`，含 `T61`、`T58`）及当次产物落盘**：

```bash
docker exec "${PG_CONTAINER}" psql -U postgres -d postgres -c "
SELECT a.name, e.status, e.scheduled_at, e.started_at, e.completed_at, e.server_id
FROM automation_executions e
JOIN automations a ON a.automation_id = e.automation_id
WHERE a.deleted_at IS NULL
  AND e.scheduled_at >= '${SAT_WINDOW_START}'::timestamptz
  AND e.scheduled_at <= '${SAT_WINDOW_END}'::timestamptz
  AND EXTRACT(DOW FROM e.scheduled_at AT TIME ZONE a.timezone) = 6
  AND EXTRACT(MINUTE FROM e.scheduled_at AT TIME ZONE a.timezone) = 0
  AND EXTRACT(SECOND FROM e.scheduled_at AT TIME ZONE a.timezone) = 0
  AND EXTRACT(HOUR FROM e.scheduled_at AT TIME ZONE a.timezone) IN (9, 10, 11)
  AND (
    a.name IN ('dalton-earnings-calendar', 'dalton-director-weekly')
    OR a.name LIKE 'dalton-%-delta'
  )
ORDER BY e.scheduled_at;
"
docker exec "${PG_CONTAINER}" psql -U postgres -d postgres -c "
SELECT run_id, job_key, trigger_source, scheduled_slot_utc, status, started_at, completed_at, frozen_snapshot_dir
FROM dalton_data_task_runs
WHERE trigger_source = 'cron'
  AND scheduled_slot_utc >= '${SAT_WINDOW_START}'::timestamptz
  AND scheduled_slot_utc <= '${SAT_WINDOW_END}'::timestamptz
  AND job_key IN ('weekly-token-usage', 'gs-pb-weekly-rundown')
ORDER BY scheduled_slot_utc;
"
T58_RUN_ID="<从上表 gs-pb-weekly-rundown 的 trigger_source='cron' 行复制 run_id>"
T58_FROZEN_DIR="<从上表对应行复制 frozen_snapshot_dir>"
test -n "${T58_RUN_ID}" && test -d "${T58_FROZEN_DIR}" && \
  find "${T58_FROZEN_DIR}" -maxdepth 2 -type f -size +0c -exec ls -lh {} +
```

   - **通过条件**：
     - `dalton-earnings-calendar`（北京时间周六 `09:00` 排程槽）：`status = 'completed'`；
     - `dalton-director-weekly`（北京时间周六 `10:00` 排程槽）：`status = 'completed'`；
     - `dalton-<ticker>-delta` 与 `dalton-sector-<slug>-delta`（北京时间周六 `11:00` 排程槽）：`status = 'completed'`；
     - `T61`（`weekly-token-usage`，`trigger_source = 'cron'`，北京时间周六 `12:00` 排程槽，12:15 前完成）：`status = 'succeeded'`；
     - `T58`（`gs-pb-weekly-rundown`，`trigger_source = 'cron'`，纽约时间周六 `09:00` 排程槽）：`status = 'succeeded'`，且按当次排程 `run_id` 对应的冻结产物目录 `${T58_FROZEN_DIR}` 存在并包含非空 `CSV` 与 `JSON` 产物文件（与 `var/dalton/openclaw-data/research-outputs/gs-pb-weekly/` 产出一致，避免受后续手动补跑覆盖影响）。

4. **核对第 3b 批完整观察窗口内的零回滚、零异常退出历史证据与短观察窗口（至少 3 个完整工作日有效观测 + 1 次跨周六排程窗口）**：

```bash
.venv/bin/python - "${T_CUTOVER_ISO}" <<'PY'
import json, sys
from pathlib import Path

t_cutover = sys.argv[1]
obs = json.loads(Path("var/dalton/short_observation_metrics.json").read_text(encoding="utf-8"))
hj_path = Path("var/dalton/cutover-snapshots/research-host/handoff-journal.json")
hj = json.loads(hj_path.read_text(encoding="utf-8")) if hj_path.is_file() else {}
bs_path = Path("var/dalton/cutover-snapshots/research-host/baseline-snapshot.json")
bs = json.loads(bs_path.read_text(encoding="utf-8")) if bs_path.is_file() else {}
svcs = obs.get("services") if isinstance(obs.get("services"), dict) else {}
rh = svcs.get("research_host_8951") or {}
br = svcs.get("legacy_bridge_8960") or {}
snaps_root = Path("var/dalton/cutover-snapshots")
recent_snaps = sorted(p.name for p in snaps_root.glob("*")) if snaps_root.is_dir() else []
print(json.dumps({
    "t_cutover": t_cutover,
    "t_metrics_live": obs.get("t_metrics_live"),
    "last_sample_at": obs.get("last_sample_at"),
    "last_sample_valid": obs.get("last_sample_valid"),
    "effective_observation_seconds": obs.get("effective_observation_seconds"),
    "unobserved_seconds": obs.get("unobserved_seconds"),
    "launchd_abnormal_exits_recorded": obs.get("launchd_abnormal_exits"),
    "rollbacks_count_recorded": obs.get("rollbacks_count"),
    "rh_non_200_samples": rh.get("non_200_samples"),
    "rh_boot_changes": rh.get("boot_changes"),
    "rh_unreconciled_boot_change_count": rh.get("unreconciled_boot_change_count"),
    "bridge_non_200_samples": br.get("non_200_samples"),
    "bridge_boot_changes": br.get("boot_changes"),
    "bridge_unreconciled_boot_change_count": br.get("unreconciled_boot_change_count"),
    "journal_operation": hj.get("operation"),
    "journal_completed": hj.get("completed"),
    "journal_updated_at": hj.get("updated_at"),
    "baseline_active_batch": bs.get("active_batch"),
    "baseline_pending_transition": bs.get("pending_transition"),
    "snapshot_dirs": recent_snaps,
}, ensure_ascii=False, indent=2))
PY
grep -iE "Traceback|CRITICAL|FATAL|exit code" ~/Library/Logs/dalton-research-host*.log ~/Library/Logs/dalton-researchdata-bridge*.log | tail -n 20 || true
```

   - **通过条件**：`last_sample_valid == true`、`rh_non_200_samples == 0`、`bridge_non_200_samples == 0`、`rh_unreconciled_boot_change_count == 0`、`bridge_unreconciled_boot_change_count == 0`，结合完整窗口内的 `launchd` 服务日志、值班/发布记录与快照目录共同核验整个观察期零异常崩溃退出与零历史回滚（任何 `boot_changes > 0` 须在发布/值班记录中有对应的计划内重启记录），`journal_operation` 为第 3b 批切换记录且 `journal_completed == true`，短观察时长与工作日/周六窗口满足 `preflight.py --batch4` 核验。

5. **确认离线交接与一级回滚演练全部通过，且定时任务迁移计划已人工审阅**：

```bash
.venv/bin/python -m pytest -q \
  tests/unit/dalton/test_researchdata_connectors_b4_manual.py \
  tests/unit/dalton/test_researchdata_connectors_b4_step1.py \
  tests/unit/dalton/test_researchdata_connectors_b4_step2.py
```

   - **通过条件**：全部用例通过（退出码 `0`）；且计划文件中每条拟执行任务均已设为 `decision: "apply"`，保持原样的任务均已设为 `decision: "skip"`。

---

## 第一章：切换前准备（全部只读或零停服准备）

以下步骤均在业务时段在线完成，保持线上服务正常访问。

### 1.1 生成并核验一致性 PostgreSQL 备份集

运行生产一致性备份脚本 `backup.sh`（默认写入 `${DALTON_BACKUP_ROOT:-/Volumes/EveSSD/Dalton/backups}` 并输出 `YYYY-mm-dd HH:MM:SS ok <大小> <dump路径> set=<备份集ID>`），按脚本返回的实际备份文件路径与备份集编号完成校验：

```bash
BACKUP_LINE="$(bash scripts/dalton/ops/prod/backup.sh --tag manual-b4-pre)" && \
  echo "${BACKUP_LINE}" && \
  BACKUP_DUMP_PATH="$(printf '%s\n' "${BACKUP_LINE}" | awk '{print $5}')" && \
  BACKUP_SET_ID="$(printf '%s\n' "${BACKUP_LINE}" | awk '{print $6}')" && \
  echo "Verified backup ${BACKUP_SET_ID}: ${BACKUP_DUMP_PATH}" && \
  test -s "${BACKUP_DUMP_PATH}" && \
  ls -lh "${BACKUP_DUMP_PATH}"
```

**预期输出**：`backup.sh` 退出码为 `0` 且摘要行包含 `ok`、实际 dump 路径及 `set=<backup_set_id>`；`test -s` 与 `ls -lh` 确认该备份文件非空可读。

**失败处理**：检查外接存储挂载（`${DALTON_EXTERNAL_MOUNT_ROOT:-/Volumes/EveSSD}`）、磁盘剩余空间、PostgreSQL 连接状态与 `~/Library/Logs/dalton-pg-backup-detail.log`，备份验证通过后再继续。

### 1.2 生成生产定时任务双字段迁移建议计划（只读扫描）

以只读事务扫描存量 `automations` 的 `instruction` 与 `additional_context` 字段，生成带行号、疑似引用与建议改写的计划文件（每条任务初始 `decision` 为 `"pending"`）：

```bash
PLAN_FILE="var/dalton/cutover-snapshots/research-host/b4-automations-plan.json"
PYTHONPATH=. .venv/bin/python scripts/dalton/ops/prod/migrate_automation_instructions_b4.py \
  --plan \
  --out "${PLAN_FILE}"
```

**预期输出**：退出码为 `0`，输出 JSON 摘要（含 `mode: "plan"`、`plan_id`、`total_scanned`、`total_flagged` 与输出路径），磁盘生成权限为 `0600` 的计划文件。

**失败处理**：检查 `.env` 中的数据库连接配置与目录写权限，排查后重新运行（本步纯只读，可随时重跑）。

### 1.3 人工审阅并编辑计划文件

逐条打开 `${PLAN_FILE}` 审阅：

1. 对每条任务核对 `suspected_references`（字段名、行号、原始片段）与 `suggested_instruction` / `suggested_additional_context` 及差异对照；
2. 需要微调措辞或参数时，直接编辑对应条目的 `target_instruction` 或 `target_additional_context`；
3. 将确认在维护窗口写入的任务设为 `"decision": "apply"`，将保持原样的任务设为 `"decision": "skip"`，确保全部条目均已完成审阅；
4. 审阅编辑完成后，执行离线封签命令校验全部条目状态并刷新计划文件的规范 `plan_sha256` 摘要（用于第 1.5 节预检、第 1 步停服前校验与第 6 步登记，确保人工修改内容与摘要一致）：

```bash
PYTHONPATH=. .venv/bin/python scripts/dalton/ops/prod/migrate_automation_instructions_b4.py \
  --seal-plan \
  --plan-file "${PLAN_FILE}"
```

**预期输出**：退出码为 `0`，输出 JSON 摘要（含 `mode: "seal_plan"`、`schema_version`、`plan_id`、`plan_sha256`、`apply_count` 与 `skip_count`）。

### 1.4 核验双端 AlphaEngine 路径与权限、发布固定恢复目录并初始化批次指针

1. 核对 `~/.config/dalton/research-host.env` 与 `~/.config/dalton/researchdata-bridge.env` 权限均为 `0600`，且显式写入一致的字面绝对路径：`DALTON_ALPHAENGINE_CACHE_DB`、`DALTON_BRIDGE_USAGE_FILE`、`DALTON_ALPHAENGINE_USAGE_FILE`、`DALTON_ALPHAENGINE_QUERY_LOG_DIR`。
2. 如需预构建新前端版本，先将前端构建到 `web/releases/<新版本ID>/`（保持 `web/releases/current` 暂指旧版本，留待切换窗口第 6 步原子切换）。
3. 将包含第 4 批回滚脚本与批次守卫的恢复工具原子发布至固定恢复目录 `var/dalton/cutover-snapshots/recovery-bin/`，立即校验 SHA-256 清单（含 `--require-batch4`），并在 `.ops.lock` 保护下仅当 `baseline-snapshot.json` 缺失时才初始化 `active_batch="b3b"`（已有指针时原样保留，若处于非 `b3b` 稳态或存在未完成转移则立即报错阻止误覆盖）：

```bash
.venv/bin/python scripts/dalton/ops/prod/preflight.py recovery-publish \
  --repo "$(pwd)" \
  --src-dir "$(pwd)/scripts/dalton/ops/prod" \
  --gp-lock-src "$(pwd)/scripts/dalton/research_runtime/guidepoint_lock.py" \
  --ae-lock-src "$(pwd)/scripts/dalton/research_runtime/alphaengine_lock.py" \
  --source-commit "$(git rev-parse HEAD)" && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py manifest-verify \
    --recovery-dir var/dalton/cutover-snapshots/recovery-bin \
    --require-batch4 && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py baseline-set \
    --repo "$(pwd)" \
    --init-if-missing \
    --active-batch b3b \
    --rollback-snapshot-dir null \
    --pending-transition-json null \
    --print-json
```

**预期输出**：三项命令均返回退出码 `0`，末尾输出 `{"active_batch": "b3b", "rollback_snapshot_dir": null, "pending_transition": null, ...}`。

**失败处理**：若 `baseline-set --init-if-missing` 提示已有进行中的转移或已处于 `b4` 稳态，先查明现网批次状态再决定继续恢复或退出；若是目录权限或磁盘空间问题，修复后重新运行。

### 1.5 运行第 4 批只读预检

运行 `--batch4` 只读预检（全程内存传参，零临时文件写盘），一次性核验短观察指标（含工作日有效观测时长、完整周六排程窗口与未观测时段扣除）、`:8960` 物理持有 `.alphaengine.owner.lock` 且 `:8951` AlphaEngine 待命、双端四项 AlphaEngine 路径一致与 `0600` 权限、`web/releases/current` 与现网 `/version.json` 一致、定时任务计划文件全部已确认（仅 `apply` 或 `skip`）、共享 `.env` / `launchctl getenv` / `.plist` / 进程环境均无读取失败与控制键冲突，以及切换前无落盘入库预览与 AI Finance 探针就绪（`:8951/ingest/{wiki,sales-notes}` 直连、`:8960/{wiki,sales-notes}/ingest` 受控探针转发及 `:8960/internal/ai-finance/prepare-probe` 均返回 HTTP `200` 且确认 `transport_target == "legacy_bridge_8960"`）：

```bash
PLAN_FILE="var/dalton/cutover-snapshots/research-host/b4-automations-plan.json"
.venv/bin/python scripts/dalton/ops/prod/preflight.py --batch4 \
  --repo "$(pwd)" \
  --home "${HOME}" \
  --plan-file "${PLAN_FILE}" \
  --report-json
```

**预期输出**：退出码为 `0`，顶层 `"ok": true`，7 项检查（`short_observation_metrics`、`alphaengine_owner_lock_8960`、`two_sided_alphaengine_paths`、`web_releases_current_and_live_tag`、`automation_migration_plan`、`cutover_mode_and_env_conflicts`、`pre_cutover_ingest_preview`）状态全部为 `"ok"`。

**失败处理**：逐项对照 JSON 中的 `detail` 补齐前置条件（如补足工作日与周六观测窗口、修正文件权限 `chmod 0600`、消除待确认的 `pending` 任务或清理服务私有 env / `launchctl` / `.plist` 中的控制键），重新运行预检直至全部 `"ok"` 再预约停机窗口。

---

## 第二章：停机连接器切换（维护窗口内 10 步顺序执行）

> **会话与运维锁约定**：第 1 步至第 10 步必须在**同一个 Bash 终端会话**中依次执行。第 1 步加载共用库并在文件描述符 `8` 上持有互斥锁 `.ops.lock`；后续每步先调用 `rh_require_ops_lock_held` 确认当前会话仍持有该锁再执行。
>
> **从持锁切换会话转入回滚的统一交接步骤**：任一步决定中止切换并回滚时，按以下三步交接运维锁：
> 1. 停止当前正在运行的正向切换命令（如仍在执行按 `Ctrl-C`）；
> 2. 在原切换终端执行 `rh_release_ops_lock` 释放 `.ops.lock`；
> 3. 再启动恢复目录下的回滚脚本：`bash var/dalton/cutover-snapshots/recovery-bin/rollback_batch4_connectors.sh --dry-run "${SNAP_B4_DIR}" && bash var/dalton/cutover-snapshots/recovery-bin/rollback_batch4_connectors.sh "${SNAP_B4_DIR}"`（如已进入第 6 步定时任务迁移，脚本会自动读取日志中登记的存档与计划路径，或按第三章 3.2 显式附带 `--archive` 与 `--plan-file`）。

开始前先在当前 Bash 终端设置变量：

```bash
DOMAIN="gui/$(id -u)"
OP_ID="switch-b4-$(date -u +%Y%m%dT%H%M%SZ)"
PLAN_FILE="var/dalton/cutover-snapshots/research-host/b4-automations-plan.json"
NEW_FRONTEND_RELEASE_ID="<预构建的新前端版本目录名>"
```

### 第 1 步：获取运维锁、刷新并校验固定恢复目录、核验计划摘要与稳态前置条件

加载共用库获取互斥运维锁 `.ops.lock`，刷新并校验 `recovery-bin/` SHA-256 清单，**在落闸和停服之前**读取并校验 `${PLAN_FILE}` 的 `schema_version`、`plan_id`、零 `pending` 项及规范 `plan_sha256` 摘要，并在同一把 FD 8 运维锁下强制校验 `baseline-snapshot.json` 处于 `active_batch == "b3b"`、`pending_transition == null` 且 `handoff-journal.json` 为 `completed == true`：

```bash
source scripts/dalton/ops/prod/_research_host_handoff_lib.sh && \
  rh_acquire_ops_lock "manual_switch_b4" && \
  rh_persist_recovery_bin "$(git rev-parse HEAD)" && \
  rh_verify_recovery_manifest var/dalton/cutover-snapshots/recovery-bin --require-batch4 && \
  eval "$(PYTHONPATH=. .venv/bin/python -c '
import json, shlex, sys
from scripts.dalton.ops.prod.migrate_automation_instructions_b4 import compute_plan_sha256, _validate_plan_payload
plan = json.load(open(sys.argv[1], encoding="utf-8"))
_validate_plan_payload(plan)
recorded = str(plan.get("plan_sha256") or "").strip().lower()
expected = compute_plan_sha256(plan)
if not recorded or recorded != expected:
    raise SystemExit(
        f"计划文件 {sys.argv[1]} 缺少或未刷新 plan_sha256（recorded={recorded or None}, expected={expected}），"
        "请先执行 migrate_automation_instructions_b4.py --seal-plan --plan-file 后再重试第 1 步"
    )
plan_id = str(plan["plan_id"])
print(f"PLAN_ID={shlex.quote(plan_id)}")
print(f"PLAN_SHA256={shlex.quote(recorded)}")
' "${PLAN_FILE}")" && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py verify-switch-ready \
    --repo "$(pwd)" \
    --lock-fd 8 \
    --from-batch b3b \
    --to-batch b4 \
    --json
```

**预期输出**：退出码为 `0`，输出中 `"ok": true`、`"active_batch": "b3b"`、`"pending_transition": null`、`"journal_completed": true`。

**失败处理**：此时系统状态保持原样、准入闸门保持开放，排查锁持有者、未完成交接状态或恢复目录权限后重试。

### 第 2 步：复核稳态后生成并校验 `b4_pre` 快照、登记 `pending_transition` 与未完成日志

在落闸、停服或修改任何配置之前，先在同一把 FD 8 运维锁下再次校验 `b3b` 稳态与零待处理转移，再在完好的 `b3b_steady` 态原子生成并校验 `snapshot_stage="b4_pre"` 快照（切换前日志另存为只读审计副本 `files/pre_handoff_journal.json`），随即原子登记 `baseline-snapshot.json` 的 `pending_transition`（含当前 `${OP_ID}`，同时永久标记旧 `:8943` 回滚入口退役）与 `handoff-journal.json` 的新操作与未完成状态（保留现有的 `target_owner`，需待暂停准入后再写入的归属字段放到第 4 步与第 6 步写入）：

```bash
rh_require_ops_lock_held && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py verify-switch-ready \
    --repo "$(pwd)" \
    --lock-fd 8 \
    --from-batch b3b \
    --to-batch b4 && \
  SNAP_B4_DIR="$(bash scripts/dalton/ops/prod/snapshot_research_host.sh --stage b4_pre --label b4-cutover --print-path)" && \
  bash scripts/dalton/ops/prod/snapshot_research_host.sh --verify "${SNAP_B4_DIR}" --stage b4_pre && \
  echo "SNAP_B4_DIR=${SNAP_B4_DIR}" && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py baseline-set \
    --repo "$(pwd)" \
    --lock-fd 8 \
    --pending-transition-json "{\"op\":\"switch\",\"from_batch\":\"b3b\",\"to_batch\":\"b4\",\"snapshot_dir\":\"${SNAP_B4_DIR}\",\"operation_id\":\"${OP_ID}\"}" \
    --print-json && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py journal-set \
    --repo "$(pwd)" \
    --lock-fd 8 \
    operation=switch_b4 \
    operation_id="${OP_ID}" \
    snapshot_dir="${SNAP_B4_DIR}" \
    phase=pausing_admission \
    completed=false
```

**预期输出**：输出 `SNAPSHOT_VERIFY_OK: <SNAP_B4_DIR>`、非空的 `SNAP_B4_DIR`，以及更新后的 `baseline-snapshot.json`（含 `pending_transition`）。记录 `SNAP_B4_DIR` 到值班日志中供整个观察期使用。

**失败处理**：若快照创建失败，准入闸门仍处于开放态且零配置改动，排查后重试即可；一旦 `pending_transition` 写入成功，需中止时按「统一交接步骤」先执行 `rh_release_ops_lock` 再运行第三章一键回滚脚本收敛回 `b3b_steady`。

### 第 3 步：落闸暂停准入并确认后端 `:8000` 返回 `503`

```bash
rh_require_ops_lock_held && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py gate-set \
    --repo "$(pwd)" \
    --paused true \
    --pause-host-direct true \
    --operation switch_b4 \
    --reason "downtime_batch4_connectors_cutover" && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py gate-verify \
    --repo "$(pwd)" \
    --expected-paused true \
    --backend-url http://127.0.0.1:8000
```

**预期输出**：`gate-set` 输出 `"paused": true` 与 `"pause_host_direct": true`；`gate-verify` 输出 `"status": "verified"` 且 `"probe_status_code": 503`。

**失败处理**：先释放当前会话运维锁，再执行恢复目录下的一键回滚脚本（脚本复核 `:8960` 仍持锁、配置一致且 `b3b_steady` 探针通过后，直接清理 `pending_transition` 并重新开闸）：

```bash
rh_release_ops_lock && \
  bash var/dalton/cutover-snapshots/recovery-bin/rollback_batch4_connectors.sh "${SNAP_B4_DIR}"
```

### 第 4 步：等待后端回合、子智能体与数据任务槽位空闲

准入闸门已确认关闭后，等待在途任务归零，并向 `handoff-journal.json` 写入 `phase=preparing_alphaengine_handoff` 与当前双锁归属基线：

```bash
rh_require_ops_lock_held && \
  bash scripts/dalton/ops/prod/wait_backend_idle.sh --max-wait-seconds 600 && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py journal-set \
    --repo "$(pwd)" \
    --lock-fd 8 \
    phase=preparing_alphaengine_handoff \
    target_owner=research_host_8951 \
    alphaengine_target_owner=legacy_bridge_8960
```

**预期输出**：输出 `idle (maintenance mode, checks=...) threads=0 subagents=0 data_slots=0 data_runs=0`，退出码 `0`。

**失败处理**：若超时仍忙碌决定改期，先执行 `rh_release_ops_lock` 释放运维锁，再运行第 3 步的一键回滚命令清理转移状态并重新开闸。

### 第 5 步：在旧桥 `:8960` 运行态内完成收尾与检查点，确认磁盘回执后再卸载并确认释锁

1. 在运行中的 `:8960` 上执行 `drain-bridge`（覆盖 180 秒入库上限，带 `--allow-down` 以兼容幂等检查）与 `prepare-alphaengine-handoff`（完成停止接单、后台写线程归零、五字段用量同步、日志落盘与 `wal_checkpoint(TRUNCATE)` `busy == 0`），核验 HTTP 返回与磁盘持久化回执（匹配当前 `${OP_ID}`）均有效后，执行 `launchctl bootout`：

```bash
rh_require_ops_lock_held && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py drain-bridge \
    --repo "$(pwd)" \
    --home "${HOME}" \
    --url http://127.0.0.1:8960 \
    --timeout 240 \
    --allow-down && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py prepare-alphaengine-handoff \
    --repo "$(pwd)" \
    --home "${HOME}" \
    --target legacy-bridge \
    --url http://127.0.0.1:8960 \
    --operation-id "${OP_ID}" \
    --timeout 60 && \
  launchctl bootout "${DOMAIN}/com.dalton.researchdata-bridge"
```

2. 独立确认 `.alphaengine.owner.lock` 已释放且 `:8960` 已停止监听（已卸载后重跑可直接执行本步）：

```bash
rh_require_ops_lock_held && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py wait-lock-free \
    --repo "$(pwd)" \
    --home "${HOME}" \
    --lock alphaengine \
    --timeout 30 && \
  (lsof -nP -iTCP:8960 -sTCP:LISTEN || true)
```

**预期输出**：`prepare-alphaengine-handoff` 输出 `"handoff_ready": true`、`"wal_checkpoint_busy": 0`、`"usage_synced": true` 且核验磁盘 `.alphaengine.handoff-receipt.json` 与 `${OP_ID}` 一致；`wait-lock-free` 输出 `"free": true`；`lsof` 输出为空。

**失败处理**：
- 若 `prepare-alphaengine-handoff` 返回检查点繁忙（`wal_checkpoint_busy != 0`）、写线程超时或磁盘回执校验失败，原持锁进程 `:8960` 仍保持在线，等待数秒排查后重试子步骤 1；
- 若 `:8960` 已完成 `bootout`（`launchctl print "${DOMAIN}/com.dalton.researchdata-bridge"` 提示未加载且 `lsof` 无监听）而子步骤 2 `wait-lock-free` 失败，直接带 `--require-valid-receipt` 强制核对当次 `${OP_ID}` 磁盘回执有效（`receipt_valid == true`）后再重跑 `wait-lock-free`；若回执校验返回非零（缺失、损坏或不属于本次 `${OP_ID}`），立即停止常规交接并转入附录 A.2 崩溃恢复流程：

```bash
.venv/bin/python scripts/dalton/ops/prod/preflight.py alphaengine-lock-holder \
  --repo "$(pwd)" \
  --home "${HOME}" \
  --operation-id "${OP_ID}" \
  --require-valid-receipt && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py wait-lock-free \
    --repo "$(pwd)" \
    --home "${HOME}" \
    --lock alphaengine \
    --timeout 30
```

- 如决定中止切换，先执行 `rh_release_ops_lock` 再按第三章执行一键回滚。

### 第 6 步：排空 `:8951`、切换配置与前端版本并执行已确认的定时任务双字段迁移

1. 对运行中的 `:8951` 执行 Guidepoint `TTL <= 60s` 受控刷新与排空（带 `--allow-down`），随后卸载 `:8951`；再独立确认 `.guidepoint.owner.lock` 释放（若 `:8951` 已卸载仅重跑后一条 `wait-lock-free`）：

```bash
rh_require_ops_lock_held && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py drain-refresher \
    --repo "$(pwd)" \
    --home "${HOME}" \
    --target research-host \
    --url http://127.0.0.1:8951 \
    --timeout 30 \
    --allow-down && \
  launchctl bootout "${DOMAIN}/com.dalton.research-host"
```

```bash
rh_require_ops_lock_held && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py wait-lock-free \
    --repo "$(pwd)" \
    --home "${HOME}" \
    --lock guidepoint \
    --timeout 30
```

2. 更新交接日志将 AlphaEngine 写入权目标设为 `research_host_8951`：

```bash
rh_require_ops_lock_held && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py journal-set \
    --repo "$(pwd)" \
    --lock-fd 8 \
    phase=switching_alphaengine_owner \
    target_owner=research_host_8951 \
    alphaengine_target_owner=research_host_8951
```

3. 在仓库根目录 `.env` 中写入或更新第 4 批切流控制键（保持其余配置完整）：
   - `DALTON_BATCH4_CONNECTORS_ENABLED=true`
   - `DALTON_BRIDGE_MCP_MODE=forward_migrated`
   - `DALTON_DISCORD_BRIDGE_MCP_URL`（指向宿主机 `:8960` 的 `/mcp` 入口，主机部分为 `http://host.docker.internal:8960`）

4. 使用仓库现有的 macOS 原子符号链接替换函数切换 `web/releases/current` 至预构建的新前端版本（若本次切换包含前端变更；函数会自动校验发布目录、沿用旧版本哈希静态资源，并通过 `os.replace` 原子替换符号链接，同时复用当前会话 FD 8 运维锁）：

```bash
rh_require_ops_lock_held && \
  DALTON_REPO_ROOT="$(pwd)" DALTON_DEPLOY_LIB_ONLY=1 bash -c \
    'source scripts/dalton/ops/prod/deploy_main.sh && manual_switch_frontend_release "$1"' \
    _ "${NEW_FRONTEND_RELEASE_ID}"
```

5. 应用定时任务双字段迁移前，先按当前 `${OP_ID}` 与计划文件 `plan_id` 将可确定的存档、回执与计划路径登记至 `handoff-journal.json`（即使 `--apply` 在落盘前中断，回滚脚本会在停服前通过只读 `--verify-unapplied` 自动核验数据库未改动；一旦迁移完成并回滚，按 `automation_migration_state=rolled_back` 跳过重复回滚），再以 `--apply --plan-file` 执行迁移并标记 `applied`：

```bash
rh_require_ops_lock_held && \
  eval "$(PYTHONPATH=. .venv/bin/python -c '
import json, shlex, sys
from scripts.dalton.ops.prod.migrate_automation_instructions_b4 import compute_plan_sha256, _validate_plan_payload
plan = json.load(open(sys.argv[1], encoding="utf-8"))
_validate_plan_payload(plan)
recorded = str(plan.get("plan_sha256") or "").strip().lower()
expected = compute_plan_sha256(plan)
if not recorded or recorded != expected:
    raise SystemExit(
        f"计划文件 {sys.argv[1]} 的 plan_sha256 缺失或与当前内容不一致（recorded={recorded or None}, expected={expected}）"
    )
plan_id = str(plan["plan_id"])
print(f"PLAN_ID={shlex.quote(plan_id)}")
print(f"PLAN_SHA256={shlex.quote(recorded)}")
' "${PLAN_FILE}")" && \
  ARCHIVE_FILE="var/dalton/cutover-snapshots/research-host/automation-instructions-b4-archive-${PLAN_ID}.json" && \
  RECEIPT_FILE="var/dalton/cutover-snapshots/research-host/automation-instructions-b4-receipt-${PLAN_ID}.json" && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py journal-set \
    --repo "$(pwd)" \
    --lock-fd 8 \
    automation_migration_operation_id="${OP_ID}" \
    automation_migration_state=pending \
    automation_migration_plan_id="${PLAN_ID}" \
    automation_migration_plan_sha256="${PLAN_SHA256}" \
    automation_migration_archive="${ARCHIVE_FILE}" \
    automation_migration_receipt="${RECEIPT_FILE}" \
    automation_migration_plan_files="${PLAN_FILE}" && \
  PYTHONPATH=. .venv/bin/python scripts/dalton/ops/prod/migrate_automation_instructions_b4.py \
    --apply \
    --plan-file "${PLAN_FILE}" && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py journal-set \
    --repo "$(pwd)" \
    --lock-fd 8 \
    automation_migration_state=applied
```

**预期输出**：`drain-refresher` 与 `wait-lock-free` 均返回 `0`；`manual_switch_frontend_release` 输出 `switched .../web/releases/current -> <版本目录名>`；`migrate_automation_instructions_b4.py --apply --plan-file` 输出回执 JSON（含 `plan_id`、`archive_path`、`updated_count`、`updated_automation_ids`、`skipped_drifted_rows` 与读回校验通过后的 `verified_rows`）。

**失败处理**：任一步报错时，先执行 `rh_release_ops_lock` 释放当前会话运维锁，再按第三章执行一键回滚（脚本会自动读取 `handoff-journal.json` 中登记的存档与计划路径；如对多次应用合并后的存档回滚，请按第三章 3.2 传入全部参与合并的 `--plan-file`）。

### 第 7 步：拉起 `:8951`（双持锁）与 `:8960`（`forward_migrated` 态）并验活

```bash
rh_require_ops_lock_held && \
  launchctl bootstrap "${DOMAIN}" "${HOME}/Library/LaunchAgents/com.dalton.research-host.plist" && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py wait-owner \
    --target batch4-research-host \
    --url http://127.0.0.1:8951 \
    --timeout 30 && \
  launchctl bootstrap "${DOMAIN}" "${HOME}/Library/LaunchAgents/com.dalton.researchdata-bridge.plist" && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py wait-health \
    --url http://127.0.0.1:8960/healthz \
    --timeout 30
```

确认 `:8960/healthz` 报告 `draining == false`、`mcp_mode == "forward_migrated"` 且 `alphaengine.owner_lock_held == false`：

```bash
curl -fsS http://127.0.0.1:8960/healthz | .venv/bin/python -m json.tool
```

**预期输出**：`wait-owner` 输出 `:8951/healthz` JSON，其中 `draining: false`、`probes.guidepoint.owner_lock_held: true`、`probes.alphaengine.owner_lock_held: true`；`:8960/healthz` 返回 `draining: false`、`mcp_mode: "forward_migrated"` 且 `alphaengine.owner_lock_held: false`。

**失败处理**：先执行 `rh_release_ops_lock`，再执行第三章一键回滚命令恢复 `b3b_steady`。

### 第 8 步：强制重建 `backend` 与 `edge` 容器、刷新活跃沙箱并复核闭闸仍为 `503`

```bash
rh_require_ops_lock_held && \
  COMPOSE_LINES="$(.venv/bin/python scripts/dalton/ops/prod/preflight.py compose-args --repo "$(pwd)")" && \
  COMPOSE_ARGS=() && \
  while IFS= read -r line; do
    if [ -n "${line}" ]; then
      COMPOSE_ARGS+=("${line}")
    fi
  done <<< "${COMPOSE_LINES}" && \
  docker compose "${COMPOSE_ARGS[@]}" up -d --no-deps --force-recreate backend edge && \
  SANDBOX_IDS="$(docker ps -q --filter "name=langalpha-sandbox-")" && \
  if [ -n "${SANDBOX_IDS}" ]; then
    docker stop ${SANDBOX_IDS}
  fi && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py wait-health \
    --url http://127.0.0.1:8000/health \
    --timeout 60 && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py gate-verify \
    --repo "$(pwd)" \
    --expected-paused true \
    --backend-url http://127.0.0.1:8000
```

**预期输出**：`backend` 与 `edge` 重建完成、活跃沙箱已停止刷新、`:8000/health` 返回 HTTP `200`，且 `gate-verify` 输出 `"status": "verified"` 与 `"probe_status_code": 503`。

**失败处理**：检查 `docker compose logs backend edge`；维护窗口内若无法快速修复，先执行 `rh_release_ops_lock`，再执行第三章一键回滚命令。

### 第 9 步：实调探针验收与单测试工作区验收

1. 运行服务端全量第 4 批探针与分阶段桥校验脚本（验证直连 `:8951` 连接器、`:8951/ingest/{wiki,sales-notes}` 真实预览入库、受控探针下的旧桥 `:8960` MCP 路由三态与两条管理入库转发以及 AI Finance `prepare` 内部回调探针，期间真实业务转发计数增量为 `0`）：

```bash
rh_require_ops_lock_held && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py probe-services \
    --repo "$(pwd)" \
    --home "${HOME}" \
    --target batch4 && \
  bash scripts/dalton/check_bridge.sh --mode forward-migrated
```

2. 对单个受控测试工作区临时放行闸门（保持 `pause_host_direct=true`），在前端与沙箱侧验证：
   - 第 4 批连接器直连检索（AlphaEngine 检索与 `get_document`、`all` 进程内联搜、`dalton_office`、`estimates`、`cn-hk`、`market-regime`、`community`）；
   - `gcal` 内部双模式回调与 AI Finance 日报 `prepare` 直调 `:8951/mcp/alphaengine`；
   - `wiki_ingest.py` 通过 `dalton_discord_history` 完成 Discord 频道消息分页拉取与失效附件单条刷新：

```bash
rh_require_ops_lock_held && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py gate-set \
    --repo "$(pwd)" \
    --paused true \
    --pause-host-direct true \
    --allow-workspace-id "<TEST_WORKSPACE_UUID>" \
    --operation switch_b4 \
    --reason "batch4_single_workspace_verification"
```

3. 测试工作区全部验证通过后，先收回单工作区放行豁免再进入第 10 步：

```bash
rh_require_ops_lock_held && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py gate-set \
    --repo "$(pwd)" \
    --paused true \
    --pause-host-direct true \
    --operation switch_b4 \
    --reason "batch4_verification_done_revoke_exemption"
```

**预期输出**：`probe-services --target batch4` 全部探针（含四项入库预览 HTTP `200` 与 `ai_finance_prepare`）打印 `[OK]`；`check_bridge.sh --mode forward-migrated` 打印 `ALL 6 BRIDGE CHECKS PASSED`；单测试工作区业务验收全部通过。

**失败处理**：任意探针或测试工作区验收异常时，先执行 `rh_release_ops_lock` 释放当前会话运维锁，再执行第三章一键回滚命令（脚本第一步会全量闭闸并收回豁免）。

### 第 10 步：核对前端版本、原子更新 `active_batch="b4"`、开闸、记录 14 天转发基线并标记完成

先核对实际对外提供的前端 `/version.json` 与磁盘 `web/releases/current/version.json` 一致，再原子更新 `baseline-snapshot.json` 为 `active_batch="b4"`、`rollback_snapshot_dir="${SNAP_B4_DIR}"`、`pending_transition=null`，随后开放准入闸门、核验 `:8000` 恢复 `200`，紧接着在同一把 FD 8 运维锁下记录第 4 批完成时刻的转发计数基线（供第四章 14 天观察窗精确计算增量与检测缺口），最后原子写入 `handoff-journal.json` `phase=completed`、`completed=true` 并安全释放 `.ops.lock`：

```bash
rh_require_ops_lock_held && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py verify-frontend-version \
    --repo "$(pwd)" && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py baseline-set \
    --repo "$(pwd)" \
    --lock-fd 8 \
    --active-batch b4 \
    --rollback-snapshot-dir "${SNAP_B4_DIR}" \
    --pending-transition-json null \
    --print-json && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py gate-set \
    --repo "$(pwd)" \
    --paused false \
    --pause-host-direct false \
    --operation switch_b4 \
    --reason "batch4_cutover_verified" && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py gate-verify \
    --repo "$(pwd)" \
    --expected-paused false \
    --backend-url http://127.0.0.1:8000 && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py record-b4-forwarding-baseline \
    --repo "$(pwd)" \
    --lock-fd 8 \
    --print-json && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py journal-set \
    --repo "$(pwd)" \
    --lock-fd 8 \
    phase=completed \
    completed=true \
    gate_state=open && \
  if declare -F rh_release_ops_lock >/dev/null 2>&1; then rh_release_ops_lock; fi
```

**预期输出**：`verify-frontend-version` 返回 `"ok": true`；`baseline-set` 输出 `"active_batch": "b4"`；`gate-verify` 输出 `"probe_status_code": 200`；`record-b4-forwarding-baseline` 写入 `var/dalton/cutover-snapshots/research-host/b4-forwarding-baseline.json`；`journal-set` 退出码 `0`。保留 `${SNAP_B4_DIR}` 与 `web/releases/.pinned-releases/` 保留标记满 14 天观察期。

**失败处理**：
- **开闸前报错**：先执行 `rh_release_ops_lock`，再执行第三章一键回滚命令；
- **`gate-set --paused false` 已成功但 `gate-verify --expected-paused false` 失败**：立即重新闭闸并确认闭闸生效，查明 `:8000` 拒绝原因；如决定回滚，释放 `.ops.lock` 后执行第三章一键回滚：

```bash
rh_require_ops_lock_held && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py gate-set \
    --repo "$(pwd)" \
    --paused true \
    --pause-host-direct true \
    --operation switch_b4 \
    --reason "b4_open_gate_verify_failed" && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py gate-verify \
    --repo "$(pwd)" \
    --expected-paused true \
    --backend-url http://127.0.0.1:8000
# 排查确认需回滚时交接锁并回滚：
rh_release_ops_lock && \
  bash var/dalton/cutover-snapshots/recovery-bin/rollback_batch4_connectors.sh "${SNAP_B4_DIR}"
```

- **开闸与 `gate-verify` 均已成功，仅 `record-b4-forwarding-baseline` 或 `journal-set` 失败**：此时业务已恢复开放（保持在线，无需回滚），排查 `short_observation_metrics.json` 或磁盘权限后，在同一终端补跑 `record-b4-forwarding-baseline` 与 `journal-set --lock-fd 8 phase=completed completed=true gate_state=open`，用 `journal-read` 读回确认后执行 `rh_release_ops_lock`。

---

## 第三章：早期/中途中断重跑与一键回滚至第 3b 批稳态（一级回滚 `B4 → b3b_steady`）

### 3.1 触发回滚判定与单连接器原地处置原则

- **立即触发一级回滚的情形**：`:8951` 未能双持 Guidepoint 与 AlphaEngine 排他锁、AlphaEngine 读文用量对账异常、`backend`/`edge` 重建后健康或权限异常、实调验收发现核心检索/入库/AI Finance `prepare`/`wiki_ingest.py` 不可用，或停机切换过程中任意一步中断并决定中止切换。
- **单个第 3b 批或非核心连接器问题原地处置**：若第 4 批整体已平稳运行，仅发现单个独立连接器上游异常，可原地修复或通过共享 `.env` 临时关闭对应单项 `DALTON_CAP_*` 能力开关，保持其余连接器平稳运行。

### 3.2 交接运维锁、执行只读演练与正式一级回滚

1. **如仍在第 1–10 步的持锁终端内操作，先停止正向切换命令并释放 `.ops.lock`**：

```bash
if declare -F rh_release_ops_lock >/dev/null 2>&1; then rh_release_ops_lock; fi
```

2. 从固定恢复目录 `var/dalton/cutover-snapshots/recovery-bin/` 执行一键回滚（先跑 `--dry-run` 核对快照、当前持锁分支与恢复计划，再执行正式回滚；如第 6 步已登记定时任务迁移，脚本会自动读取 `handoff-journal.json` 中记录的存档与计划路径并核验）：

```bash
bash var/dalton/cutover-snapshots/recovery-bin/rollback_batch4_connectors.sh --dry-run "${SNAP_B4_DIR}" && \
  bash var/dalton/cutover-snapshots/recovery-bin/rollback_batch4_connectors.sh "${SNAP_B4_DIR}"
```

3. 如需显式指定单个定时任务迁移存档与计划文件执行正式回滚（仅按 `instruction` 与 `additional_context` 两字段 SHA-256 摘要匹配迁移写入值恢复，用户编辑过的两字段自动保留并写入回滚报告；若中断点 3 重跑时定时任务迁移已完成回滚，推荐直接运行第 2 步无 `--archive` 命令，若沿用原带 `--archive` 命令重跑，脚本核验归属后也会按 `automation_migration_state=rolled_back` 自动跳过重复回滚与重复拆装）：

```bash
bash var/dalton/cutover-snapshots/recovery-bin/rollback_batch4_connectors.sh \
  "${SNAP_B4_DIR}" \
  --archive "${ARCHIVE_FILE}" \
  --plan-file "${PLAN_FILE}"
```

4. 如本次存档由多次应用合并生成，执行正式回滚时**传入全部参与合并的计划文件**（重复使用 `--plan-file` 参数）：

```bash
bash var/dalton/cutover-snapshots/recovery-bin/rollback_batch4_connectors.sh \
  "${SNAP_B4_DIR}" \
  --archive "${ARCHIVE_FILE}" \
  --plan-file "<plan_1.json>" \
  --plan-file "<plan_2.json>"
```

如需单独对合并存档执行定时任务双字段回滚，同样传入全部参与合并的计划文件：

```bash
PYTHONPATH=. .venv/bin/python scripts/dalton/ops/prod/migrate_automation_instructions_b4.py \
  --rollback \
  --archive "${ARCHIVE_FILE}" \
  --plan-file "<plan_1.json>" \
  --plan-file "<plan_2.json>"
```

**预期输出**：`--dry-run` 打印批次守卫校验通过、当前持锁分支（`Branch A` / `B` / `C`）与拟恢复文件清单且退出码为 `0`；正式回滚末尾打印 `ROLLBACK_B4_OK: restored b3b_steady from <SNAP_B4_DIR>`。

### 3.3 按实际持锁方的三种恢复分支与三处中断点重跑机制

`rollback_batch4_connectors.sh` 获取 `.ops.lock` 后在锁内调用 `preflight.py verify-rollback-target` 校验当前批次、未完成操作及快照路径，拒绝误传旧快照或跨批调用；随后在首次写入 `handoff-journal.json` 之前先完成存档、计划摘要归属与缺存档只读 `--verify-unapplied` 校验（该窗口内任一拒绝或信号中断均原样退出，对日志、指针、准入闸与服务零改动）；校验全部通过后再原子写入 `operation=rollback_b4`、`completed=false`，落闸并确认后端空闲；再以内核 `.alphaengine.owner.lock` 实际锁状态与持锁方元数据为主判断恢复分支（当锁状态未知、持锁方无法确认或与健康检查矛盾/超时时，保持暂停准入与服务现状并立即报错退出，跳过拆装）：

1. **分支 A（`:8951` 当前持有 `.alphaengine.owner.lock`）**：先排空并停服非持锁方 `:8960`，再对持锁方 `:8951` 完成 Guidepoint `TTL <= 60s` 受控刷新与 `POST :8951/admin/alphaengine/prepare-handoff`（核验 HTTP 返回与磁盘持久化回执均匹配当前 `operation_id`、`wal_checkpoint_busy == 0`），随后停服 `:8951` 并确认双锁释放。
2. **分支 B（`:8960` 仍持有 `.alphaengine.owner.lock`，即正向早期中断）**：先对 AlphaEngine 待命态的 `:8951` 完成 Guidepoint 临期刷新与停服；若 `:8960` 配置与 `SNAP_B4_DIR` 一致且处于健康未封存态则直接保留在线，否则先对持锁的 `:8960` 执行 `drain-bridge` 与 `prepare-handoff` 确认 `handoff_ready == true` 与磁盘回执后再停服重载。
3. **分支 C（双端均停且内核锁已确认空闲）**：核对当次 `operation_id` 磁盘收尾回执；匹配 `sealed == true` 且 `wal_checkpoint_busy == 0` 直接还原拉起；缺少有效回执时原样保留 `.sqlite3`、`.sqlite3-wal` 与 `.sqlite3-shm` 文件，交由目标进程 `:8960` 持锁启动后完成原生 WAL 恢复、`PRAGMA quick_check(1)`、`PRAGMA wal_checkpoint(TRUNCATE)` 及五字段对账。

脚本对三处关键中断点均支持原命令幂等重跑收敛：
- **暂停准入后立即中断（`active_batch == "b3b"`、`pending_transition` 为 `b3b → b4`）**：脚本复核 `:8960` 仍持锁且未封存、线上配置与 `SNAP_B4_DIR` 一致、且 `b3b_steady` 探针与前端版本全部通过后，跳过停服、快照还原与容器重建，直接清空 `pending_transition`、开放准入并写 `completed=true`。
- **`restore_cutover_snapshot()` 完成后中断**：`restore_cutover_snapshot()` 原样保留线上 `handoff-journal.json`（`operation=rollback_b4`、`completed=false` 及已登记的定时任务迁移存档信息），重跑脚本继续完成存档核验/回滚、服务拉起、容器重建、探针核验与收尾。
- **`baseline-snapshot.json` 指针更新后、开放准入前中断**：重跑脚本识别 `handoff-journal.json` 中 `operation=rollback_b4` 且 `completed=false`，幂等复核 `b3b_steady` 探针（含四项入库预览与 AI Finance `prepare`）及前端版本后直接开放准入并置 `completed=true`。

### 3.4 回滚后验收

回滚输出 `ROLLBACK_B4_OK` 后，执行以下复核确认完全回到 `b3b_steady` 稳态：

```bash
.venv/bin/python scripts/dalton/ops/prod/preflight.py probe-services \
  --repo "$(pwd)" \
  --home "${HOME}" \
  --target b3b-steady && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py baseline-read --repo "$(pwd)" && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py journal-read --repo "$(pwd)"
```

**预期输出**：`probe-services --target b3b-steady` 全部探针（含 `:8951` 直连与入库预览、`:8960` AlphaEngine 与入库转发预览、`ai_finance_prepare` 以及 `:8000/health`）均打印 `[OK]`；`baseline-snapshot.json` 中 `active_batch == "b3b"`、`rollback_snapshot_dir == null`、`pending_transition == null`；`handoff-journal.json` 中 `completed == true`、`target_owner == "research_host_8951"`、`alphaengine_target_owner == "legacy_bridge_8960"`。

---

## 第四章：14 天观察期达标后的「转发退出」（`forward_migrated → discord_only`）

当第 4 批连续平稳运行满 **14 个自然日**，以第 10 步记录的 `b4-forwarding-baseline.json` 为起点，核验全 14 天观测记录完整连续（零缺失采样窗口、跨进程重启累计连续且无重置、全部必填计数字段齐备、实时 `:8960/healthz` 一致），且 `legacy_forwarded_calls_by_route`（18 条 MCP 路由）与 `legacy_forwarded_ingests_by_target`（2 条管理入库接口）相对 B4 完成基线的真实业务转发增量（`real`）全部为 `0` 后，在共享 `.ops.lock` 保护下执行转发退出：

1. 在同一 Bash 会话中获取 `.ops.lock`，运行 `check-forwarding-exit` 完整性与零转发增量核验（任一时段缺少采样、跨重启累计不连续或文件无法读取时立即返回非零并列出全部 `gaps` 与 `errors`，判定未达标）：

```bash
source scripts/dalton/ops/prod/_research_host_handoff_lib.sh && \
  rh_acquire_ops_lock "b4_forwarding_exit" && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py check-forwarding-exit \
    --repo "$(pwd)" \
    --min-days 14 \
    --json
```

2. 确认上步输出 `"ok": true`、`"eligible": true`、`"gaps": []` 且 `"errors": []` 后，将仓库根 `.env` 中的 `DALTON_BRIDGE_MCP_MODE` 从 `forward_migrated` 更新为 `discord_only`（保持 `DALTON_BATCH4_CONNECTORS_ENABLED=true` 不变）。
3. 在同一持锁会话内排空并重载 `:8960`，同步强制重建 `backend` 容器使三端配置一致：

```bash
rh_require_ops_lock_held && \
  DOMAIN="gui/$(id -u)" && \
  COMPOSE_LINES="$(.venv/bin/python scripts/dalton/ops/prod/preflight.py compose-args --repo "$(pwd)")" && \
  COMPOSE_ARGS=() && \
  while IFS= read -r line; do
    if [ -n "${line}" ]; then
      COMPOSE_ARGS+=("${line}")
    fi
  done <<< "${COMPOSE_LINES}" && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py drain-bridge \
    --repo "$(pwd)" \
    --home "${HOME}" \
    --url http://127.0.0.1:8960 \
    --timeout 240 \
    --allow-down && \
  launchctl bootout "${DOMAIN}/com.dalton.researchdata-bridge" && \
  launchctl bootstrap "${DOMAIN}" "${HOME}/Library/LaunchAgents/com.dalton.researchdata-bridge.plist" && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py wait-health \
    --url http://127.0.0.1:8960/healthz \
    --timeout 30 && \
  docker compose "${COMPOSE_ARGS[@]}" up -d --no-deps --force-recreate backend && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py wait-health \
    --url http://127.0.0.1:8000/health \
    --timeout 60
```

4. 运行分阶段桥验收脚本确认 `discord_only` 契约完全生效，最后释放 `.ops.lock`：

```bash
rh_require_ops_lock_held && \
  bash scripts/dalton/check_bridge.sh --mode discord-only && \
  rh_release_ops_lock
```

**预期输出**：第 1 步退出码 `0` 且输出 `"eligible": true`、`"gaps": []`、`"errors": []`、`"nonzero_real_calls_delta": {}`、`"nonzero_real_ingests_delta": {}`；`check_bridge.sh --mode discord-only` 输出 `ALL 6 BRIDGE CHECKS PASSED. state=b4_discord_only`，确认旧桥 `:8960` 的 MCP 入口仅暴露并放行 `discord-history` 读消息、已迁移 MCP 路由统一返回 `bridge_mcp_discord_only`、两条旧入库口返回 HTTP `410` 与 `route_migrated`，且 `:8951` 全部直连连接器正常。

**失败处理**：
- 若第 1 步 `check-forwarding-exit` 返回非零（未达标），先排查输出的 `gaps`、`errors` 或 `nonzero_real_*_delta`（修复采样中断、未衔接重启或清理遗留调用方），确认系统恢复连续健康采样后，在同一把 `.ops.lock` 下执行可核验的观察窗口重新起算（保留原第 10 步 `switch_baseline` 审计记录，并记录新的 14 天观察起点），随后释放 `.ops.lock`，待连续 14 个自然日达标后再重试本章：

```bash
rh_require_ops_lock_held && \
  .venv/bin/python scripts/dalton/ops/prod/preflight.py record-b4-forwarding-baseline \
    --repo "$(pwd)" \
    --lock-fd 8 \
    --reset-window \
    --reason "<填写本次缺口或遗留流量排查结论>" \
    --print-json && \
  rh_release_ops_lock
```

- 若退出转发后发现仍有遗留调用方依赖旧桥转发，保持或重新获取 `.ops.lock`，将 `.env` 中 `DALTON_BRIDGE_MCP_MODE` 改回 `forward_migrated` 并按第 3 步重载 `:8960` 与重建 `backend`，确认正常后释放 `.ops.lock`。

---

## 附录：多重故障与无完成标记崩溃恢复的人工处置指引

### A.1 `prepare-alphaengine-handoff` 返回 `wal_checkpoint_busy != 0`、写线程排空超时或磁盘回执校验失败

- 原持锁进程（`:8960` 或 `:8951`）仍保持在线，此时维持进程运行并排查是否有外部只读工具打开了 `alphaengine_search_cache.sqlite3`，或检查缓存目录权限与 `.alphaengine.handoff-receipt.json` 内容。
- 排除故障后，使用同一 `${OP_ID}` 重新调用 `prepare-alphaengine-handoff`，确认返回 `"handoff_ready": true`、`"wal_checkpoint_busy": 0` 且磁盘回执匹配当前 `${OP_ID}` 后再执行 `launchctl bootout`。

### A.2 双端均已停止且缺少有效收尾回执（崩溃恢复）

- 完整保留 `alphaengine_search_cache.sqlite3`、`alphaengine_search_cache.sqlite3-wal` 与 `alphaengine_search_cache.sqlite3-shm` 原文件（保持磁盘文件原样，由目标进程接管恢复）。
- 确认 `handoff-journal.json` 的 `alphaengine_target_owner` 指向目标恢复端（回滚态为 `legacy_bridge_8960`，切流态为 `research_host_8951`），确认 `.alphaengine.owner.lock` 空闲后启动目标服务，观察其日志与 `/healthz` 确认 `PRAGMA quick_check(1)`、WAL 检查点与 `bridge-usage.json` 五字段对账全部完成。

### A.3 工作树已回退或 `baseline-snapshot.json` 已回退但开闸步骤失败（及 `--keep-admission-paused` 收尾）

- 如当前终端仍持有 `.ops.lock`，先执行 `if declare -F rh_release_ops_lock >/dev/null 2>&1; then rh_release_ops_lock; fi`。
- 从固定恢复目录重跑 `bash var/dalton/cutover-snapshots/recovery-bin/rollback_batch4_connectors.sh "${SNAP_B4_DIR}"`（脚本自动识别 `pointer_already_reverted`、已回滚完成的 `automation_migration_state=rolled_back` 与未完成的 `rollback_b4` 日志，直接复核探针后开闸）。
- 若回滚时显式使用了 `--keep-admission-paused`，脚本会在 `handoff-journal.json` 写入 `phase=completed_gate_paused`、`completed=false`、`gate_state=closed` 与下一步命令；人工复核完毕后按提示执行 `gate-set --paused false`、`gate-verify --expected-paused false` 与 `journal-set phase=completed completed=true gate_state=open`，完成后日常 `deploy_main.sh` 即可恢复放行。
- 若开闸已成功而仅 `journal-set phase=completed completed=true` 写入失败，排查磁盘权限后直接运行 `preflight.py journal-set --repo "$(pwd)" phase=completed completed=true gate_state=open` 并用 `journal-read` 读回确认即可。
