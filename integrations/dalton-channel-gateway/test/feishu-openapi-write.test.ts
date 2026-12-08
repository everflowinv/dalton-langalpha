import { EventEmitter } from "node:events";
import { mkdtemp, readFile, rm, stat, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import { normalizeMultipartUploadData } from "../src/channels/feishu/client.js";
import { loadConfig } from "../src/config.js";
import {
  FeishuOpenApiClient,
  type FeishuSdkClientLike,
  type FeishuSdkRequestOptions,
} from "../src/feishu-openapi/client.js";
import {
  FeishuDocRegistry,
  resolveDefaultFeishuDocRegistryPath,
} from "../src/feishu-openapi/doc-registry.js";
import {
  bindDocxImages,
  FEISHU_IMAGE_MAX_BYTES,
  FEISHU_IMAGE_TOTAL_MAX_BYTES,
  fetchRemoteFeishuImage,
  sanitizeImageRefForOutput,
} from "../src/feishu-openapi/image-bind.js";
import { FeishuOpenApiService } from "../src/feishu-openapi/read-routes.js";
import {
  FEISHU_DOC_GRANT_BODY_MAX_BYTES,
  FEISHU_DOC_WRITE_BODY_MAX_BYTES,
  FEISHU_WRITE_ROUTE_PATHS,
  partitionDescendantBatches,
  sanitizeFeishuBlock,
} from "../src/feishu-openapi/write-routes.js";
import { createGatewayApp, type GatewayApp } from "../src/server.js";
import {
  createSubsystemLogger,
  type LoggerSink,
} from "../src/shared/logger.js";
import { createMockBackend, TEST_SERVICE_TOKEN } from "./helpers.js";

interface DispatchedResponse {
  status: number;
  headers: Record<string, string>;
  text: string;
  json<T = unknown>(): T;
}

const tempDirs: string[] = [];

afterEach(async () => {
  while (tempDirs.length > 0) {
    const dir = tempDirs.pop()!;
    await rm(dir, { recursive: true, force: true });
  }
});

async function makeTempDir(prefix = "feishu-openapi-write-"): Promise<string> {
  const dir = await mkdtemp(path.join(os.tmpdir(), prefix));
  tempDirs.push(dir);
  return dir;
}

async function dispatchToGateway(
  app: GatewayApp,
  routePath: string,
  options: {
    method?: string;
    headers?: Record<string, string>;
    body?: string;
  } = {},
): Promise<DispatchedResponse> {
  const normalizedHeaders: Record<string, string> = {};
  for (const [k, v] of Object.entries(options.headers ?? {})) {
    normalizedHeaders[k.toLowerCase()] = v;
  }
  const bodyText = options.body ?? "";
  return await new Promise<DispatchedResponse>((resolveRes) => {
    const reqIter = async function* () {
      if (bodyText.length > 0) {
        yield Buffer.from(bodyText, "utf8");
      }
    };
    const reqEvents = new EventEmitter();
    const fakeReq = Object.assign(reqIter(), {
      method: options.method ?? "POST",
      url: routePath,
      headers: normalizedHeaders,
      once: reqEvents.once.bind(reqEvents),
      off: reqEvents.off.bind(reqEvents),
      destroy() {
        return fakeReq;
      },
    });
    const resEvents = new EventEmitter();
    let statusCode = 200;
    const respHeaders: Record<string, string> = {};
    let responseBody = "";
    const fakeRes = {
      writableEnded: false,
      destroyed: false,
      once: resEvents.once.bind(resEvents),
      off: resEvents.off.bind(resEvents),
      writeHead(
        code: number,
        headers?: Record<string, string | number | string[]>,
      ) {
        statusCode = code;
        if (headers) {
          for (const [hk, hv] of Object.entries(headers)) {
            respHeaders[hk.toLowerCase()] = Array.isArray(hv)
              ? hv.join(", ")
              : String(hv);
          }
        }
        return this;
      },
      end(chunk?: string | Buffer, cb?: () => void) {
        if (chunk !== undefined) {
          responseBody += Buffer.isBuffer(chunk)
            ? chunk.toString("utf8")
            : String(chunk);
        }
        this.writableEnded = true;
        cb?.();
        resolveRes({
          status: statusCode,
          headers: respHeaders,
          text: responseBody,
          json<T = unknown>(): T {
            return JSON.parse(responseBody) as T;
          },
        });
      },
    };
    app.server.emit("request", fakeReq, fakeRes);
  });
}

function createFakeSdkClient(
  handler: (opts: FeishuSdkRequestOptions) => Promise<unknown> | unknown,
): {
  sdkClient: FeishuSdkClientLike;
  calls: FeishuSdkRequestOptions[];
} {
  const calls: FeishuSdkRequestOptions[] = [];
  const sdkClient: FeishuSdkClientLike = {
    async request(opts: FeishuSdkRequestOptions): Promise<unknown> {
      calls.push(opts);
      return await handler(opts);
    },
  };
  return { sdkClient, calls };
}

function createTestGateway(options: {
  sdkHandler?: (opts: FeishuSdkRequestOptions) => Promise<unknown> | unknown;
  appId?: string;
  appSecret?: string;
  mode?: "incoming" | "outgoing";
  registryFilePath?: string;
  enableLease?: boolean;
  descendantMaxBlocks?: number;
  feishuWriteLeaseReady?: () => boolean;
  feishuWriteLogger?: ReturnType<typeof createSubsystemLogger>;
  imageFetchOptions?: Parameters<typeof createGatewayApp>[0]["feishuImageFetchOptions"];
}) {
  const config = loadConfig({
    INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
    DALTON_BACKEND_URL: "http://127.0.0.1:8000",
    DALTON_GATEWAY_MODE: options.mode ?? "incoming",
    DALTON_FEISHU_ENABLED: "false",
    DALTON_FEISHU_APP_ID: options.appId ?? "cli_test_app_id",
    DALTON_FEISHU_APP_SECRET: options.appSecret ?? "sec_super_secret_token",
    DALTON_CREDENTIAL_SOURCE: "env",
  });
  const backend = createMockBackend();
  const { sdkClient, calls } = createFakeSdkClient(
    options.sdkHandler ?? (() => ({ code: 0, data: {} })),
  );
  const feishuOpenApi = new FeishuOpenApiService({
    getCredentials: () => ({
      appId: options.appId ?? "cli_test_app_id",
      appSecret: options.appSecret ?? "sec_super_secret_token",
    }),
    clientFactory: (creds, timeoutMs) =>
      new FeishuOpenApiClient({
        ...creds,
        timeoutMs,
        sdkClient,
      }),
  });
  const docRegistry = new FeishuDocRegistry({
    filePath: options.registryFilePath,
  });
  const app = createGatewayApp({
    config,
    backend,
    adapters: new Map(),
    feishuOpenApi,
    feishuDocRegistry: docRegistry,
    feishuImageFetchOptions: options.imageFetchOptions,
    feishuDescendantMaxBlocks: options.descendantMaxBlocks,
    feishuWriteLeaseReady: options.feishuWriteLeaseReady,
    feishuWriteLogger: options.feishuWriteLogger,
    enableLease: options.enableLease ?? false,
  });
  return { app, calls, docRegistry };
}

const AUTH_HEADERS = {
  "X-Service-Token": TEST_SERVICE_TOKEN,
  "Content-Type": "application/json",
};

describe("normalizeMultipartUploadData upload_all allowlist", () => {
  it("converts /open-apis/drive/v1/medias/upload_all payloads to FormData with Blob", () => {
    const imageBytes = Buffer.from([0x89, 0x50, 0x4e, 0x47]);
    const normalized = normalizeMultipartUploadData({
      method: "POST",
      url: "https://open.feishu.cn/open-apis/drive/v1/medias/upload_all",
      headers: {
        "Content-Type": "application/json",
        Authorization: "Bearer t-demo",
      },
      data: {
        file_name: "chart.png",
        parent_type: "docx_image",
        parent_node: "blk_img_1",
        extra: JSON.stringify({ drive_route_token: "doxcn12345" }),
        size: String(imageBytes.byteLength),
        file: imageBytes,
      },
    }) as { headers?: Record<string, string>; data?: unknown };

    expect(normalized.data).toBeInstanceOf(FormData);
    const fd = normalized.data as FormData;
    expect(fd.get("file_name")).toBe("chart.png");
    expect(fd.get("parent_type")).toBe("docx_image");
    expect(fd.get("parent_node")).toBe("blk_img_1");
    const fileEntry = fd.get("file") as File;
    expect(fileEntry).toBeInstanceOf(Blob);
    expect(fileEntry.name).toBe("chart.png");
    expect(normalized.headers?.["Content-Type"]).toBeUndefined();
    expect(normalized.headers?.Authorization).toBe("Bearer t-demo");
  });
});

describe("FeishuDocRegistry", () => {
  it("resolves default path to ../../var/dalton/feishu_doc_registry.json", () => {
    const resolved = resolveDefaultFeishuDocRegistryPath(
      "/workspace/integrations/dalton-channel-gateway",
    );
    expect(resolved).toBe("/workspace/var/dalton/feishu_doc_registry.json");
  });

  it("persists flat JSON schema with 0600 permissions and handles concurrent writes", async () => {
    const dir = await makeTempDir();
    const filePath = path.join(dir, "feishu_doc_registry.json");
    const registry = new FeishuDocRegistry({ filePath });

    await Promise.all([
      registry.register({
        documentId: "doxcn_a",
        creatorEmail: "Alice@Example.com",
        creatorOpenId: "ou_testcreator1",
        title: "Doc A",
      }),
      registry.register({
        documentId: "doxcn_b",
        creatorEmail: "bob@example.com",
        title: "Doc B",
        spaceId: "spc_1",
        nodeToken: "wik_1",
      }),
    ]);

    const raw = JSON.parse(await readFile(filePath, "utf8")) as Record<
      string,
      Record<string, unknown>
    >;
    expect(raw.doxcn_a?.creator_email).toBe("alice@example.com");
    expect(raw.doxcn_a?.creator_open_id).toBe("ou_testcreator1");
    expect(raw.doxcn_b?.space_id).toBe("spc_1");
    expect(raw.doxcn_b?.node_token).toBe("wik_1");
    expect(raw.doxcn_b?.creator_open_id).toBeUndefined();

    const fileStat = await stat(filePath);
    expect(fileStat.mode & 0o777).toBe(0o600);
  });

  it("prunes oldest entries when exceeding maxEntries cap", async () => {
    const dir = await makeTempDir();
    const filePath = path.join(dir, "feishu_doc_registry.json");
    let tick = 0;
    const registry = new FeishuDocRegistry({
      filePath,
      maxEntries: 2,
      nowFn: () => new Date(1_700_000_000_000 + ++tick * 1000),
    });

    await registry.register({ documentId: "doc_1", creatorEmail: "a@x.com" });
    await registry.register({ documentId: "doc_2", creatorEmail: "b@x.com" });
    await registry.register({ documentId: "doc_3", creatorEmail: "c@x.com" });

    const all = await registry.readAll();
    expect(Object.keys(all).sort()).toEqual(["doc_2", "doc_3"]);
  });

  it("refuses to overwrite corrupted registry and fails closed on get", async () => {
    const dir = await makeTempDir();
    const filePath = path.join(dir, "feishu_doc_registry.json");
    await writeFile(filePath, "{not valid json", "utf8");

    const registry = new FeishuDocRegistry({ filePath });
    expect(await registry.get("doc_1")).toBeNull();
    await registry.register({ documentId: "doc_1", creatorEmail: "a@x.com" });
    expect(await readFile(filePath, "utf8")).toBe("{not valid json");
  });
});

describe("sanitizeFeishuBlock and descendant batching", () => {
  it("strips parent_id, merge_info, read-only table fields, and normalizes cell children", () => {
    const sanitized = sanitizeFeishuBlock({
      block_id: "tbl_1",
      parent_id: "root",
      block_type: 31,
      table: {
        cells: ["cell_1"],
        property: {
          row_size: 2,
          column_size: 2,
          column_width: [100, 200],
          merge_info: [{ row_span: 1, col_span: 1 }],
        },
      },
      extra_nested: {
        merge_info: { bad: true },
        keep: "yes",
      },
    }) as Record<string, unknown>;

    expect(sanitized.parent_id).toBeUndefined();
    expect(sanitized.table).toEqual({
      property: { row_size: 2, column_size: 2, column_width: [100, 200] },
    });
    expect(sanitized.extra_nested).toEqual({ keep: "yes" });

    const cell = sanitizeFeishuBlock({
      block_id: "cell_1",
      parent_id: "tbl_1",
      block_type: 32,
      children: "txt_1",
    }) as Record<string, unknown>;
    expect(cell.children).toEqual(["txt_1"]);
  });

  it("partitions > maxBlocks descendants preserving subtrees", () => {
    const childrenIds = ["r1", "r2", "r3"];
    const descendants = [
      { block_id: "r1", block_type: 2, children: ["c1a", "c1b"] },
      { block_id: "c1a", block_type: 2 },
      { block_id: "c1b", block_type: 2 },
      { block_id: "r2", block_type: 2, children: ["c2a"] },
      { block_id: "c2a", block_type: 2 },
      { block_id: "r3", block_type: 2 },
    ];
    const batches = partitionDescendantBatches(childrenIds, descendants, 3);
    expect(batches).toHaveLength(2);
    expect(batches[0]!.childrenIds).toEqual(["r1"]);
    expect(batches[0]!.descendants.map((b) => b.block_id)).toEqual([
      "r1",
      "c1a",
      "c1b",
    ]);
    expect(batches[1]!.childrenIds).toEqual(["r2", "r3"]);
    expect(batches[1]!.descendants.map((b) => b.block_id)).toEqual([
      "r2",
      "c2a",
      "r3",
    ]);
  });
});

describe("SSRF-safe remote image fetch and two-stage image binding", () => {
  it("blocks private, loopback, link-local, CGNAT, and IPv6-mapped private URLs", async () => {
    const blockedUrls = [
      "http://127.0.0.1/a.png",
      "http://localhost/a.png",
      "http://10.0.0.5/a.png",
      "http://172.16.5.4/a.png",
      "http://192.168.1.10/a.png",
      "http://169.254.169.254/latest/meta-data/",
      "http://100.64.0.1/a.png",
      "http://[::1]/a.png",
      "http://[::ffff:127.0.0.1]/a.png",
      "file:///etc/passwd",
      "https://user:pass@example.com/a.png",
    ];
    for (const url of blockedUrls) {
      await expect(
        fetchRemoteFeishuImage(url, {
          resolveHostIps: async () => ["93.184.216.34"],
        }),
      ).rejects.toMatchObject({ errorCode: "image_url_blocked" });
    }
  });

  it("blocks hostnames resolving to private IPs and blocks redirects to private IPs", async () => {
    await expect(
      fetchRemoteFeishuImage("https://rebind.example.com/a.png", {
        resolveHostIps: async () => ["10.20.30.40"],
      }),
    ).rejects.toMatchObject({ errorCode: "image_url_blocked" });

    await expect(
      fetchRemoteFeishuImage("https://cdn.example.com/start.png", {
        resolveHostIps: async (host) =>
          host === "cdn.example.com" ? ["93.184.216.34"] : ["169.254.169.254"],
        createDispatcher: (ip) => ({ dispatcher: { pinnedIp: ip } }),
        fetchImpl: (async () =>
          new Response(null, {
            status: 302,
            headers: { location: "http://internal.example.com/secret.png" },
          })) as typeof fetch,
      }),
    ).rejects.toMatchObject({ errorCode: "image_url_blocked" });
  });

  it("pins the pre-validated public IP in dispatcher and closes dispatcher on completion", async () => {
    const pinnedIps: string[] = [];
    let closedCount = 0;
    const pngBytes = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a]);
    const result = await fetchRemoteFeishuImage(
      "https://cdn.example.com/chart.png",
      {
        resolveHostIps: async () => ["93.184.216.34"],
        createDispatcher: (ip) => {
          pinnedIps.push(ip);
          return {
            dispatcher: { pinnedIp: ip },
            close: () => {
              closedCount += 1;
            },
          };
        },
        fetchImpl: (async (_url, init) => {
          expect(
            (init as { dispatcher?: { pinnedIp?: string } }).dispatcher
              ?.pinnedIp,
          ).toBe("93.184.216.34");
          expect(init?.redirect).toBe("manual");
          return new Response(pngBytes, { status: 200 });
        }) as typeof fetch,
      },
    );

    expect(pinnedIps).toEqual(["93.184.216.34"]);
    expect(closedCount).toBe(1);
    expect(result.data.equals(pngBytes)).toBe(true);
  });

  it("falls back from parent_node=block_id to parent_node=document_id during upload_all", async () => {
    const uploadParentNodes: string[] = [];
    let boundAfterSecondPatch = false;
    const { sdkClient } = createFakeSdkClient((opts) => {
      if (opts.url === "/open-apis/drive/v1/medias/upload_all") {
        const parentNode = String(opts.data?.parent_node ?? "");
        uploadParentNodes.push(parentNode);
        if (parentNode === "real_img_1") {
          return { code: 1061001, msg: "invalid parent_node" };
        }
        return { code: 0, data: { file_token: "boxcn_token_2" } };
      }
      if (
        opts.method === "PATCH" &&
        opts.url === "/open-apis/docx/v1/documents/doxcn_img/blocks/real_img_1"
      ) {
        boundAfterSecondPatch = true;
        return { code: 0, data: {} };
      }
      if (
        opts.method === "GET" &&
        opts.url === "/open-apis/docx/v1/documents/doxcn_img/blocks/real_img_1"
      ) {
        return {
          code: 0,
          data: {
            block: {
              block_id: "real_img_1",
              image: { token: boundAfterSecondPatch ? "boxcn_token_2" : "" },
            },
          },
        };
      }
      return { code: 0, data: {} };
    });

    const client = new FeishuOpenApiClient({
      appId: "cli_test",
      appSecret: "sec_test",
      sdkClient,
    });

    const outcome = await bindDocxImages(
      client,
      "doxcn_img",
      "Here is a chart: ![chart](charts/c1.png)",
      {
        "charts/c1.png": {
          filename: "c1.png",
          data_b64: Buffer.from("fake-png").toString("base64"),
        },
      },
      {
        convertedBlocks: [{ block_id: "tmp_img_1", block_type: 27 }],
        insertResponses: [
          {
            block_id_relations: [
              { temporary_block_id: "tmp_img_1", block_id: "real_img_1" },
            ],
          },
        ],
      },
    );

    expect(uploadParentNodes).toEqual(["real_img_1", "doxcn_img"]);
    expect(outcome).toEqual({ total: 1, bound: 1, failed: [] });
  });
});

describe("POST /internal/feishu/doc/create", () => {
  it("enforces X-Service-Token and waits for leaseReady before serving writes", async () => {
    const dir = await makeTempDir();
    const { app } = createTestGateway({
      registryFilePath: path.join(dir, "reg.json"),
      enableLease: true,
    });

    const unauth = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docCreate,
      { body: JSON.stringify({ title: "T", markdown: "M" }) },
    );
    expect(unauth.status).toBe(401);

    const starting = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docCreate,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({ title: "T", markdown: "M" }),
      },
    );
    expect(starting.status).toBe(503);
    expect(starting.json<{ code: string }>().code).toBe("gateway_starting");
  });

  it("creates doc, writes registry, grants optional grant_chat_id and user, and strips hardcoded chats", async () => {
    const dir = await makeTempDir();
    const registryPath = path.join(dir, "feishu_doc_registry.json");
    const permissionCalls: Array<Record<string, unknown>> = [];

    const { app } = createTestGateway({
      registryFilePath: registryPath,
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/docx/v1/documents/blocks/convert") {
          return {
            code: 0,
            data: {
              first_level_block_ids: ["tmp_1"],
              blocks: [
                {
                  block_id: "tmp_1",
                  parent_id: "should_be_stripped",
                  block_type: 2,
                },
              ],
            },
          };
        }
        if (opts.url === "/open-apis/wiki/v2/spaces/spc_99/nodes") {
          return {
            code: 0,
            data: {
              node: { obj_token: "doxcn_created_1", node_token: "wik_node_1" },
            },
          };
        }
        if (opts.url.endsWith("/descendant")) {
          const descendants = opts.data?.descendants as Array<
            Record<string, unknown>
          >;
          expect(descendants[0]?.parent_id).toBeUndefined();
          return { code: 0, data: {} };
        }
        if (opts.url === "/open-apis/docx/v1/documents/doxcn_created_1") {
          return { code: 0, data: { document: { title: "Weekly Note" } } };
        }
        if (
          opts.url ===
          "/open-apis/drive/v1/permissions/doxcn_created_1/members"
        ) {
          permissionCalls.push(opts.data ?? {});
          return { code: 0, data: {} };
        }
        return { code: 0, data: {} };
      },
    });

    const resp = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docCreate,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({
          title: "Weekly Note",
          markdown: "# Hello",
          space_id: "spc_99",
          grant_email: "Alice@Example.com",
          grant_open_id: "ou_testcreator42",
          grant_chat_id: "oc_testgroupchat123456",
        }),
      },
    );

    expect(resp.status).toBe(200);
    const body = resp.json<Record<string, unknown>>();
    expect(body.ok).toBe(true);
    expect(body.document_id).toBe("doxcn_created_1");
    expect(body.space_id).toBe("spc_99");
    expect(body.node_token).toBe("wik_node_1");
    expect(body.grant_member).toBe("openid");
    expect(permissionCalls).toEqual([
      {
        member_type: "openchat",
        member_id: "oc_testgroupchat123456",
        perm: "full_access",
      },
      {
        member_type: "openid",
        member_id: "ou_testcreator42",
        perm: "full_access",
      },
    ]);

    const reg = JSON.parse(await readFile(registryPath, "utf8")) as Record<
      string,
      Record<string, unknown>
    >;
    expect(reg.doxcn_created_1?.creator_email).toBe("alice@example.com");
    expect(reg.doxcn_created_1?.creator_open_id).toBe("ou_testcreator42");
  });

  it("does not grant any chat when grant_chat_id is omitted, and skips malformed grant_chat_id with warning without blocking doc or user grant", async () => {
    const dir = await makeTempDir();
    const permissionCalls: Array<Record<string, unknown>> = [];
    const { app } = createTestGateway({
      registryFilePath: path.join(dir, "reg.json"),
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/docx/v1/documents/blocks/convert") {
          return {
            code: 0,
            data: {
              first_level_block_ids: ["b1"],
              blocks: [{ block_id: "b1", block_type: 2 }],
            },
          };
        }
        if (opts.url === "/open-apis/docx/v1/documents") {
          return { code: 0, data: { document: { document_id: "doxcn_no_chat" } } };
        }
        if (opts.url.includes("/permissions/")) {
          permissionCalls.push(opts.data ?? {});
        }
        return { code: 0, data: {} };
      },
    });

    const badChat = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docCreate,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({
          title: "Doc",
          markdown: "Body",
          grant_chat_id: "not_a_chat",
          grant_open_id: "ou_testcreator55",
        }),
      },
    );
    expect(badChat.status).toBe(200);
    const badChatData = badChat.json<Record<string, unknown>>();
    expect(badChatData.ok).toBe(true);
    expect(badChatData.document_id).toBe("doxcn_no_chat");
    expect(badChatData.grant_member).toBe("openid");
    expect(String(badChatData.warning)).toContain("grant_failed");
    expect(permissionCalls).toEqual([
      {
        member_type: "openid",
        member_id: "ou_testcreator55",
        perm: "full_access",
      },
    ]);

    permissionCalls.length = 0;
    const noChat = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docCreate,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({ title: "Doc", markdown: "Body" }),
      },
    );
    expect(noChat.status).toBe(200);
    expect(permissionCalls).toHaveLength(0);
  });

  it("returns 502 content_insert_failed with document_id and url when descendant insert fails", async () => {
    const dir = await makeTempDir();
    const { app } = createTestGateway({
      registryFilePath: path.join(dir, "reg.json"),
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/docx/v1/documents/blocks/convert") {
          return {
            code: 0,
            data: {
              first_level_block_ids: ["b1"],
              blocks: [{ block_id: "b1", block_type: 2 }],
            },
          };
        }
        if (opts.url === "/open-apis/docx/v1/documents") {
          return { code: 0, data: { document: { document_id: "doxcn_empty_1" } } };
        }
        if (opts.url.endsWith("/descendant")) {
          return { code: 1770001, msg: "invalid param sec_super_secret_token" };
        }
        return { code: 0, data: {} };
      },
    });

    const resp = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docCreate,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({ title: "Doc", markdown: "Body" }),
      },
    );
    expect(resp.status).toBe(502);
    const data = resp.json<Record<string, unknown>>();
    expect(data.ok).toBe(false);
    expect(data.error).toBe("content_insert_failed");
    expect(data.document_id).toBe("doxcn_empty_1");
    expect(data.url).toBe("https://feishu.cn/docx/doxcn_empty_1");
    expect(String(data.detail)).not.toContain("sec_super_secret_token");
  });

  it("returns 200 ok:true with warning on partial image bind failure, and 200 ok:false image_bind_failed when all fail", async () => {
    const dir = await makeTempDir();
    const makeGatewayForImages = (boundBlockIds: Set<string>) =>
      createTestGateway({
        registryFilePath: path.join(dir, `reg_${boundBlockIds.size}.json`),
        imageFetchOptions: {
          resolveHostIps: async () => ["127.0.0.1"], // triggers SSRF block for remote image
        },
        sdkHandler: (opts) => {
          if (opts.url === "/open-apis/docx/v1/documents/blocks/convert") {
            return {
              code: 0,
              data: {
                first_level_block_ids: ["tmp_i1", "tmp_i2"],
                blocks: [
                  { block_id: "tmp_i1", block_type: 27 },
                  { block_id: "tmp_i2", block_type: 27 },
                ],
              },
            };
          }
          if (opts.url === "/open-apis/docx/v1/documents") {
            return { code: 0, data: { document: { document_id: "doxcn_imgs" } } };
          }
          if (opts.url.endsWith("/descendant")) {
            return {
              code: 0,
              data: {
                block_id_relations: [
                  { temporary_block_id: "tmp_i1", block_id: "blk_1" },
                  { temporary_block_id: "tmp_i2", block_id: "blk_2" },
                ],
              },
            };
          }
          if (opts.url === "/open-apis/drive/v1/medias/upload_all") {
            return { code: 0, data: { file_token: "ft_ok" } };
          }
          if (opts.method === "GET" && opts.url.includes("/blocks/blk_")) {
            const bid = opts.url.split("/").pop()!;
            return {
              code: 0,
              data: {
                block: {
                  block_id: bid,
                  image: { token: boundBlockIds.has(bid) ? "ft_ok" : "" },
                },
              },
            };
          }
          return { code: 0, data: {} };
        },
      });

    // Partial failure: local image binds, remote image hits SSRF block.
    const partialGw = makeGatewayForImages(new Set(["blk_1"]));
    const partialRes = await dispatchToGateway(
      partialGw.app,
      FEISHU_WRITE_ROUTE_PATHS.docCreate,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({
          title: "Images",
          markdown:
            "![a](local.png)\n![b](https://private-target.example.com/b.png)",
          image_files: {
            "local.png": {
              filename: "local.png",
              content_b64: Buffer.from("png-bytes").toString("base64"),
            },
          },
        }),
      },
    );
    expect(partialRes.status).toBe(200);
    const partialData = partialRes.json<Record<string, unknown>>();
    expect(partialData.ok).toBe(true);
    expect(String(partialData.warning)).toContain("image_bind_partial");
    expect((partialData.images as { bound: number; total: number }).bound).toBe(
      1,
    );

    // All failed: returns HTTP 200 with ok: false, error: image_bind_failed.
    const allFailGw = makeGatewayForImages(new Set());
    const allFailRes = await dispatchToGateway(
      allFailGw.app,
      FEISHU_WRITE_ROUTE_PATHS.docCreate,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({
          title: "Images",
          markdown:
            "![a](http://127.0.0.1/a.png)\n![b](http://169.254.169.254/b.png)",
        }),
      },
    );
    expect(allFailRes.status).toBe(200);
    const allFailData = allFailRes.json<Record<string, unknown>>();
    expect(allFailData.ok).toBe(false);
    expect(allFailData.error).toBe("image_bind_failed");
    expect(allFailData.document_id).toBe("doxcn_imgs");
    expect(allFailData.url).toBe("https://feishu.cn/docx/doxcn_imgs");
    expect(String(allFailData.message)).toContain("正文已写入，只缺图片");
    expect(String(allFailData.message)).not.toContain("重试");
  });

  it("enforces 30 MiB limit on doc/create", async () => {
    const dir = await makeTempDir();
    const { app } = createTestGateway({
      registryFilePath: path.join(dir, "reg.json"),
    });
    const res = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docCreate,
      {
        headers: {
          ...AUTH_HEADERS,
          "Content-Length": String(FEISHU_DOC_WRITE_BODY_MAX_BYTES + 1),
        },
        body: "{}",
      },
    );
    expect(res.status).toBe(413);
    expect(res.json<{ error: string }>().error).toBe("payload_too_large");
  });
});

describe("POST /internal/feishu/doc/append", () => {
  it("appends in 1000-block batches at root children count", async () => {
    const dir = await makeTempDir();
    const descendantBatches: Array<{
      index: number;
      childrenIds: string[];
      count: number;
    }> = [];
    const { app } = createTestGateway({
      registryFilePath: path.join(dir, "reg.json"),
      descendantMaxBlocks: 2,
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/wiki/v2/spaces/get_node") {
          return { code: 131005, msg: "not found" };
        }
        if (opts.url === "/open-apis/docx/v1/documents/blocks/convert") {
          return {
            code: 0,
            data: {
              first_level_block_ids: ["b1", "b2", "b3"],
              blocks: [
                { block_id: "b1", block_type: 2 },
                { block_id: "b2", block_type: 2 },
                { block_id: "b3", block_type: 2 },
              ],
            },
          };
        }
        if (opts.url.endsWith("/children")) {
          return { code: 0, data: { items: [{}, {}, {}], has_more: false } };
        }
        if (opts.url.endsWith("/descendant")) {
          descendantBatches.push({
            index: Number(opts.data?.index ?? -1),
            childrenIds: (opts.data?.children_id as string[]) ?? [],
            count: ((opts.data?.descendants as unknown[]) ?? []).length,
          });
          return { code: 0, data: {} };
        }
        return { code: 0, data: {} };
      },
    });

    const resp = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docAppend,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({
          token: "https://example.feishu.cn/docx/doxcn_append_1",
          markdown: "Line 1\n\nLine 2\n\nLine 3",
        }),
      },
    );
    expect(resp.status).toBe(200);
    expect(resp.json()).toEqual({
      ok: true,
      document_id: "doxcn_append_1",
      appended_blocks: 3,
    });
    expect(descendantBatches).toEqual([
      { index: 3, childrenIds: ["b1", "b2"], count: 2 },
      { index: 5, childrenIds: ["b3"], count: 1 },
    ]);
  });

  it("marks outcome='unknown' on network error and outcome='rejected' on 4xx refusal", async () => {
    const dir = await makeTempDir();

    const networkGw = createTestGateway({
      registryFilePath: path.join(dir, "reg1.json"),
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/wiki/v2/spaces/get_node") {
          return { code: 131005, msg: "not found" };
        }
        if (opts.url === "/open-apis/docx/v1/documents/blocks/convert") {
          return {
            code: 0,
            data: {
              first_level_block_ids: ["b1"],
              blocks: [{ block_id: "b1", block_type: 2 }],
            },
          };
        }
        if (opts.url.endsWith("/children")) {
          return { code: 0, data: { items: [], has_more: false } };
        }
        if (opts.url.endsWith("/descendant")) {
          const err = new Error("socket hang up") as Error & { code?: string };
          err.code = "ECONNRESET";
          throw err;
        }
        return { code: 0, data: {} };
      },
    });

    const netRes = await dispatchToGateway(
      networkGw.app,
      FEISHU_WRITE_ROUTE_PATHS.docAppend,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({ token: "doxcn_a1", markdown: "hello" }),
      },
    );
    expect(netRes.status).toBe(502);
    expect(netRes.json<Record<string, unknown>>()).toMatchObject({
      ok: false,
      error: "content_insert_failed",
      outcome: "unknown",
      document_id: "doxcn_a1",
    });

    const rejectedGw = createTestGateway({
      registryFilePath: path.join(dir, "reg2.json"),
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/wiki/v2/spaces/get_node") {
          return { code: 131005, msg: "not found" };
        }
        if (opts.url === "/open-apis/docx/v1/documents/blocks/convert") {
          return {
            code: 0,
            data: {
              first_level_block_ids: ["b1"],
              blocks: [{ block_id: "b1", block_type: 2 }],
            },
          };
        }
        if (opts.url.endsWith("/children")) {
          return { code: 0, data: { items: [], has_more: false } };
        }
        if (opts.url.endsWith("/descendant")) {
          throw {
            response: {
              status: 400,
              data: { code: 1770001, msg: "invalid block" },
              headers: {},
            },
          };
        }
        return { code: 0, data: {} };
      },
    });

    const rejRes = await dispatchToGateway(
      rejectedGw.app,
      FEISHU_WRITE_ROUTE_PATHS.docAppend,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({ token: "doxcn_a2", markdown: "hello" }),
      },
    );
    expect(rejRes.status).toBe(502);
    expect(rejRes.json<Record<string, unknown>>()).toMatchObject({
      ok: false,
      error: "content_insert_failed",
      outcome: "rejected",
      document_id: "doxcn_a2",
    });
  });
});

describe("POST /internal/feishu/doc/grant", () => {
  it("returns 403 grant_scope_denied for unregistered docs and non-creator callers", async () => {
    const dir = await makeTempDir();
    const registryPath = path.join(dir, "reg.json");
    const { app, docRegistry } = createTestGateway({
      registryFilePath: registryPath,
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/wiki/v2/spaces/get_node") {
          return { code: 131005, msg: "not found" };
        }
        return { code: 0, data: {} };
      },
    });

    const unreg = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docGrant,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({ token: "doxcn_unknown", email: "a@example.com" }),
      },
    );
    expect(unreg.status).toBe(403);
    expect(unreg.json<{ error: string }>().error).toBe("grant_scope_denied");

    await docRegistry.register({
      documentId: "doxcn_owned",
      creatorEmail: "owner@example.com",
    });

    const wrongUser = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docGrant,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({
          token: "doxcn_owned",
          email: "other@example.com",
        }),
      },
    );
    expect(wrongUser.status).toBe(403);
    expect(wrongUser.json<{ error: string }>().error).toBe(
      "grant_scope_denied",
    );
  });

  it("returns 400 not_docx for non-docx wiki nodes", async () => {
    const dir = await makeTempDir();
    const { app, docRegistry } = createTestGateway({
      registryFilePath: path.join(dir, "reg.json"),
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/wiki/v2/spaces/get_node") {
          return {
            code: 0,
            data: {
              node: {
                node_token: "wik_sheet_1",
                obj_token: "shtcn_1",
                obj_type: "sheet",
              },
            },
          };
        }
        return { code: 0, data: {} };
      },
    });

    await docRegistry.register({
      documentId: "shtcn_1",
      creatorEmail: "owner@example.com",
    });

    const resp = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docGrant,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({
          token: "https://example.feishu.cn/wiki/wik_sheet_1",
          email: "owner@example.com",
        }),
      },
    );
    expect(resp.status).toBe(400);
    expect(resp.json<Record<string, unknown>>()).toMatchObject({
      ok: false,
      error: "not_docx",
      obj_type: "sheet",
    });
  });

  it("supports openid -> email fallback on identity refusal and returns phases on success and failure", async () => {
    const dir = await makeTempDir();
    const { app, docRegistry } = createTestGateway({
      registryFilePath: path.join(dir, "reg.json"),
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/wiki/v2/spaces/get_node") {
          return { code: 131005, msg: "not found" };
        }
        if (opts.url === "/open-apis/contact/v3/users/batch_get_id") {
          return {
            code: 0,
            data: {
              user_list: [
                { email: "owner@example.com", user_id: "ou_dir_user_7" },
              ],
            },
          };
        }
        if (opts.url.includes("/permissions/doxcn_fallback/members")) {
          if (opts.data?.member_type === "openid") {
            throw {
              response: {
                status: 400,
                data: {
                  code: 1063002,
                  msg: "user not exist ou_dir_user_7",
                  log_id: "log_id_1",
                },
                headers: {},
              },
            };
          }
          return { code: 0, data: {} };
        }
        if (opts.url.includes("/permissions/doxcn_perm_deny/members")) {
          throw {
            response: {
              status: 403,
              data: {
                code: 99991672,
                msg: "missing scope for ou_testcreator99",
                log_id: "log_id_perm",
              },
              headers: {},
            },
          };
        }
        return { code: 0, data: {} };
      },
    });

    await docRegistry.register({
      documentId: "doxcn_fallback",
      creatorEmail: "owner@example.com",
    });

    const okRes = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docGrant,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({
          token: "doxcn_fallback",
          email: "owner@example.com",
        }),
      },
    );
    expect(okRes.status).toBe(200);
    const okData = okRes.json<Record<string, unknown>>();
    expect(okData.ok).toBe(true);
    expect(okData.granted).toBe("owner@example.com");
    expect(okData.grant_member).toBe("email:owner@example.com");
    const phases = okData.phases as Array<Record<string, string>>;
    expect(phases.map((p) => `${p.stage}:${p.status}`)).toEqual([
      "lookup:ok",
      "openid:failed",
      "email:ok",
    ]);
    expect(phases[1]!.feishu_msg).not.toContain("ou_dir_user_7");

    // Permission refusal (403) does not fall back to email and scrubs open_id.
    await docRegistry.register({
      documentId: "doxcn_perm_deny",
      creatorEmail: "owner@example.com",
      creatorOpenId: "ou_testcreator99",
    });

    const denyRes = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docGrant,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({
          token: "doxcn_perm_deny",
          email: "owner@example.com",
          open_id: "ou_testcreator99",
        }),
      },
    );
    expect(denyRes.status).toBe(502);
    const denyData = denyRes.json<Record<string, unknown>>();
    expect(denyData.ok).toBe(false);
    expect(denyData.error).toBe("feishu_grant_failed");
    expect(String(denyData.detail)).not.toContain("ou_testcreator99");
    const denyPhases = denyData.phases as Array<Record<string, string>>;
    expect(denyPhases).toHaveLength(1);
    expect(denyPhases[0]!.stage).toBe("bound_openid");
    expect(denyPhases[0]!.note).toBe("class=permission");
    expect(denyPhases[0]!.feishu_msg).not.toContain("ou_testcreator99");
  });

  it("enforces 256 KiB body limit on doc/grant and rejects oversized images", async () => {
    const dir = await makeTempDir();
    const { app } = createTestGateway({
      registryFilePath: path.join(dir, "reg.json"),
    });
    const res = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docGrant,
      {
        headers: {
          ...AUTH_HEADERS,
          "Content-Length": String(FEISHU_DOC_GRANT_BODY_MAX_BYTES + 1),
        },
        body: "{}",
      },
    );
    expect(res.status).toBe(413);
    expect(FEISHU_IMAGE_MAX_BYTES).toBe(10 * 1024 * 1024);
    expect(FEISHU_IMAGE_TOTAL_MAX_BYTES).toBe(20 * 1024 * 1024);
  });
});

describe("Round 2 review fixes (partial/post-insert honesty, lease checks, scoped image blocks, budget, redaction)", () => {
  it("reports outcome='unknown' and partial-write warning when doc/create fails on a later batch", async () => {
    const dir = await makeTempDir();
    let descendantCalls = 0;
    const { app } = createTestGateway({
      registryFilePath: path.join(dir, "reg.json"),
      descendantMaxBlocks: 1,
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/docx/v1/documents/blocks/convert") {
          return {
            code: 0,
            data: {
              first_level_block_ids: ["b1", "b2"],
              blocks: [
                { block_id: "b1", block_type: 2 },
                { block_id: "b2", block_type: 2 },
              ],
            },
          };
        }
        if (opts.url === "/open-apis/docx/v1/documents") {
          return { code: 0, data: { document: { document_id: "doxcn_part_1" } } };
        }
        if (opts.url.endsWith("/descendant")) {
          descendantCalls += 1;
          if (descendantCalls === 1) {
            return { code: 0, data: {} };
          }
          throw {
            response: {
              status: 400,
              data: { code: 1770001, msg: "bad second batch" },
              headers: {},
            },
          };
        }
        return { code: 0, data: {} };
      },
    });

    const res = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docCreate,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({ title: "Partial Create", markdown: "A\n\nB" }),
      },
    );
    expect(res.status).toBe(502);
    const data = res.json<Record<string, unknown>>();
    expect(data).toMatchObject({
      ok: false,
      error: "content_insert_failed",
      outcome: "unknown",
      document_id: "doxcn_part_1",
      url: "https://feishu.cn/docx/doxcn_part_1",
    });
    expect(String(data.message)).toContain("正文可能已部分写入");
    expect(String(data.message)).toContain("不要重新创建");
  });

  it("reports outcome='unknown' and partial-write warning when doc/append fails on a later batch", async () => {
    const dir = await makeTempDir();
    let descendantCalls = 0;
    const { app } = createTestGateway({
      registryFilePath: path.join(dir, "reg.json"),
      descendantMaxBlocks: 1,
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/wiki/v2/spaces/get_node") {
          return { code: 131005, msg: "not found" };
        }
        if (opts.url === "/open-apis/docx/v1/documents/blocks/convert") {
          return {
            code: 0,
            data: {
              first_level_block_ids: ["b1", "b2"],
              blocks: [
                { block_id: "b1", block_type: 2 },
                { block_id: "b2", block_type: 2 },
              ],
            },
          };
        }
        if (opts.url.endsWith("/children")) {
          return { code: 0, data: { items: [{}], has_more: false } };
        }
        if (opts.url.endsWith("/descendant")) {
          descendantCalls += 1;
          if (descendantCalls === 1) {
            return { code: 0, data: {} };
          }
          throw {
            response: {
              status: 400,
              data: { code: 1770001, msg: "bad second batch" },
              headers: {},
            },
          };
        }
        return { code: 0, data: {} };
      },
    });

    const res = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docAppend,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({ token: "doxcn_part_app", markdown: "A\n\nB" }),
      },
    );
    expect(res.status).toBe(502);
    const data = res.json<Record<string, unknown>>();
    expect(data).toMatchObject({
      ok: false,
      error: "content_insert_failed",
      outcome: "unknown",
      document_id: "doxcn_part_app",
      url: "https://feishu.cn/docx/doxcn_part_app",
    });
    expect(String(data.message)).toContain("正文可能已部分写入");
    expect(String(data.message)).toContain("不要重新追加");
  });

  it("returns 200 post_insert_failed with document_id and url when readback fails after body insert", async () => {
    const dir = await makeTempDir();
    const { app } = createTestGateway({
      registryFilePath: path.join(dir, "reg.json"),
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/docx/v1/documents/blocks/convert") {
          return {
            code: 0,
            data: {
              first_level_block_ids: ["b1"],
              blocks: [{ block_id: "b1", block_type: 2 }],
            },
          };
        }
        if (opts.url === "/open-apis/docx/v1/documents") {
          return { code: 0, data: { document: { document_id: "doxcn_rb_1" } } };
        }
        if (opts.url.endsWith("/descendant")) {
          return { code: 0, data: {} };
        }
        if (opts.url === "/open-apis/docx/v1/documents/doxcn_rb_1") {
          throw new Error("readback timeout");
        }
        return { code: 0, data: {} };
      },
    });

    const res = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docCreate,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({ title: "Readback Fail", markdown: "Hello" }),
      },
    );
    expect(res.status).toBe(200);
    const data = res.json<Record<string, unknown>>();
    expect(data).toMatchObject({
      ok: false,
      error: "post_insert_failed",
      document_id: "doxcn_rb_1",
      url: "https://feishu.cn/docx/doxcn_rb_1",
    });
    expect(String(data.message)).toContain("正文已写入");
    expect(String(data.message)).toContain("不要重新创建");
  });

  it("rejects all 3 write routes in outgoing mode and aborts mid-write when lease is lost", async () => {
    const dir = await makeTempDir();
    const { app: outgoingApp } = createTestGateway({
      mode: "outgoing",
      registryFilePath: path.join(dir, "reg_out.json"),
    });
    for (const route of Object.values(FEISHU_WRITE_ROUTE_PATHS)) {
      const res = await dispatchToGateway(outgoingApp, route, {
        headers: AUTH_HEADERS,
        body: JSON.stringify({ title: "T", token: "doxcn_1", markdown: "M", email: "a@b.com" }),
      });
      expect(res.status).toBe(503);
      expect(res.json<{ code: string }>().code).toBe("gateway_starting");
    }

    // Lose lease between batch 1 and batch 2 in doc/create -> batch 2 never runs.
    let leaseActive = true;
    let batchCalls = 0;
    const { app: midLeaseApp } = createTestGateway({
      registryFilePath: path.join(dir, "reg_mid.json"),
      descendantMaxBlocks: 1,
      feishuWriteLeaseReady: () => leaseActive,
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/docx/v1/documents/blocks/convert") {
          return {
            code: 0,
            data: {
              first_level_block_ids: ["b1", "b2"],
              blocks: [
                { block_id: "b1", block_type: 2 },
                { block_id: "b2", block_type: 2 },
              ],
            },
          };
        }
        if (opts.url === "/open-apis/docx/v1/documents") {
          return { code: 0, data: { document: { document_id: "doxcn_lease_1" } } };
        }
        if (opts.url.endsWith("/descendant")) {
          batchCalls += 1;
          leaseActive = false; // lease lost right after batch 1 commits
          return { code: 0, data: {} };
        }
        return { code: 0, data: {} };
      },
    });

    const midRes = await dispatchToGateway(
      midLeaseApp,
      FEISHU_WRITE_ROUTE_PATHS.docCreate,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({ title: "Lease Drop", markdown: "A\n\nB" }),
      },
    );
    expect(batchCalls).toBe(1);
    expect(midRes.status).toBe(502);
    expect(midRes.json<Record<string, unknown>>()).toMatchObject({
      ok: false,
      error: "content_insert_failed",
      outcome: "unknown",
      document_id: "doxcn_lease_1",
    });

    // Lose lease mid-image-binding -> stops remaining upload/PATCH calls.
    let imgLease = true;
    let uploadCalls = 0;
    const { app: imgLeaseApp } = createTestGateway({
      registryFilePath: path.join(dir, "reg_img_lease.json"),
      feishuWriteLeaseReady: () => imgLease,
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/docx/v1/documents/blocks/convert") {
          return {
            code: 0,
            data: {
              first_level_block_ids: ["ti1", "ti2"],
              blocks: [
                { block_id: "ti1", block_type: 27 },
                { block_id: "ti2", block_type: 27 },
              ],
            },
          };
        }
        if (opts.url === "/open-apis/docx/v1/documents") {
          return { code: 0, data: { document: { document_id: "doxcn_img_lease" } } };
        }
        if (opts.url.endsWith("/descendant")) {
          return {
            code: 0,
            data: {
              block_id_relations: [
                { temporary_block_id: "ti1", block_id: "bi1" },
                { temporary_block_id: "ti2", block_id: "bi2" },
              ],
            },
          };
        }
        if (opts.url === "/open-apis/drive/v1/medias/upload_all") {
          uploadCalls += 1;
          return { code: 0, data: { file_token: "ft_1" } };
        }
        if (opts.method === "GET" && opts.url.endsWith("/blocks/bi1")) {
          imgLease = false; // drop lease after first image binds
          return { code: 0, data: { block: { block_id: "bi1", image: { token: "ft_1" } } } };
        }
        return { code: 0, data: {} };
      },
    });
    const imgLeaseRes = await dispatchToGateway(
      imgLeaseApp,
      FEISHU_WRITE_ROUTE_PATHS.docCreate,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({
          title: "Img Lease",
          markdown: "![1](a.png)\n![2](b.png)",
          image_files: {
            "a.png": { filename: "a.png", content_b64: Buffer.from("a").toString("base64") },
            "b.png": { filename: "b.png", content_b64: Buffer.from("b").toString("base64") },
          },
        }),
      },
    );
    expect(uploadCalls).toBe(1);
    expect(imgLeaseRes.status).toBe(200);
    const imgLeaseData = imgLeaseRes.json<Record<string, unknown>>();
    expect((imgLeaseData.images as { bound: number; failed: Array<{ reason: string }> }).bound).toBe(1);
    expect((imgLeaseData.images as { failed: Array<{ reason: string }> }).failed[0]?.reason).toBe("gateway_lease_lost");

    // Lose lease right before doc/grant permission POST -> permission POST never runs.
    let grantLease = true;
    let grantPostCalls = 0;
    const { app: grantLeaseApp, docRegistry: grantReg } = createTestGateway({
      registryFilePath: path.join(dir, "reg_grant_lease.json"),
      feishuWriteLeaseReady: () => grantLease,
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/wiki/v2/spaces/get_node") {
          grantLease = false; // drop lease after resolve, before grant write
          return { code: 131005, msg: "not found" };
        }
        if (opts.url.includes("/permissions/")) {
          grantPostCalls += 1;
        }
        return { code: 0, data: {} };
      },
    });
    await grantReg.register({
      documentId: "doxcn_grant_lease",
      creatorEmail: "owner@example.com",
    });
    const grantLeaseRes = await dispatchToGateway(
      grantLeaseApp,
      FEISHU_WRITE_ROUTE_PATHS.docGrant,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({
          token: "doxcn_grant_lease",
          email: "owner@example.com",
        }),
      },
    );
    expect(grantPostCalls).toBe(0);
    expect(grantLeaseRes.status).toBe(503);
    expect(grantLeaseRes.json<{ error: string }>().error).toBe("gateway_lease_lost");
  });

  it("never scans or mutates pre-existing image blocks when insert response lacks block mapping", async () => {
    const dir = await makeTempDir();
    let listBlocksCalled = false;
    let patchCalled = false;
    const { app } = createTestGateway({
      registryFilePath: path.join(dir, "reg.json"),
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/wiki/v2/spaces/get_node") {
          return { code: 131005, msg: "not found" };
        }
        if (opts.url === "/open-apis/docx/v1/documents/blocks/convert") {
          return {
            code: 0,
            data: {
              first_level_block_ids: ["ti1"],
              blocks: [{ block_id: "ti1", block_type: 27 }],
            },
          };
        }
        if (opts.url.endsWith("/children")) {
          return { code: 0, data: { items: [{}], has_more: false } };
        }
        if (opts.url.endsWith("/descendant")) {
          // Insert response lacks block_id_relations and children.
          return { code: 0, data: {} };
        }
        if (opts.method === "GET" && opts.url.endsWith("/blocks")) {
          listBlocksCalled = true;
          return {
            code: 0,
            data: {
              items: [{ block_id: "pre_existing_img_blk", block_type: 27, image: {} }],
            },
          };
        }
        if (opts.method === "PATCH") {
          patchCalled = true;
        }
        return { code: 0, data: {} };
      },
    });

    const res = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docAppend,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({
          token: "doxcn_old_imgs",
          markdown: "![new](new.png)",
          image_files: {
            "new.png": {
              filename: "new.png",
              content_b64: Buffer.from("png").toString("base64"),
            },
          },
        }),
      },
    );
    expect(listBlocksCalled).toBe(false);
    expect(patchCalled).toBe(false);
    expect(res.status).toBe(200);
    const data = res.json<Record<string, unknown>>();
    expect(data).toMatchObject({
      ok: false,
      error: "image_bind_failed",
      document_id: "doxcn_old_imgs",
      url: "https://feishu.cn/docx/doxcn_old_imgs",
    });
    expect(String(data.message)).toContain("正文已写入，只缺图片");
    expect(String(data.message)).not.toContain("重试");
  });

  it("enforces cumulative remote image download cap and skips remaining remote downloads", async () => {
    const fetchedUrls: string[] = [];
    const { sdkClient } = createFakeSdkClient((opts) => {
      if (opts.url === "/open-apis/drive/v1/medias/upload_all") {
        return { code: 0, data: { file_token: "ft_ok" } };
      }
      if (opts.method === "GET" && opts.url.includes("/blocks/blk_")) {
        return { code: 0, data: { block: { image: { token: "ft_ok" } } } };
      }
      return { code: 0, data: {} };
    });
    const client = new FeishuOpenApiClient({
      appId: "cli_test",
      appSecret: "sec_test",
      sdkClient,
    });

    const outcome = await bindDocxImages(
      client,
      "doxcn_budget",
      [
        "![1](https://cdn.example.com/1.png?sig=secret1#f1)",
        "![2](https://cdn.example.com/2.png?sig=secret2#f2)",
        "![3](https://cdn.example.com/3.png?sig=secret3#f3)",
      ].join("\n"),
      {},
      {
        convertedBlocks: [
          { block_id: "t1", block_type: 27 },
          { block_id: "t2", block_type: 27 },
          { block_id: "t3", block_type: 27 },
        ],
        insertResponses: [
          {
            block_id_relations: [
              { temporary_block_id: "t1", block_id: "blk_1" },
              { temporary_block_id: "t2", block_id: "blk_2" },
              { temporary_block_id: "t3", block_id: "blk_3" },
            ],
          },
        ],
        fetchOptions: {
          maxTotalRemoteBytes: 10,
          resolveHostIps: async () => ["93.184.216.34"],
          createDispatcher: (ip) => ({ dispatcher: { pinnedIp: ip } }),
          fetchImpl: (async (url) => {
            fetchedUrls.push(String(url));
            return new Response(Buffer.alloc(6, 0x41), { status: 200 });
          }) as typeof fetch,
        },
      },
    );

    // Image 1 (6B) succeeds; Image 2 exceeds remaining 4B budget; Image 3 is never fetched.
    expect(fetchedUrls).toHaveLength(2);
    expect(outcome.bound).toBe(1);
    expect(outcome.failed).toHaveLength(2);
    expect(outcome.failed[0]?.ref).toBe("https://cdn.example.com/2.png");
    expect(outcome.failed[0]?.reason).toContain("image_total_size_exceeded");
    expect(outcome.failed[1]?.ref).toBe("https://cdn.example.com/3.png");
    expect(outcome.failed[1]?.reason).toContain("image_total_size_exceeded");
  });

  it("strips URL query/fragment from image failure refs & warnings and logs only stage+error codes on grant", async () => {
    expect(
      sanitizeImageRefForOutput(
        "https://user:pw@cdn.example.com/path/img.png?X-Amz-Signature=topsecret&token=abc#frag",
      ),
    ).toBe("https://cdn.example.com/path/img.png");

    const dir = await makeTempDir();
    const logLines: string[] = [];
    const sink: LoggerSink = {
      debug: (line) => {
        logLines.push(line);
      },
      info: (line) => {
        logLines.push(line);
      },
      warn: (line) => {
        logLines.push(line);
      },
      error: (line) => {
        logLines.push(line);
      },
    };
    const writeLogger = createSubsystemLogger("feishu-openapi/write", { sink });

    const { app } = createTestGateway({
      registryFilePath: path.join(dir, "reg.json"),
      feishuWriteLogger: writeLogger,
      imageFetchOptions: {
        resolveHostIps: async () => ["127.0.0.1"], // block signed remote URL
      },
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/docx/v1/documents/blocks/convert") {
          return {
            code: 0,
            data: {
              first_level_block_ids: ["ti1", "ti2"],
              blocks: [
                { block_id: "ti1", block_type: 27 },
                { block_id: "ti2", block_type: 27 },
              ],
            },
          };
        }
        if (opts.url === "/open-apis/docx/v1/documents") {
          return { code: 0, data: { document: { document_id: "doxcn_redact" } } };
        }
        if (opts.url.endsWith("/descendant")) {
          return {
            code: 0,
            data: {
              block_id_relations: [
                { temporary_block_id: "ti1", block_id: "blk_ok" },
                { temporary_block_id: "ti2", block_id: "blk_fail" },
              ],
            },
          };
        }
        if (opts.url === "/open-apis/drive/v1/medias/upload_all") {
          return { code: 0, data: { file_token: "ft_ok" } };
        }
        if (opts.method === "GET" && opts.url.endsWith("/blocks/blk_ok")) {
          return { code: 0, data: { block: { image: { token: "ft_ok" } } } };
        }
        if (opts.url.includes("/permissions/doxcn_redact/members")) {
          throw {
            response: {
              status: 403,
              data: {
                code: 99991672,
                msg: "UPSTREAM_FREE_TEXT_DO_NOT_LOG for alice@example.com",
                log_id: "log_redact_1",
              },
              headers: {},
            },
          };
        }
        return { code: 0, data: {} };
      },
    });

    const res = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docCreate,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({
          title: "Redact Test",
          markdown:
            "![ok](local.png)\n![signed](https://signed.example.com/a/b.png?X-Amz-Signature=SECRET_SIG_999#frag1)",
          image_files: {
            "local.png": {
              filename: "local.png",
              content_b64: Buffer.from("png").toString("base64"),
            },
          },
          grant_email: "alice@example.com",
          grant_open_id: "ou_testcreator77",
        }),
      },
    );

    expect(res.status).toBe(200);
    const data = res.json<Record<string, unknown>>();
    const failed = (data.images as { failed: Array<{ ref: string }> }).failed;
    expect(failed[0]?.ref).toBe("https://signed.example.com/a/b.png");
    expect(String(data.warning)).toContain("https://signed.example.com/a/b.png");
    expect(String(data.warning)).not.toContain("SECRET_SIG_999");
    expect(String(data.warning)).not.toContain("#frag1");

    const grantLogs = logLines.filter((line) => line.includes("feishu_grant"));
    expect(grantLogs).toHaveLength(1);
    const serializedLog = grantLogs[0]!;
    expect(serializedLog).toContain("bound_openid:failed feishu_http_403 feishu_code=99991672");
    expect(serializedLog).not.toContain("UPSTREAM_FREE_TEXT_DO_NOT_LOG");
    expect(serializedLog).not.toContain("alice@example.com");
    expect(serializedLog).not.toContain("ou_testcreator77");
  });
});

describe("Round 3 review fixes (pre-batch lease drop, partial-image url & early return, failed-download budget, non-string grant_chat_id)", () => {
  it("returns 502 outcome='rejected' when lease drops before batch 0 in doc/create and doc/append", async () => {
    const dir = await makeTempDir();

    // 1. doc/create: doc created, lease drops before any descendant batch is sent.
    let createLease = true;
    let createDescendantCalls = 0;
    const { app: createApp } = createTestGateway({
      registryFilePath: path.join(dir, "reg_c.json"),
      feishuWriteLeaseReady: () => createLease,
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/docx/v1/documents/blocks/convert") {
          return {
            code: 0,
            data: {
              first_level_block_ids: ["b1"],
              blocks: [{ block_id: "b1", block_type: 2 }],
            },
          };
        }
        if (opts.url === "/open-apis/docx/v1/documents") {
          createLease = false; // drop lease right after doc creation, before batch 0
          return { code: 0, data: { document: { document_id: "doxcn_pre0_c" } } };
        }
        if (opts.url.endsWith("/descendant")) {
          createDescendantCalls += 1;
        }
        return { code: 0, data: {} };
      },
    });
    const createRes = await dispatchToGateway(
      createApp,
      FEISHU_WRITE_ROUTE_PATHS.docCreate,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({ title: "Empty Doc", markdown: "Hello" }),
      },
    );
    expect(createDescendantCalls).toBe(0);
    expect(createRes.status).toBe(502);
    const createData = createRes.json<Record<string, unknown>>();
    expect(createData).toMatchObject({
      ok: false,
      error: "content_insert_failed",
      outcome: "rejected",
      document_id: "doxcn_pre0_c",
      url: "https://feishu.cn/docx/doxcn_pre0_c",
    });
    expect(String(createData.message)).toContain(
      "文档已创建但正文没有写入，请用追加把正文写进这个文档，不要重新创建",
    );

    // 2. doc/append: lease drops before batch 0 is sent.
    let appendLease = true;
    let appendDescendantCalls = 0;
    const { app: appendApp } = createTestGateway({
      registryFilePath: path.join(dir, "reg_a.json"),
      feishuWriteLeaseReady: () => appendLease,
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/wiki/v2/spaces/get_node") {
          return { code: 131005, msg: "not found" };
        }
        if (opts.url === "/open-apis/docx/v1/documents/blocks/convert") {
          return {
            code: 0,
            data: {
              first_level_block_ids: ["b1"],
              blocks: [{ block_id: "b1", block_type: 2 }],
            },
          };
        }
        if (opts.url.endsWith("/children")) {
          appendLease = false; // drop lease before batch 0
          return { code: 0, data: { items: [], has_more: false } };
        }
        if (opts.url.endsWith("/descendant")) {
          appendDescendantCalls += 1;
        }
        return { code: 0, data: {} };
      },
    });
    const appendRes = await dispatchToGateway(
      appendApp,
      FEISHU_WRITE_ROUTE_PATHS.docAppend,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({ token: "doxcn_pre0_a", markdown: "Hello" }),
      },
    );
    expect(appendDescendantCalls).toBe(0);
    expect(appendRes.status).toBe(502);
    const appendData = appendRes.json<Record<string, unknown>>();
    expect(appendData).toMatchObject({
      ok: false,
      error: "content_insert_failed",
      outcome: "rejected",
      document_id: "doxcn_pre0_a",
      url: "https://feishu.cn/docx/doxcn_pre0_a",
    });
    expect(String(appendData.message)).toContain("正文没有写入，可以稍后重试");
  });

  it("includes document_id and url on partial image failure and skips grant when lease drops during image binding", async () => {
    const dir = await makeTempDir();
    let leaseActive = true;
    let permissionCalls = 0;
    const { app } = createTestGateway({
      registryFilePath: path.join(dir, "reg.json"),
      feishuWriteLeaseReady: () => leaseActive,
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/docx/v1/documents/blocks/convert") {
          return {
            code: 0,
            data: {
              first_level_block_ids: ["ti1", "ti2"],
              blocks: [
                { block_id: "ti1", block_type: 27 },
                { block_id: "ti2", block_type: 27 },
              ],
            },
          };
        }
        if (opts.url === "/open-apis/docx/v1/documents") {
          return { code: 0, data: { document: { document_id: "doxcn_pimg" } } };
        }
        if (opts.url.endsWith("/descendant")) {
          return {
            code: 0,
            data: {
              block_id_relations: [
                { temporary_block_id: "ti1", block_id: "bi1" },
                { temporary_block_id: "ti2", block_id: "bi2" },
              ],
            },
          };
        }
        if (opts.url === "/open-apis/drive/v1/medias/upload_all") {
          return { code: 0, data: { file_token: "ft_1" } };
        }
        if (opts.method === "GET" && opts.url.endsWith("/blocks/bi1")) {
          leaseActive = false; // drop lease during image stage
          return { code: 0, data: { block: { block_id: "bi1", image: { token: "ft_1" } } } };
        }
        if (opts.url.includes("/permissions/")) {
          permissionCalls += 1;
        }
        return { code: 0, data: {} };
      },
    });

    const res = await dispatchToGateway(
      app,
      FEISHU_WRITE_ROUTE_PATHS.docCreate,
      {
        headers: AUTH_HEADERS,
        body: JSON.stringify({
          title: "Partial Image Lease",
          markdown: "![1](a.png)\n![2](b.png)",
          image_files: {
            "a.png": { filename: "a.png", content_b64: Buffer.from("a").toString("base64") },
            "b.png": { filename: "b.png", content_b64: Buffer.from("b").toString("base64") },
          },
          grant_chat_id: "oc_testgroupchat123456",
          grant_open_id: "ou_testcreator88",
        }),
      },
    );
    expect(res.status).toBe(200);
    expect(permissionCalls).toBe(0);
    const data = res.json<Record<string, unknown>>();
    expect(data.ok).toBe(true);
    expect(data.document_id).toBe("doxcn_pimg");
    expect(data.url).toBe("https://feishu.cn/docx/doxcn_pimg");
    expect(String(data.warning)).toContain("正文已写入，部分图片没绑上");
    expect(data.grant_member).toBeUndefined();
  });

  it("counts bytes read from failed downloads against the cumulative remote budget", async () => {
    const fetchedUrls: string[] = [];
    const { sdkClient } = createFakeSdkClient((opts) => {
      if (opts.url === "/open-apis/drive/v1/medias/upload_all") {
        return { code: 0, data: { file_token: "ft_ok" } };
      }
      if (opts.method === "GET" && opts.url.includes("/blocks/blk_")) {
        return { code: 0, data: { block: { image: { token: "ft_ok" } } } };
      }
      return { code: 0, data: {} };
    });
    const client = new FeishuOpenApiClient({
      appId: "cli_test",
      appSecret: "sec_test",
      sdkClient,
    });

    const outcome = await bindDocxImages(
      client,
      "doxcn_fail_budget",
      [
        "![1](https://cdn.example.com/1.png)",
        "![2](https://cdn.example.com/2.png)",
        "![3](https://cdn.example.com/3.png)",
      ].join("\n"),
      {},
      {
        convertedBlocks: [
          { block_id: "t1", block_type: 27 },
          { block_id: "t2", block_type: 27 },
          { block_id: "t3", block_type: 27 },
        ],
        insertResponses: [
          {
            block_id_relations: [
              { temporary_block_id: "t1", block_id: "blk_1" },
              { temporary_block_id: "t2", block_id: "blk_2" },
              { temporary_block_id: "t3", block_id: "blk_3" },
            ],
          },
        ],
        fetchOptions: {
          maxTotalRemoteBytes: 10,
          resolveHostIps: async () => ["93.184.216.34"],
          createDispatcher: (ip) => ({ dispatcher: { pinnedIp: ip } }),
          fetchImpl: (async (url) => {
            const urlStr = String(url);
            fetchedUrls.push(urlStr);
            if (urlStr.endsWith("/1.png")) {
              // Emits 6 bytes on first pull, then fails mid-stream -> 6 bytes must still count against budget.
              let sentFirstChunk = false;
              const failingStream = new ReadableStream<Uint8Array>({
                pull(controller) {
                  if (!sentFirstChunk) {
                    sentFirstChunk = true;
                    controller.enqueue(new Uint8Array(6));
                  } else {
                    controller.error(new Error("connection reset"));
                  }
                },
              });
              return new Response(failingStream, { status: 200 });
            }
            // Image 2 emits 4 bytes -> cumulative reaches 10/10, exhausting budget before Image 3.
            return new Response(Buffer.alloc(4, 0x42), { status: 200 });
          }) as typeof fetch,
        },
      },
    );

    expect(fetchedUrls).toEqual([
      "https://cdn.example.com/1.png",
      "https://cdn.example.com/2.png",
    ]);
    expect(outcome.bound).toBe(1);
    expect(outcome.failed).toHaveLength(2);
    expect(outcome.failed[0]?.ref).toBe("https://cdn.example.com/1.png");
    expect(outcome.failed[1]?.ref).toBe("https://cdn.example.com/3.png");
    expect(outcome.failed[1]?.reason).toContain("image_total_size_exceeded");
  });

  it("skips non-string grant_chat_id (array, object, number) with grant_failed warning", async () => {
    const dir = await makeTempDir();
    const permissionCalls: Array<Record<string, unknown>> = [];
    const { app } = createTestGateway({
      registryFilePath: path.join(dir, "reg.json"),
      sdkHandler: (opts) => {
        if (opts.url === "/open-apis/docx/v1/documents/blocks/convert") {
          return {
            code: 0,
            data: {
              first_level_block_ids: ["b1"],
              blocks: [{ block_id: "b1", block_type: 2 }],
            },
          };
        }
        if (opts.url === "/open-apis/docx/v1/documents") {
          return { code: 0, data: { document: { document_id: "doxcn_nonstr" } } };
        }
        if (opts.url.includes("/permissions/")) {
          permissionCalls.push(opts.data ?? {});
        }
        return { code: 0, data: {} };
      },
    });

    for (const badValue of [
      ["oc_testgroupchat123456"],
      { id: "oc_testgroupchat123456" },
      12345,
    ]) {
      permissionCalls.length = 0;
      const res = await dispatchToGateway(
        app,
        FEISHU_WRITE_ROUTE_PATHS.docCreate,
        {
          headers: AUTH_HEADERS,
          body: JSON.stringify({
            title: "Non-string chat id",
            markdown: "Body",
            grant_chat_id: badValue,
            grant_open_id: "ou_testcreator91",
          }),
        },
      );
      expect(res.status).toBe(200);
      const data = res.json<Record<string, unknown>>();
      expect(data.ok).toBe(true);
      expect(String(data.warning)).toContain("grant_failed");
      expect(permissionCalls).toEqual([
        {
          member_type: "openid",
          member_id: "ou_testcreator91",
          perm: "full_access",
        },
      ]);
    }
  });
});
