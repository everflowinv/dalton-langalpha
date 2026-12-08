/**
 * Write Feishu OpenAPI routes (`doc/create`, `doc/append`, `doc/grant`):
 * - Markdown conversion, block sanitization, and 1000-block batched descendant
 *   insertion with `outcome: "unknown" | "rejected"` classification;
 * - Post-insert failure isolation (readback / image binding failures return
 *   HTTP 200 with `document_id` + `url` so callers never duplicate writes);
 * - Per-operation deployment lease checks before every batch insert, image
 *   upload/PATCH, and permission grant;
 * - Two-stage user permission grant (`bound_openid` / `lookup -> openid -> email`)
 *   with stage+error-code-only logging, and optional non-blocking `grant_chat_id`;
 * - Scoped re-grant (`doc/grant`) backed by `FeishuDocRegistry`.
 */

import {
  createSubsystemLogger,
  redactCredentialString,
  type SubsystemLogger,
} from "../shared/logger.js";
import {
  asString,
  asTrimmedString,
  cleanLogField,
  FEISHU_MAX_PAGES,
  FEISHU_PAGE_SIZE,
  FeishuApiError,
  type FeishuGrantPhase,
  type FeishuOpenApiClient,
  isFeishuOutcomeUnknown,
  isPlainRecord,
  parseFeishuToken,
  resolveFeishuDocument,
  sanitizeFeishuResponsePreview,
} from "./client.js";
import { FeishuDocRegistry, normalizeFeishuOpenId } from "./doc-registry.js";
import {
  bindDocxImages,
  extractMarkdownImageRefs,
  type FeishuImageBindOutcome,
  type FeishuRemoteImageFetchOptions,
  sanitizeImageRefForOutput,
} from "./image-bind.js";
import type {
  FeishuOpenApiService,
  FeishuRouteResult,
} from "./read-routes.js";

export const FEISHU_WRITE_ROUTE_PATHS = {
  docCreate: "/internal/feishu/doc/create",
  docAppend: "/internal/feishu/doc/append",
  docGrant: "/internal/feishu/doc/grant",
} as const;

export const FEISHU_DOC_WRITE_BODY_MAX_BYTES = 30 * 1024 * 1024;
export const FEISHU_DOC_WRITE_BODY_TIMEOUT_MS = 60_000;
export const FEISHU_DOC_GRANT_BODY_MAX_BYTES = 256 * 1024;
export const FEISHU_DOC_GRANT_BODY_TIMEOUT_MS = 15_000;
export const FEISHU_DESCENDANT_MAX_BLOCKS = 1_000;

const FEISHU_WRITE_PATH_SET: ReadonlySet<string> = new Set(
  Object.values(FEISHU_WRITE_ROUTE_PATHS),
);
const FEISHU_LARGE_WRITE_PATH_SET: ReadonlySet<string> = new Set([
  FEISHU_WRITE_ROUTE_PATHS.docCreate,
  FEISHU_WRITE_ROUTE_PATHS.docAppend,
]);

const FEISHU_BLOCK_READONLY_KEYS: ReadonlySet<string> = new Set(["merge_info"]);
const FEISHU_BLOCK_TYPE_TABLE = 31;
const FEISHU_BLOCK_TYPE_TABLE_CELL = 32;
const FEISHU_TABLE_WRITABLE_PROPS = [
  "row_size",
  "column_size",
  "column_width",
] as const;

const FEISHU_CHAT_ID_RE = /^oc_[A-Za-z0-9]{16,64}$/;
const FEISHU_OPEN_ID_RE = /\bou_[A-Za-z0-9_-]+/g;
const FEISHU_AUTH_TOKEN_RE =
  /\b(?:(?:t|u)-[A-Za-z0-9._-]{6,}|cli_[A-Za-z0-9._-]{6,})\b/gi;
const FEISHU_MEMBER_NOT_EXIST_RE =
  /(?:user|member|account)\s+not\s+(?:exist|found)|用户不存在|成员不存在|账号不存在/i;

// Verified permission-class business codes; kept empty unless backed by
// production proof so unverified codes never misroute the email fallback.
const FEISHU_GRANT_PERMISSION_CODES: ReadonlySet<string> = new Set();
const FEISHU_GRANT_FALLBACK_CLASSES: ReadonlySet<string> = new Set([
  "identity",
]);

function assertLeaseReady(isLeaseReady?: () => boolean): void {
  if (isLeaseReady && !isLeaseReady()) {
    throw new FeishuApiError("gateway_lease_lost", "gateway lease lost");
  }
}

export function isFeishuWriteRoute(pathname: string): boolean {
  return FEISHU_WRITE_PATH_SET.has(pathname);
}

export function isFeishuLargeWriteRoute(pathname: string): boolean {
  return FEISHU_LARGE_WRITE_PATH_SET.has(pathname);
}

export function isValidFeishuChatId(raw: string): boolean {
  return FEISHU_CHAT_ID_RE.test(raw);
}

export function feishuDocUrl(
  documentId: string,
  nodeToken = "",
  domain?: string,
): string {
  const normalizedDomain = (domain ?? "").trim();
  let docBase: string;
  if (!normalizedDomain || normalizedDomain === "feishu") {
    docBase = "https://feishu.cn";
  } else if (normalizedDomain === "lark") {
    docBase = "https://larksuite.com";
  } else {
    docBase = normalizedDomain.replace(/\/+$/, "").replace("://open.", "://");
  }
  return nodeToken
    ? `${docBase}/wiki/${nodeToken}`
    : `${docBase}/docx/${documentId}`;
}

/**
 * Cleans a markdown-converted docx block for the descendant-insert endpoint:
 * - drops `parent_id` on every block;
 * - normalizes a table cell's string `children` into an array;
 * - rebuilds a table block's `table.property` keeping only writable layout
 *   fields (`row_size`, `column_size`, `column_width`);
 * - recursively strips read-only keys (`merge_info`).
 */
export function sanitizeFeishuBlock(block: unknown): unknown {
  if (Array.isArray(block)) {
    return block.map((item) => sanitizeFeishuBlock(item));
  }
  if (!isPlainRecord(block)) {
    return block;
  }

  const clean: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(block)) {
    if (key === "parent_id") {
      continue;
    }
    clean[key] = value;
  }

  const blockType = clean.block_type;
  if (
    blockType === FEISHU_BLOCK_TYPE_TABLE_CELL &&
    typeof clean.children === "string"
  ) {
    clean.children = [clean.children];
  }

  if (blockType === FEISHU_BLOCK_TYPE_TABLE && isPlainRecord(clean.table)) {
    const rawProp = isPlainRecord(clean.table.property)
      ? clean.table.property
      : {};
    const rebuilt: Record<string, unknown> = {};
    for (const propKey of FEISHU_TABLE_WRITABLE_PROPS) {
      if (propKey in rawProp && rawProp[propKey] !== undefined) {
        rebuilt[propKey] = rawProp[propKey];
      }
    }
    clean.table = { property: rebuilt };
  }

  const out: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(clean)) {
    if (FEISHU_BLOCK_READONLY_KEYS.has(key)) {
      continue;
    }
    out[key] = sanitizeFeishuBlock(value);
  }
  return out;
}

export interface DescendantInsertBatch {
  childrenIds: string[];
  descendants: Array<Record<string, unknown>>;
}

function collectSubtreeBlockIds(
  rootId: string,
  byId: ReadonlyMap<string, Record<string, unknown>>,
): string[] {
  const ordered: string[] = [];
  const visited = new Set<string>();
  const stack: string[] = [rootId];

  while (stack.length > 0) {
    const currentId = stack.pop()!;
    if (!currentId || visited.has(currentId)) {
      continue;
    }
    const block = byId.get(currentId);
    if (!block) {
      continue;
    }
    visited.add(currentId);
    ordered.push(currentId);

    const children = block.children;
    if (Array.isArray(children)) {
      for (let i = children.length - 1; i >= 0; i -= 1) {
        const cid = asString(children[i]);
        if (cid && !visited.has(cid)) {
          stack.push(cid);
        }
      }
    } else if (
      typeof children === "string" &&
      children &&
      !visited.has(children)
    ) {
      stack.push(children);
    }
  }
  return ordered;
}

/**
 * Splits `(childrenIds, descendants)` into batches of at most `maxBlocks`
 * blocks (default 1000) so large markdown documents never exceed Feishu's
 * descendant-insert limit.
 */
export function partitionDescendantBatches(
  childrenIds: readonly string[],
  descendants: ReadonlyArray<Record<string, unknown>>,
  maxBlocks: number = FEISHU_DESCENDANT_MAX_BLOCKS,
): DescendantInsertBatch[] {
  const limit = Math.max(1, Math.trunc(maxBlocks));
  if (descendants.length <= limit) {
    return [
      {
        childrenIds: [...childrenIds],
        descendants: [...descendants],
      },
    ];
  }

  const byId = new Map<string, Record<string, unknown>>();
  for (const block of descendants) {
    const bid = asString(block.block_id);
    if (bid) {
      byId.set(bid, block);
    }
  }

  const batches: DescendantInsertBatch[] = [];
  let currentChildrenIds: string[] = [];
  let currentBlockIds = new Set<string>();
  let currentBlocks: Array<Record<string, unknown>> = [];

  for (const rootId of childrenIds) {
    const subtreeIds = collectSubtreeBlockIds(rootId, byId);
    const additionalIds = subtreeIds.filter((id) => !currentBlockIds.has(id));

    if (
      currentChildrenIds.length > 0 &&
      currentBlocks.length + additionalIds.length > limit
    ) {
      batches.push({
        childrenIds: currentChildrenIds,
        descendants: currentBlocks,
      });
      currentChildrenIds = [];
      currentBlockIds = new Set<string>();
      currentBlocks = [];
    }

    currentChildrenIds.push(rootId);
    for (const id of subtreeIds) {
      if (!currentBlockIds.has(id)) {
        currentBlockIds.add(id);
        const block = byId.get(id);
        if (block) {
          currentBlocks.push(block);
        }
      }
    }
  }

  if (currentChildrenIds.length > 0) {
    batches.push({
      childrenIds: currentChildrenIds,
      descendants: currentBlocks,
    });
  }

  return batches;
}

export async function createFeishuDocument(
  client: FeishuOpenApiClient,
  title: string,
  folderToken = "",
): Promise<Record<string, unknown>> {
  const body: Record<string, unknown> = { title };
  if (folderToken) {
    body.folder_token = folderToken;
  }
  const data = await client.request("POST", "/open-apis/docx/v1/documents", {
    jsonBody: body,
  });
  return isPlainRecord(data.document) ? data.document : {};
}

export async function createFeishuWikiDoc(
  client: FeishuOpenApiClient,
  spaceId: string,
  title: string,
  parentNodeToken = "",
): Promise<Record<string, unknown>> {
  const body: Record<string, unknown> = { obj_type: "docx", title };
  if (parentNodeToken) {
    body.parent_node_token = parentNodeToken;
  }
  const data = await client.request(
    "POST",
    `/open-apis/wiki/v2/spaces/${encodeURIComponent(spaceId)}/nodes`,
    { jsonBody: body },
  );
  return isPlainRecord(data.node) ? data.node : {};
}

export async function convertFeishuMarkdown(
  client: FeishuOpenApiClient,
  markdown: string,
): Promise<{ blockIds: string[]; blocks: Array<Record<string, unknown>> }> {
  const data = await client.request(
    "POST",
    "/open-apis/docx/v1/documents/blocks/convert",
    {
      jsonBody: { content_type: "markdown", content: markdown },
    },
  );
  const rawIds = data.first_level_block_ids;
  const rawBlocks = data.blocks;
  const blockIds = Array.isArray(rawIds) ? rawIds.map((i) => asString(i)) : [];
  const blocks = Array.isArray(rawBlocks)
    ? rawBlocks.filter((b): b is Record<string, unknown> => isPlainRecord(b))
    : [];
  return { blockIds, blocks };
}

export async function insertFeishuDescendantsBatched(
  client: FeishuOpenApiClient,
  documentId: string,
  blockId: string,
  childrenIds: readonly string[],
  descendants: ReadonlyArray<Record<string, unknown>>,
  startIndex: number,
  options: {
    maxBlocks?: number;
    isLeaseReady?: () => boolean;
    onBatchCommitted?: (batchIndex: number) => void;
  } = {},
): Promise<Array<Record<string, unknown>>> {
  const batches = partitionDescendantBatches(
    childrenIds,
    descendants,
    options.maxBlocks,
  );
  const responses: Array<Record<string, unknown>> = [];
  let cursor = startIndex;

  for (let i = 0; i < batches.length; i += 1) {
    assertLeaseReady(options.isLeaseReady);
    const batch = batches[i]!;
    const sanitizedDescendants = batch.descendants.map(
      (b) => sanitizeFeishuBlock(b) as Record<string, unknown>,
    );
    const resp = await client.request(
      "POST",
      `/open-apis/docx/v1/documents/${encodeURIComponent(documentId)}/blocks/${encodeURIComponent(blockId)}/descendant`,
      {
        jsonBody: {
          children_id: batch.childrenIds,
          descendants: sanitizedDescendants,
          index: cursor,
        },
      },
    );
    responses.push(resp);
    options.onBatchCommitted?.(i);
    cursor += batch.childrenIds.length;
  }

  return responses;
}

export async function countFeishuRootChildren(
  client: FeishuOpenApiClient,
  documentId: string,
): Promise<number> {
  let total = 0;
  const seenPageTokens = new Set<string>();
  let pageToken: string | undefined;

  for (let page = 0; page < FEISHU_MAX_PAGES; page += 1) {
    const data = await client.request(
      "GET",
      `/open-apis/docx/v1/documents/${encodeURIComponent(documentId)}/blocks/${encodeURIComponent(documentId)}/children`,
      {
        query: {
          page_size: FEISHU_PAGE_SIZE,
          page_token: pageToken,
        },
      },
    );
    const items = data.items;
    if (Array.isArray(items)) {
      total += items.length;
    }
    const nextPageToken = asTrimmedString(data.page_token);
    if (!data.has_more || !nextPageToken || seenPageTokens.has(nextPageToken)) {
      break;
    }
    seenPageTokens.add(nextPageToken);
    pageToken = nextPageToken;
  }

  return total;
}

export function scrubFeishuMemberText(
  raw: string,
  memberIds: readonly string[] = [],
  maxLen = 120,
): string {
  const collapsed = asString(raw)
    .replace(/[\r\n\t\x00-\x1f]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  if (!collapsed) {
    return "";
  }
  let text = redactCredentialString(collapsed, Number.MAX_SAFE_INTEGER);
  for (const memberId of memberIds) {
    if (memberId) {
      text = text.split(memberId).join("[REDACTED]");
    }
  }
  text = text.replace(FEISHU_OPEN_ID_RE, "[REDACTED]");
  text = text.replace(FEISHU_AUTH_TOKEN_RE, "[REDACTED]");
  return text.slice(0, maxLen);
}

export function classifyGrantRefusal(err: FeishuApiError): string {
  if (
    err.errorCode === "gateway_lease_lost" ||
    isFeishuOutcomeUnknown(err.errorCode)
  ) {
    return "transport";
  }
  if (FEISHU_MEMBER_NOT_EXIST_RE.test(err.feishuMsg)) {
    return "identity";
  }
  if (
    err.errorCode === "feishu_http_401" ||
    err.errorCode === "feishu_http_403"
  ) {
    return "permission";
  }
  if (FEISHU_GRANT_PERMISSION_CODES.has(err.feishuCode)) {
    return "permission";
  }
  if (err.errorCode === "feishu_http_400") {
    return "parameter";
  }
  return "unclassified";
}

function buildGrantPhase(
  client: FeishuOpenApiClient,
  stage: string,
  options: {
    status: string;
    exc?: FeishuApiError;
    note?: string;
    memberIds?: readonly string[];
  },
): FeishuGrantPhase {
  const allSecrets = [
    ...(options.memberIds ?? []),
    client.appSecret,
    client.appId,
  ];
  const exc = options.exc;
  if (!exc) {
    return {
      stage,
      status: options.status,
      note: options.note ?? "",
      error_code: "",
      feishu_code: "",
      feishu_msg: "",
      detail: "",
      log_id: "",
    };
  }
  const feishuMsg = scrubFeishuMemberText(exc.feishuMsg, allSecrets, 120);
  const detail = exc.feishuMsg
    ? ""
    : scrubFeishuMemberText(exc.message, allSecrets, 160);
  return {
    stage,
    status: options.status,
    note: options.note ?? "",
    error_code: exc.errorCode,
    feishu_code: cleanLogField(exc.feishuCode, 32),
    feishu_msg: feishuMsg,
    detail,
    log_id: cleanLogField(exc.logId, 64),
  };
}

export function formatGrantPhasesSummary(
  phases: readonly FeishuGrantPhase[],
): string {
  const parts: string[] = [];
  for (const phase of phases) {
    const bits: string[] = [`${phase.stage}:${phase.status}`];
    if (phase.error_code) {
      bits.push(phase.error_code);
    }
    if (phase.feishu_code) {
      bits.push(`feishu_code=${phase.feishu_code}`);
    }
    if (phase.feishu_msg) {
      bits.push(`msg=${phase.feishu_msg}`);
    }
    if (phase.detail) {
      bits.push(`detail=${phase.detail}`);
    }
    if (phase.log_id) {
      bits.push(`log_id=${phase.log_id}`);
    }
    if (phase.note) {
      bits.push(`(${phase.note})`);
    }
    parts.push(bits.join(" "));
  }
  return parts.join(" | ");
}

/**
 * Formats grant phases for structured gateway logs: records ONLY stage names,
 * status, and error codes — never upstream free text (`feishu_msg` / `detail`)
 * or member identifiers.
 */
export function formatGrantPhasesForLog(
  phases: readonly FeishuGrantPhase[],
): string {
  const parts: string[] = [];
  for (const phase of phases) {
    const bits: string[] = [`${phase.stage}:${phase.status}`];
    if (phase.error_code) {
      bits.push(phase.error_code);
    }
    if (phase.feishu_code) {
      bits.push(`feishu_code=${phase.feishu_code}`);
    }
    parts.push(bits.join(" "));
  }
  return parts.join(" | ");
}

export async function lookupUserOpenIdByEmail(
  client: FeishuOpenApiClient,
  email: string,
): Promise<string> {
  const data = await client.request(
    "POST",
    "/open-apis/contact/v3/users/batch_get_id",
    {
      query: { user_id_type: "open_id" },
      jsonBody: { emails: [email] },
    },
  );
  const userList = data.user_list;
  const targetEmail = email.trim().toLowerCase();
  if (Array.isArray(userList)) {
    for (const item of userList) {
      if (!isPlainRecord(item)) {
        continue;
      }
      if (asTrimmedString(item.email).toLowerCase() !== targetEmail) {
        continue;
      }
      const userId = asTrimmedString(item.user_id);
      if (userId) {
        return userId;
      }
    }
  }
  return "";
}

export async function grantChatFullAccess(
  client: FeishuOpenApiClient,
  token: string,
  chatId: string,
  isLeaseReady?: () => boolean,
): Promise<void> {
  assertLeaseReady(isLeaseReady);
  await client.request(
    "POST",
    `/open-apis/drive/v1/permissions/${encodeURIComponent(token)}/members`,
    {
      query: { type: "docx", need_notification: "false" },
      jsonBody: {
        member_type: "openchat",
        member_id: chatId,
        perm: "full_access",
      },
    },
  );
}

export async function grantFullAccessWithPhases(
  client: FeishuOpenApiClient,
  token: string,
  email = "",
  openId = "",
  logger?: SubsystemLogger,
  isLeaseReady?: () => boolean,
): Promise<{ spelling: string; phases: FeishuGrantPhase[] }> {
  const boundOpenId = normalizeFeishuOpenId(openId);
  const cleanEmail = email.trim().toLowerCase();
  if (!boundOpenId && !cleanEmail) {
    throw new FeishuApiError("feishu_grant_failed", "no grant member", {
      phases: [],
    });
  }

  const phases: FeishuGrantPhase[] = [];
  const memberIds: string[] = [];
  if (cleanEmail) {
    memberIds.push(cleanEmail);
  }
  if (boundOpenId) {
    memberIds.push(boundOpenId);
  }

  const fail = (cause: FeishuApiError): FeishuApiError => {
    const summary = formatGrantPhasesSummary(phases);
    logger?.warn("feishu_grant outcome=failed", {
      stages: formatGrantPhasesForLog(phases),
    });
    const code =
      cause.errorCode === "gateway_lease_lost"
        ? "gateway_lease_lost"
        : "feishu_grant_failed";
    return new FeishuApiError(code, summary, {
      phases,
      cause,
    });
  };

  if (boundOpenId) {
    try {
      assertLeaseReady(isLeaseReady);
      await client.request(
        "POST",
        `/open-apis/drive/v1/permissions/${encodeURIComponent(token)}/members`,
        {
          query: { type: "docx", need_notification: "false" },
          jsonBody: {
            member_type: "openid",
            member_id: boundOpenId,
            perm: "full_access",
          },
        },
      );
      phases.push(buildGrantPhase(client, "bound_openid", { status: "ok" }));
      logger?.info("feishu_grant outcome=ok", {
        stages: formatGrantPhasesForLog(phases),
      });
      return { spelling: "openid", phases };
    } catch (err) {
      if (!(err instanceof FeishuApiError)) {
        throw err;
      }
      const refusalClass = classifyGrantRefusal(err);
      phases.push(
        buildGrantPhase(client, "bound_openid", {
          status: "failed",
          exc: err,
          note: `class=${refusalClass}`,
          memberIds,
        }),
      );
      if (
        !FEISHU_GRANT_FALLBACK_CLASSES.has(refusalClass) ||
        !cleanEmail
      ) {
        throw fail(err);
      }
    }
  }

  let lookedUpOpenId = "";
  try {
    assertLeaseReady(isLeaseReady);
    lookedUpOpenId = await lookupUserOpenIdByEmail(client, cleanEmail);
  } catch (err) {
    if (!(err instanceof FeishuApiError)) {
      throw err;
    }
    phases.push(
      buildGrantPhase(client, "lookup", {
        status: "failed",
        exc: err,
        memberIds,
      }),
    );
    phases.push(
      buildGrantPhase(client, "email", {
        status: "skipped",
        note: "no fallback: lookup itself failed",
      }),
    );
    throw fail(err);
  }

  phases.push(
    buildGrantPhase(client, "lookup", {
      status: "ok",
      note: lookedUpOpenId ? "found" : "not_found",
    }),
  );
  if (lookedUpOpenId && !memberIds.includes(lookedUpOpenId)) {
    memberIds.push(lookedUpOpenId);
  }

  if (lookedUpOpenId) {
    try {
      assertLeaseReady(isLeaseReady);
      await client.request(
        "POST",
        `/open-apis/drive/v1/permissions/${encodeURIComponent(token)}/members`,
        {
          query: { type: "docx", need_notification: "false" },
          jsonBody: {
            member_type: "openid",
            member_id: lookedUpOpenId,
            perm: "full_access",
          },
        },
      );
      phases.push(buildGrantPhase(client, "openid", { status: "ok" }));
      logger?.info("feishu_grant outcome=ok", {
        stages: formatGrantPhasesForLog(phases),
      });
      return { spelling: "openid", phases };
    } catch (err) {
      if (!(err instanceof FeishuApiError)) {
        throw err;
      }
      const refusalClass = classifyGrantRefusal(err);
      phases.push(
        buildGrantPhase(client, "openid", {
          status: "failed",
          exc: err,
          note: `class=${refusalClass}`,
          memberIds,
        }),
      );
      if (!FEISHU_GRANT_FALLBACK_CLASSES.has(refusalClass)) {
        phases.push(
          buildGrantPhase(client, "email", {
            status: "skipped",
            note: `no fallback: openid refusal class=${refusalClass}`,
          }),
        );
        throw fail(err);
      }
    }
  } else {
    phases.push(
      buildGrantPhase(client, "openid", {
        status: "skipped",
        note: "no fallback needed: lookup not_found",
      }),
    );
  }

  try {
    assertLeaseReady(isLeaseReady);
    await client.request(
      "POST",
      `/open-apis/drive/v1/permissions/${encodeURIComponent(token)}/members`,
      {
        query: { type: "docx", need_notification: "false" },
        jsonBody: {
          member_type: "email",
          member_id: cleanEmail,
          perm: "full_access",
        },
      },
    );
  } catch (err) {
    if (!(err instanceof FeishuApiError)) {
      throw err;
    }
    phases.push(
      buildGrantPhase(client, "email", {
        status: "failed",
        exc: err,
        memberIds,
      }),
    );
    throw fail(err);
  }

  phases.push(buildGrantPhase(client, "email", { status: "ok" }));
  logger?.info("feishu_grant outcome=ok", {
    stages: formatGrantPhasesForLog(phases),
  });
  return { spelling: `email:${cleanEmail}`, phases };
}

function buildPartialImageWarning(outcome: FeishuImageBindOutcome): string {
  const failedRefs = outcome.failed
    .slice(0, 5)
    .map((f) => `${sanitizeImageRefForOutput(f.ref) || f.block_id}（${f.reason}）`)
    .join("; ");
  return `image_bind_partial: 正文已写入，部分图片没绑上（${outcome.bound}/${outcome.total} 张图片已写入），失败的图片：${failedRefs}`;
}

export interface FeishuOpenApiWriteHandlerOptions {
  feishuOpenApi: FeishuOpenApiService;
  docRegistry?: FeishuDocRegistry;
  imageFetchOptions?: FeishuRemoteImageFetchOptions;
  descendantMaxBlocks?: number;
  isLeaseReady?: () => boolean;
  logger?: SubsystemLogger;
}

export class FeishuOpenApiWriteHandler {
  private readonly feishuOpenApi: FeishuOpenApiService;
  readonly docRegistry: FeishuDocRegistry;
  private readonly imageFetchOptions?: FeishuRemoteImageFetchOptions;
  private readonly descendantMaxBlocks: number;
  private readonly isLeaseReady: () => boolean;
  private readonly logger: SubsystemLogger;

  constructor(options: FeishuOpenApiWriteHandlerOptions) {
    this.feishuOpenApi = options.feishuOpenApi;
    this.docRegistry = options.docRegistry ?? new FeishuDocRegistry();
    this.imageFetchOptions = options.imageFetchOptions;
    this.descendantMaxBlocks =
      options.descendantMaxBlocks ?? FEISHU_DESCENDANT_MAX_BLOCKS;
    this.isLeaseReady = options.isLeaseReady ?? (() => true);
    this.logger =
      options.logger ?? createSubsystemLogger("feishu-openapi/write");
  }

  async handleDocCreate(
    body: Record<string, unknown>,
  ): Promise<FeishuRouteResult> {
    const title = asTrimmedString(body.title);
    const markdown = asTrimmedString(body.markdown);
    if (!title) {
      return { status: 400, data: { ok: false, error: "title_required" } };
    }
    if (!markdown) {
      return { status: 400, data: { ok: false, error: "markdown_required" } };
    }

    const rawGrantChatId = body.grant_chat_id;
    const grantChatIdInvalidType =
      rawGrantChatId !== undefined &&
      rawGrantChatId !== null &&
      typeof rawGrantChatId !== "string";
    const grantChatId =
      typeof rawGrantChatId === "string" ? rawGrantChatId.trim() : "";
    const spaceId = asTrimmedString(body.space_id);
    const parentNodeToken = asTrimmedString(body.parent_node_token);
    const folderToken = asTrimmedString(body.folder_token);
    const grantEmail = asTrimmedString(body.grant_email).toLowerCase();
    const grantOpenId = normalizeFeishuOpenId(body.grant_open_id);

    const res = await this.feishuOpenApi.run(async (client) => {
      const { blockIds, blocks } = await convertFeishuMarkdown(
        client,
        markdown,
      );
      if (blockIds.length === 0) {
        throw new FeishuApiError(
          "markdown_convert_empty",
          "markdown conversion produced no blocks",
        );
      }

      if (!this.isLeaseReady()) {
        return {
          ok: false,
          code: "gateway_starting",
          error: "gateway_lease_lost",
          detail: "Gateway lease lost before document creation.",
        };
      }

      let nodeToken = "";
      let documentId = "";
      if (spaceId) {
        const node = await createFeishuWikiDoc(
          client,
          spaceId,
          title,
          parentNodeToken,
        );
        documentId = asString(node.obj_token);
        nodeToken = asString(node.node_token);
      } else {
        const doc = await createFeishuDocument(client, title, folderToken);
        documentId = asString(doc.document_id);
      }
      if (!documentId) {
        throw new FeishuApiError("feishu_create_failed");
      }

      await this.docRegistry.register({
        documentId,
        creatorEmail: grantEmail,
        creatorOpenId: grantOpenId,
        title,
        spaceId,
        nodeToken,
      });

      const docUrl = feishuDocUrl(documentId, nodeToken, client.domain);

      let insertResponses: Array<Record<string, unknown>>;
      let anyBatchCommitted = false;
      try {
        insertResponses = await insertFeishuDescendantsBatched(
          client,
          documentId,
          documentId,
          blockIds,
          blocks,
          0,
          {
            maxBlocks: this.descendantMaxBlocks,
            isLeaseReady: this.isLeaseReady,
            onBatchCommitted: () => {
              anyBatchCommitted = true;
            },
          },
        );
      } catch (err) {
        if (err instanceof FeishuApiError) {
          const sanitizedReason = sanitizeFeishuResponsePreview(
            `${err.errorCode}: ${err.message}`,
            {
              secrets: [client.appSecret, client.appId],
              dynamicIds: [
                documentId,
                nodeToken,
                spaceId,
                parentNodeToken,
                folderToken,
              ],
              limit: 200,
            },
          );
          const isPreBatchLeaseLoss =
            err.errorCode === "gateway_lease_lost" && !anyBatchCommitted;
          const outcome = isPreBatchLeaseLoss
            ? "rejected"
            : anyBatchCommitted ||
                err.errorCode === "gateway_lease_lost" ||
                isFeishuOutcomeUnknown(err.errorCode)
              ? "unknown"
              : "rejected";
          const message = isPreBatchLeaseLoss
            ? `文档已创建但正文没有写入，请用追加把正文写进这个文档，不要重新创建 (${sanitizedReason}); url=${docUrl}`
            : outcome === "unknown"
              ? `文档已创建，正文可能已部分写入，请先打开文档核对，不要重新创建 (${sanitizedReason}); url=${docUrl}`
              : `document created but its body was NOT written (${sanitizedReason}); fix manually at ${docUrl}`;
          return {
            ok: false,
            error: "content_insert_failed",
            outcome,
            message,
            detail: sanitizedReason,
            document_id: documentId,
            url: docUrl,
          };
        }
        throw err;
      }

      // From this point on, the document body HAS been written. Any post-insert
      // failure (readback or image binding) must return HTTP 200 with
      // `document_id` and `url` so callers never recreate the document.
      let readback: Record<string, unknown>;
      try {
        readback = await client.getDocument(documentId);
      } catch (err) {
        const rawErr =
          err instanceof FeishuApiError
            ? `${err.errorCode}: ${err.message}`
            : err instanceof Error
              ? err.name
              : "Error";
        const sanitizedDetail = sanitizeFeishuResponsePreview(rawErr, {
          secrets: [client.appSecret, client.appId],
          dynamicIds: [
            documentId,
            nodeToken,
            spaceId,
            parentNodeToken,
            folderToken,
          ],
          limit: 200,
        });
        const failPayload: Record<string, unknown> = {
          ok: false,
          error: "post_insert_failed",
          document_id: documentId,
          url: docUrl,
          detail: sanitizedDetail,
          message: `正文已写入，但文档回读失败（${sanitizedDetail}），只需打开文档核对，不要重新创建。url=${docUrl}`,
        };
        if (spaceId) {
          failPayload.space_id = spaceId;
        }
        if (nodeToken) {
          failPayload.node_token = nodeToken;
        }
        return failPayload;
      }

      const payload: Record<string, unknown> = {
        ok: true,
        document_id: documentId,
        title: asString(readback.title) || title,
      };
      if (spaceId) {
        payload.space_id = spaceId;
      }
      if (nodeToken) {
        payload.node_token = nodeToken;
      }

      const imageFiles = isPlainRecord(body.image_files)
        ? body.image_files
        : {};
      let imagesOutcome: FeishuImageBindOutcome;
      try {
        imagesOutcome = await bindDocxImages(
          client,
          documentId,
          markdown,
          imageFiles,
          {
            convertedBlocks: blocks,
            insertResponses,
            fetchOptions: this.imageFetchOptions,
            isLeaseReady: this.isLeaseReady,
          },
        );
      } catch (err) {
        const refs = extractMarkdownImageRefs(markdown, false);
        const rawErr =
          err instanceof FeishuApiError
            ? `${err.errorCode}: ${err.message}`
            : err instanceof Error
              ? err.name
              : "Error";
        const sanitizedReason =
          sanitizeFeishuResponsePreview(rawErr, {
            secrets: [client.appSecret, client.appId],
            limit: 120,
          }) || "image_bind_error";
        imagesOutcome = {
          total: Math.max(1, refs.length),
          bound: 0,
          failed:
            refs.length > 0
              ? refs.map((ref) => ({
                  ref: sanitizeImageRefForOutput(ref),
                  block_id: "",
                  reason: sanitizedReason,
                }))
              : [{ ref: "", block_id: "", reason: sanitizedReason }],
        };
      }

      const warnings: string[] = [];
      if (imagesOutcome.total > 0) {
        payload.images = imagesOutcome;
        if (imagesOutcome.failed.length > 0 && imagesOutcome.bound > 0) {
          payload.url = docUrl;
          warnings.push(buildPartialImageWarning(imagesOutcome));
        }
      }

      const leaseLostDuringImages = imagesOutcome.failed.some(
        (f) => f.reason === "gateway_lease_lost",
      );
      if (leaseLostDuringImages) {
        if (warnings.length > 0) {
          payload.warning = warnings.join(" ");
        }
        if (imagesOutcome.total > 0 && imagesOutcome.bound === 0) {
          payload.ok = false;
          payload.error = "image_bind_failed";
          payload.message =
            "正文已写入，只缺图片（见 images.failed），只需在文档中手动补图或核对，不要重新创建。";
          payload.url = docUrl;
        }
        return payload;
      }

      if (
        grantChatIdInvalidType ||
        (grantChatId && !isValidFeishuChatId(grantChatId))
      ) {
        warnings.push(
          "grant_failed: document created, but sharing it with the team group was skipped (invalid_grant_chat_id); share it manually.",
        );
      } else if (grantChatId) {
        try {
          await grantChatFullAccess(
            client,
            documentId,
            grantChatId,
            this.isLeaseReady,
          );
        } catch (err) {
          if (err instanceof FeishuApiError) {
            const sanitized = sanitizeFeishuResponsePreview(
              `${err.errorCode}: ${err.message}`,
              {
                secrets: [client.appSecret, client.appId],
                dynamicIds: [
                  documentId,
                  nodeToken,
                  spaceId,
                  parentNodeToken,
                  folderToken,
                ],
                limit: 200,
              },
            );
            warnings.push(
              `grant_failed: document created, but sharing it with the team group failed (${sanitized}); share it manually.`,
            );
          } else {
            throw err;
          }
        }
      }

      if (grantEmail || grantOpenId) {
        try {
          const { spelling, phases } = await grantFullAccessWithPhases(
            client,
            documentId,
            grantEmail,
            grantOpenId,
            this.logger,
            this.isLeaseReady,
          );
          payload.grant_member = spelling;
          payload.grant_phases = phases;
        } catch (err) {
          if (err instanceof FeishuApiError) {
            const sanitized = sanitizeFeishuResponsePreview(
              `${err.errorCode}: ${err.message}`,
              {
                secrets: [client.appSecret, client.appId, grantOpenId],
                dynamicIds: [
                  documentId,
                  nodeToken,
                  spaceId,
                  parentNodeToken,
                  folderToken,
                ],
                limit: 600,
              },
            );
            const targetDesc = grantEmail || "bound feishu user";
            warnings.push(
              `grant_failed: document created, but granting ${targetDesc} full access failed (${sanitized}); share it manually or re-grant with feishu_grant_access.`,
            );
            if (err.phases && err.phases.length > 0) {
              payload.grant_phases = err.phases;
            }
          } else {
            throw err;
          }
        }
      }

      if (warnings.length > 0) {
        payload.warning = warnings.join(" ");
      }

      if (imagesOutcome.total > 0 && imagesOutcome.bound === 0) {
        payload.ok = false;
        payload.error = "image_bind_failed";
        payload.message =
          "正文已写入，只缺图片（见 images.failed），只需在文档中手动补图或核对，不要重新创建。";
        payload.url = docUrl;
      }

      return payload;
    });

    if (res.data.error === "gateway_lease_lost") {
      return { status: 503, data: res.data };
    }
    if (res.data.error === "content_insert_failed") {
      return { status: 502, data: res.data };
    }
    return res;
  }

  async handleDocAppend(
    body: Record<string, unknown>,
  ): Promise<FeishuRouteResult> {
    const { kind, token } = parseFeishuToken(body.token);
    if (!token) {
      return { status: 400, data: { ok: false, error: "invalid_token" } };
    }
    const markdown = asTrimmedString(body.markdown);
    if (!markdown) {
      return { status: 400, data: { ok: false, error: "markdown_required" } };
    }

    const res = await this.feishuOpenApi.run(async (client) => {
      const { documentId, node } = await resolveFeishuDocument(
        client,
        kind,
        token,
      );
      const { blockIds, blocks } = await convertFeishuMarkdown(
        client,
        markdown,
      );
      if (blockIds.length === 0) {
        throw new FeishuApiError(
          "markdown_convert_empty",
          "markdown conversion produced no blocks",
        );
      }

      const nodeToken =
        asString(node?.node_token) || (kind === "wiki" ? token : "");
      const docUrl = feishuDocUrl(documentId, nodeToken, client.domain);

      let insertResponses: Array<Record<string, unknown>>;
      let anyBatchCommitted = false;
      try {
        const index = await countFeishuRootChildren(client, documentId);
        insertResponses = await insertFeishuDescendantsBatched(
          client,
          documentId,
          documentId,
          blockIds,
          blocks,
          index,
          {
            maxBlocks: this.descendantMaxBlocks,
            isLeaseReady: this.isLeaseReady,
            onBatchCommitted: () => {
              anyBatchCommitted = true;
            },
          },
        );
      } catch (err) {
        if (err instanceof FeishuApiError) {
          const reason = sanitizeFeishuResponsePreview(
            `${err.errorCode}: ${err.message}`,
            {
              secrets: [client.appSecret, client.appId],
              dynamicIds: [documentId, nodeToken, token],
              limit: 200,
            },
          );
          const isPreBatchLeaseLoss =
            err.errorCode === "gateway_lease_lost" && !anyBatchCommitted;
          const outcome = isPreBatchLeaseLoss
            ? "rejected"
            : anyBatchCommitted ||
                err.errorCode === "gateway_lease_lost" ||
                isFeishuOutcomeUnknown(err.errorCode)
              ? "unknown"
              : "rejected";
          const lead = isPreBatchLeaseLoss
            ? "正文没有写入，可以稍后重试"
            : outcome === "unknown"
              ? "追加请求结果未知，正文可能已部分写入；请先打开文档核对，不要重新追加"
              : "追加内容没有写入，原文档未改变";
          return {
            ok: false,
            error: "content_insert_failed",
            outcome,
            message: `${lead} (${reason}); url=${docUrl}`,
            detail: reason,
            document_id: documentId,
            url: docUrl,
          };
        }
        throw err;
      }

      // Body append succeeded: post-insert image binding errors must return
      // HTTP 200 with `document_id` and `url`, never a generic 502.
      const imageFiles = isPlainRecord(body.image_files)
        ? body.image_files
        : {};
      let imagesOutcome: FeishuImageBindOutcome;
      try {
        imagesOutcome = await bindDocxImages(
          client,
          documentId,
          markdown,
          imageFiles,
          {
            convertedBlocks: blocks,
            insertResponses,
            fetchOptions: this.imageFetchOptions,
            isLeaseReady: this.isLeaseReady,
          },
        );
      } catch (err) {
        const refs = extractMarkdownImageRefs(markdown, false);
        const rawErr =
          err instanceof FeishuApiError
            ? `${err.errorCode}: ${err.message}`
            : err instanceof Error
              ? err.name
              : "Error";
        const sanitizedReason =
          sanitizeFeishuResponsePreview(rawErr, {
            secrets: [client.appSecret, client.appId],
            limit: 120,
          }) || "image_bind_error";
        imagesOutcome = {
          total: Math.max(1, refs.length),
          bound: 0,
          failed:
            refs.length > 0
              ? refs.map((ref) => ({
                  ref: sanitizeImageRefForOutput(ref),
                  block_id: "",
                  reason: sanitizedReason,
                }))
              : [{ ref: "", block_id: "", reason: sanitizedReason }],
        };
      }

      const payload: Record<string, unknown> = {
        ok: true,
        document_id: documentId,
        appended_blocks: blockIds.length,
      };
      if (imagesOutcome.total > 0) {
        payload.images = imagesOutcome;
        if (imagesOutcome.failed.length > 0 && imagesOutcome.bound > 0) {
          payload.url = docUrl;
          payload.warning = buildPartialImageWarning(imagesOutcome);
        }
        if (imagesOutcome.bound === 0) {
          payload.ok = false;
          payload.error = "image_bind_failed";
          payload.message =
            "正文已写入，只缺图片（见 images.failed），只需在文档中手动补图或核对，不要重新追加。";
          payload.url = docUrl;
        }
      }

      return payload;
    });

    if (res.data.error === "content_insert_failed") {
      return { status: 502, data: res.data };
    }
    return res;
  }

  async handleDocGrant(
    body: Record<string, unknown>,
  ): Promise<FeishuRouteResult> {
    const { kind, token } = parseFeishuToken(body.token);
    if (!token) {
      return { status: 400, data: { ok: false, error: "invalid_token" } };
    }
    const email = asTrimmedString(body.email).toLowerCase();
    const openId = normalizeFeishuOpenId(body.open_id);
    if (email && !email.includes("@")) {
      return { status: 400, data: { ok: false, error: "invalid_email" } };
    }
    if (!email && !openId) {
      return { status: 400, data: { ok: false, error: "invalid_email" } };
    }

    const res = await this.feishuOpenApi.run(async (client) => {
      const { documentId, node } = await resolveFeishuDocument(
        client,
        kind,
        token,
      );
      const record = await this.docRegistry.get(documentId);
      if (!record) {
        return {
          ok: false,
          error: "grant_scope_denied",
          document_id: documentId,
          message:
            "该文档不是通过 Dalton 创建的（未在创建登记中），不能通过本端点补授权；请在飞书客户端手动分享。",
        };
      }

      const creatorEmail = record.creator_email.trim().toLowerCase();
      const creatorOpenId = normalizeFeishuOpenId(record.creator_open_id);
      if (!creatorEmail && !creatorOpenId) {
        return {
          ok: false,
          error: "grant_scope_denied",
          document_id: documentId,
          message:
            "该文档创建时没有记录创建者身份，无法核验补授权对象；请在飞书客户端手动分享。",
        };
      }

      const confirmedEmail =
        email && creatorEmail && email === creatorEmail ? email : "";
      const confirmedOpenId =
        openId && creatorOpenId && openId === creatorOpenId ? openId : "";
      if (!confirmedEmail && !confirmedOpenId) {
        return {
          ok: false,
          error: "grant_scope_denied",
          document_id: documentId,
          message: "补授权对象与文档创建者不一致，只允许给创建者本人补授权。",
        };
      }

      const objType = node ? asString(node.obj_type) : "";
      if (
        (kind === "wiki" && objType !== "docx") ||
        (objType !== "" && objType !== "docx")
      ) {
        return {
          ok: false,
          error: "not_docx",
          document_id: documentId,
          obj_type: objType || "unknown",
          message: `目标对象不是 docx 文档（obj_type=${objType || "unknown"}），编辑授权只支持 docx 文档；请在飞书客户端手动分享该对象。`,
        };
      }

      const nodeToken =
        asString(node?.node_token) || (kind === "wiki" ? token : "");
      const { spelling, phases } = await grantFullAccessWithPhases(
        client,
        documentId,
        confirmedEmail,
        confirmedOpenId,
        this.logger,
        this.isLeaseReady,
      );

      return {
        ok: true,
        document_id: documentId,
        url: feishuDocUrl(documentId, nodeToken, client.domain),
        granted: confirmedEmail || "bound_openid",
        grant_member: spelling,
        phases,
      };
    });

    if (res.data.error === "grant_scope_denied") {
      return { status: 403, data: res.data };
    }
    if (res.data.error === "not_docx") {
      return { status: 400, data: res.data };
    }
    if (res.data.error === "gateway_lease_lost") {
      const payload: Record<string, unknown> = {
        ok: false,
        code: "gateway_starting",
        error: "gateway_lease_lost",
        detail: "Gateway lease lost; grant aborted.",
      };
      if (Array.isArray(res.data.phases)) {
        payload.phases = [...res.data.phases];
      }
      return { status: 503, data: payload };
    }
    if (res.status === 502) {
      const detail = sanitizeFeishuResponsePreview(asString(res.data.detail), {
        secrets: openId ? [openId] : [],
        dynamicIds: [token],
        limit: 200,
      });
      const payload: Record<string, unknown> = {
        ok: false,
        error: asString(res.data.error) || "grant_failed",
        detail,
        message: `授权失败（${detail}）；若是邮箱对不上账号，请改用该用户的飞书登录邮箱重试。`,
      };
      if (Array.isArray(res.data.phases)) {
        payload.phases = [...res.data.phases];
      }
      return { status: 502, data: payload };
    }

    return res;
  }

  async handleWriteRoute(
    pathname: string,
    body: Record<string, unknown>,
  ): Promise<FeishuRouteResult | null> {
    switch (pathname) {
      case FEISHU_WRITE_ROUTE_PATHS.docCreate:
        return await this.handleDocCreate(body);
      case FEISHU_WRITE_ROUTE_PATHS.docAppend:
        return await this.handleDocAppend(body);
      case FEISHU_WRITE_ROUTE_PATHS.docGrant:
        return await this.handleDocGrant(body);
      default:
        return null;
    }
  }
}
