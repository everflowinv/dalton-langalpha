/**
 * Read-only Feishu OpenAPI proxy service (`FeishuOpenApiService`) and handlers
 * for `POST /internal/feishu/{bot-info,chats,chat-member,doc/read,wiki/nodes,wiki/node}`.
 *
 * Reads Feishu credentials independently from `config.channels.feishu` (decoupled
 * from inbound WebSocket adapters) and automatically rebuilds the SDK client
 * whenever credentials change (e.g. on credential hot-refresh).
 */

import type * as Lark from "@larksuiteoapi/node-sdk";
import {
  createSubsystemLogger,
  type SubsystemLogger,
} from "../shared/logger.js";
import {
  asString,
  asTrimmedString,
  FEISHU_DEFAULT_CONTENT_CHARS,
  FEISHU_HTTP_TIMEOUT_MS,
  FEISHU_MAX_CONTENT_CHARS,
  FEISHU_MIN_CONTENT_CHARS,
  FeishuApiError,
  FeishuOpenApiClient,
  type FeishuOpenApiCredentials,
  feishuNodeSummary,
  parseFeishuToken,
  resolveFeishuDocument,
  resolveFeishuNodeForCheck,
  sanitizeFeishuResponsePreview,
  softGetNode,
} from "./client.js";

export const FEISHU_READ_BODY_MAX_BYTES = 256 * 1024;
export const FEISHU_READ_BODY_TIMEOUT_MS = 15_000;

export const FEISHU_READ_ROUTE_PATHS = {
  botInfo: "/internal/feishu/bot-info",
  chats: "/internal/feishu/chats",
  chatMember: "/internal/feishu/chat-member",
  docRead: "/internal/feishu/doc/read",
  wikiNodes: "/internal/feishu/wiki/nodes",
  wikiNode: "/internal/feishu/wiki/node",
} as const;

const FEISHU_READ_ONLY_PATH_SET: ReadonlySet<string> = new Set(
  Object.values(FEISHU_READ_ROUTE_PATHS),
);

export function isFeishuReadOnlyRoute(pathname: string): boolean {
  return FEISHU_READ_ONLY_PATH_SET.has(pathname);
}

const FEISHU_CHAT_ID_RE = /^oc_[A-Za-z0-9_-]+$/;
const FEISHU_OPEN_ID_RE = /^ou_[A-Za-z0-9_-]+$/;

export interface FeishuRouteResult {
  status: number;
  data: Record<string, unknown>;
}

export interface FeishuOpenApiServiceOptions {
  getCredentials: () => FeishuOpenApiCredentials | null | undefined;
  timeoutMs?: number;
  logger?: SubsystemLogger;
  baseHttpInstance?: Lark.HttpInstance;
  clientFactory?: (
    creds: FeishuOpenApiCredentials,
    timeoutMs: number,
  ) => FeishuOpenApiClient;
}

interface CachedClientEntry {
  appId: string;
  appSecret: string;
  domain: string | undefined;
  client: FeishuOpenApiClient;
}

function parseOptionalInt(raw: unknown, fallback: number): number {
  if (
    raw === undefined ||
    raw === null ||
    raw === "" ||
    raw === 0 ||
    typeof raw === "boolean"
  ) {
    return fallback;
  }
  if (typeof raw === "number") {
    if (!Number.isFinite(raw)) {
      return fallback;
    }
    const truncated = Math.trunc(raw);
    if (truncated > Number.MAX_SAFE_INTEGER) {
      return Number.MAX_SAFE_INTEGER;
    }
    if (truncated < -Number.MAX_SAFE_INTEGER) {
      return -Number.MAX_SAFE_INTEGER;
    }
    return truncated;
  }
  if (typeof raw === "string") {
    const trimmed = raw.trim();
    if (/^[+-]?\d+$/.test(trimmed)) {
      const parsed = Number.parseInt(trimmed, 10);
      if (Number.isSafeInteger(parsed)) {
        return parsed;
      }
      return trimmed.startsWith("-")
        ? -Number.MAX_SAFE_INTEGER
        : Number.MAX_SAFE_INTEGER;
    }
  }
  return fallback;
}

export class FeishuOpenApiService {
  private readonly getCredentials: () =>
    | FeishuOpenApiCredentials
    | null
    | undefined;
  private readonly timeoutMs: number;
  private readonly logger: SubsystemLogger;
  private readonly clientFactory: (
    creds: FeishuOpenApiCredentials,
    timeoutMs: number,
  ) => FeishuOpenApiClient;
  private cached: CachedClientEntry | null = null;

  constructor(options: FeishuOpenApiServiceOptions) {
    this.getCredentials = options.getCredentials;
    this.timeoutMs = options.timeoutMs ?? FEISHU_HTTP_TIMEOUT_MS;
    this.logger =
      options.logger ?? createSubsystemLogger("feishu-openapi");
    this.clientFactory =
      options.clientFactory ??
      ((creds, timeoutMs) =>
        new FeishuOpenApiClient({
          appId: creds.appId,
          appSecret: creds.appSecret,
          domain: creds.domain,
          timeoutMs,
          baseHttpInstance: options.baseHttpInstance,
          logger: this.logger,
        }));
  }

  /**
   * Returns a cached `FeishuOpenApiClient` for the current credentials,
   * automatically rebuilding it when `appId`, `appSecret`, or `domain`
   * changes (credential hot-refresh) and returning `null` when unconfigured.
   */
  getClient(): FeishuOpenApiClient | null {
    const creds = this.getCredentials();
    const appId = (creds?.appId ?? "").trim();
    const appSecret = (creds?.appSecret ?? "").trim();
    const domain = creds?.domain?.trim() || undefined;
    if (!appId || !appSecret) {
      this.cached = null;
      return null;
    }
    if (
      this.cached &&
      this.cached.appId === appId &&
      this.cached.appSecret === appSecret &&
      this.cached.domain === domain
    ) {
      return this.cached.client;
    }
    const client = this.clientFactory(
      { appId, appSecret, ...(domain ? { domain } : {}) },
      this.timeoutMs,
    );
    this.cached = { appId, appSecret, domain, client };
    return client;
  }

  async run(
    fn: (client: FeishuOpenApiClient) => Promise<Record<string, unknown>>,
  ): Promise<FeishuRouteResult> {
    const client = this.getClient();
    if (!client) {
      return {
        status: 503,
        data: { ok: false, error: "feishu_not_configured" },
      };
    }
    try {
      const data = await fn(client);
      return { status: 200, data };
    } catch (err) {
      if (err instanceof FeishuApiError) {
        const safeDetail =
          sanitizeFeishuResponsePreview(err.message, {
            secrets: [client.appSecret, client.appId],
            limit: 400,
          }) || err.errorCode;
        this.logger.warn("Feishu OpenAPI route call failed", {
          error_code: err.errorCode,
        });
        const payload: Record<string, unknown> = {
          ok: false,
          error: err.errorCode,
          detail: safeDetail,
        };
        if (err.phases && err.phases.length > 0) {
          payload.phases = err.phases;
        }
        return { status: 502, data: payload };
      }
      throw err;
    }
  }

  async handleBotInfo(
    _body: Record<string, unknown>,
  ): Promise<FeishuRouteResult> {
    const res = await this.run(async (client) => {
      const appName = await client.botInfo();
      return { app_name: appName };
    });
    if (res.status !== 200) {
      return res;
    }
    const appName = asTrimmedString(res.data.app_name);
    if (!appName) {
      return {
        status: 502,
        data: { ok: false, error: "feishu_bot_name_missing" },
      };
    }
    return {
      status: 200,
      data: { ok: true, app_name: appName },
    };
  }

  async handleChats(
    _body: Record<string, unknown>,
  ): Promise<FeishuRouteResult> {
    return await this.run(async (client) => {
      const chats = await client.listBotChats();
      return { ok: true, chats };
    });
  }

  /** `{chat_id: "oc_*", open_id: "ou_*"}` -> `{ok: true, is_member}`; the backend's report-target check. */
  async handleChatMember(
    body: Record<string, unknown>,
  ): Promise<FeishuRouteResult> {
    if (typeof body.chat_id !== "string") {
      return { status: 400, data: { ok: false, error: "invalid_chat_id" } };
    }
    if (typeof body.open_id !== "string") {
      return { status: 400, data: { ok: false, error: "invalid_open_id" } };
    }
    const chatId = body.chat_id.trim();
    const openId = body.open_id.trim();
    if (!FEISHU_CHAT_ID_RE.test(chatId)) {
      return { status: 400, data: { ok: false, error: "invalid_chat_id" } };
    }
    if (!FEISHU_OPEN_ID_RE.test(openId)) {
      return { status: 400, data: { ok: false, error: "invalid_open_id" } };
    }
    return await this.run(async (client) => ({
      ok: true,
      is_member: await client.isChatMember(chatId, openId),
    }));
  }

  async handleDocRead(
    body: Record<string, unknown>,
  ): Promise<FeishuRouteResult> {
    const { kind, token } = parseFeishuToken(body.token);
    const preResolved = asTrimmedString(body.document_id);
    if (!token && !preResolved) {
      return {
        status: 400,
        data: { ok: false, error: "invalid_token" },
      };
    }
    const rawMaxChars = parseOptionalInt(
      body.max_chars,
      FEISHU_DEFAULT_CONTENT_CHARS,
    );
    const maxChars = Math.max(
      FEISHU_MIN_CONTENT_CHARS,
      Math.min(rawMaxChars, FEISHU_MAX_CONTENT_CHARS),
    );
    const rawOffset = parseOptionalInt(body.offset, 0);
    const offset = Math.max(0, rawOffset);

    return await this.run(async (client) => {
      const { documentId, node } = preResolved
        ? { documentId: preResolved, node: null }
        : await resolveFeishuDocument(client, kind, token);

      const document = await client.getDocument(documentId);
      const content = await client.rawContent(documentId);

      // Slice by Unicode code points so pagination offsets match Python `len(str)` / `str[a:b]`.
      const chars = Array.from(content);
      const totalChars = chars.length;
      const segmentChars = chars.slice(offset, offset + maxChars);
      const segment = segmentChars.join("");
      const endOffset = offset + segmentChars.length;
      const truncated = endOffset < totalChars;
      const nextOffset = truncated ? endOffset : null;

      const payload: Record<string, unknown> = {
        ok: true,
        document_id: documentId,
        title: asString(document.title) || asString(node?.title) || "",
        content: segment,
        offset,
        total_chars: totalChars,
        next_offset: nextOffset,
        truncated,
      };
      if (node && Object.keys(node).length > 0) {
        payload.node_token = asString(node.node_token);
        payload.space_id = asString(node.space_id);
      }
      return payload;
    });
  }

  async handleWikiNodes(
    body: Record<string, unknown>,
  ): Promise<FeishuRouteResult> {
    const spaceId = asTrimmedString(body.space_id);
    const parentNodeToken = asTrimmedString(body.parent_node_token);

    if (!spaceId) {
      return await this.run(async (client) => {
        const spaces = await client.listSpaces();
        return {
          ok: true,
          spaces: spaces.map((s) => ({
            space_id: asString(s.space_id),
            name: asString(s.name),
            description: asString(s.description),
          })),
        };
      });
    }

    return await this.run(async (client) => {
      const nodes = await client.listNodes(spaceId, parentNodeToken);
      return {
        ok: true,
        space_id: spaceId,
        nodes: nodes.map((n) => feishuNodeSummary(n)),
      };
    });
  }

  async handleWikiNode(
    body: Record<string, unknown>,
  ): Promise<FeishuRouteResult> {
    const { kind, token } = parseFeishuToken(body.token);
    if (!token) {
      return {
        status: 400,
        data: { ok: false, error: "invalid_token" },
      };
    }
    const objType = asTrimmedString(body.obj_type);

    return await this.run(async (client) => {
      const node = objType
        ? await softGetNode(client, token, objType)
        : (await resolveFeishuNodeForCheck(client, kind, token)).node;
      if (!node || Object.keys(node).length === 0) {
        return { ok: true, node: null, reason: "not_in_wiki" };
      }
      return { ok: true, node: feishuNodeSummary(node) };
    });
  }

  async handleReadRoute(
    pathname: string,
    body: Record<string, unknown>,
  ): Promise<FeishuRouteResult | null> {
    switch (pathname) {
      case FEISHU_READ_ROUTE_PATHS.botInfo:
        return await this.handleBotInfo(body);
      case FEISHU_READ_ROUTE_PATHS.chats:
        return await this.handleChats(body);
      case FEISHU_READ_ROUTE_PATHS.chatMember:
        return await this.handleChatMember(body);
      case FEISHU_READ_ROUTE_PATHS.docRead:
        return await this.handleDocRead(body);
      case FEISHU_READ_ROUTE_PATHS.wikiNodes:
        return await this.handleWikiNodes(body);
      case FEISHU_READ_ROUTE_PATHS.wikiNode:
        return await this.handleWikiNode(body);
      default:
        return null;
    }
  }
}
