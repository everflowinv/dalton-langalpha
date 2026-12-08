/**
 * Markdown image extraction, SSRF-safe remote image download (with DNS IP
 * pinning, manual per-hop redirect re-validation, and per-request 20 MiB total
 * remote download budget), multipart upload to `/open-apis/drive/v1/medias/upload_all`,
 * and two-stage docx image block binding (`parent_node = block_id` with
 * `document_id` fallback) strictly scoped to blocks inserted by the current call.
 */

import { isIP } from "node:net";
import path from "node:path";
import { Agent as UndiciAgent } from "undici";
import {
  defaultResolveHostIps,
  type HostIpResolver,
  isBlockedHostnameOrIp,
  readStreamWithLimit,
  SafeFetchError,
} from "../shared/safe-fetch.js";
import {
  asString,
  asTrimmedString,
  FeishuApiError,
  type FeishuOpenApiClient,
  isPlainRecord,
  sanitizeFeishuResponsePreview,
} from "./client.js";

export const FEISHU_IMAGE_MAX_BYTES = 10 * 1024 * 1024;
export const FEISHU_IMAGE_TOTAL_MAX_BYTES = 20 * 1024 * 1024;
export const FEISHU_DOC_IMAGE_BLOCK_TYPE = 27;
export const FEISHU_IMAGE_MAX_REDIRECTS = 3;
export const FEISHU_IMAGE_FETCH_TIMEOUT_MS = 30_000;

export const FEISHU_IMAGE_ALLOWED_EXTENSIONS: ReadonlySet<string> = new Set([
  ".png",
  ".jpg",
  ".jpeg",
  ".webp",
  ".gif",
]);

const FEISHU_IMAGE_REDIRECT_CODES: ReadonlySet<number> = new Set([
  301, 302, 303, 307, 308,
]);

const MARKDOWN_IMAGE_RE =
  /!\[[^\]\n]*\]\(\s*([^)\s]+)(?:\s+"[^"]*")?\s*\)/g;
const URL_WITH_QUERY_OR_FRAG_RE =
  /\bhttps?:\/\/[^\s"'<>)\]}]+/gi;

export interface FeishuImageBindFailure {
  ref: string;
  block_id: string;
  reason: string;
}

export interface FeishuImageBindOutcome {
  total: number;
  bound: number;
  failed: FeishuImageBindFailure[];
}

export interface PinnedDispatcherHandle {
  dispatcher: unknown;
  close?: () => Promise<void> | void;
}

export type PinnedDispatcherFactory = (
  pinnedIp: string,
  hostname: string,
) => PinnedDispatcherHandle;

export interface FeishuRemoteImageFetchOptions {
  resolveHostIps?: HostIpResolver;
  fetchImpl?: typeof fetch;
  createDispatcher?: PinnedDispatcherFactory;
  timeoutMs?: number;
  maxBytes?: number;
  maxTotalRemoteBytes?: number;
  maxRedirects?: number;
  onBytesRead?: (deltaBytes: number) => void;
}

/**
 * Strips credentials, query strings, and fragments from URL references so
 * signed links / tokens never appear in `images.failed[].ref` or `warning`.
 * Returns `scheme://host/path` for URLs, or strips `?`/`#` suffixes for paths.
 */
export function sanitizeImageRefForOutput(ref: string): string {
  const trimmed = asString(ref).trim();
  if (!trimmed) {
    return "";
  }
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(trimmed)) {
    try {
      const parsed = new URL(trimmed);
      return `${parsed.protocol}//${parsed.host}${parsed.pathname}`;
    } catch {
      return trimmed.split(/[?#]/, 1)[0] ?? "";
    }
  }
  return trimmed.split(/[?#]/, 1)[0] ?? trimmed;
}

function scrubUrlsInText(text: string): string {
  return text.replace(URL_WITH_QUERY_OR_FRAG_RE, (match) =>
    sanitizeImageRefForOutput(match),
  );
}

export function extractMarkdownImageRefs(
  markdown: string,
  dedup = true,
): string[] {
  const refs: string[] = [];
  const seen = new Set<string>();
  const source = markdown || "";
  MARKDOWN_IMAGE_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = MARKDOWN_IMAGE_RE.exec(source)) !== null) {
    const ref = (match[1] ?? "").trim();
    if (!ref) {
      continue;
    }
    if (dedup) {
      if (seen.has(ref)) {
        continue;
      }
      seen.add(ref);
    }
    refs.push(ref);
  }
  return refs;
}

/**
 * Creates a single-use undici `Agent` whose `connect.lookup` callback always
 * returns the pre-validated public IP while leaving the URL hostname intact
 * for the HTTP `Host` header and TLS SNI / certificate verification.
 */
export function createPinnedIpDispatcher(
  pinnedIp: string,
): PinnedDispatcherHandle {
  const family: 4 | 6 = isIP(pinnedIp) === 6 ? 6 : 4;
  const lookup = (
    _hostname: string,
    lookupOptions: unknown,
    callback: (...args: unknown[]) => void,
  ): void => {
    const wantsAll =
      typeof lookupOptions === "object" &&
      lookupOptions !== null &&
      Boolean((lookupOptions as { all?: unknown }).all);
    if (wantsAll) {
      callback(null, [{ address: pinnedIp, family }]);
    } else {
      callback(null, pinnedIp, family);
    }
  };
  const agent = new UndiciAgent({
    connect: {
      lookup: lookup as never,
    },
  });
  return {
    dispatcher: agent,
    close: async () => {
      try {
        await agent.close();
      } catch {
        // Ignore pool close errors after hop finishes.
      }
    },
  };
}

async function* trackStreamBytes(
  body: ReadableStream<Uint8Array>,
  onBytesRead: (deltaBytes: number) => void,
): AsyncGenerator<Uint8Array> {
  const reader = body.getReader();
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) {
        break;
      }
      if (value && value.byteLength > 0) {
        onBytesRead(value.byteLength);
        yield value;
      }
    }
  } finally {
    try {
      await reader.cancel();
    } catch {
      // Ignore cancellation errors during stream teardown.
    }
    try {
      reader.releaseLock();
    } catch {
      // Ignore lock release errors.
    }
  }
}

async function cancelBodyQuietly(response: Response): Promise<void> {
  try {
    await response.body?.cancel();
  } catch {
    // Ignore cancellation errors.
  }
}

/**
 * Downloads a remote `http(s)://` image with full SSRF validation on every hop
 * (blocking loopback, RFC1918, link-local `169.254/16`, CGNAT `100.64/10`,
 * multicast/reserved, and IPv4-mapped IPv6 addresses), manual redirect handling
 * up to 3 hops, and per-hop IP pinning via custom dispatcher `lookup`.
 */
export async function fetchRemoteFeishuImage(
  rawUrl: string,
  options: FeishuRemoteImageFetchOptions = {},
): Promise<{ data: Buffer; finalUrl: string }> {
  const resolveHostIps = options.resolveHostIps ?? defaultResolveHostIps;
  const fetchFn = options.fetchImpl ?? globalThis.fetch;
  const createDispatcher =
    options.createDispatcher ?? ((ip: string) => createPinnedIpDispatcher(ip));
  const timeoutMs = options.timeoutMs ?? FEISHU_IMAGE_FETCH_TIMEOUT_MS;
  const maxBytes = options.maxBytes ?? FEISHU_IMAGE_MAX_BYTES;
  const maxRedirects = options.maxRedirects ?? FEISHU_IMAGE_MAX_REDIRECTS;

  let current = rawUrl;
  for (let hop = 0; hop <= maxRedirects; hop += 1) {
    let parsed: URL;
    try {
      parsed = new URL(current);
    } catch {
      throw new FeishuApiError("image_url_blocked", "unparseable URL");
    }

    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      throw new FeishuApiError(
        "image_url_blocked",
        `URL must be http(s), got scheme ${parsed.protocol}`,
      );
    }

    if (parsed.username || parsed.password) {
      throw new FeishuApiError(
        "image_url_blocked",
        "URL must not contain embedded credentials",
      );
    }

    const hostname = parsed.hostname;
    if (!hostname || isBlockedHostnameOrIp(hostname)) {
      throw new FeishuApiError(
        "image_url_blocked",
        `access to blocked/private host ${hostname || "(empty)"} is not allowed`,
      );
    }

    let resolvedIps: readonly string[];
    try {
      resolvedIps = await resolveHostIps(hostname);
    } catch (err) {
      throw new FeishuApiError(
        "image_url_blocked",
        `DNS resolution failed for ${hostname}`,
        { cause: err },
      );
    }

    if (!resolvedIps || resolvedIps.length === 0) {
      throw new FeishuApiError(
        "image_url_blocked",
        `DNS resolution returned no addresses for ${hostname}`,
      );
    }

    const blockedIp = resolvedIps.find((ip) => isBlockedHostnameOrIp(ip));
    if (blockedIp) {
      throw new FeishuApiError(
        "image_url_blocked",
        `host ${hostname} resolves to private/reserved address ${blockedIp}`,
      );
    }

    const pinnedIp = resolvedIps[0]!;
    const pinnedHandle = createDispatcher(pinnedIp, hostname);
    const controller = new AbortController();
    const timer =
      timeoutMs > 0
        ? setTimeout(() => controller.abort(), timeoutMs)
        : undefined;
    timer?.unref?.();

    try {
      const requestInit: RequestInit & { dispatcher?: unknown } = {
        method: "GET",
        headers: {
          "User-Agent": "dalton-channel-gateway/1.0",
          Accept: "*/*",
        },
        redirect: "manual",
        signal: controller.signal,
        dispatcher: pinnedHandle.dispatcher,
      };
      let response: Response;
      try {
        response = await fetchFn(parsed.toString(), requestInit);
      } catch (err) {
        if (controller.signal.aborted) {
          throw new FeishuApiError("feishu_network_error", "timeout", {
            cause: err,
          });
        }
        const errName = err instanceof Error ? err.name : "Error";
        throw new FeishuApiError("feishu_network_error", errName, {
          cause: err,
        });
      }

      if (FEISHU_IMAGE_REDIRECT_CODES.has(response.status)) {
        const location = response.headers.get("location")?.trim();
        await cancelBodyQuietly(response);
        if (location) {
          if (hop === maxRedirects) {
            throw new FeishuApiError(
              "image_url_blocked",
              `more than ${maxRedirects} redirects fetching image`,
            );
          }
          try {
            current = new URL(location, parsed).toString();
          } catch {
            throw new FeishuApiError(
              "image_url_blocked",
              "unparseable redirect Location URL",
            );
          }
          continue;
        }
      }

      if (response.status < 200 || response.status >= 300) {
        await cancelBodyQuietly(response);
        throw new FeishuApiError(
          "image_fetch_failed",
          `HTTP ${response.status}`,
        );
      }

      const contentLengthHeader = response.headers.get("content-length");
      if (contentLengthHeader) {
        const declaredBytes = Number.parseInt(contentLengthHeader, 10);
        if (Number.isFinite(declaredBytes) && declaredBytes > maxBytes) {
          await cancelBodyQuietly(response);
          throw new FeishuApiError(
            "image_too_large",
            `${declaredBytes} bytes`,
          );
        }
      }

      let data: Buffer;
      try {
        const bodySource =
          response.body && options.onBytesRead
            ? trackStreamBytes(response.body, options.onBytesRead)
            : response.body;
        data = bodySource
          ? await readStreamWithLimit(bodySource, {
              maxBytes,
              chunkIdleTimeoutMs: Math.min(timeoutMs, 15_000),
              signal: controller.signal,
            })
          : Buffer.alloc(0);
      } catch (err) {
        await cancelBodyQuietly(response);
        if (err instanceof SafeFetchError) {
          if (err.code === "size_exceeded") {
            throw new FeishuApiError(
              "image_too_large",
              `exceeds ${maxBytes} bytes`,
              { cause: err },
            );
          }
          if (err.code === "timeout") {
            throw new FeishuApiError("feishu_network_error", "timeout", {
              cause: err,
            });
          }
        }
        const errName = err instanceof Error ? err.name : "Error";
        throw new FeishuApiError("feishu_network_error", errName, {
          cause: err,
        });
      }

      return { data, finalUrl: parsed.toString() };
    } finally {
      if (timer !== undefined) {
        clearTimeout(timer);
      }
      await pinnedHandle.close?.();
    }
  }

  throw new FeishuApiError(
    "image_url_blocked",
    `more than ${maxRedirects} redirects fetching image`,
  );
}

function deriveImageFilenameFromUrl(finalUrl: string): string {
  let pathname = "/image";
  try {
    pathname = new URL(finalUrl).pathname || "/image";
  } catch {
    pathname = "/image";
  }
  const base = path.posix.basename(pathname);
  let filename = base && base !== "/" ? base : "image";
  const ext = path.posix.extname(filename).toLowerCase();
  if (!FEISHU_IMAGE_ALLOWED_EXTENSIONS.has(ext) && !filename.includes(".")) {
    filename = `${filename}.png`;
  }
  return filename;
}

interface RemoteBudgetState {
  usedBytes: number;
  maxTotalBytes: number;
  exhausted: boolean;
}

export async function resolveImagePayload(
  ref: string,
  imageFiles: Record<string, unknown>,
  fetchOptions?: FeishuRemoteImageFetchOptions,
  remoteBudget?: RemoteBudgetState,
): Promise<{ data: Buffer; filename: string }> {
  const supplied = imageFiles[ref];
  if (isPlainRecord(supplied)) {
    const rawB64 =
      typeof supplied.content_b64 === "string" && supplied.content_b64.trim()
        ? supplied.content_b64
        : typeof supplied.data_b64 === "string" && supplied.data_b64.trim()
          ? supplied.data_b64
          : "";
    if (!rawB64) {
      throw new FeishuApiError("image_payload_invalid", "content_b64 missing");
    }
    const data = Buffer.from(rawB64.trim(), "base64");
    const filename = asTrimmedString(supplied.filename) || "image.png";
    if (data.byteLength > FEISHU_IMAGE_MAX_BYTES) {
      throw new FeishuApiError("image_too_large", `${data.byteLength} bytes`);
    }
    return { data, filename };
  }

  if (ref.startsWith("http://") || ref.startsWith("https://")) {
    const perImageLimit = fetchOptions?.maxBytes ?? FEISHU_IMAGE_MAX_BYTES;
    let effectiveLimit = perImageLimit;
    let limitedByTotalBudget = false;
    if (remoteBudget) {
      const remaining = remoteBudget.maxTotalBytes - remoteBudget.usedBytes;
      if (remoteBudget.exhausted || remaining <= 0) {
        remoteBudget.exhausted = true;
        throw new FeishuApiError(
          "image_total_size_exceeded",
          `remote image total exceeds ${remoteBudget.maxTotalBytes} bytes`,
        );
      }
      if (remaining < perImageLimit) {
        effectiveLimit = remaining;
        limitedByTotalBudget = true;
      }
    }

    let fetched: { data: Buffer; finalUrl: string };
    try {
      fetched = await fetchRemoteFeishuImage(ref, {
        ...fetchOptions,
        maxBytes: effectiveLimit,
        onBytesRead: remoteBudget
          ? (deltaBytes: number) => {
              remoteBudget.usedBytes += deltaBytes;
              if (remoteBudget.usedBytes >= remoteBudget.maxTotalBytes) {
                remoteBudget.exhausted = true;
              }
              fetchOptions?.onBytesRead?.(deltaBytes);
            }
          : fetchOptions?.onBytesRead,
      });
    } catch (err) {
      if (
        err instanceof FeishuApiError &&
        err.errorCode === "image_too_large" &&
        limitedByTotalBudget &&
        remoteBudget
      ) {
        remoteBudget.exhausted = true;
        throw new FeishuApiError(
          "image_total_size_exceeded",
          `remote image total exceeds ${remoteBudget.maxTotalBytes} bytes`,
          { cause: err },
        );
      }
      throw err;
    }

    const { data, finalUrl } = fetched;
    if (remoteBudget && remoteBudget.usedBytes > remoteBudget.maxTotalBytes) {
      remoteBudget.exhausted = true;
      throw new FeishuApiError(
        "image_total_size_exceeded",
        `remote image total exceeds ${remoteBudget.maxTotalBytes} bytes`,
      );
    }
    if (data.byteLength > perImageLimit) {
      throw new FeishuApiError("image_too_large", `${data.byteLength} bytes`);
    }
    if (data.byteLength === 0) {
      throw new FeishuApiError("image_empty");
    }
    return { data, filename: deriveImageFilenameFromUrl(finalUrl) };
  }

  throw new FeishuApiError(
    "image_unavailable",
    "本地路径未随请求提供图片字节（调用方需读取工作区文件后以 image_files 传入）",
  );
}

export async function uploadDocxImage(
  client: FeishuOpenApiClient,
  params: {
    documentId: string;
    imageBlockId: string;
    filename: string;
    data: Buffer;
  },
): Promise<string> {
  if (params.data.byteLength === 0) {
    throw new FeishuApiError("image_empty");
  }
  if (params.data.byteLength > FEISHU_IMAGE_MAX_BYTES) {
    throw new FeishuApiError(
      "image_too_large",
      `${params.data.byteLength} bytes`,
    );
  }
  const resp = await client.request(
    "POST",
    "/open-apis/drive/v1/medias/upload_all",
    {
      jsonBody: {
        file_name: params.filename,
        parent_type: "docx_image",
        parent_node: params.imageBlockId,
        extra: JSON.stringify({ drive_route_token: params.documentId }),
        size: String(params.data.byteLength),
        file: params.data,
      },
    },
  );
  const fileToken = asTrimmedString(resp.file_token);
  if (!fileToken) {
    throw new FeishuApiError("image_upload_no_token");
  }
  return fileToken;
}

export async function replaceBlockImage(
  client: FeishuOpenApiClient,
  documentId: string,
  blockId: string,
  fileToken: string,
): Promise<Record<string, unknown>> {
  return await client.request(
    "PATCH",
    `/open-apis/docx/v1/documents/${encodeURIComponent(documentId)}/blocks/${encodeURIComponent(blockId)}`,
    {
      jsonBody: { replace_image: { token: fileToken } },
    },
  );
}

export async function getDocumentBlock(
  client: FeishuOpenApiClient,
  documentId: string,
  blockId: string,
): Promise<Record<string, unknown>> {
  const data = await client.request(
    "GET",
    `/open-apis/docx/v1/documents/${encodeURIComponent(documentId)}/blocks/${encodeURIComponent(blockId)}`,
  );
  return isPlainRecord(data.block) ? data.block : {};
}

async function isImageBlockBound(
  client: FeishuOpenApiClient,
  documentId: string,
  blockId: string,
): Promise<boolean> {
  try {
    const block = await getDocumentBlock(client, documentId, blockId);
    const image = isPlainRecord(block.image) ? block.image : {};
    return Boolean(asTrimmedString(image.token));
  } catch (err) {
    if (err instanceof FeishuApiError) {
      return false;
    }
    throw err;
  }
}

function isParentNodeRejectionError(err: FeishuApiError): boolean {
  return (
    err.errorCode === "feishu_api_error" ||
    err.errorCode === "feishu_http_400" ||
    err.errorCode === "feishu_http_403"
  );
}

/**
 * Extracts image placeholder block IDs created by THIS insert operation only
 * (from `block_id_relations` / `children`), plus the ordered list of all block
 * IDs created by this insert so any fallback read stays strictly scoped to
 * newly inserted blocks and never touches pre-existing document blocks.
 */
function inspectInsertedBlocks(
  convertedBlocks: ReadonlyArray<Record<string, unknown>> | undefined,
  insertResponses:
    | ReadonlyArray<Record<string, unknown>>
    | Record<string, unknown>
    | null
    | undefined,
): {
  resolvedImageBlockIds: string[];
  insertedBlockIds: string[];
} {
  if (!insertResponses) {
    return { resolvedImageBlockIds: [], insertedBlockIds: [] };
  }
  const responses = Array.isArray(insertResponses)
    ? insertResponses
    : [insertResponses];

  const relMap = new Map<string, string>();
  const childImgIds: string[] = [];
  const insertedBlockIds: string[] = [];
  const insertedSet = new Set<string>();

  const recordInsertedId = (id: string): void => {
    if (id && !insertedSet.has(id)) {
      insertedSet.add(id);
      insertedBlockIds.push(id);
    }
  };

  for (const resp of responses) {
    if (!isPlainRecord(resp)) {
      continue;
    }
    const relations = resp.block_id_relations;
    if (Array.isArray(relations)) {
      for (const rel of relations) {
        if (!isPlainRecord(rel)) {
          continue;
        }
        const tempId = asString(rel.temporary_block_id);
        const realId = asString(rel.block_id);
        if (tempId && realId) {
          relMap.set(tempId, realId);
          recordInsertedId(realId);
        }
      }
    }
    const children = resp.children;
    if (Array.isArray(children)) {
      for (const child of children) {
        if (!isPlainRecord(child)) {
          continue;
        }
        const cid = asString(child.block_id);
        if (cid) {
          recordInsertedId(cid);
          if (child.block_type === FEISHU_DOC_IMAGE_BLOCK_TYPE) {
            childImgIds.push(cid);
          }
        }
      }
    }
  }

  if (relMap.size > 0 && convertedBlocks && convertedBlocks.length > 0) {
    const convImgIds: string[] = [];
    for (const block of convertedBlocks) {
      if (block.block_type === FEISHU_DOC_IMAGE_BLOCK_TYPE) {
        convImgIds.push(asString(block.block_id));
      }
    }
    if (
      convImgIds.length > 0 &&
      convImgIds.every((cid) => cid && relMap.has(cid))
    ) {
      return {
        resolvedImageBlockIds: convImgIds.map((cid) => relMap.get(cid)!),
        insertedBlockIds,
      };
    }
  }

  if (childImgIds.length > 0) {
    return { resolvedImageBlockIds: childImgIds, insertedBlockIds };
  }

  return { resolvedImageBlockIds: [], insertedBlockIds };
}

export function resolveInsertedImageBlockIds(
  convertedBlocks: ReadonlyArray<Record<string, unknown>> | undefined,
  insertResponses:
    | ReadonlyArray<Record<string, unknown>>
    | Record<string, unknown>
    | null
    | undefined,
): string[] {
  return inspectInsertedBlocks(convertedBlocks, insertResponses)
    .resolvedImageBlockIds;
}

function assertLeaseReady(isLeaseReady?: () => boolean): void {
  if (isLeaseReady && !isLeaseReady()) {
    throw new FeishuApiError("gateway_lease_lost", "gateway lease lost");
  }
}

/**
 * Uploads and binds every markdown image that markdown conversion left as a
 * placeholder block. Only operates on blocks created by THIS insert call
 * (never scans or mutates pre-existing document blocks). Checks `isLeaseReady`
 * before every upload and `PATCH`, enforces the per-request 20 MiB remote
 * download budget, and strips query strings / fragments from reported refs.
 */
export async function bindDocxImages(
  client: FeishuOpenApiClient,
  documentId: string,
  markdown: string,
  imageFiles: Record<string, unknown>,
  options: {
    convertedBlocks?: ReadonlyArray<Record<string, unknown>>;
    insertResponses?:
      | ReadonlyArray<Record<string, unknown>>
      | Record<string, unknown>
      | null;
    fetchOptions?: FeishuRemoteImageFetchOptions;
    isLeaseReady?: () => boolean;
  } = {},
): Promise<FeishuImageBindOutcome> {
  const allRefs = extractMarkdownImageRefs(markdown, false);
  const uniqueRefs = extractMarkdownImageRefs(markdown, true);
  if (allRefs.length === 0) {
    return { total: 0, bound: 0, failed: [] };
  }

  const inspected = inspectInsertedBlocks(
    options.convertedBlocks,
    options.insertResponses,
  );
  let placeholderIds = inspected.resolvedImageBlockIds;

  // Fallback ONLY over block IDs created by THIS insert call — never scan the
  // whole document so pre-existing image blocks can never be overwritten.
  if (placeholderIds.length === 0 && inspected.insertedBlockIds.length > 0) {
    const found: string[] = [];
    for (const insertedId of inspected.insertedBlockIds) {
      if (options.isLeaseReady && !options.isLeaseReady()) {
        return {
          total: allRefs.length,
          bound: 0,
          failed: allRefs.map((ref) => ({
            ref: sanitizeImageRefForOutput(ref),
            block_id: "",
            reason: "gateway_lease_lost",
          })),
        };
      }
      try {
        const block = await getDocumentBlock(client, documentId, insertedId);
        if (block.block_type === FEISHU_DOC_IMAGE_BLOCK_TYPE) {
          const image = isPlainRecord(block.image) ? block.image : {};
          if (!asTrimmedString(image.token)) {
            found.push(insertedId);
          }
        }
      } catch (err) {
        if (!(err instanceof FeishuApiError)) {
          throw err;
        }
      }
    }
    placeholderIds = found;
  }

  let refs: string[];
  if (placeholderIds.length === allRefs.length) {
    refs = allRefs;
  } else if (placeholderIds.length === uniqueRefs.length) {
    refs = uniqueRefs;
  } else {
    const reason =
      placeholderIds.length === 0
        ? "本次插入响应未找到新增的图片占位块映射（未触碰文档原有图片块）"
        : `本次插入的占位图片块（${placeholderIds.length}）与 markdown 图片（${allRefs.length}）数量不一致，无法一一对应绑定`;
    return {
      total: allRefs.length,
      bound: 0,
      failed: allRefs.map((ref) => ({
        ref: sanitizeImageRefForOutput(ref),
        block_id: "",
        reason,
      })),
    };
  }

  const remoteBudget: RemoteBudgetState = {
    usedBytes: 0,
    maxTotalBytes:
      options.fetchOptions?.maxTotalRemoteBytes ?? FEISHU_IMAGE_TOTAL_MAX_BYTES,
    exhausted: false,
  };

  let bound = 0;
  const failures: FeishuImageBindFailure[] = [];

  for (let i = 0; i < refs.length; i += 1) {
    const blockId = placeholderIds[i]!;
    const ref = refs[i]!;
    const safeRef = sanitizeImageRefForOutput(ref);

    if (options.isLeaseReady && !options.isLeaseReady()) {
      for (let j = i; j < refs.length; j += 1) {
        failures.push({
          ref: sanitizeImageRefForOutput(refs[j]!),
          block_id: placeholderIds[j]!,
          reason: "gateway_lease_lost",
        });
      }
      break;
    }

    try {
      const { data, filename } = await resolveImagePayload(
        ref,
        imageFiles,
        options.fetchOptions,
        remoteBudget,
      );

      let firstUploadToken = "";
      let firstUploadRejected = false;
      try {
        assertLeaseReady(options.isLeaseReady);
        firstUploadToken = await uploadDocxImage(client, {
          documentId,
          imageBlockId: blockId,
          filename,
          data,
        });
      } catch (err) {
        if (err instanceof FeishuApiError && isParentNodeRejectionError(err)) {
          firstUploadRejected = true;
        } else {
          throw err;
        }
      }

      if (!firstUploadRejected && firstUploadToken) {
        try {
          assertLeaseReady(options.isLeaseReady);
          await replaceBlockImage(client, documentId, blockId, firstUploadToken);
        } catch (err) {
          if (err instanceof FeishuApiError && err.errorCode === "gateway_lease_lost") {
            throw err;
          }
          if (!(err instanceof FeishuApiError)) {
            throw err;
          }
        }
        if (await isImageBlockBound(client, documentId, blockId)) {
          bound += 1;
          continue;
        }
      }

      // Fallback: retry upload using document_id as parent_node.
      assertLeaseReady(options.isLeaseReady);
      const retryToken = await uploadDocxImage(client, {
        documentId,
        imageBlockId: documentId,
        filename,
        data,
      });
      if (retryToken) {
        try {
          assertLeaseReady(options.isLeaseReady);
          await replaceBlockImage(client, documentId, blockId, retryToken);
        } catch (err) {
          if (err instanceof FeishuApiError && err.errorCode === "gateway_lease_lost") {
            throw err;
          }
          if (!(err instanceof FeishuApiError)) {
            throw err;
          }
        }
      }
      if (await isImageBlockBound(client, documentId, blockId)) {
        bound += 1;
        continue;
      }

      failures.push({
        ref: safeRef,
        block_id: blockId,
        reason: "素材已上传但图片块未绑定 token（回读校验失败）",
      });
    } catch (err) {
      if (err instanceof FeishuApiError) {
        if (err.errorCode === "gateway_lease_lost") {
          for (let j = i; j < refs.length; j += 1) {
            failures.push({
              ref: sanitizeImageRefForOutput(refs[j]!),
              block_id: placeholderIds[j]!,
              reason: "gateway_lease_lost",
            });
          }
          break;
        }
        const safeMsg = sanitizeFeishuResponsePreview(
          scrubUrlsInText(err.message),
          {
            secrets: [client.appSecret, client.appId],
            limit: 120,
          },
        );
        failures.push({
          ref: safeRef,
          block_id: blockId,
          reason: safeMsg ? `${err.errorCode}: ${safeMsg}` : err.errorCode,
        });
      } else {
        const rawMsg =
          err instanceof Error ? `${err.name}: ${err.message}` : String(err);
        failures.push({
          ref: safeRef,
          block_id: blockId,
          reason:
            sanitizeFeishuResponsePreview(scrubUrlsInText(rawMsg), {
              secrets: [client.appSecret, client.appId],
              limit: 160,
            }) || "image_bind_error",
        });
      }
    }
  }

  return { total: refs.length, bound, failed: failures };
}
