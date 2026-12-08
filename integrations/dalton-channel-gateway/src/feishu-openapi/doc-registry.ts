/**
 * Persistent created-document registry (`var/dalton/feishu_doc_registry.json`)
 * used to scope `/internal/feishu/doc/grant` strictly to documents created by
 * Dalton and to their recorded creator identity.
 *
 * Uses the same flat `{ [document_id]: record }` JSON layout on disk so
 * pre-existing records remain readable seamlessly and rollbacks remain lossless.
 */

import { randomBytes } from "node:crypto";
import {
  chmod,
  mkdir,
  open,
  readFile,
  rename,
  unlink,
} from "node:fs/promises";
import path from "node:path";
import {
  createSubsystemLogger,
  type SubsystemLogger,
} from "../shared/logger.js";
import { asString, isPlainRecord } from "./client.js";

export const FEISHU_DOC_REGISTRY_MAX_ENTRIES = 5_000;

const FEISHU_BOUND_OPEN_ID_RE = /^ou_[A-Za-z0-9_]{1,61}$/;

/**
 * Validates and returns a Feishu `open_id` (`ou_...`, <= 64 chars,
 * ASCII letters/digits/underscore only), or `""`.
 */
export function normalizeFeishuOpenId(raw: unknown): string {
  const candidate = typeof raw === "string" ? raw.trim() : "";
  if (!candidate || !FEISHU_BOUND_OPEN_ID_RE.test(candidate)) {
    return "";
  }
  return candidate;
}

export function resolveDefaultFeishuDocRegistryPath(
  cwd: string = process.cwd(),
): string {
  return path.resolve(cwd, "../../var/dalton/feishu_doc_registry.json");
}

export interface FeishuDocRegistryRecord {
  creator_email: string;
  creator_open_id?: string;
  title: string;
  space_id: string;
  node_token: string;
  created_at: string;
}

export interface RegisterFeishuDocInput {
  documentId: string;
  creatorEmail?: string;
  creatorOpenId?: string;
  title?: string;
  spaceId?: string;
  nodeToken?: string;
}

export interface FeishuDocRegistryOptions {
  filePath?: string;
  maxEntries?: number;
  logger?: SubsystemLogger;
  nowFn?: () => Date;
}

function isErrnoException(err: unknown): err is NodeJS.ErrnoException {
  return err instanceof Error && "code" in err;
}

function toRegistryRecord(raw: Record<string, unknown>): FeishuDocRegistryRecord {
  const record: FeishuDocRegistryRecord = {
    creator_email: asString(raw.creator_email).trim().toLowerCase(),
    title: asString(raw.title),
    space_id: asString(raw.space_id),
    node_token: asString(raw.node_token),
    created_at: asString(raw.created_at),
  };
  const normOpenId = normalizeFeishuOpenId(raw.creator_open_id);
  if (normOpenId) {
    record.creator_open_id = normOpenId;
  }
  return record;
}

function pruneToMaxEntries(
  entries: Record<string, FeishuDocRegistryRecord>,
  maxEntries: number,
  pinnedDocumentId: string,
): Record<string, FeishuDocRegistryRecord> {
  const keys = Object.keys(entries);
  if (keys.length <= maxEntries) {
    return entries;
  }
  const ranked = keys.map((key, idx) => ({
    key,
    idx,
    createdAt: entries[key]?.created_at ?? "",
  }));
  ranked.sort((a, b) => {
    if (a.key === pinnedDocumentId && b.key !== pinnedDocumentId) {
      return 1;
    }
    if (b.key === pinnedDocumentId && a.key !== pinnedDocumentId) {
      return -1;
    }
    if (a.createdAt !== b.createdAt) {
      return a.createdAt < b.createdAt ? -1 : 1;
    }
    return a.idx - b.idx;
  });
  const toDrop = new Set(
    ranked.slice(0, keys.length - maxEntries).map((item) => item.key),
  );
  const next: Record<string, FeishuDocRegistryRecord> = {};
  for (const key of keys) {
    if (!toDrop.has(key)) {
      next[key] = entries[key]!;
    }
  }
  return next;
}

async function fsyncDirectoryBestEffort(dirPath: string): Promise<void> {
  let fh: Awaited<ReturnType<typeof open>> | null = null;
  try {
    fh = await open(dirPath, "r");
    await fh.sync();
  } catch {
    // Directory fsync is unsupported on some filesystems/platforms; ignore.
  } finally {
    if (fh !== null) {
      try {
        await fh.close();
      } catch {
        // Ignore close errors.
      }
    }
  }
}

export class FeishuDocRegistry {
  readonly filePath: string;
  readonly maxEntries: number;
  private readonly logger: SubsystemLogger;
  private readonly nowFn: () => Date;
  private writeChain: Promise<void> = Promise.resolve();

  constructor(options: FeishuDocRegistryOptions = {}) {
    this.filePath = options.filePath ?? resolveDefaultFeishuDocRegistryPath();
    this.maxEntries = Math.max(
      1,
      Math.trunc(options.maxEntries ?? FEISHU_DOC_REGISTRY_MAX_ENTRIES),
    );
    this.logger =
      options.logger ?? createSubsystemLogger("feishu-openapi/doc-registry");
    this.nowFn = options.nowFn ?? (() => new Date());
  }

  /**
   * Serializes an operation behind the in-process async mutex so concurrent
   * writes never clobber each other.
   */
  private withMutex<T>(fn: () => Promise<T>): Promise<T> {
    const run = this.writeChain.then(fn, fn);
    this.writeChain = run.then(
      () => undefined,
      () => undefined,
    );
    return run;
  }

  /**
   * Reads `document_id -> record` from disk; returns `{}` when missing or
   * unreadable (fail closed at grant time).
   */
  async readAll(): Promise<Record<string, FeishuDocRegistryRecord>> {
    let rawText: string;
    try {
      rawText = await readFile(this.filePath, "utf8");
    } catch (err) {
      if (isErrnoException(err) && err.code === "ENOENT") {
        return {};
      }
      this.logger.error("Failed reading feishu doc registry", {
        error: err instanceof Error ? err.name : "Error",
      });
      return {};
    }
    let parsed: unknown;
    try {
      parsed = JSON.parse(rawText);
    } catch (err) {
      this.logger.error("Failed parsing feishu doc registry", {
        error: err instanceof Error ? err.name : "Error",
      });
      return {};
    }
    if (!isPlainRecord(parsed)) {
      return {};
    }
    const out: Record<string, FeishuDocRegistryRecord> = {};
    for (const [key, value] of Object.entries(parsed)) {
      if (isPlainRecord(value)) {
        out[key] = toRegistryRecord(value);
      }
    }
    return out;
  }

  async get(documentId: string): Promise<FeishuDocRegistryRecord | null> {
    const all = await this.readAll();
    return all[documentId] ?? null;
  }

  /**
   * Persists a newly created document record under the in-process mutex using
   * `0600` temp file + `fsync` + atomic `rename`.
   *
   * Never throws: a failed write only logs so an unregistered doc fails closed
   * at grant time. Refuses to overwrite a corrupted existing registry file.
   */
  async register(input: RegisterFeishuDocInput): Promise<void> {
    await this.withMutex(async () => {
      const documentId = input.documentId.trim();
      if (!documentId) {
        return;
      }
      const dirPath = path.dirname(this.filePath);
      try {
        await mkdir(dirPath, { recursive: true });

        let current: Record<string, FeishuDocRegistryRecord> = {};
        try {
          const existingText = await readFile(this.filePath, "utf8");
          let parsed: unknown;
          try {
            parsed = JSON.parse(existingText);
          } catch (parseErr) {
            this.logger.error(
              "Refusing to overwrite corrupted feishu doc registry",
              {
                error: parseErr instanceof Error ? parseErr.name : "Error",
              },
            );
            return;
          }
          if (!isPlainRecord(parsed)) {
            this.logger.error(
              "Refusing to overwrite corrupted feishu doc registry",
              {
                error: "InvalidRootType",
              },
            );
            return;
          }
          for (const [key, value] of Object.entries(parsed)) {
            if (isPlainRecord(value)) {
              current[key] = toRegistryRecord(value);
            }
          }
        } catch (readErr) {
          if (!isErrnoException(readErr) || readErr.code !== "ENOENT") {
            throw readErr;
          }
        }

        const record: FeishuDocRegistryRecord = {
          creator_email: (input.creatorEmail ?? "").trim().toLowerCase(),
          title: input.title ?? "",
          space_id: input.spaceId ?? "",
          node_token: input.nodeToken ?? "",
          created_at: this.nowFn().toISOString(),
        };
        const normOpenId = normalizeFeishuOpenId(input.creatorOpenId);
        if (normOpenId) {
          record.creator_open_id = normOpenId;
        }
        current[documentId] = record;
        current = pruneToMaxEntries(current, this.maxEntries, documentId);

        const tmpPath = path.join(
          dirPath,
          `.feishu_reg_${process.pid}_${randomBytes(8).toString("hex")}.tmp`,
        );
        const serialized = JSON.stringify(current, null, 2);
        let fh: Awaited<ReturnType<typeof open>> | null = null;
        try {
          fh = await open(tmpPath, "wx", 0o600);
          await chmod(tmpPath, 0o600);
          await fh.writeFile(serialized, "utf8");
          await fh.sync();
          await fh.close();
          fh = null;
          await rename(tmpPath, this.filePath);
          await fsyncDirectoryBestEffort(dirPath);
        } catch (writeErr) {
          if (fh !== null) {
            try {
              await fh.close();
            } catch {
              // Ignore close errors during cleanup.
            }
          }
          try {
            await unlink(tmpPath);
          } catch {
            // Ignore cleanup errors.
          }
          throw writeErr;
        }
      } catch (err) {
        this.logger.warn("Failed registering created feishu doc", {
          error: err instanceof Error ? err.name : "Error",
        });
      }
    });
  }
}
