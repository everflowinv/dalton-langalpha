# 确定性数据任务层（Data Jobs）

这页讲清 Dalton 确定性数据任务层 `manifest.yaml` 的字段契约、容器（`container`）和宿主机（`host`）双执行器、内存准入保护，以及任务跑完后的监控面板自动发布链路。

## 1. 总开关与架构边界

- **是否可用由能力 `CapabilityId.DATA_JOBS` 决定**（`src/dalton/capabilities.py`）：Everflow 形态默认开启，独立核心安装默认关闭。能力开启时调度循环启动，数据任务的接口与「自动化」页里的数据任务条目可用。开关按这个顺序取值：环境变量 `DALTON_CAP_DATA_JOBS=true|false`、`DALTON_DATA_JOBS_ENABLED`、配置文件的 `capabilities.data_jobs`、配置文件的 `data_jobs.enabled`（`src/dalton/dalton.yaml` 里是 `true`）、形态默认值。
- **内存保护**：最低空闲内存保护阈值 `min_free_mem_mb: 1280`。
- **单任务默认安全阀**：登记在 `plugins/dalton_data/data_jobs/manifest.yaml` 里的任务（当前共 42 项）默认都以 `enabled: false` 合入。真正在不在生产跑，看数据库 `dalton_data_task_defs` 表的运行期开关，免得合一次代码就把新任务意外拉起来。
- **表结构**：迁移 `d029_data_tasks` 建了三张表——`dalton_data_task_defs`（任务定义同步）、`dalton_data_task_slot`（调度槽位防重）和 `dalton_data_task_runs`（执行历史与输出摘要）。

## 2. Manifest 字段契约（`DataTaskManifestEntry`）

每条任务都在 `plugins/dalton_data/data_jobs/manifest.yaml` 里定义，由 `src/dalton/data_jobs/manifest.py:DataTaskManifestEntry` 校验加载。这个文件存在就读；核心发布包剔除了 `plugins/dalton_data/`，此时读核心自带的空清单 `src/dalton/data_jobs/manifest.yaml`。同目录的 `everflow_defaults.yaml`（通知目标等默认值）和 `workspace.dalton.yaml`（容器内工作目录）也是存在就读；临时任务容器以只读方式挂载这个目录。

| 字段 | 含义与类型 | 用途说明 |
|---|---|---|
| `task_code` / `job_key` | 唯一编号（如 `T5`、`T85`）与短键名（如 `cn-intraday`） | 关联监控面板绑定与调度台账主键 |
| `title` | 任务中文说明 | 展示在 Settings / System Jobs 视图 |
| `batch_no` | 迁移批次号（`1`–`4`） | 记下这条任务属于哪个迁出批次 |
| `runner` | `"container"` \| `"host"` | 指定走独立临时 Docker 容器还是宿主任务守护进程 |
| `host_mode` | `"mirror"` \| `"run"` \| `null` | `runner="host"` 时的运行模式 |
| `cron` / `timezone` | Cron 表达式与 IANA 时区 | 比如 `"45 17 * * 1-5"` 和 `"Asia/Shanghai"`；可选 `cutover_cron` / `cutover_timezone` |
| `timeout_seconds` | 超时秒数 | 没填时用 `DEFAULT_TIMEOUT_SECONDS = 1800`；还支持 `no_output_timeout_seconds`（无输出超时）和 `output_max_bytes` |
| `cwd` | 执行工作目录（清单显式填写的路径照用；默认值与工作区占位符按环境变量 `DALTON_DATA_TASK_CONTAINER_WORKSPACE` → Everflow 叠加配置 → 核心默认 `/workspace` 解析，容器 `HOME` 核心默认 `/home/dalton`，见 `src/dalton/data_jobs/task_config.py`） | 容器里会映射到受管工作副本目录 |
| `command` / `command_argv` | Shell 命令串与显式 `argv` 列表 | 容器里用 `/app/.venv/bin/python`（`CONTAINER_PYTHON_BIN`）跑 Python 脚本 |
| `secret_names` / `env` | 要注入的 Vault 密钥名列表与明文环境字典 | URL 等非敏感环境声明在 `env` 里 |
| `freeze_paths` | 产物冻结路径 glob 列表 | 任务跑完后核对关键数据和 HTML 输出 |
| `notify_enabled` / `enabled` | 默认通知开关与初始启用状态 | 控制跑完要不要发通知、要不要自动排期 |
| `final_failure_alert` | 布尔，默认 `true` | 运行以失败结束（当天的重试都用完）后，向部署的运维通知目标发一条失败提醒，每个任务每天一条，与任务自己的推送开关无关。运维通知目标是部署级设置 `DALTON_OPS_NOTIFY_TARGETS`，由管理员在后台维护（`src/dalton/ops_notify_targets.py`）。任务已有自己的失败提醒（例如看板发布失败提醒）时写 `false` |
| `payload_source` | `"outbox_file"`（默认）\| `"stdout_json"` \| `"stdout_markdown"` \| `"stdout_text"` \| `"none"` | 通知内容从哪取：脚本写的 outbox 文件、标准输出里的 JSON / Markdown / 纯文本；`"none"` 表示不从标准输出取通知内容（脚本自己写出的 outbox 仍会读取；发不发由 `notify_enabled` 等决定） |
| `text_attachments` | 列表，取值 `".md"`、`".txt"`（默认空） | 通知可附带的非图片文件类型；图片总是可以附带 |
| `evaluator` | 判定器名 \| `null`（默认） | 退出码 0 之后再做的成败核对。核心提供 `"cn_leverage"`、`"megacap_relative_signal"`、`"sentiment_dashboard"`（`src/dalton/data_jobs/evaluators.py:EVALUATOR_REGISTRY`）；部署在清单旁的 `evaluators.py` 里登记自己的判定器（`EVALUATORS`，如 Everflow 的 `"bbg_data_pull"`），核心按文件路径加载并合并。留空时退出码 0 即成功 |
| `exit_failure_markers` | 字符串列表（默认空） | 运行以非零退出码结束、输出里又没有 JSON 失败原因时，输出中出现的第一个标记文本就是这次失败的原因和失败码 |
| `host_command` | `"manifest"`（默认）\| `"bridge"` | `runner="host"` 时由谁定命令：默认把清单的 `command_argv` 和 `cwd` 发给宿主任务守护进程；`"bridge"` 让宿主任务运行器跑它内置的命令 |
| `monitor_panels` | 面板列表（默认空），每项含 `slug`、`title`、`category`、`rel_dir` 等 | 任务跑完后发布哪些看板面板，字段见 [monitors.md](./monitors.md) §3 |
| `monitor_failure_state_dir` | 数据目录下的相对路径 \| `null`（默认） | 面板发布失败时，从这个目录的 `index_meta.json`、`status.json` 读出数据日期与失败原因，补进失败提示 |
| `message_builder` | 拼装器名 \| `null`（默认） | 把运行输出拼成要发的消息。核心提供 `"plain_text"`、`"announce_stdout"`（`src/dalton/data_jobs/batch3_messages.py:MESSAGE_BUILDERS`）；部署在清单旁的 `builders.py` 里登记自己的拼装器和发送后写回（`MESSAGE_BUILDERS`、`DELIVERY_WRITEBACKS`），核心按文件路径加载并合并。留空时按 `payload_source` 取到的内容原样发送 |
| `message_target` | `{channel: "discord" \| "feishu", env: <设置名>}` \| `null` | 拼好的消息发到哪：`env` 写保存目标编号的设置名，取值依次读环境变量、工作区 `config/data_tasks.env`、部署默认值 `everflow_defaults.yaml` |
| `discord_mirror` | 运行目录下的相对路径 \| `null`（默认） | 写上部署写回（`DELIVERY_WRITEBACKS`）记下的 Discord 副本快照路径（如 `writeback/<名字>.json`）后，主消息发出时再把这份副本发到快照记录的目标；留空时只发主消息 |

清单顶层还有三个字段：

- `forwarded_env`：任务脚本需要的设置。每项是一个设置名，或「设置名 + 旧名」的列表。它们与各任务的 `message_target.env` 一起转发进临时任务容器，也是 `scripts/dalton/seed_openclaw_data.sh` 预检要求写进 `config/data_tasks.env` 的必填键（`manifest.manifest_required_env_specs`）。核心自己转发的设置名见 `task_config.CORE_DATA_TASK_KEY_SPECS`。
- `forwarded_env_optional`：同样转发进任务容器的设置名；脚本在没设置时用自己的默认值，预检不要求。
- `automation_skip_chat_env`：一个设置名及其旧名，第一个有值的设置给出一个飞书群。部署自己的卡片脚本往这个群发卡片并负责镜像，所以发往这个群的自动化完成通知直接跳过（跳过码 `chat_mirror_pending`）。

## 3. 容器执行器与宿主机执行器

- **容器执行器（`src/dalton/data_jobs/container_runner.py`）**：
  - 调度器通过 `aiodocker`（`docker.sock`）为每次运行拉起**独立的临时 Docker 容器**（`dalton-dt-<job_key>-<run_id8>`，镜像默认 `dalton-langalpha-backend`），并加上资源与挂载硬限：内存硬限 `1 GiB`（`Memory = MemorySwap = 1 GiB`）、CPU 限额 `2.0` 核（`NanoCpus`）、进程上限 `PidsLimit = 256`、读写挂载 `var/dalton/openclaw-data` 到解析后的工作区挂载路径（核心默认 `/workspace`，Everflow 由叠加配置指定）、只读挂载 `var/dalton/run-secrets/<run_id>` 和宿主机 `src/`（`/app/src`），再加上 `16 MiB` `tmpfs`（`/run/dalton-outbox`，`src/dalton/data_jobs/runner_wrapper.py:DEFAULT_TMPFS_OUTBOX_DIR`）。排查任务日志和容器资源占用时，直接看对应的临时任务容器。
  - **并发与内存保护**：`src/dalton/data_jobs/scheduler.py` 在派发前检查宿主机或容器可用空闲内存不少于 `min_free_mem_mb`（`1280` MiB），防止多个大内存行情计算或绘图脚本同时拉起来把机器打爆。
- **宿主机执行器（`src/dalton/data_jobs/host_runner.py`）**：
  - 用来跑必须在宿主机执行的任务，比如要通过 SSH 触发另一台机器刷新数据、或要读取宿主机本地文件的任务；清单里 `runner: "host"` 的任务走这里，其余走容器。Everflow 生产当前的宿主机任务清单见 [scripts/dalton/ops/prod/README.md](../../../scripts/dalton/ops/prod/README.md)「宿主机任务」。
  - 请求发给宿主任务守护进程（`scripts/dalton/ops/prod/host_task_daemon.py`，`launchd` 服务 `com.dalton.host-task-daemon`，`127.0.0.1:8952`，地址由 `DALTON_HOST_RUNNER_URL` 指定）的 `/internal/data-tasks/host-run` 与 `/internal/data-tasks/host-kill`，用 **`DALTON_HOST_TASK_ADMIN_TOKEN`**（未设置时用 `DALTON_BRIDGE_ADMIN_TOKEN`）鉴权，同时通过 `Authorization: Bearer` 和 `X-Dalton-Host-Task-Token` 发送，守护进程由 `_require_admin_token` 校验。Everflow 形态未设置 `DALTON_HOST_RUNNER_URL` 时，请求改发旧研究数据桥 `researchdata_bridge.py` 的同名路由（`DALTON_BRIDGE_ADMIN_TOKEN` + `X-Dalton-Bridge-Token`）；设置后旧桥停用内置宿主任务。执行端只按任务 `secret_names` 从解密通道按需注入指定密钥，其余宿主机凭据一律剥掉。
  - **宿主机任务通知投递**：宿主机定时任务运行结束后，调度器同样通过 `read_run_artifacts` 读取宿主任务运行器留在 `.dalton-runs/<run_id>/outbox.json` 中的投递载荷再发通知；无通知产物时正常跳过投递，严格读取或校验运行元数据（`outbox.json`、`frozen_manifest.json`）报出 `SafeFsError` 时（包括符号链接、文件打开失败、内容解析或校验失败），与容器任务一致按 `invalid_run_metadata:<错误码>` 记失败。

## 4. 任务调度与面板自动发布联动

`src/dalton/data_jobs/scheduler.py` 按 `cron` 和 `timezone` 生成时间槽（`dalton_data_task_slot`），确保同一分钟槽只触发一次：

1. 任务跑完成功后，把状态写进 `dalton_data_task_runs`。
2. 调度器立刻调用 `maybe_publish_data_job_monitor(job_key)`，查这个 `job_key` 有没有在 `src/dalton/monitors/data_job_registry.py:MONITOR_DATA_JOB_REGISTRY` 登记面板绑定。
3. 只要有绑定且 `DALTON_ARTIFACT_PUBLISHING_ENABLED` 开着，就自动校验目标 HTML 和静态文件，把新版本发到对应监控面板（见 [monitors.md](./monitors.md)），一条龙完成发布。

## 5. 数据缺口上报（`data_gaps.json`）

任务脚本执行成功但部分数据缺失或降级时，可在当次运行目录写出 `data_gaps.json`，让运行记录保留缺口明细而状态仍记为成功（所有数据任务通用，清单里无需声明）。

- **位置**：`<数据目录>/.dalton-runs/<run_id>/data_gaps.json`（与 `outbox.json` 同目录）：
  - 容器任务脚本使用 `$OPENCLAW_WORKSPACE/.dalton-runs/$DALTON_RUN_ID/data_gaps.json`；
  - 宿主机任务脚本使用已注入的环境变量 `$DALTON_RUN_DIR/data_gaps.json`。
- **字段**：UTF-8 编码的 JSON 数组，最多保留 20 条，每个字符串字段最多保留 200 字：

| 字段 | 必填 | 类型 | 说明 |
|---|---|---|---|
| `item` | 是 | `string` | 缺失或降级的数据项短句 |
| `reason` | 是 | `string` | 缺失或降级原因短句 |
| `source` | 否 | `string` | 数据来源或脚本标识 |

- **示例**：

```json
[
  {
    "item": "韩国信用余额",
    "reason": "接口超时",
    "source": "kr-leverage"
  },
  {
    "item": "北向资金",
    "reason": "最新交易日尚未发布"
  }
]
```

- **读取与合并**：运行以 `succeeded` 结束时，调度器读取 `data_gaps.json` 并与评估器的 `warnings` 一并写入 `dalton_data_task_runs.data_gaps`。文件缺失、为空或为空数组时运行照常完成，若评估器有 `warnings` 仍会写入 `data_gaps`，两者均为空时 `data_gaps` 保持为空（`NULL`）；文件格式无效时记录一条 `WARNING` 日志并跳过文件内容，评估器 `warnings`（如有）照常写入，运行照常完成。运行以失败或超时结束时仅记录失败原因，`data_gaps` 保持为空。
