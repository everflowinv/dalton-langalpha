/**
 * Independent Feishu OpenAPI HTTP client wrapper, error classifier,
 * link/token parser, and response/log sanitizer.
 *
 * Builds an isolated `Lark.Client` with a per-credential-version token cache so
 * rotating `appSecret` for the same `appId` always acquires a fresh tenant
 * access token and stays decoupled from inbound WebSocket adapters.
 */

import * as Lark from "@larksuiteoapi/node-sdk";
import {
  createFeishuHttpInstance,
  createFeishuSdkLogger,
  DEFAULT_FEISHU_HTTP_TIMEOUT_MS,
  type FeishuDomain,
  resolveFeishuDomain,
} from "../channels/feishu/client.js";
import {
  redactCredentialString,
  type SubsystemLogger,
} from "../shared/logger.js";

export const FEISHU_HTTP_TIMEOUT_MS = DEFAULT_FEISHU_HTTP_TIMEOUT_MS;
export const FEISHU_MIN_CONTENT_CHARS = 1_000;
export const FEISHU_DEFAULT_CONTENT_CHARS = 20_000;
export const FEISHU_MAX_CONTENT_CHARS = 50_000;
export const FEISHU_PAGE_SIZE = 50;
export const FEISHU_MAX_PAGES = 20;
export const FEISHU_BOT_CHATS_PAGE_SIZE = 100;
export const FEISHU_BOT_CHATS_MAX_PAGES = 10;
export const FEISHU_CHAT_MEMBERS_PAGE_SIZE = 100;
export const FEISHU_CHAT_MEMBERS_MAX_PAGES = 200;

export type FeishuTokenKind = "" | "wiki" | "docx";

const FEISHU_LINK_KINDS: ReadonlyMap<string, "wiki" | "docx"> = new Map([
  ["wiki", "wiki"],
  ["docx", "docx"],
  ["docs", "docx"],
]);

const FEISHU_UNKNOWN_OUTCOME_CODES: ReadonlySet<string> = new Set([
  "feishu_network_error",
  "feishu_invalid_response",
  "feishu_empty_error_response",
]);

const FEISHU_STATIC_PATH_SEGMENTS: ReadonlySet<string> = new Set([
  "open-apis",
  "auth",
  "v1",
  "v2",
  "v3",
  "tenant_access_token",
  "internal",
  "bot",
  "info",
  "docx",
  "documents",
  "blocks",
  "convert",
  "raw_content",
  "descendant",
  "children",
  "wiki",
  "spaces",
  "get_node",
  "nodes",
  "drive",
  "permissions",
  "members",
  "files",
  "download",
  "medias",
  "upload_all",
  "contact",
  "users",
  "batch_get_id",
  "im",
  "messages",
  "chats",
  "bitable",
  "apps",
  "tables",
  "records",
  "fields",
]);

const FEISHU_DYNAMIC_ID_KEYS: ReadonlySet<string> = new Set([
  "document_id",
  "block_id",
  "node_token",
  "space_id",
  "folder_token",
  "parent_node_token",
  "obj_token",
  "origin_node_token",
  "origin_space_id",
  "token",
  "member_id",
]);

const FEISHU_AUTH_TOKEN_RE =
  /\b(?:(?:t|u)-[A-Za-z0-9._-]{6,}|cli_[A-Za-z0-9._-]{6,})\b/gi;
const FEISHU_OPEN_ID_RE = /\bou_[A-Za-z0-9_-]+/g;
const FEISHU_DOC_ID_RE = /\b(?:doc|dox|wik|bas|box|fld)[A-Za-z0-9]{8,}\b/gi;
const FEISHU_TENANT_TOKEN_PATH =
  "/open-apis/auth/v3/tenant_access_token/internal";

export interface FeishuGrantPhase {
  stage: string;
  status: string;
  note: string;
  error_code: string;
  feishu_code: string;
  feishu_msg: string;
  detail: string;
  log_id: string;
}

export interface FeishuBotChat {
  chat_id: string;
  name: string;
}

export interface FeishuWikiNodeSummary {
  node_token: string;
  obj_token: string;
  obj_type: string;
  title: string;
  space_id: string;
  node_type: string;
  origin_space_id: string;
  parent_node_token: string;
  has_child: boolean;
}

export interface FeishuOpenApiCredentials {
  appId: string;
  appSecret: string;
  domain?: FeishuDomain;
}

export interface FeishuSdkRequestOptions {
  method: string;
  url: string;
  params?: Record<string, unknown>;
  data?: Record<string, unknown>;
  timeout?: number;
  $return_headers?: boolean;
}

export interface FeishuSdkClientLike {
  request(opts: FeishuSdkRequestOptions): Promise<unknown>;
}

export interface FeishuOpenApiClientOptions extends FeishuOpenApiCredentials {
  timeoutMs?: number;
  sdkClient?: FeishuSdkClientLike;
  baseHttpInstance?: Lark.HttpInstance;
  logger?: SubsystemLogger;
}

/**
 * Isolated in-memory token cache for a single credential version
 * (`appId` + `appSecret` + `domain`), avoiding `@larksuiteoapi/node-sdk`'s
 * process-global `internalCache` which keys only on `appId`.
 *
 * Matches `@larksuiteoapi/node-sdk@1.74.0` `DefaultCache` contract:
 * `expiredTime` passed to `set()` is an absolute epoch timestamp in milliseconds
 * (e.g. `new Date().getTime() + expire * 1000 - 3 * 60 * 1000`), or
 * `undefined` / `Infinity` for non-expiring entries.
 */
export function createIsolatedFeishuTokenCache(): Lark.Cache {
  const values = new Map<
    string | symbol,
    { value: unknown; expiredTime?: number }
  >();

  const toKey = (
    key: string | symbol,
    namespace?: string,
  ): string | symbol => {
    if (namespace) {
      return `${namespace}/${String(key)}`;
    }
    return key;
  };

  return {
    async get(key, options) {
      const cacheKey = toKey(key as string | symbol, options?.namespace);
      const entry = values.get(cacheKey);
      if (entry) {
        if (!entry.expiredTime || entry.expiredTime - Date.now() > 0) {
          return entry.value;
        }
        values.delete(cacheKey);
      }
      return undefined;
    },
    async set(key, value, expiredTime, options) {
      const cacheKey = toKey(key as string | symbol, options?.namespace);
      values.set(cacheKey, { value, expiredTime });
      return true;
    },
  };
}

export function isPlainRecord(
  value: unknown,
): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function asString(value: unknown): string {
  if (typeof value === "string") {
    return value;
  }
  if (value === null || value === undefined) {
    return "";
  }
  return String(value);
}

export function asTrimmedString(value: unknown): string {
  return asString(value).trim();
}

export class FeishuApiError extends Error {
  readonly errorCode: string;
  readonly feishuCode: string;
  readonly feishuMsg: string;
  readonly logId: string;
  readonly phases?: FeishuGrantPhase[];

  constructor(
    errorCode: string,
    message = "",
    options?: {
      feishuCode?: string;
      feishuMsg?: string;
      logId?: string;
      phases?: FeishuGrantPhase[];
      cause?: unknown;
    },
  ) {
    super(
      message || errorCode,
      options?.cause !== undefined ? { cause: options.cause } : undefined,
    );
    this.name = "FeishuApiError";
    this.errorCode = errorCode;
    this.feishuCode = options?.feishuCode ?? "";
    this.feishuMsg = options?.feishuMsg ?? "";
    this.logId = options?.logId ?? "";
    this.phases = options?.phases;
  }
}

export function isFeishuOutcomeUnknown(errorCode: string): boolean {
  return (
    FEISHU_UNKNOWN_OUTCOME_CODES.has(errorCode) ||
    errorCode.startsWith("feishu_http_5")
  );
}

/**
 * Splits a docx/wiki URL or bare token into `{ kind, token }`.
 *
 * `kind` is `"wiki"` for `/wiki/<token>` links, `"docx"` for `/docx/<token>`
 * and `/docs/<token>` links, and `""` for a bare token.
 */
export function parseFeishuToken(raw: unknown): {
  kind: FeishuTokenKind;
  token: string;
} {
  const cleaned = typeof raw === "string" ? raw.trim() : "";
  if (!cleaned) {
    return { kind: "", token: "" };
  }
  if (cleaned.includes("://") || cleaned.startsWith("/")) {
    let pathname = "";
    try {
      const parsed = new URL(
        cleaned.includes("://") ? cleaned : `https://x${cleaned}`,
      );
      pathname = parsed.pathname;
    } catch {
      return { kind: "", token: "" };
    }
    const segments = pathname.split("/").filter(Boolean);
    for (let idx = 0; idx < segments.length; idx += 1) {
      const seg = segments[idx]!;
      const kind = FEISHU_LINK_KINDS.get(seg);
      if (kind && idx + 1 < segments.length) {
        const token = segments[idx + 1]!.trim();
        if (token) {
          return { kind, token };
        }
      }
    }
    return { kind: "", token: "" };
  }
  return { kind: "", token: cleaned };
}

export function feishuPathTemplate(path: string): string {
  let clean = "/";
  try {
    clean = new URL(path || "/", "https://open.feishu.cn").pathname || "/";
  } catch {
    clean = path || "/";
  }
  const parts = clean.split("/").filter(Boolean);
  const out: string[] = [];
  for (let i = 0; i < parts.length; i += 1) {
    const seg = parts[i]!;
    const prev = i > 0 ? parts[i - 1]! : "";
    if (prev === "documents" && !FEISHU_STATIC_PATH_SEGMENTS.has(seg)) {
      out.push("{document_id}");
    } else if (prev === "blocks" && !FEISHU_STATIC_PATH_SEGMENTS.has(seg)) {
      out.push("{block_id}");
    } else if (prev === "spaces" && !FEISHU_STATIC_PATH_SEGMENTS.has(seg)) {
      out.push("{space_id}");
    } else if (
      prev === "permissions" &&
      !FEISHU_STATIC_PATH_SEGMENTS.has(seg)
    ) {
      out.push("{token}");
    } else if (!FEISHU_STATIC_PATH_SEGMENTS.has(seg)) {
      out.push("{token}");
    } else {
      out.push(seg);
    }
  }
  return `/${out.join("/")}`;
}

function collectDynamicIds(node: unknown, ids: string[]): void {
  if (isPlainRecord(node)) {
    for (const [key, val] of Object.entries(node)) {
      if (
        key.endsWith("_id") ||
        key.endsWith("_token") ||
        key === "children" ||
        key === "cells"
      ) {
        if (typeof val === "string") {
          const trimmed = val.trim();
          if (trimmed) {
            ids.push(trimmed);
          }
          continue;
        }
        if (Array.isArray(val)) {
          for (const item of val) {
            if (typeof item === "string") {
              const trimmed = item.trim();
              if (trimmed) {
                ids.push(trimmed);
              }
            } else {
              collectDynamicIds(item, ids);
            }
          }
          continue;
        }
      }
      collectDynamicIds(val, ids);
    }
  } else if (Array.isArray(node)) {
    for (const item of node) {
      collectDynamicIds(item, ids);
    }
  }
}

export function feishuRequestDynamicIds(
  path: string,
  query?: Record<string, unknown>,
  jsonBody?: Record<string, unknown>,
): string[] {
  let clean = "/";
  try {
    clean = new URL(path || "/", "https://open.feishu.cn").pathname || "/";
  } catch {
    clean = path || "/";
  }
  const ids: string[] = [];
  for (const seg of clean.split("/")) {
    if (seg && !FEISHU_STATIC_PATH_SEGMENTS.has(seg)) {
      ids.push(seg);
    }
  }
  if (query) {
    for (const [key, val] of Object.entries(query)) {
      if (
        FEISHU_DYNAMIC_ID_KEYS.has(key) &&
        typeof val === "string" &&
        val.trim()
      ) {
        ids.push(val.trim());
      }
    }
  }
  if (jsonBody) {
    collectDynamicIds(jsonBody, ids);
  }
  return [...new Set(ids)].sort((a, b) => b.length - a.length);
}

export function cleanLogField(raw: unknown, maxLen: number): string {
  const collapsed = asString(raw)
    .replace(/[\r\n\t\x00-\x1f]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  if (!collapsed) {
    return "";
  }
  const redacted = redactCredentialString(collapsed, Math.max(maxLen * 2, 128))
    .replace(FEISHU_OPEN_ID_RE, "[REDACTED]")
    .replace(FEISHU_AUTH_TOKEN_RE, "[REDACTED]");
  return redacted.slice(0, maxLen);
}

export function sanitizeFeishuResponsePreview(
  raw: string,
  options: {
    secrets?: readonly string[];
    dynamicIds?: readonly string[];
    limit?: number;
  } = {},
): string {
  const limit = options.limit ?? 120;
  let text = (raw || "").trim().replace(/\s+/g, " ");
  if (!text) {
    return "";
  }
  for (const secret of options.secrets ?? []) {
    if (secret) {
      text = text.split(secret).join("[REDACTED]");
    }
  }
  for (const did of options.dynamicIds ?? []) {
    if (did) {
      text = text.split(did).join("<id>");
    }
  }
  // Redact over the whole text before truncating, so nothing straddling a cut keeps a credential prefix.
  text = redactCredentialString(text, Number.MAX_SAFE_INTEGER);
  text = text.replace(FEISHU_AUTH_TOKEN_RE, "[REDACTED]");
  text = text.replace(FEISHU_OPEN_ID_RE, "[REDACTED]");
  text = text.replace(FEISHU_DOC_ID_RE, "<id>");
  text = text.trim().replace(/\s+/g, " ");
  return text.slice(0, limit);
}

function extractFeishuErrorPayloadIds(
  payload: Record<string, unknown>,
  secrets: readonly string[],
  headerRequestId = "",
): {
  feishuCode: string;
  feishuMsg: string;
  logId: string;
} {
  // Sanitize before truncating to 200 chars so tokens/secrets straddling the boundary are fully redacted.
  const feishuMsg = sanitizeFeishuResponsePreview(asString(payload.msg), {
    secrets,
    limit: 200,
  });
  return {
    feishuCode: cleanLogField(payload.code, 32),
    feishuMsg,
    logId: cleanLogField(
      headerRequestId || payload.log_id || payload.request_id || "",
      64,
    ),
  };
}

function unwrapHeaderEnvelope(raw: unknown): {
  body: unknown;
  headers: unknown;
} {
  if (isPlainRecord(raw)) {
    const keys = Object.keys(raw);
    if (
      keys.length === 2 &&
      "data" in raw &&
      "headers" in raw &&
      typeof raw.headers === "object" &&
      raw.headers !== null
    ) {
      return { body: raw.data, headers: raw.headers };
    }
  }
  return { body: raw, headers: undefined };
}

function extractHeaderValue(headers: unknown, name: string): string {
  if (!headers || typeof headers !== "object") {
    return "";
  }
  const targetLower = name.toLowerCase();
  const maybeGet = (headers as { get?: (key: string) => unknown }).get;
  if (typeof maybeGet === "function") {
    const val =
      maybeGet.call(headers, name) ?? maybeGet.call(headers, targetLower);
    return asString(val);
  }
  for (const [k, v] of Object.entries(headers as Record<string, unknown>)) {
    if (k.toLowerCase() === targetLower) {
      return Array.isArray(v) ? asString(v[0]) : asString(v);
    }
  }
  return "";
}

function extractRequestIdFromHeaders(headers: unknown): string {
  return cleanLogField(
    extractHeaderValue(headers, "x-request-id") ||
      extractHeaderValue(headers, "x-tt-logid"),
    64,
  );
}

function extractRequestPathFromError(err: unknown, fallbackPath: string): string {
  if (isPlainRecord(err) && isPlainRecord(err.config)) {
    const cfgUrl = err.config.url;
    if (typeof cfgUrl === "string" && cfgUrl.trim()) {
      return cfgUrl.trim();
    }
  }
  return fallbackPath;
}

function formatStructuredErrorDetail(parts: {
  status?: number;
  path?: string;
  code?: string;
  msg?: string;
  requestId?: string;
  errorName?: string;
}): string {
  const tokens: string[] = [];
  if (parts.status !== undefined) {
    tokens.push(`http_${parts.status}`);
  }
  if (parts.path) {
    tokens.push(`path=${feishuPathTemplate(parts.path)}`);
  }
  if (parts.code !== undefined && parts.code !== "") {
    tokens.push(`code=${parts.code}`);
  }
  if (parts.msg !== undefined && parts.msg !== "") {
    tokens.push(`msg=${parts.msg.slice(0, 200)}`);
  }
  if (parts.requestId) {
    tokens.push(`x-request-id=${parts.requestId}`);
  }
  if (parts.errorName) {
    tokens.push(`error=${parts.errorName}`);
  }
  return tokens.join(" ");
}

function extractNetworkErrorName(err: unknown): string {
  if (isPlainRecord(err)) {
    if (typeof err.code === "string" && err.code.trim()) {
      return err.code.trim().slice(0, 64);
    }
    if (typeof err.name === "string" && err.name.trim()) {
      return err.name.trim().slice(0, 64);
    }
  }
  if (err instanceof Error) {
    const code = (err as Error & { code?: unknown }).code;
    if (typeof code === "string" && code.trim()) {
      return code.trim().slice(0, 64);
    }
    return err.name || "Error";
  }
  return "Error";
}

export function feishuNodeSummary(
  node: Record<string, unknown>,
): FeishuWikiNodeSummary {
  return {
    node_token: asString(node.node_token),
    obj_token: asString(node.obj_token),
    obj_type: asString(node.obj_type),
    title: asString(node.title),
    space_id: asString(node.space_id),
    node_type: asString(node.node_type),
    origin_space_id: asString(node.origin_space_id),
    parent_node_token: asString(node.parent_node_token),
    has_child: Boolean(node.has_child),
  };
}

export async function softGetNode(
  client: FeishuOpenApiClient,
  token: string,
  objType = "",
): Promise<Record<string, unknown> | null> {
  try {
    const node = await client.getNode(token, objType);
    return Object.keys(node).length > 0 ? node : null;
  } catch (err) {
    if (
      err instanceof FeishuApiError &&
      (err.errorCode === "feishu_api_error" ||
        err.errorCode.startsWith("feishu_http_"))
    ) {
      return null;
    }
    throw err;
  }
}

export async function resolveFeishuDocument(
  client: FeishuOpenApiClient,
  kind: FeishuTokenKind,
  token: string,
): Promise<{ documentId: string; node: Record<string, unknown> | null }> {
  if (kind === "wiki") {
    const node = await client.getNode(token);
    const documentId = asString(node.obj_token);
    if (!documentId) {
      throw new FeishuApiError("wiki_node_not_found");
    }
    return { documentId, node };
  }
  if (kind === "docx") {
    const node = await softGetNode(client, token, "docx");
    const documentId = asString(node?.obj_token) || token;
    return { documentId, node };
  }
  const node = await softGetNode(client, token);
  const documentId = asString(node?.obj_token);
  if (documentId) {
    return { documentId, node };
  }
  return { documentId: token, node: null };
}

export async function resolveFeishuNodeForCheck(
  client: FeishuOpenApiClient,
  kind: FeishuTokenKind,
  token: string,
): Promise<{ documentId: string; node: Record<string, unknown> | null }> {
  if (kind === "wiki") {
    const node = await softGetNode(client, token);
    return { documentId: asString(node?.obj_token), node };
  }
  if (kind === "docx") {
    const node = await softGetNode(client, token, "docx");
    return { documentId: asString(node?.obj_token) || token, node };
  }
  const directNode = await softGetNode(client, token);
  if (directNode) {
    return { documentId: asString(directNode.obj_token), node: directNode };
  }
  const reverseNode = await softGetNode(client, token, "docx");
  if (reverseNode) {
    return {
      documentId: asString(reverseNode.obj_token) || token,
      node: reverseNode,
    };
  }
  return { documentId: token, node: null };
}

export class FeishuOpenApiClient {
  readonly appId: string;
  readonly appSecret: string;
  readonly domain?: FeishuDomain;
  readonly timeoutMs: number;
  private readonly sdkClient: FeishuSdkClientLike;

  constructor(options: FeishuOpenApiClientOptions) {
    this.appId = options.appId;
    this.appSecret = options.appSecret;
    this.domain = options.domain;
    this.timeoutMs = options.timeoutMs ?? FEISHU_HTTP_TIMEOUT_MS;
    if (options.sdkClient) {
      this.sdkClient = options.sdkClient;
    } else {
      const sdkLogger = createFeishuSdkLogger({
        appId: this.appId,
        appSecret: this.appSecret,
        logger: options.logger,
      });
      const baseHttp = createFeishuHttpInstance({
        defaultTimeoutMs: this.timeoutMs,
        baseHttpInstance: options.baseHttpInstance,
      });
      const wrappedHttp: Lark.HttpInstance = {
        ...baseHttp,
        post: (async (url, data, opts) => {
          if (
            typeof url !== "string" ||
            !url.includes(FEISHU_TENANT_TOKEN_PATH)
          ) {
            return await baseHttp.post(url, data, opts);
          }
          const postOpts = {
            ...(isPlainRecord(opts) ? opts : {}),
            $return_headers: true,
          };
          const rawResp = await baseHttp.post(
            url,
            data,
            postOpts as Parameters<typeof baseHttp.post>[2],
          );
          const { body, headers } = unwrapHeaderEnvelope(rawResp);
          const headerRequestId = extractRequestIdFromHeaders(headers);
          return this.validateTenantTokenResponse(body, headerRequestId);
        }) as Lark.HttpInstance["post"],
      };
      const client = new Lark.Client({
        appId: this.appId,
        appSecret: this.appSecret,
        appType: Lark.AppType.SelfBuild,
        domain: resolveFeishuDomain(this.domain),
        logger: sdkLogger,
        loggerLevel: Lark.LoggerLevel.warn,
        cache: createIsolatedFeishuTokenCache(),
        httpInstance: wrappedHttp,
      });
      this.sdkClient = client as unknown as FeishuSdkClientLike;
    }
  }

  private validateTenantTokenResponse(
    rawBody: unknown,
    headerRequestId: string,
  ): Record<string, unknown> {
    let payload: Record<string, unknown>;
    if (
      rawBody === undefined ||
      rawBody === null ||
      (typeof rawBody === "string" && rawBody.trim() === "")
    ) {
      throw new FeishuApiError(
        "feishu_invalid_response",
        formatStructuredErrorDetail({
          status: 200,
          path: FEISHU_TENANT_TOKEN_PATH,
          requestId: headerRequestId || undefined,
        }),
      );
    } else if (isPlainRecord(rawBody)) {
      payload = rawBody;
    } else if (typeof rawBody === "string") {
      try {
        const parsed: unknown = JSON.parse(rawBody);
        if (!isPlainRecord(parsed)) {
          throw new FeishuApiError(
            "feishu_invalid_response",
            formatStructuredErrorDetail({
              status: 200,
              path: FEISHU_TENANT_TOKEN_PATH,
              requestId: headerRequestId || undefined,
            }),
            { logId: headerRequestId },
          );
        }
        payload = parsed;
      } catch (err) {
        if (err instanceof FeishuApiError) {
          throw err;
        }
        throw new FeishuApiError(
          "feishu_invalid_response",
          formatStructuredErrorDetail({
            status: 200,
            path: FEISHU_TENANT_TOKEN_PATH,
            requestId: headerRequestId || undefined,
          }),
          { logId: headerRequestId },
        );
      }
    } else {
      throw new FeishuApiError(
        "feishu_invalid_response",
        formatStructuredErrorDetail({
          status: 200,
          path: FEISHU_TENANT_TOKEN_PATH,
          requestId: headerRequestId || undefined,
        }),
        { logId: headerRequestId },
      );
    }

    const code = payload.code;
    if (code !== undefined && code !== null && code !== 0) {
      const { feishuCode, feishuMsg, logId } = extractFeishuErrorPayloadIds(
        payload,
        [this.appSecret, this.appId],
        headerRequestId,
      );
      throw new FeishuApiError(
        "feishu_api_error",
        formatStructuredErrorDetail({
          status: 200,
          path: FEISHU_TENANT_TOKEN_PATH,
          code: feishuCode || String(code),
          msg: feishuMsg || undefined,
          requestId: logId || undefined,
        }),
        { feishuCode, feishuMsg, logId },
      );
    }

    if (!asTrimmedString(payload.tenant_access_token)) {
      const { feishuCode, feishuMsg, logId } = extractFeishuErrorPayloadIds(
        payload,
        [this.appSecret, this.appId],
        headerRequestId,
      );
      throw new FeishuApiError(
        "feishu_auth_failed",
        formatStructuredErrorDetail({
          status: 200,
          path: FEISHU_TENANT_TOKEN_PATH,
          code: feishuCode || undefined,
          msg: feishuMsg || undefined,
          requestId: logId || undefined,
        }),
        { feishuCode, feishuMsg, logId },
      );
    }

    return payload;
  }

  private parseErrorPayload(
    status: number,
    path: string,
    requestId: string,
    rawData: unknown,
  ): Record<string, unknown> {
    const isEmpty =
      rawData === undefined ||
      rawData === null ||
      (typeof rawData === "string" && rawData.trim() === "") ||
      (Buffer.isBuffer(rawData) && rawData.toString("utf8").trim() === "");

    if (status >= 500 && isEmpty) {
      throw new FeishuApiError(
        "feishu_empty_error_response",
        formatStructuredErrorDetail({ status, path, requestId }),
        { logId: requestId },
      );
    }
    if (isEmpty) {
      return {};
    }
    if (isPlainRecord(rawData)) {
      return rawData;
    }
    const rawText =
      typeof rawData === "string"
        ? rawData
        : Buffer.isBuffer(rawData)
          ? rawData.toString("utf8")
          : "";
    if (rawText) {
      try {
        const parsed: unknown = JSON.parse(rawText);
        if (isPlainRecord(parsed)) {
          return parsed;
        }
      } catch {
        // Fall through to invalid response error without leaking upstream body.
      }
    }
    throw new FeishuApiError(
      "feishu_invalid_response",
      formatStructuredErrorDetail({ status, path, requestId }),
      { logId: requestId },
    );
  }

  async request(
    method: string,
    path: string,
    options: {
      jsonBody?: Record<string, unknown>;
      query?: Record<string, unknown>;
      unwrapData?: boolean;
    } = {},
  ): Promise<Record<string, unknown>> {
    const { jsonBody, query, unwrapData = true } = options;
    const cleanedQuery: Record<string, unknown> = {};
    if (query) {
      for (const [k, v] of Object.entries(query)) {
        if (v !== undefined && v !== null && v !== "") {
          cleanedQuery[k] = v;
        }
      }
    }

    let rawResponse: unknown;
    try {
      rawResponse = await this.sdkClient.request({
        method,
        url: path,
        ...(Object.keys(cleanedQuery).length > 0 ? { params: cleanedQuery } : {}),
        ...(jsonBody !== undefined ? { data: jsonBody } : {}),
        timeout: this.timeoutMs,
        $return_headers: true,
      });
    } catch (err) {
      if (err instanceof FeishuApiError) {
        throw err;
      }
      if (
        typeof err === "object" &&
        err !== null &&
        "response" in err &&
        isPlainRecord((err as { response?: unknown }).response)
      ) {
        const resp = (err as { response: Record<string, unknown> }).response;
        const status =
          typeof resp.status === "number" && Number.isFinite(resp.status)
            ? resp.status
            : 0;
        if (status >= 100 && status <= 599) {
          const errPath = extractRequestPathFromError(err, path);
          const headerRequestId = extractRequestIdFromHeaders(resp.headers);
          const payload = this.parseErrorPayload(
            status,
            errPath,
            headerRequestId,
            resp.data,
          );
          const { feishuCode, feishuMsg, logId } = extractFeishuErrorPayloadIds(
            payload,
            [this.appSecret, this.appId],
            headerRequestId,
          );
          throw new FeishuApiError(
            `feishu_http_${status}`,
            formatStructuredErrorDetail({
              status,
              path: errPath,
              code: feishuCode || undefined,
              msg: feishuMsg || undefined,
              requestId: logId || undefined,
            }),
            { feishuCode, feishuMsg, logId, cause: err },
          );
        }
      }
      throw new FeishuApiError(
        "feishu_network_error",
        formatStructuredErrorDetail({
          path: extractRequestPathFromError(err, path),
          errorName: extractNetworkErrorName(err),
        }),
        { cause: err },
      );
    }

    const { body: rawResult, headers: responseHeaders } =
      unwrapHeaderEnvelope(rawResponse);
    const headerRequestId = extractRequestIdFromHeaders(responseHeaders);

    let payload: Record<string, unknown>;
    if (
      rawResult === undefined ||
      rawResult === null ||
      (typeof rawResult === "string" && rawResult.trim() === "")
    ) {
      payload = {};
    } else if (isPlainRecord(rawResult)) {
      payload = rawResult;
    } else if (typeof rawResult === "string") {
      try {
        const parsed: unknown = JSON.parse(rawResult);
        if (!isPlainRecord(parsed)) {
          throw new FeishuApiError(
            "feishu_invalid_response",
            formatStructuredErrorDetail({
              status: 200,
              path,
              requestId: headerRequestId || undefined,
            }),
            { logId: headerRequestId },
          );
        }
        payload = parsed;
      } catch (parseErr) {
        if (parseErr instanceof FeishuApiError) {
          throw parseErr;
        }
        throw new FeishuApiError(
          "feishu_invalid_response",
          formatStructuredErrorDetail({
            status: 200,
            path,
            requestId: headerRequestId || undefined,
          }),
          { logId: headerRequestId },
        );
      }
    } else {
      throw new FeishuApiError(
        "feishu_invalid_response",
        formatStructuredErrorDetail({
          status: 200,
          path,
          requestId: headerRequestId || undefined,
        }),
        { logId: headerRequestId },
      );
    }

    const code = payload.code;
    if (code !== undefined && code !== null && code !== 0) {
      const { feishuCode, feishuMsg, logId } = extractFeishuErrorPayloadIds(
        payload,
        [this.appSecret, this.appId],
        headerRequestId,
      );
      throw new FeishuApiError(
        "feishu_api_error",
        formatStructuredErrorDetail({
          status: 200,
          path,
          code: feishuCode || String(code),
          msg: feishuMsg || undefined,
          requestId: logId || undefined,
        }),
        { feishuCode, feishuMsg, logId },
      );
    }

    if (!unwrapData) {
      return payload;
    }
    return isPlainRecord(payload.data) ? payload.data : {};
  }

  // -- im / bot --

  async botInfo(): Promise<string> {
    const payload = await this.request("GET", "/open-apis/bot/v3/info", {
      unwrapData: false,
    });
    const bot = isPlainRecord(payload.bot) ? payload.bot : {};
    return asTrimmedString(bot.app_name);
  }

  async listBotChats(
    options: { pageSize?: number; maxPages?: number } = {},
  ): Promise<FeishuBotChat[]> {
    const pageSize = options.pageSize ?? FEISHU_BOT_CHATS_PAGE_SIZE;
    const maxPages = options.maxPages ?? FEISHU_BOT_CHATS_MAX_PAGES;
    const chats: FeishuBotChat[] = [];
    let pageToken: string | undefined;

    for (let page = 0; page < maxPages; page += 1) {
      const data = await this.request("GET", "/open-apis/im/v1/chats", {
        query: {
          page_size: pageSize,
          page_token: pageToken,
        },
      });
      const items = data.items;
      if (Array.isArray(items)) {
        for (const item of items) {
          if (!isPlainRecord(item)) {
            continue;
          }
          const chatId = asTrimmedString(item.chat_id);
          if (chatId) {
            chats.push({
              chat_id: chatId,
              name: asString(item.name),
            });
          }
        }
      }
      if (!data.has_more) {
        break;
      }
      const nextPageToken = asTrimmedString(data.page_token);
      if (!nextPageToken) {
        break;
      }
      pageToken = nextPageToken;
    }

    return chats;
  }

  /**
   * Whether `openId` is a member of group `chatId`. `false` only after the last
   * page; a page without `has_more`, a missing or repeated page token, or the
   * page limit throws, so the caller cannot read an incomplete scan as "not a member".
   */
  async isChatMember(chatId: string, openId: string): Promise<boolean> {
    const seenTokens = new Set<string>();
    let pageToken: string | undefined;
    for (let page = 0; page < FEISHU_CHAT_MEMBERS_MAX_PAGES; page += 1) {
      const data = await this.request(
        "GET",
        `/open-apis/im/v1/chats/${encodeURIComponent(chatId)}/members`,
        {
          query: {
            member_id_type: "open_id",
            page_size: FEISHU_CHAT_MEMBERS_PAGE_SIZE,
            page_token: pageToken,
          },
        },
      );
      const items = data.items ?? [];
      if (typeof data.has_more !== "boolean" || !Array.isArray(items)) {
        throw new FeishuApiError(
          "feishu_invalid_response",
          "chat members page has no has_more flag or item list",
        );
      }
      for (const item of items) {
        if (isPlainRecord(item) && asTrimmedString(item.member_id) === openId) {
          return true;
        }
      }
      if (!data.has_more) {
        return false;
      }
      const nextPageToken = asTrimmedString(data.page_token);
      if (!nextPageToken || seenTokens.has(nextPageToken)) {
        throw new FeishuApiError(
          "feishu_members_incomplete",
          "chat members page token missing or repeated",
        );
      }
      seenTokens.add(nextPageToken);
      pageToken = nextPageToken;
    }
    throw new FeishuApiError(
      "feishu_members_incomplete",
      `chat members not exhausted within ${FEISHU_CHAT_MEMBERS_MAX_PAGES} pages`,
    );
  }

  // -- docx --

  async getDocument(documentId: string): Promise<Record<string, unknown>> {
    const data = await this.request(
      "GET",
      `/open-apis/docx/v1/documents/${encodeURIComponent(documentId)}`,
    );
    return isPlainRecord(data.document) ? data.document : {};
  }

  async rawContent(documentId: string): Promise<string> {
    const data = await this.request(
      "GET",
      `/open-apis/docx/v1/documents/${encodeURIComponent(documentId)}/raw_content`,
    );
    return asString(data.content);
  }

  // -- wiki --

  async getNode(token: string, objType = ""): Promise<Record<string, unknown>> {
    const data = await this.request(
      "GET",
      "/open-apis/wiki/v2/spaces/get_node",
      {
        query: {
          token,
          obj_type: objType,
        },
      },
    );
    return isPlainRecord(data.node) ? data.node : {};
  }

  async listSpaces(): Promise<Array<Record<string, unknown>>> {
    const spaces: Array<Record<string, unknown>> = [];
    let pageToken: string | undefined;

    for (let page = 0; page < FEISHU_MAX_PAGES; page += 1) {
      const data = await this.request("GET", "/open-apis/wiki/v2/spaces", {
        query: {
          page_size: FEISHU_PAGE_SIZE,
          page_token: pageToken,
        },
      });
      const items = data.items;
      if (Array.isArray(items)) {
        for (const item of items) {
          if (isPlainRecord(item)) {
            spaces.push(item);
          }
        }
      }
      const nextPageToken = asTrimmedString(data.page_token);
      if (!data.has_more || !nextPageToken) {
        break;
      }
      pageToken = nextPageToken;
    }

    return spaces;
  }

  async listNodes(
    spaceId: string,
    parentNodeToken = "",
  ): Promise<Array<Record<string, unknown>>> {
    const nodes: Array<Record<string, unknown>> = [];
    let pageToken: string | undefined;

    for (let page = 0; page < FEISHU_MAX_PAGES; page += 1) {
      const data = await this.request(
        "GET",
        `/open-apis/wiki/v2/spaces/${encodeURIComponent(spaceId)}/nodes`,
        {
          query: {
            page_size: FEISHU_PAGE_SIZE,
            parent_node_token: parentNodeToken,
            page_token: pageToken,
          },
        },
      );
      const items = data.items;
      if (Array.isArray(items)) {
        for (const item of items) {
          if (isPlainRecord(item)) {
            nodes.push(item);
          }
        }
      }
      const nextPageToken = asTrimmedString(data.page_token);
      if (!data.has_more || !nextPageToken) {
        break;
      }
      pageToken = nextPageToken;
    }

    return nodes;
  }
}
