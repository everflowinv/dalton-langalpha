# 渠道附件大小上限按平台放宽与全链路流式传输设计

本方案将飞书、Discord、个人微信的入站与出站附件上限拆分为按渠道独立定义，对齐各平台实际接口能力（飞书入站 `100 MB`、出站文件 `30 MB` / 图片 `10 MB`）；入站改为从平台流式读取并按固定分片直写后端主对象存储与沙箱，出站改为流式落网关临时文件再流式上传，超出平台出站上限时自动改发工作区下载链接。全部改动落在 `integrations/dalton-channel-gateway/` 与 `src/dalton/` 自有目录内，形态与能力判断分别只用 `src.dalton.profile` 与 `src.dalton.capabilities`。

## 1. 各渠道上限与官方依据

| 渠道 | 入站单文件 / 单消息总计 | 出站文件 / 图片 / 单轮总计 | 官方文档依据 |
|---|---|---|---|
| **飞书** (`feishu`) | `100 MB` / `200 MB` | `30 MB` / `10 MB` / `90 MB`（`10~30 MB` 图片自动走文件接口） | 飞书开放平台服务端 API（同步载于 `@larksuiteoapi/node-sdk@1.74.0` `lib/index.js` 官方接口注释）：①「获取消息中的资源文件」`GET /open-apis/im/v1/messages/:message_id/resources/:file_key`（`open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message-resource/get`，`:67728`）限 `100 MB` 以内；②「上传文件」`POST /open-apis/im/v1/files`（`.../im-v1/file/create`，`:67695`）限 `30 MB`；③「上传图片」`POST /open-apis/im/v1/images`（`.../im-v1/image/create`，`:67443`）限 `10 MB`，超 `10 MB` 官方建议走上传文件接口。 |
| **Discord** (`discord`) | `100 MiB` / `200 MiB` | `10 MiB` / `10 MiB` / `30 MiB`（遇 `413` 或错误码 `40005`/`50045` 自动转链接） | Discord 开发者文档（`discord.com/developers/docs/reference#uploading-files`）：付费 Nitro 用户可发送 `500 MiB~1 GiB` 附件，入站取 `100 MiB` 对齐飞书并留足 `RELAY_MAX_BYTES = 256 MiB` 余量；Bot 账号仅享基础上传额度（私聊与普通频道默认 `10 MiB`；群频道在网关侧统一发网页深链）。 |
| **个人微信** (`weixin`) | `20 MiB` / `50 MiB`（密文 `+16 B`） | `20 MiB` / `10 MiB` / `50 MiB` | 个人微信 iLink 协议缺乏公开官方文档，拆为独立常量保持 `20 MiB`，**需 lead 核实**是否调整。 |

## 2. 后端现有入站接口与对象存储流式能力核查

1. **当前渠道入站调用的后端接口**：网关 `uploadWorkspaceFile`（`backend-client.ts:3002-3077`）调用 `POST /api/v1/workspaces/{workspace_id}/files/upload?path=...`（`src/server/app/workspace_files/crud.py:1494-1693`）。
   - **当前大小上限**：`crud.py:1596-1600` 取 `min(MAX_UPLOAD_BYTES, scan_cap_bytes)`，开启主桶时为 `RELAY_MAX_BYTES = 256 MiB`（`_shared.py:203`、`src/server/database/blob_keys.py:48`），仅内联库时为 `INLINE_MAX_BYTES = 100 MiB`（`blob_keys.py:43`）。
   - **当前流式状态**：整包内存缓冲。FastAPI `UploadFile` 先写临时盘，`crud.py:1605-1606` 在 `held_bytes_budget`（单 worker `512 MiB`）内调用 `read_capped(file, upload_cap)`（`src/server/utils/uploads.py:20-50`）把全文读成单个 `bytes` 驻留内存，再调 `sandbox.aupload_file_bytes`（`:1629, 1680`）整块送入沙箱。
2. **对象存储与沙箱流式 / 分片现状**：**底层已具备完整分片与流式能力**。
   - **主桶 S3 分片接口**（`src/utils/storage/s3_compatible.py`）：已提供 `open_multipart_upload`（`:337`）、`upload_part`（`:386`）、`list_uploaded_parts`（`:463`）、`complete_multipart_upload`（`:514`）、存储服务端免回流复制 `copy_object`（`:416`）与流式哈希校验 `sha256_object`（`:537`），主桶已配 `uploads/` 2 天过期规则（`workspace-file-storage.md` §1.5）。
   - **沙箱与读取流式基建**：`src/dalton/services/chat_uploads.py:946-1142, 3333-3601` 已跑通 `Semaphore` 限并发 `8 MiB` 分片接流 + `pull_direct` / `4 MiB` 分块落盘沙箱；`src/dalton/workspace_file_stream.py:77-220, 522` 与 `src/dalton/streaming_redactor.py:184` 已提供沙箱内流式算哈希（`_live_file_digest_command`）、`8 MiB` 切片读存储（`resolve_stored_byte_range`）和字节级流式脱敏（`StreamingSecretRedactor`）。

## 3. 全量路径清单（现状 → 改法）

| 环节 | 现状（文件:行号） | 改法 |
|---|---|---|
| **共享常量与流限长器** | `integrations/dalton-channel-gateway/src/types.ts:90-92` 全局共用 `MAX_ATTACHMENT_BYTES = 20 MB`、`MAX_TOTAL_ATTACHMENT_BYTES = 50 MB`；`shared/safe-fetch.ts:15, 232-235, 787` 将 `readStreamWithLimit` 硬封顶在 `20 MB + 16 B` 并拼成整块 `Buffer`。 | `types.ts` 定义按渠道独立的 `CHANNEL_ATTACHMENT_LIMITS` 与查询函数，扩展 `DownloadedAttachment`（增 `stream`）与 `SendFileOptions`（增 `filePath`）；`safe-fetch.ts` 改为遵循调用方 `maxBytes`，新增固定分块流式透传的 `createBoundedByteStream` 与 `safeFetchStream`。 |
| **入站下载（飞书 / Discord / 微信）** | 飞书 `channels/feishu/monitor.ts:1626` 与 `media.ts:30, 288-304, 345-346` 调 `readStreamWithLimit` 按 20 MB 读成 `Buffer`；Discord `channels/discord/index.ts:1982` 与 `inbound.ts:319, 342` 调 `safeFetchBuffer` 按 20 MB 缓冲；微信 `channels/weixin/cdn.ts:338, 365, 405` 引用共享 20 MB。 | 飞书直接将 SDK `response.getReadableStream()` 包入 `createBoundedByteStream(100 MB)` 返回流句柄（保留 502 退 `media` 重试）；Discord 改调 `safeFetchStream(100 MiB)` 返回受控流；微信 `cdn.ts` 切换至 `CHANNEL_ATTACHMENT_LIMITS.weixin`（`20 MiB`）。 |
| **入站转交后端** | `orchestrator.ts:3167, 3200-3212, 3239-3299` 按 20 MB / 50 MB 校验并持有整块 `downloaded.content`；`backend-client.ts:3002-3049`（及测试辅助 `shared/workspace-upload.ts:64`）构造内存 `Blob` POST `/files/upload`。 | `orchestrator.ts` 改读渠道入站上限，仅在 `<= 5 MB` 常见图片时旁路留存小缓冲生成 `data_url`（超 5 MB 立即释放旁路缓冲）；`backend-client.ts` 新增 `uploadWorkspaceFileStream`，用 Node 22 `fetch(..., { method: "PUT", body: stream, duplex: "half" })` 边收边推后端。 |
| **后端入站存储与落沙箱** | `src/server/app/workspace_files/crud.py:1494-1693` 经 `read_capped` 整份读进后端内存再调 `aupload_file_bytes`。 | 新增 `src/dalton/channel_attachments.py` 与 `channels_router.py` 的 `PUT /internal/attachments/upload`：共享 `ByteBudget` 限并发（单 worker 在途记账缓冲约 `32 MiB`，另加单次传输的打包开销，附件内存有界且不随文件大小增长），迭代 `request.stream()` 增量算 SHA-256；主桶开启时 `<= 8 MiB` 直传、`> 8 MiB` 按 `8 MiB` 分片调 `s3_compatible.upload_part` 写 `uploads/{storage_user_id}/{upload_id}`（片传完即清缓冲）后经 `copy_object` 转入 `blobs/{storage_user_id}/{sha256}` 并登记 `workspace_file_blobs`（使回合末 `sync_to_db` 命中已登记摘要直接跳过二次中继读取），随后经 `pull_direct` 或 `4 MiB` 分块写入沙箱并保留微信双锁校验。 |
| **后端交付物记录与流式下载** | `src/dalton/channel_deliverables.py:58, 420-469` 遇 `> 20 MB` 直接丢弃且把全文读入内存算哈希；`:927, 944-1090`（含 `:1062`）与 `channels_router.py:1029-1061` 整份读成 `bytes` 返回。 | `TurnDeliverableRecorder` 记录上限提至 `RELAY_MAX_BYTES`（`256 MiB`），复用 `workspace_file_stream._live_file_digest_command` 在沙箱内校验路径、`FileStamp` 与 SHA-256；`download_verified_deliverable` 接收渠道 `max_bytes` 预检并改返 `StreamingResponse`（在线走 `sandbox.astream_file_bytes`、离线走 `resolve_stored_byte_range`，文本走 `StreamingSecretRedactor`）。 |
| **工作区文件下载给网关** | `backend-client.ts:3100-3115, 3243-3258, 3336, 3493`（及测试辅助 `shared/workspace-download.ts:47`、`data-task-notifications.ts:52`、`chart-snapshots.ts:1565`）按 20 MB 用 `readStreamWithLimit` 读入内存 `Buffer`。 | `backend-client.ts` 新增 `downloadToTempFile` 流式管道（`pipeline` 写入 `os.tmpdir()/dalton-gw-outbound/` 临时文件并实时卡渠道 `maxBytes`，`finally` 删除 + 启动清扫残留）；`send_message` 文件拉取同步走内部流式读取分支，网关与后端全程只驻留固定分块。 |
| **出站上传与超限改发链接** | `orchestrator.ts:11649-11653` 按 20 MB / 50 MB 拆分；`delivery-service.ts:2074-2142` 仅对 `deliverable` 降级发链接，`agent-routes.ts:511` 的 `send_message(files=...)` 超限时记 `failed`；`feishu/media.ts:29-30, 406, 459, 519`、`feishu/monitor.ts:1447`、`discord/send.ts:393`、`discord/index.ts:1945`、`weixin/cdn.ts:515` 均收内存 `Buffer`。 | `orchestrator.ts` 与 `delivery-service.ts` 改按目标渠道出站上限预检，对 `deliverable` 和 `agent_send` 统一开启超限转链接（预检超限、后端返 `413` 或平台返 `413`/`40005`/`50045` 时统一调 `buildWorkspaceFileDeepLinkLine` 发送网页工作区深链并记 `status: "linked"`）；飞书 `im.file.create` / `im.image.create` 传 `fs.createReadStream(filePath)`（文件 `30 MB`、图片 `10 MB`），Discord 传 Node 22 `fs.openAsBlob(filePath)`（`discord/rest.ts:201` 原生支持 `Blob`）。 |

## 4. 两步实施计划（每步约 1 小时、10 个文件以内）

### 第 1 步：按渠道拆分上限 + 飞书入站全链路流式（共 10 个文件，含单测）
- **改动文件**：
  1. `integrations/dalton-channel-gateway/src/types.ts`（定义 `CHANNEL_ATTACHMENT_LIMITS` 与读取函数，扩展 `DownloadedAttachment.stream`、`SendFileOptions.filePath`）
  2. `integrations/dalton-channel-gateway/src/shared/safe-fetch.ts`（放开 `readStreamWithLimit` 封顶，新增 `createBoundedByteStream` 与 `safeFetchStream`）
  3. `integrations/dalton-channel-gateway/src/channels/feishu/media.ts`（飞书 `100 MB` 流式入站与 `30 MB` 文件常量）
  4. `integrations/dalton-channel-gateway/src/channels/feishu/monitor.ts`（`:1626` 入站切流式，`:1463` 出站透传 `filePath`）
  5. `integrations/dalton-channel-gateway/src/backend-client.ts`（新增 `uploadWorkspaceFileStream` 流式 `PUT`）
  6. `integrations/dalton-channel-gateway/src/orchestrator.ts`（`:3167` 入站按渠道上限流式转发与 `<= 5 MB` 小图旁路；`:11649` 出站按渠道上限拆分附件与链接）
  7. `src/dalton/channel_attachments.py`（新建：`Semaphore(4)` 接流、`8 MiB` 分片写主桶登记 `workspace_file_blobs`、`4 MiB` 分块落沙箱与微信双锁校验）
  8. `src/dalton/app/channels_router.py`（挂载 `PUT /internal/attachments/upload`，走 `src.dalton.capabilities` 门禁）
  9. `integrations/dalton-channel-gateway/test/feishu.test.ts`（飞书 `100 MB` 流式入站与 `101 MB` 早停单测）
  10. `tests/unit/dalton/test_channel_gateway.py`（后端流式分片入主桶、登记摘要与落沙箱单测）
- **验收方法（远程 Mac 可直接运行）**：
  - 构造 `35 MiB` 流式假负载断言入站落主桶与沙箱成功且 `workspace_file_blobs` 已登记摘要，`101 MB` 流式请求立即中止并返回超限提示：
    ```bash
    DALTON_BASE_REF=HEAD ./scripts/dalton/check_hooks.sh
    pnpm --dir integrations/dalton-channel-gateway typecheck
    pnpm --dir integrations/dalton-channel-gateway test -- test/feishu.test.ts
    uv run ruff check --select F821,E9 src/dalton/channel_attachments.py src/dalton/app/channels_router.py
    uv run pytest tests/unit/dalton/test_channel_gateway.py -q
    ```

### 第 2 步：出站提额 + 临时文件流式上传 + 超限改发链接 + Discord/微信切换（共 10 个文件，含单测）
- **改动文件**：
  1. `src/dalton/channel_deliverables.py`（沙箱探针记录至 `256 MiB`；`download_verified_deliverable` 流式响应 + `StreamingSecretRedactor`）
  2. `src/dalton/app/channels_router.py`（`/internal/deliverables/download` 流式返回 + 内部工作区文件流式读取分支）
  3. `integrations/dalton-channel-gateway/src/backend-client.ts`（出站流式写入网关临时文件并校验长度与哈希）
  4. `integrations/dalton-channel-gateway/src/delivery-service.ts`（按渠道出站上限预检、`finally` 清理临时文件、`deliverable` 与 `agent_send` 统一超限/413 改发网页深链并记 `status: "linked"`）
  5. `integrations/dalton-channel-gateway/src/channels/feishu/media.ts`（`fs.createReadStream(filePath)` 流式上传，文件 `30 MB` / 图片 `10 MB`）
  6. `integrations/dalton-channel-gateway/src/channels/discord/inbound.ts`（`:319, 342` 切换 `safeFetchStream` 与 `100 MiB` 入站上限）
  7. `integrations/dalton-channel-gateway/src/channels/discord/index.ts`（`:1945, 1982` 接入 Discord 入站上限与出站 `filePath`）
  8. `integrations/dalton-channel-gateway/src/channels/discord/send.ts`（`fs.openAsBlob(filePath)` 流式上传并识别 `40005`/`50045` 超限码；同步在 `weixin/cdn.ts` 切独立常量时合并网关单测，总计保持 10 个文件内）
  9. `integrations/dalton-channel-gateway/test/feishu.test.ts`（`25 MB` 直发、`12 MB` 图片转文件、`35 MB` 自动与 `send_message` 双路径转深链及临时文件清零单测）
  10. `tests/unit/dalton/test_channel_phase2_batch1.py`（`> 20 MB` 交付物沙箱探针登记与流式脱敏下载单测）
- **验收方法（远程 Mac 可直接运行）**：
  - 验证飞书 `25 MB` 文件返回 `status: "sent"`、`35 MB` 文件在自动附带与 `send_message(files=...)` 均发出网页工作区深链且返回 `status: "linked"`、Discord `40005` 自动转链接、临时目录零残留：
    ```bash
    DALTON_BASE_REF=HEAD ./scripts/dalton/check_hooks.sh
    pnpm --dir integrations/dalton-channel-gateway typecheck
    pnpm --dir integrations/dalton-channel-gateway test -- test/feishu.test.ts test/discord.test.ts test/weixin.test.ts
    uv run ruff check --select F821,E9 src/dalton/channel_deliverables.py src/dalton/app/channels_router.py
    uv run pytest tests/unit/dalton/test_channel_phase2_batch1.py tests/unit/dalton/test_channel_gateway.py -q
    ```

## 5. 需要用户决定的事项（共 3 项）

1. **出站超限改发的下载链接形态**
   - **推荐**：复用现有需登录的网页工作区深链 `buildWorkspaceFileDeepLinkLine`（`📎 文件名 — 请前往网页查看：[文件名](url)`），登录后在线预览或经 60 秒 `dl_token` 流式下载，安全边界与群聊、HTML 交付物一致且零新增鉴权面。
   - **备选**：签发带较长时效（如 24 小时）的免登录签名直下链接，手机端点击更直接，但聊天消息被转发时有效期内均可下载。
2. **Discord 与个人微信的渠道上限取值**
   - **推荐**：Discord 入站设为 `100 MiB`、出站设为 Bot 基础值 `10 MiB`（遇 `413`/`40005`/`50045` 自动转链接）；个人微信 iLink 保持独立常量 `20 MiB`（待 lead 核实后再调）。
   - **备选**：Discord 入站放宽至 `200 MiB`（对齐网页端聊天大文件上限），或同步调整个人微信上限。
3. **单条消息多附件总大小预算**
   - **推荐**：入站单消息总上限由 `50 MB` 提至 `200 MB`（最多 10 个文件），出站单轮自动附带总上限提至 `90 MB`（如飞书单轮最多附带 3 个 `30 MB` 文件，其余自动转为网页深链）。
   - **备选**：维持出站单轮总上限 `50 MB`，优先缩短单轮回复等待时长。
