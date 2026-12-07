import type { IncomingMessage, ServerResponse } from "node:http";
import { verifyBearerToken } from "./auth.js";
import {
  DISCORD_API_BASE_URL,
  DiscordError,
  type DiscordFetch,
  DiscordQueueError,
  RateLimitError,
  RequestClient,
} from "./channels/discord/rest.js";
import { sleepWithAbort } from "./shared/async.js";
import {
  createSubsystemLogger,
  type SubsystemLogger,
} from "./shared/logger.js";
import { SafeFetchError } from "./shared/safe-fetch.js";

export const DISCORD_HISTORY_MCP_PATH = "/mcp/discord-history";
export const DISCORD_HISTORY_MCP_MAX_BODY_BYTES = 64 * 1024;
export const DISCORD_HISTORY_DEFAULT_LIMIT = 100;
export const DISCORD_HISTORY_MAX_LIMIT = 100;
export const DISCORD_HISTORY_DEFAULT_TIMEOUT_S = 30;
export const DISCORD_HISTORY_MIN_TIMEOUT_S = 1;
export const DISCORD_HISTORY_MAX_TIMEOUT_S = 60;
export const DISCORD_HISTORY_RETRY_CAP_S = 60;
export const DISCORD_HISTORY_DEFAULT_RETRY_S = 1;
export const DISCORD_HISTORY_MAX_SOURCES = 50;
export const DISCORD_HISTORY_MAX_DOC_ID_LEN = 200;
export const DISCORD_HISTORY_MAX_TITLE_LEN = 300;

const DEFAULT_PROTOCOL_VERSION = "2025-03-26";
const SUPPORTED_PROTOCOL_VERSIONS = new Set<string>([
  "2024-11-05",
  "2025-03-26",
  "2025-11-25",
]);

const SERVER_INFO = {
  name: "dalton_discord_history",
  version: "0.1.0",
} as const;

const SNOWFLAKE_RE = /^[0-9]{1,32}$/;
const ISO_DATE_PREFIX_RE = /^\d{4}-\d{2}-\d{2}/;

const ROUTE_ALIAS_KEYS = ["route", "source", "channel", "provider"] as const;
const ACCEPTED_ROUTES = ["discord-history"] as const;
const ACCEPTED_OPERATIONS = ["list_messages"] as const;
const ACCEPTED_TOP_PARAMETERS = [
  "after",
  "channel_id",
  "limit",
  "operation",
  "route",
] as const;
const ALLOWED_TOP_PARAMETERS = new Set<string>([
  ...ACCEPTED_TOP_PARAMETERS,
  "timeout",
  "mode",
]);

/**
 * Parameter alias mapping aligned with `scripts/dalton/researchdata_bridge.py:PARAM_ALIAS_TABLE`.
 */
const PARAM_ALIAS_TABLE: Readonly<Record<string, string>> = {
  // Stock / security code aliases -> canonical `ticker`
  symbol: "ticker",
  code: "ticker",
  stock: "ticker",
  stock_code: "ticker",
  sec_code: "ticker",
  security: "ticker",
  // Date window aliases -> canonical `start` / `end`
  from: "start",
  from_: "start",
  from_date: "start",
  date_from: "start",
  start_date: "start",
  begin: "start",
  begin_date: "start",
  since: "start",
  to: "end",
  to_date: "end",
  date_to: "end",
  end_date: "end",
  until: "end",
  // Search query aliases -> canonical `query`
  q: "query",
  keyword: "query",
  keywords: "query",
  search_query: "query",
  term: "query",
  question: "query",
  topic: "query",
  // Operation aliases -> canonical `operation`
  op: "operation",
  action: "operation",
  method: "operation",
  subcommand: "operation",
  cmd: "operation",
  // Route aliases -> canonical `route`
  source: "route",
  channel: "route",
  provider: "route",
  // Document ID aliases -> canonical `document`
  doc_id: "document",
  document_id: "document",
  doc: "document",
  id: "document",
  accession: "document",
  accession_number: "document",
  file_id: "document",
  // Result limit aliases -> canonical `limit`
  max_results: "limit",
  size: "limit",
  n: "limit",
  top_k: "limit",
  num_results: "limit",
  per_page: "limit",
  count: "limit",
  // SEC / finance parameter aliases
  form_type: "form",
  filing_type: "form",
  report_type: "form",
  section: "item",
};

const HINT_INVALID_ROUTE =
  "dalton_discord_history 只支持 route='discord-history'。";
const HINT_INVALID_CHANNEL = "channel_id 需要是 1 到 32 位数字。";
const HINT_WHITELIST = "频道不在 DALTON_DISCORD_HISTORY_CHANNELS 白名单。";
const HINT_INVALID_AFTER = "after 需要是数字雪花 ID 字符串。";
const HINT_INVALID_LIMIT = "limit 需要是 1 到 100 的整数。";
const HINT_MISSING_TOKEN = "渠道网关没有 DALTON_DISCORD_BOT_TOKEN。";
const HINT_NOT_AUTHORIZED = "Discord 拒绝了这次读取。";
const HINT_RATE_LIMITED = "退避一次后仍然被限流。";
const HINT_TIMEOUT = "Discord 历史读取超时。";
const HINT_UPSTREAM_ERROR = "Discord 历史读取失败。";

export const DISCORD_HISTORY_RESEARCH_TOOL = {
  name: "research",
  description:
    "Read-only Discord channel message history connector (`route='discord-history'`, `operation='list_messages'`).",
  inputSchema: {
    type: "object",
    properties: {
      route: {
        type: "string",
        enum: ["discord-history"],
        description: "Connector route (`discord-history`).",
      },
      operation: {
        type: "string",
        enum: ["list_messages"],
        description: "Operation (`list_messages`).",
      },
      channel_id: {
        type: "string",
        description: "Whitelisted Discord channel snowflake ID (1-32 digits).",
      },
      after: {
        type: "string",
        description:
          "Optional lower-bound Discord message snowflake ID (exclusive).",
      },
      limit: {
        type: "integer",
        minimum: 1,
        maximum: 100,
        description: "Page size (1..100, default 100).",
      },
      timeout: {
        type: "number",
        description: "Optional request timeout in seconds.",
      },
    },
    required: ["route"],
  },
} as const;

export interface DiscordHistoryAttachment {
  id: string;
  filename: string;
  content_type: string;
  size: number;
  url: string;
}

export interface DiscordHistoryEmbed {
  url?: string;
  title?: string;
}

export interface DiscordHistoryMessage {
  id: string;
  timestamp: string;
  author_id: string;
  author_is_bot: boolean;
  content: string;
  attachments: DiscordHistoryAttachment[];
  embeds: DiscordHistoryEmbed[];
}

export interface DiscordHistorySourceEntry {
  document_id: string;
  identifier: string;
  route: "discord-history";
  source_type: "community_post";
  identity: "internal_note";
  detail: "internal_note";
  tier: null;
  publisher: "Discord";
  provider: "discord-history:Discord";
  title: string;
  as_of: string;
  as_of_basis: "publish_time";
  url: null;
  private: true;
  independent: true;
}

export interface DiscordHistorySuccessEnvelope {
  ok: true;
  status: "ok";
  data: {
    messages: DiscordHistoryMessage[];
    has_more: boolean;
    message_count: number;
  };
  normalized_params: Record<string, unknown>;
  _declared_sources: DiscordHistorySourceEntry[];
  _sources: DiscordHistorySourceEntry[];
}

export interface DiscordHistoryFailureEnvelope {
  ok: false;
  status: string;
  error_code: string;
  error_category: string;
  error: string;
  hint: string;
  data?: null;
  normalized_params: Record<string, unknown>;
  missing_parameters?: string[];
  accepted_routes?: string[];
  accepted_operations?: string[];
  accepted_parameters?: string[];
  _declared_sources: [];
  _sources: [];
}

export type DiscordHistoryToolPayload =
  | DiscordHistorySuccessEnvelope
  | DiscordHistoryFailureEnvelope;

export interface DiscordHistoryMcpHandlerOptions {
  getExpectedToken: () => string;
  getAllowedChannels: () => ReadonlySet<string>;
  getBotToken: () => string;
  isStopping?: () => boolean;
  apiBaseUrl?: string;
  fetchImpl?: typeof fetch;
  sleepFn?: (ms: number, signal?: AbortSignal) => Promise<void>;
  nowFn?: () => number;
  logger?: SubsystemLogger;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function formatPyStringList(items: readonly string[]): string {
  return `[${items.map((item) => `'${item}'`).join(", ")}]`;
}

function formatPyRepr(value: unknown): string {
  if (typeof value === "string") {
    return `'${value}'`;
  }
  return String(value);
}

function valuesEqualForAlias(a: unknown, b: unknown): boolean {
  if (typeof a === "string" && typeof b === "string") {
    return a.trim() === b.trim();
  }
  return a === b;
}

/**
 * Truncates a string by Unicode code points (matching Python `s[:max]`) so
 * surrogate pairs (e.g. emoji) are never split into broken UTF-16 halves.
 */
function truncateCodePoints(text: string, maxCodePoints: number): string {
  if (text.length <= maxCodePoints) {
    return text;
  }
  const codePoints = Array.from(text);
  return codePoints.length <= maxCodePoints
    ? text
    : codePoints.slice(0, maxCodePoints).join("");
}

function sendJsonResponse(
  res: ServerResponse,
  statusCode: number,
  payload: unknown,
  extraHeaders?: Record<string, string>,
): void {
  const body = JSON.stringify(payload);
  res.writeHead(statusCode, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": Buffer.byteLength(body, "utf8"),
    ...extraHeaders,
  });
  res.end(body);
}

class BodyTooLargeError extends Error {
  constructor() {
    super("Request body too large");
    this.name = "BodyTooLargeError";
  }
}

async function readBoundedRequestBody(
  req: IncomingMessage,
  maxBytes: number,
): Promise<string> {
  const chunks: Buffer[] = [];
  let totalBytes = 0;
  for await (const rawChunk of req) {
    const chunk = Buffer.isBuffer(rawChunk) ? rawChunk : Buffer.from(rawChunk);
    totalBytes += chunk.byteLength;
    if (totalBytes > maxBytes) {
      throw new BodyTooLargeError();
    }
    chunks.push(chunk);
  }
  return Buffer.concat(chunks, totalBytes).toString("utf8");
}

function buildNormalizedParams(
  args: Record<string, unknown>,
): Record<string, unknown> {
  const normalized: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(args)) {
    if (key === "timeout" || value === null || value === undefined) {
      continue;
    }
    if (isRecord(value)) {
      const nested: Record<string, unknown> = {};
      for (const [pk, pv] of Object.entries(value)) {
        if (pv !== null && pv !== undefined) {
          nested[pk] = pv;
        }
      }
      normalized[key] = nested;
    } else {
      normalized[key] = value;
    }
  }
  return normalized;
}

function resolveOperation(raw: unknown): string {
  if (raw === undefined || raw === null) {
    return "list_messages";
  }
  if (typeof raw === "string") {
    const trimmed = raw.trim();
    return trimmed || "list_messages";
  }
  return String(raw);
}

function resolveTimeoutSeconds(raw: unknown): number {
  if (typeof raw !== "number" || !Number.isFinite(raw)) {
    return DISCORD_HISTORY_DEFAULT_TIMEOUT_S;
  }
  return Math.min(
    DISCORD_HISTORY_MAX_TIMEOUT_S,
    Math.max(DISCORD_HISTORY_MIN_TIMEOUT_S, raw),
  );
}

function normalizeRawSnowflake(value: unknown): string | null {
  let text: string;
  if (typeof value === "number") {
    if (!Number.isInteger(value) || value < 0) {
      return null;
    }
    text = String(value);
  } else if (typeof value === "string") {
    text = value.trim();
  } else {
    return null;
  }
  return SNOWFLAKE_RE.test(text) ? text : null;
}

function normalizeDiscordMessage(raw: unknown): DiscordHistoryMessage | null {
  if (!isRecord(raw)) {
    return null;
  }
  const messageId = normalizeRawSnowflake(raw.id);
  if (!messageId) {
    return null;
  }
  const author = isRecord(raw.author) ? raw.author : {};
  const authorId = normalizeRawSnowflake(author.id) ?? "";

  const attachments: DiscordHistoryAttachment[] = [];
  if (Array.isArray(raw.attachments)) {
    for (const item of raw.attachments) {
      if (!isRecord(item)) {
        continue;
      }
      const rawSize = item.size;
      const size =
        typeof rawSize === "number" &&
        Number.isInteger(rawSize) &&
        rawSize >= 0
          ? rawSize
          : 0;
      attachments.push({
        id: normalizeRawSnowflake(item.id) ?? "",
        filename: typeof item.filename === "string" ? item.filename : "",
        content_type:
          typeof item.content_type === "string" ? item.content_type : "",
        size,
        url: typeof item.url === "string" ? item.url : "",
      });
    }
  }

  const embeds: DiscordHistoryEmbed[] = [];
  if (Array.isArray(raw.embeds)) {
    for (const item of raw.embeds) {
      if (!isRecord(item)) {
        continue;
      }
      const url = typeof item.url === "string" ? item.url : "";
      const title = typeof item.title === "string" ? item.title : "";
      if (!url && !title) {
        continue;
      }
      const entry: DiscordHistoryEmbed = {};
      if (url) {
        entry.url = url;
      }
      if (title) {
        entry.title = title;
      }
      embeds.push(entry);
    }
  }

  return {
    id: messageId,
    timestamp: typeof raw.timestamp === "string" ? raw.timestamp : "",
    author_id: authorId,
    author_is_bot: author.bot === true,
    content: typeof raw.content === "string" ? raw.content : "",
    attachments,
    embeds,
  };
}

function extractAsOfDate(timestamp: string): string {
  const trimmed = timestamp.trim();
  if (ISO_DATE_PREFIX_RE.test(trimmed)) {
    return trimmed.slice(0, 10);
  }
  return "";
}

function buildSources(
  channelId: string,
  redactedMessages: readonly DiscordHistoryMessage[],
): DiscordHistorySourceEntry[] {
  const sources: DiscordHistorySourceEntry[] = [];
  const seen = new Set<string>();
  for (const msg of redactedMessages) {
    if (seen.has(msg.id)) {
      continue;
    }
    seen.add(msg.id);
    const docId = truncateCodePoints(
      `discord-history:${channelId}:${msg.id}`,
      DISCORD_HISTORY_MAX_DOC_ID_LEN,
    );
    const content = msg.content.trim();
    const title = truncateCodePoints(
      content || `Discord ${msg.id}`,
      DISCORD_HISTORY_MAX_TITLE_LEN,
    );
    sources.push({
      document_id: docId,
      identifier: docId,
      route: "discord-history",
      source_type: "community_post",
      identity: "internal_note",
      detail: "internal_note",
      tier: null,
      publisher: "Discord",
      provider: "discord-history:Discord",
      title,
      as_of: extractAsOfDate(msg.timestamp),
      as_of_basis: "publish_time",
      url: null,
      private: true,
      independent: true,
    });
    if (sources.length >= DISCORD_HISTORY_MAX_SOURCES) {
      break;
    }
  }
  return sources;
}

/**
 * Recursively replaces any accidental occurrence of `botToken` in both keys and
 * string values with `"[redacted]"`.
 */
export function redactBotToken<T>(value: T, botToken: string): T {
  if (!botToken) {
    return value;
  }
  if (typeof value === "string") {
    return (
      value.includes(botToken) ? value.replaceAll(botToken, "[redacted]") : value
    ) as T;
  }
  if (Array.isArray(value)) {
    return value.map((item) => redactBotToken(item, botToken)) as T;
  }
  if (isRecord(value)) {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(value)) {
      const safeKey = k.includes(botToken)
        ? k.replaceAll(botToken, "[redacted]")
        : k;
      out[safeKey] = redactBotToken(v, botToken);
    }
    return out as T;
  }
  return value;
}

/**
 * Computes 429 retry delay in seconds matching the legacy bridge contract:
 * `Retry-After` header first, then JSON body `retry_after`, fallback 1.0s,
 * negative clamped to 0.0s, capped at 60.0s.
 */
export function parseDiscordHistoryRetryAfterSeconds(
  headers: Headers | undefined,
  body: unknown,
): number {
  let delay: number | null = null;
  const headerRaw = headers?.get("retry-after")?.trim() ?? "";
  if (headerRaw) {
    const parsedHeader = Number(headerRaw);
    if (Number.isFinite(parsedHeader)) {
      delay = parsedHeader;
    }
  }
  if (delay === null && isRecord(body)) {
    const raw = body.retry_after;
    if (typeof raw === "number" && Number.isFinite(raw)) {
      delay = raw;
    }
  }
  if (delay === null || !Number.isFinite(delay)) {
    delay = DISCORD_HISTORY_DEFAULT_RETRY_S;
  } else if (delay < 0) {
    delay = 0;
  }
  return Math.min(DISCORD_HISTORY_RETRY_CAP_S, delay);
}

function isTimeoutOrAbortError(err: unknown, signal?: AbortSignal): boolean {
  if (signal?.aborted) {
    return true;
  }
  if (err instanceof DiscordQueueError && err.reason === "queue_aborted") {
    return true;
  }
  if (err instanceof SafeFetchError && err.code === "timeout") {
    return true;
  }
  if (typeof err === "object" && err !== null && "name" in err) {
    const name = (err as { name?: unknown }).name;
    if (name === "AbortError" || name === "TimeoutError") {
      return true;
    }
  }
  return false;
}

function makeFailure(params: {
  status: string;
  errorCode: string;
  errorCategory: string;
  hint: string;
  error?: string;
  includeDataNull?: boolean;
  normalizedParams: Record<string, unknown>;
  missingParameters?: readonly string[];
  acceptedRoutes?: readonly string[];
  acceptedOperations?: readonly string[];
  acceptedParameters?: readonly string[];
}): DiscordHistoryFailureEnvelope {
  return {
    ok: false,
    status: params.status,
    error_code: params.errorCode,
    error_category: params.errorCategory,
    error: params.error ?? `[${params.errorCategory}] ${params.hint}`,
    hint: params.hint,
    ...(params.includeDataNull ? { data: null } : {}),
    normalized_params: params.normalizedParams,
    ...(params.missingParameters
      ? { missing_parameters: [...params.missingParameters] }
      : {}),
    ...(params.acceptedRoutes
      ? { accepted_routes: [...params.acceptedRoutes] }
      : {}),
    ...(params.acceptedOperations
      ? { accepted_operations: [...params.acceptedOperations] }
      : {}),
    ...(params.acceptedParameters
      ? { accepted_parameters: [...params.acceptedParameters] }
      : {}),
    _declared_sources: [],
    _sources: [],
  };
}

export class DiscordHistoryMcpHandler {
  private readonly getExpectedToken: () => string;
  private readonly getAllowedChannels: () => ReadonlySet<string>;
  private readonly getBotToken: () => string;
  private readonly isStopping: () => boolean;
  private readonly apiBaseUrl: string;
  private readonly fetchImpl: typeof fetch;
  private readonly sleepFn: (ms: number, signal?: AbortSignal) => Promise<void>;
  private readonly nowFn: () => number;
  private readonly logger: SubsystemLogger;

  constructor(options: DiscordHistoryMcpHandlerOptions) {
    this.getExpectedToken = options.getExpectedToken;
    this.getAllowedChannels = options.getAllowedChannels;
    this.getBotToken = options.getBotToken;
    this.isStopping = options.isStopping ?? (() => false);
    this.apiBaseUrl = (options.apiBaseUrl ?? DISCORD_API_BASE_URL).replace(
      /\/+$/,
      "",
    );
    this.fetchImpl = options.fetchImpl ?? globalThis.fetch;
    this.sleepFn = options.sleepFn ?? sleepWithAbort;
    this.nowFn = options.nowFn ?? Date.now;
    this.logger =
      options.logger ?? createSubsystemLogger("discord-history-mcp");
  }

  async handleHttpRequest(
    req: IncomingMessage,
    res: ServerResponse,
  ): Promise<void> {
    const authHeader =
      req.headers.authorization ??
      (req.headers as Record<string, string | string[] | undefined>)[
        "Authorization"
      ];
    if (!verifyBearerToken(authHeader, this.getExpectedToken())) {
      sendJsonResponse(res, 401, { error: "unauthorized" });
      return;
    }

    if (this.isStopping()) {
      sendJsonResponse(res, 503, {
        ok: false,
        code: "gateway_stopping",
        detail: "Gateway is shutting down.",
      });
      return;
    }

    const method = (req.method ?? "GET").toUpperCase();
    if (method !== "POST") {
      sendJsonResponse(
        res,
        405,
        { error: "method_not_allowed" },
        { Allow: "POST" },
      );
      return;
    }

    let rawBody: string;
    try {
      rawBody = await readBoundedRequestBody(
        req,
        DISCORD_HISTORY_MCP_MAX_BODY_BYTES,
      );
    } catch (err) {
      if (err instanceof BodyTooLargeError) {
        sendJsonResponse(res, 413, {
          jsonrpc: "2.0",
          id: null,
          error: {
            code: -32600,
            message: "Request body too large",
          },
        });
        return;
      }
      sendJsonResponse(res, 400, {
        jsonrpc: "2.0",
        id: null,
        error: {
          code: -32700,
          message: "Parse error",
        },
      });
      return;
    }

    let parsed: unknown;
    try {
      parsed = JSON.parse(rawBody);
    } catch {
      sendJsonResponse(res, 400, {
        jsonrpc: "2.0",
        id: null,
        error: {
          code: -32700,
          message: "Parse error",
        },
      });
      return;
    }

    if (
      !isRecord(parsed) ||
      parsed.jsonrpc !== "2.0" ||
      typeof parsed.method !== "string" ||
      parsed.method.trim() === ""
    ) {
      sendJsonResponse(res, 400, {
        jsonrpc: "2.0",
        id: null,
        error: {
          code: -32600,
          message: "Invalid Request",
        },
      });
      return;
    }

    const hasId =
      "id" in parsed && parsed.id !== null && parsed.id !== undefined;
    if (
      hasId &&
      typeof parsed.id !== "string" &&
      typeof parsed.id !== "number"
    ) {
      sendJsonResponse(res, 400, {
        jsonrpc: "2.0",
        id: null,
        error: {
          code: -32600,
          message: "Invalid Request",
        },
      });
      return;
    }

    if (!hasId) {
      res.writeHead(202, { "Content-Length": 0 });
      res.end();
      return;
    }

    const reqId = parsed.id as string | number;
    const rpcMethod = parsed.method;
    const params = isRecord(parsed.params) ? parsed.params : {};

    if (rpcMethod === "initialize") {
      const requestedVersion =
        typeof params.protocolVersion === "string"
          ? params.protocolVersion
          : "";
      const protocolVersion = SUPPORTED_PROTOCOL_VERSIONS.has(requestedVersion)
        ? requestedVersion
        : DEFAULT_PROTOCOL_VERSION;
      sendJsonResponse(res, 200, {
        jsonrpc: "2.0",
        id: reqId,
        result: {
          protocolVersion,
          capabilities: { tools: {} },
          serverInfo: SERVER_INFO,
        },
      });
      return;
    }

    if (rpcMethod === "ping") {
      sendJsonResponse(res, 200, {
        jsonrpc: "2.0",
        id: reqId,
        result: {},
      });
      return;
    }

    if (rpcMethod === "tools/list") {
      sendJsonResponse(res, 200, {
        jsonrpc: "2.0",
        id: reqId,
        result: {
          tools: [DISCORD_HISTORY_RESEARCH_TOOL],
        },
      });
      return;
    }

    if (rpcMethod === "tools/call") {
      const toolName = typeof params.name === "string" ? params.name : "";
      const toolArgs = isRecord(params.arguments) ? params.arguments : {};
      const requestAbort = new AbortController();
      const onClientClose = (): void => {
        if (!res.writableEnded) {
          requestAbort.abort(new Error("client_disconnected"));
        }
      };
      req.once?.("aborted", onClientClose);
      res.once?.("close", onClientClose);
      try {
        const payload = await this.callTool(
          toolName,
          toolArgs,
          requestAbort.signal,
        );
        if (requestAbort.signal.aborted || res.writableEnded || res.destroyed) {
          return;
        }
        sendJsonResponse(res, 200, {
          jsonrpc: "2.0",
          id: reqId,
          result: {
            content: [
              {
                type: "text",
                text: JSON.stringify(payload),
              },
            ],
            structuredContent: payload,
            isError: !payload.ok,
          },
        });
      } finally {
        req.off?.("aborted", onClientClose);
        res.off?.("close", onClientClose);
      }
      return;
    }

    sendJsonResponse(res, 200, {
      jsonrpc: "2.0",
      id: reqId,
      error: {
        code: -32601,
        message: "Method not found",
      },
    });
  }

  async callTool(
    toolName: string,
    rawArgs: Record<string, unknown>,
    externalSignal?: AbortSignal,
  ): Promise<DiscordHistoryToolPayload> {
    const startedAt = this.nowFn();
    const botToken = this.getBotToken().trim();

    let logChannelId = "";
    let logLimit: number = DISCORD_HISTORY_DEFAULT_LIMIT;
    let logHasAfter = false;

    const finalize = (
      payload: DiscordHistoryToolPayload,
    ): DiscordHistoryToolPayload => {
      const redacted = redactBotToken(payload, botToken);
      const messageCount = redacted.ok ? redacted.data.message_count : 0;
      const durationMs = Math.max(0, this.nowFn() - startedAt);
      const logMeta = {
        channelId: logChannelId,
        limit: logLimit,
        hasAfter: logHasAfter,
        status: redacted.status,
        messageCount,
        durationMs,
      };
      if (redacted.ok) {
        this.logger.info("discord-history request completed", logMeta);
      } else {
        this.logger.warn("discord-history request failed", logMeta);
      }
      return redacted;
    };

    // 1. Route alias conflict check (researchdata_bridge.py:4050-4073)
    const routeEntries: Array<[string, unknown]> = [];
    for (const key of ROUTE_ALIAS_KEYS) {
      if (
        key in rawArgs &&
        rawArgs[key] !== null &&
        rawArgs[key] !== undefined
      ) {
        routeEntries.push([key, rawArgs[key]]);
      }
    }
    if (
      routeEntries.length > 1 &&
      !routeEntries.every(([, val]) =>
        valuesEqualForAlias(val, routeEntries[0]![1]),
      )
    ) {
      const conflictDesc = routeEntries
        .map(([k, v]) => `${k}=${formatPyRepr(v)}`)
        .join(", ");
      return finalize(
        makeFailure({
          status: "invalid_arguments",
          errorCode: "parameter_conflict",
          errorCategory: "参数错误",
          error: `[参数错误] 参数冲突：同一个参数 'route' 同时传入了不一致的值 (${conflictDesc})。请只传正名参数 'route'。`,
          hint: `参数 'route' 同时收到别名与正名且值不一致（${conflictDesc}）；请统一使用标准参数名 'route' 重试。`,
          normalizedParams: buildNormalizedParams(rawArgs),
        }),
      );
    }

    // Only a string names a route: String() would let an array or object through.
    const rawRoute = routeEntries.length > 0 ? routeEntries[0]![1] : "";
    // A present but non-string route is a wrong route, not a missing one.
    const route =
      typeof rawRoute === "string" ? rawRoute.trim() : routeEntries.length > 0 ? "\u0000non-string" : "";

    // 2. Parameter alias normalization & conflict check (researchdata_bridge.py:4112-4155)
    const grouped = new Map<string, Array<[string, unknown]>>();
    const nullKeys = new Set<string>();
    for (const [rawKey, rawVal] of Object.entries(rawArgs)) {
      const canonKey = PARAM_ALIAS_TABLE[rawKey] ?? rawKey;
      if (rawVal === null || rawVal === undefined) {
        nullKeys.add(canonKey);
        continue;
      }
      const list = grouped.get(canonKey);
      if (list) {
        list.push([rawKey, rawVal]);
      } else {
        grouped.set(canonKey, [[rawKey, rawVal]]);
      }
    }

    const normalized: Record<string, unknown> = {};
    for (const canonKey of nullKeys) {
      if (!grouped.has(canonKey)) {
        normalized[canonKey] = null;
      }
    }
    for (const [canonKey, entries] of grouped.entries()) {
      if (entries.length > 1) {
        const firstVal = entries[0]![1];
        if (!entries.every(([, val]) => valuesEqualForAlias(val, firstVal))) {
          const conflictDesc = entries
            .map(([k, v]) => `${k}=${formatPyRepr(v)}`)
            .join(", ");
          return finalize(
            makeFailure({
              status: "invalid_arguments",
              errorCode: "parameter_conflict",
              errorCategory: "参数错误",
              error: `[参数错误] 参数冲突：同一个参数 '${canonKey}' 同时传入了不一致的值 (${conflictDesc})。请只保留标准参数名 '${canonKey}'。`,
              hint: `参数 '${canonKey}' 存在正名与别名冲突（${conflictDesc}）；请统一使用标准参数名 '${canonKey}' 并只传一个值后重试。`,
              normalizedParams: buildNormalizedParams(normalized),
            }),
          );
        }
      }
      const canonicalEntry = entries.find(([k]) => k === canonKey);
      normalized[canonKey] = canonicalEntry ? canonicalEntry[1] : entries[0]![1];
    }

    const normalizedParams = buildNormalizedParams(normalized);

    // 3. Tool name & route checks (shared route-contract errors omit `data`)
    if (toolName !== "research") {
      return finalize(
        makeFailure({
          status: "invalid_arguments",
          errorCode: "invalid_route",
          errorCategory: "参数错误",
          acceptedRoutes: ACCEPTED_ROUTES,
          hint: HINT_INVALID_ROUTE,
          normalizedParams,
        }),
      );
    }

    if (!route) {
      const routesText = formatPyStringList(ACCEPTED_ROUTES);
      return finalize(
        makeFailure({
          status: "invalid_arguments",
          errorCode: "missing_required_parameters",
          errorCategory: "参数错误",
          missingParameters: ["route"],
          acceptedRoutes: ACCEPTED_ROUTES,
          error: `[参数错误] research 缺少必填参数 'route'（或其别名 'source'/'channel'/'provider'）。可选路由: ${routesText}。`,
          hint: `请传入必填参数 route（支持的值: ${routesText}；也接受别名 source/channel/provider）后重试。`,
          normalizedParams,
        }),
      );
    }

    if (route !== "discord-history") {
      return finalize(
        makeFailure({
          status: "invalid_arguments",
          errorCode: "invalid_route",
          errorCategory: "参数错误",
          acceptedRoutes: ACCEPTED_ROUTES,
          hint: HINT_INVALID_ROUTE,
          normalizedParams,
        }),
      );
    }

    // 4. Operation validation (researchdata_bridge.py:4425-4452, omits `data`)
    const operation = resolveOperation(normalized.operation);
    if (operation !== "list_messages") {
      const opsText = formatPyStringList(ACCEPTED_OPERATIONS);
      const paramsText = formatPyStringList(ACCEPTED_TOP_PARAMETERS);
      return finalize(
        makeFailure({
          status: "invalid_arguments",
          errorCode: "invalid_operation",
          errorCategory: "参数错误",
          acceptedOperations: ACCEPTED_OPERATIONS,
          acceptedParameters: ACCEPTED_TOP_PARAMETERS,
          error: `[参数错误] 路由 'discord-history' 不支持 operation='${operation}'。支持的操作: ${opsText}；接受的参数: ${paramsText}。`,
          hint: `请将 operation 改为 ${opsText} 之一（可调用 catalog(route='discord-history') 查看完整参数说明与示例）。`,
          normalizedParams,
        }),
      );
    }

    // 5. Unknown parameters validation (researchdata_bridge.py:4454-4493, omits `data`)
    const unknownParams = Object.entries(normalized)
      .filter(
        ([k, v]) =>
          v !== null && v !== undefined && !ALLOWED_TOP_PARAMETERS.has(k),
      )
      .map(([k]) => k)
      .sort();
    if (unknownParams.length > 0) {
      const unknownText = formatPyStringList(unknownParams);
      const paramsText = formatPyStringList(ACCEPTED_TOP_PARAMETERS);
      return finalize(
        makeFailure({
          status: "invalid_arguments",
          errorCode: "unknown_parameters",
          errorCategory: "参数错误",
          acceptedParameters: ACCEPTED_TOP_PARAMETERS,
          error: `[参数错误] 路由 'discord-history'（operation='list_messages'）收到不认识的参数: ${unknownText}。该操作接受的参数: ${paramsText}。`,
          hint: `请移除或修正未知参数 ${unknownText}，仅使用 ${paramsText} 中的参数（不确定参数时先查 catalog(route='discord-history')）。`,
          normalizedParams,
        }),
      );
    }

    // 6. Discord-handler parameter & credential checks (_discord_failure includes `data: null`)
    const rawChannelId = normalized.channel_id;
    const channelId =
      typeof rawChannelId === "string" ? rawChannelId.trim() : "";
    if (!SNOWFLAKE_RE.test(channelId)) {
      return finalize(
        makeFailure({
          status: "invalid_arguments",
          errorCode: "invalid_arguments",
          errorCategory: "参数错误",
          hint: HINT_INVALID_CHANNEL,
          includeDataNull: true,
          normalizedParams,
        }),
      );
    }
    logChannelId = channelId;

    if (!this.getAllowedChannels().has(channelId)) {
      return finalize(
        makeFailure({
          status: "invalid_arguments",
          errorCode: "invalid_arguments",
          errorCategory: "参数错误",
          hint: HINT_WHITELIST,
          includeDataNull: true,
          normalizedParams,
        }),
      );
    }

    let after: string | undefined;
    const rawAfter = normalized.after;
    if (
      rawAfter === undefined ||
      rawAfter === null ||
      (typeof rawAfter === "string" && rawAfter.trim() === "")
    ) {
      after = undefined;
    } else if (
      typeof rawAfter === "string" &&
      SNOWFLAKE_RE.test(rawAfter.trim())
    ) {
      after = rawAfter.trim();
      logHasAfter = true;
    } else {
      return finalize(
        makeFailure({
          status: "invalid_arguments",
          errorCode: "invalid_arguments",
          errorCategory: "参数错误",
          hint: HINT_INVALID_AFTER,
          includeDataNull: true,
          normalizedParams,
        }),
      );
    }

    let limit = DISCORD_HISTORY_DEFAULT_LIMIT;
    const rawLimit = normalized.limit;
    if (rawLimit !== undefined && rawLimit !== null) {
      if (
        typeof rawLimit !== "number" ||
        !Number.isInteger(rawLimit) ||
        rawLimit < 1 ||
        rawLimit > DISCORD_HISTORY_MAX_LIMIT
      ) {
        return finalize(
          makeFailure({
            status: "invalid_arguments",
            errorCode: "invalid_arguments",
            errorCategory: "参数错误",
            hint: HINT_INVALID_LIMIT,
            includeDataNull: true,
            normalizedParams,
          }),
        );
      }
      limit = rawLimit;
    }
    logLimit = limit;

    if (!botToken) {
      return finalize(
        makeFailure({
          status: "source_missing",
          errorCode: "source_missing",
          errorCategory: "上游不可用",
          hint: HINT_MISSING_TOKEN,
          includeDataNull: true,
          normalizedParams,
        }),
      );
    }

    const timeoutSeconds = resolveTimeoutSeconds(normalized.timeout);
    const totalBudgetMs = Math.round(timeoutSeconds * 1000);
    const deadlineAt = this.nowFn() + totalBudgetMs;
    const budgetController = new AbortController();
    const budgetTimer = setTimeout(() => {
      const timeoutErr = new Error("Discord history request timed out");
      timeoutErr.name = "TimeoutError";
      budgetController.abort(timeoutErr);
    }, totalBudgetMs);
    budgetTimer.unref?.();

    const callSignal = externalSignal
      ? AbortSignal.any([budgetController.signal, externalSignal])
      : budgetController.signal;

    const getRemainingMs = (): number => deadlineAt - this.nowFn();
    const isBudgetExhausted = (): boolean =>
      callSignal.aborted || getRemainingMs() <= 0;

    const makeTimeoutFailure = (): DiscordHistoryToolPayload =>
      finalize(
        makeFailure({
          status: "timeout",
          errorCode: "timeout",
          errorCategory: "上游不可用",
          hint: HINT_TIMEOUT,
          includeDataNull: true,
          normalizedParams,
        }),
      );

    const executeAttempt = async (): Promise<{
      body: unknown;
      status: number;
    }> => {
      const remainingMs = getRemainingMs();
      if (callSignal.aborted || remainingMs <= 0) {
        const timeoutErr = new Error("Discord history request timed out");
        timeoutErr.name = "TimeoutError";
        throw timeoutErr;
      }
      let lastHeaders: Headers | undefined;
      let lastStatus = 200;
      const observingFetch: DiscordFetch = async (url, init) => {
        const resp = await this.fetchImpl(url, {
          ...init,
          redirect: "error",
        });
        lastHeaders = resp.headers;
        lastStatus = resp.status;
        return resp;
      };
      const restClient = new RequestClient(botToken, {
        apiBaseUrl: this.apiBaseUrl,
        timeoutMs: remainingMs,
        queueRequests: false,
        fetchImpl: observingFetch,
      });
      try {
        const body = await restClient.executeRequest(
          "GET",
          `/channels/${channelId}/messages`,
          {
            query: after ? { limit, after } : { limit },
            signal: callSignal,
          },
        );
        return { body, status: lastStatus };
      } catch (err) {
        if (err instanceof RateLimitError) {
          (
            err as RateLimitError & { _responseHeaders?: Headers }
          )._responseHeaders = lastHeaders;
        }
        throw err;
      }
    };

    let parsedBody: unknown;
    let responseStatus = 200;
    try {
      try {
        const first = await executeAttempt();
        parsedBody = first.body;
        responseStatus = first.status;
      } catch (firstErr) {
        if (isBudgetExhausted() || isTimeoutOrAbortError(firstErr, callSignal)) {
          return makeTimeoutFailure();
        }
        if (firstErr instanceof RateLimitError) {
          const headers = (
            firstErr as RateLimitError & { _responseHeaders?: Headers }
          )._responseHeaders;
          const retrySeconds = parseDiscordHistoryRetryAfterSeconds(
            headers,
            firstErr.rawBody,
          );
          const retryMs = Math.round(retrySeconds * 1000);
          const remainingBeforeSleep = getRemainingMs();
          if (
            callSignal.aborted ||
            remainingBeforeSleep <= 0 ||
            retryMs >= remainingBeforeSleep
          ) {
            return makeTimeoutFailure();
          }
          await this.sleepFn(retryMs, callSignal);
          if (isBudgetExhausted()) {
            return makeTimeoutFailure();
          }
          const second = await executeAttempt();
          parsedBody = second.body;
          responseStatus = second.status;
        } else {
          throw firstErr;
        }
      }
    } catch (err) {
      // Timeout takes precedence over HTTP error mapping (e.g. budget exhausted while reading 429 body).
      if (isBudgetExhausted() || isTimeoutOrAbortError(err, callSignal)) {
        return makeTimeoutFailure();
      }
      if (err instanceof RateLimitError) {
        return finalize(
          makeFailure({
            status: "rate_limited",
            errorCode: "rate_limited",
            errorCategory: "权限或额度",
            hint: HINT_RATE_LIMITED,
            includeDataNull: true,
            normalizedParams,
          }),
        );
      }
      if (err instanceof DiscordError) {
        if (err.status === 401 || err.status === 403) {
          return finalize(
            makeFailure({
              status: "not_authorized",
              errorCode: "not_authorized",
              errorCategory: "权限或额度",
              hint: HINT_NOT_AUTHORIZED,
              includeDataNull: true,
              normalizedParams,
            }),
          );
        }
        return finalize(
          makeFailure({
            status: "upstream_error",
            errorCode: "upstream_error",
            errorCategory: "上游不可用",
            hint: `Discord 历史读取失败，HTTP 状态 ${err.status}。`,
            includeDataNull: true,
            normalizedParams,
          }),
        );
      }
      return finalize(
        makeFailure({
          status: "upstream_error",
          errorCode: "upstream_error",
          errorCategory: "上游不可用",
          hint: HINT_UPSTREAM_ERROR,
          includeDataNull: true,
          normalizedParams,
        }),
      );
    } finally {
      clearTimeout(budgetTimer);
    }

    if (isBudgetExhausted()) {
      return makeTimeoutFailure();
    }

    if (responseStatus !== 200) {
      return finalize(
        makeFailure({
          status: "upstream_error",
          errorCode: "upstream_error",
          errorCategory: "上游不可用",
          hint: `Discord 历史读取失败，HTTP 状态 ${responseStatus}。`,
          includeDataNull: true,
          normalizedParams,
        }),
      );
    }

    if (!Array.isArray(parsedBody)) {
      return finalize(
        makeFailure({
          status: "upstream_error",
          errorCode: "upstream_error",
          errorCategory: "上游不可用",
          hint: HINT_UPSTREAM_ERROR,
          includeDataNull: true,
          normalizedParams,
        }),
      );
    }

    const messages: DiscordHistoryMessage[] = [];
    for (const item of parsedBody) {
      const normalizedMsg = normalizeDiscordMessage(item);
      if (normalizedMsg) {
        // Redact botToken before title derivation so truncation can never leak a partial token.
        messages.push(redactBotToken(normalizedMsg, botToken));
      }
    }
    messages.sort((a, b) => {
      const aId = BigInt(a.id);
      const bId = BigInt(b.id);
      return aId < bId ? -1 : aId > bId ? 1 : 0;
    });

    const declaredSources = buildSources(channelId, messages);
    const envelope: DiscordHistorySuccessEnvelope = {
      ok: true,
      status: "ok",
      data: {
        messages,
        has_more: parsedBody.length === limit,
        message_count: messages.length,
      },
      normalized_params: normalizedParams,
      _declared_sources: declaredSources,
      _sources: declaredSources,
    };

    return finalize(envelope);
  }
}
