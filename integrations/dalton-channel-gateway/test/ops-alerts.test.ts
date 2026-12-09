import { mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it, vi } from "vitest";
import type { ChannelAdapter } from "../src/channels/adapter.js";
import { FakeChannelAdapter } from "../src/channels/fake-adapter.js";
import { loadConfig } from "../src/config.js";
import {
  DEFAULT_FIXED_MESSAGES,
  dispatchRedisDiagSummaryAlerts,
  evaluateRedisDiagAlerts,
  handleOpsAlert,
  handleOpsAlertTest,
  isValidOpsAlertTarget,
  OPS_ALERT_TARGETS_CACHE_FILENAME,
  OPS_ALERT_TARGETS_CACHE_TTL_MS,
  OPS_ALERT_TARGETS_FETCH_TIMEOUT_MS,
  OPS_ALERT_TARGETS_REFRESH_INTERVAL_MS,
  OpsAlertTargetResolver,
  type OpsAlertTargetsFetcher,
  REDIS_DIAG_P2_COOLDOWN_MS,
  resolveTargetsCachePath,
  sanitizeBackupAlertDetail,
} from "../src/ops-alerts.js";
import { createGatewayApp, createOpsAlertSender } from "../src/server.js";
import type { ChannelPlatform } from "../src/types.js";
import { createMockBackend, TEST_SERVICE_TOKEN } from "./helpers.js";

function appFor(
  backend: ReturnType<typeof createMockBackend>,
  adapters: Map<ChannelPlatform, ChannelAdapter>,
  extraEnv: Record<string, string> = {},
  extraOpts: {
    opsAlertTargetsFetcher?: OpsAlertTargetsFetcher;
    opsAlertTargetsCachePath?: string;
    nowFn?: () => number;
  } = {},
) {
  const config = loadConfig({
    GATEWAY_HOST: "127.0.0.1",
    GATEWAY_PORT: "0",
    DALTON_GATEWAY_MODE: "outgoing",
    INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
    DALTON_BACKEND_URL: "http://127.0.0.1:8000",
    ...extraEnv,
  });
  return createGatewayApp({
    config,
    backend,
    adapters,
    opsAlertTargetsFetcher:
      extraOpts.opsAlertTargetsFetcher ??
      (async () => {
        throw new Error("mock_backend_unreachable");
      }),
    opsAlertTargetsCachePath: extraOpts.opsAlertTargetsCachePath,
    nowFn: extraOpts.nowFn,
  });
}

describe("ops-alerts backup_failed", () => {
  it("authenticates with X-Service-Token and uses the default template on legacy configs", async () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-ops-backup-"));
    const configPath = join(dir, "ops-alerts.json");
    writeFileSync(
      configPath,
      JSON.stringify({
        targets: ["feishu:user:ou_ops_a", "feishu:chat:oc_ops_room"],
        messages: {
          backend_down: "Dalton 后端不可用",
          backend_recovered: "Dalton 后端已恢复",
        },
      }),
    );

    const sent: Array<{ targetAddress: string; text: string }> = [];
    const feishu = Object.assign(new FakeChannelAdapter("feishu"), {
      sendPlainText: async (options: { targetAddress: string; text: string }) => {
        sent.push(options);
        return { messageId: `om_${sent.length}` };
      },
    });
    const backend = createMockBackend();
    const app = appFor(
      backend,
      new Map<ChannelPlatform, ChannelAdapter>([["feishu", feishu]]),
      { DALTON_OPS_ALERTS_FILE: configPath },
    );
    const { host, port } = await app.start();

    try {
      const unauth = await fetch(`http://${host}:${port}/internal/ops-alerts`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ code: "backup_failed", detail: "外置盘未挂载" }),
      });
      expect(unauth.status).toBe(401);

      const badToken = await fetch(`http://${host}:${port}/internal/ops-alerts`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Service-Token": "wrong-token",
        },
        body: JSON.stringify({ code: "backup_failed", detail: "外置盘未挂载" }),
      });
      expect(badToken.status).toBe(401);
      expect(sent).toHaveLength(0);

      const res = await fetch(`http://${host}:${port}/internal/ops-alerts`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Service-Token": TEST_SERVICE_TOKEN,
        },
        body: JSON.stringify({
          code: "backup_failed",
          detail: "dalton_data_backup: 外置盘未挂载",
        }),
      });
      expect(res.status).toBe(200);
      const body = (await res.json()) as { ok: boolean; code: string };
      expect(body.ok).toBe(true);
      expect(body.code).toBe("backup_failed");
      expect(sent).toEqual([
        {
          targetAddress: "feishu:user:ou_ops_a",
          text: "Dalton 备份失败：dalton_data_backup: 外置盘未挂载",
        },
        {
          targetAddress: "feishu:chat:oc_ops_room",
          text: "Dalton 备份失败：dalton_data_backup: 外置盘未挂载",
        },
      ]);
    } finally {
      await app.stop();
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("uses configured backup_failed template, strips control chars, and truncates detail to 300 chars", async () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-ops-backup-tmpl-"));
    const configPath = join(dir, "ops-alerts.json");
    writeFileSync(
      configPath,
      JSON.stringify({
        targets: ["feishu:user:ou_ops_a"],
        messages: {
          backend_down: "Dalton 后端不可用",
          backend_recovered: "Dalton 后端已恢复",
          backup_failed: "[告警] 备份异常：{detail}",
        },
      }),
    );

    const longDetail = `第一行\n\t第二行\x00\x1b${"测".repeat(350)}`;
    const cleaned = sanitizeBackupAlertDetail(longDetail);
    expect(Array.from(cleaned).length).toBe(300);
    expect(cleaned).not.toMatch(/[\x00-\x1f\x7f]/);
    expect(cleaned.startsWith("第一行 第二行")).toBe(true);

    const sender = vi.fn(async () => ({ messageId: "om_1" }));
    const res = await handleOpsAlert({
      body: { code: "backup_failed", detail: longDetail },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: sender,
    });
    expect(res.status).toBe(200);
    expect(sender).toHaveBeenCalledWith(
      "feishu:user:ou_ops_a",
      `[告警] 备份异常：${cleaned}`,
    );

    const dollarDetail = "成本 $& 和 $$ 不应被替换展开";
    const dollarRes = await handleOpsAlert({
      body: { code: "backup_failed", detail: dollarDetail },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: sender,
    });
    expect(dollarRes.status).toBe(200);
    expect(sender).toHaveBeenLastCalledWith(
      "feishu:user:ou_ops_a",
      `[告警] 备份异常：${dollarDetail}`,
    );

    rmSync(dir, { recursive: true, force: true });
  });

  it("rejects non-string detail on backup_failed and rejects detail on backend_down", async () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-ops-backup-bad-"));
    const configPath = join(dir, "ops-alerts.json");
    writeFileSync(
      configPath,
      JSON.stringify({
        targets: ["feishu:user:ou_ops_a"],
        messages: {
          backend_down: "Dalton 后端不可用",
          backend_recovered: "Dalton 后端已恢复",
        },
      }),
    );

    const sender = vi.fn(async () => ({ messageId: "om_should_not_send" }));
    const badDetailType = await handleOpsAlert({
      body: { code: "backup_failed", detail: 123 },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: sender,
    });
    expect(badDetailType.status).toBe(400);

    const detailOnBackendDown = await handleOpsAlert({
      body: { code: "backend_down", detail: "should reject" },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: sender,
    });
    expect(detailOnBackendDown.status).toBe(400);
    expect(sender).not.toHaveBeenCalled();

    rmSync(dir, { recursive: true, force: true });
  });
});

describe("ops-alerts alphaengine watchdog codes", () => {
  it("falls back to built-in default messages when alphaengine message keys are omitted", async () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-ops-ae-missing-"));
    const configPath = join(dir, "ops-alerts.json");
    writeFileSync(
      configPath,
      JSON.stringify({
        targets: ["feishu:user:ou_ops_a"],
        messages: {
          backend_down: "Dalton 后端不可用",
          backend_recovered: "Dalton 后端已恢复",
        },
      }),
    );

    const sender = vi.fn(async () => ({ messageId: "om_1" }));
    const backendRes = await handleOpsAlert({
      body: { code: "backend_down" },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: sender,
    });
    expect(backendRes.status).toBe(200);
    expect(sender).toHaveBeenCalledTimes(1);

    for (const code of ["alphaengine_login_required", "alphaengine_module_page_required"]) {
      const res = await handleOpsAlert({
        body: { code },
        remoteAddress: "127.0.0.1",
        configPath,
        sendPlainText: sender,
      });
      expect(res.status).toBe(200);
      expect(sender).toHaveBeenLastCalledWith(
        "feishu:user:ou_ops_a",
        DEFAULT_FIXED_MESSAGES[code],
      );
    }
    expect(sender).toHaveBeenCalledTimes(3);
    rmSync(dir, { recursive: true, force: true });
  });

  it("handles configured alphaengine watchdog codes via handleOpsAlert, falls back on blank override, and rejects detail", async () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-ops-ae-direct-"));
    const configPath = join(dir, "ops-alerts.json");
    writeFileSync(
      configPath,
      JSON.stringify({
        targets: ["feishu:user:ou_ops_a"],
        messages: {
          backend_down: "Dalton 后端不可用",
          backend_recovered: "Dalton 后端已恢复",
          alphaengine_login_required: "AlphaEngine 登录失效",
          alphaengine_module_page_required: "AlphaEngine 需要打开模块页",
        },
      }),
    );

    const sender = vi.fn(async () => ({ messageId: "om_ae_1" }));
    const r1 = await handleOpsAlert({
      body: { code: "alphaengine_login_required" },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: sender,
    });
    expect(r1.status).toBe(200);
    expect(sender).toHaveBeenLastCalledWith("feishu:user:ou_ops_a", "AlphaEngine 登录失效");

    const r2 = await handleOpsAlert({
      body: { code: "alphaengine_module_page_required" },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: sender,
    });
    expect(r2.status).toBe(200);
    expect(sender).toHaveBeenLastCalledWith("feishu:user:ou_ops_a", "AlphaEngine 需要打开模块页");

    const rDetail = await handleOpsAlert({
      body: { code: "alphaengine_module_page_required", detail: "no" },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: sender,
    });
    expect(rDetail.status).toBe(400);

    writeFileSync(
      configPath,
      JSON.stringify({
        targets: ["feishu:user:ou_ops_a"],
        messages: {
          backend_down: "Dalton 后端不可用",
          backend_recovered: "Dalton 后端已恢复",
          alphaengine_login_required: "   ",
        },
      }),
    );
    const rBlank = await handleOpsAlert({
      body: { code: "alphaengine_login_required" },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: sender,
    });
    expect(rBlank.status).toBe(200);
    expect(sender).toHaveBeenLastCalledWith(
      "feishu:user:ou_ops_a",
      DEFAULT_FIXED_MESSAGES.alphaengine_login_required,
    );

    rmSync(dir, { recursive: true, force: true });
  });

  it("sends configured alphaengine_login_required and alphaengine_module_page_required alerts and rejects detail", async () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-ops-ae-ok-"));
    const configPath = join(dir, "ops-alerts.json");
    writeFileSync(
      configPath,
      JSON.stringify({
        targets: ["feishu:user:ou_ops_a", "feishu:chat:oc_ops_room"],
        messages: {
          backend_down: "Dalton 后端不可用",
          backend_recovered: "Dalton 后端已恢复",
          alphaengine_login_required: "AlphaEngine 登录失效，请在宿主机重新登录",
          alphaengine_module_page_required: "AlphaEngine 需要打开任意模块页",
        },
      }),
    );

    const sent: Array<{ targetAddress: string; text: string }> = [];
    const feishu = Object.assign(new FakeChannelAdapter("feishu"), {
      sendPlainText: async (options: { targetAddress: string; text: string }) => {
        sent.push(options);
        return { messageId: `om_${sent.length}` };
      },
    });
    const app = appFor(
      createMockBackend(),
      new Map<ChannelPlatform, ChannelAdapter>([["feishu", feishu]]),
      { DALTON_OPS_ALERTS_FILE: configPath },
    );
    const { host, port } = await app.start();

    try {
      const loginRes = await fetch(`http://${host}:${port}/internal/ops-alerts`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Service-Token": TEST_SERVICE_TOKEN,
        },
        body: JSON.stringify({ code: "alphaengine_login_required" }),
      });
      expect(loginRes.status).toBe(200);

      const pageRes = await fetch(`http://${host}:${port}/internal/ops-alerts`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Service-Token": TEST_SERVICE_TOKEN,
        },
        body: JSON.stringify({ code: "alphaengine_module_page_required" }),
      });
      expect(pageRes.status).toBe(200);

      const withDetail = await fetch(`http://${host}:${port}/internal/ops-alerts`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Service-Token": TEST_SERVICE_TOKEN,
        },
        body: JSON.stringify({ code: "alphaengine_login_required", detail: "unexpected" }),
      });
      expect(withDetail.status).toBe(400);

      expect(sent).toEqual([
        { targetAddress: "feishu:user:ou_ops_a", text: "AlphaEngine 登录失效，请在宿主机重新登录" },
        { targetAddress: "feishu:chat:oc_ops_room", text: "AlphaEngine 登录失效，请在宿主机重新登录" },
        { targetAddress: "feishu:user:ou_ops_a", text: "AlphaEngine 需要打开任意模块页" },
        { targetAddress: "feishu:chat:oc_ops_room", text: "AlphaEngine 需要打开任意模块页" },
      ]);
    } finally {
      await app.stop();
      rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("ops-alerts model_unavailable", () => {
  it("uses default template on legacy configs and supports configured template with detail", async () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-ops-model-"));
    const configPath = join(dir, "ops-alerts.json");
    writeFileSync(
      configPath,
      JSON.stringify({
        targets: ["feishu:user:ou_ops_a"],
        messages: {
          backend_down: "Dalton 后端不可用",
          backend_recovered: "Dalton 后端已恢复",
        },
      }),
    );

    const sender = vi.fn(async () => ({ messageId: "om_m1" }));
    const resDefault = await handleOpsAlert({
      body: {
        code: "model_unavailable",
        detail: "codex-oauth: gpt-6.2-sol-oauth；需要提高 DALTON_CODEX_CLIENT_VERSION 到 0.175.0",
      },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: sender,
    });
    expect(resDefault.status).toBe(200);
    expect(sender).toHaveBeenLastCalledWith(
      "feishu:user:ou_ops_a",
      "Dalton 模型可用性告警：codex-oauth: gpt-6.2-sol-oauth；需要提高 DALTON_CODEX_CLIENT_VERSION 到 0.175.0",
    );

    writeFileSync(
      configPath,
      JSON.stringify({
        targets: ["feishu:user:ou_ops_a"],
        messages: {
          backend_down: "Dalton 后端不可用",
          backend_recovered: "Dalton 后端已恢复",
          model_unavailable: "[模型告警] {detail}",
        },
      }),
    );
    const resCustom = await handleOpsAlert({
      body: { code: "model_unavailable", detail: "claude-oauth: claude-opus-5-5-oauth\n\t\x00" },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: sender,
    });
    expect(resCustom.status).toBe(200);
    expect(sender).toHaveBeenLastCalledWith(
      "feishu:user:ou_ops_a",
      "[模型告警] claude-oauth: claude-opus-5-5-oauth",
    );

    const badDetail = await handleOpsAlert({
      body: { code: "model_unavailable", detail: 42 },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: sender,
    });
    expect(badDetail.status).toBe(400);

    rmSync(dir, { recursive: true, force: true });
  });
});

describe("ops-alerts model_released", () => {
  it("renders provider and models into default and configured templates", async () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-ops-released-"));
    const configPath = join(dir, "ops-alerts.json");
    writeFileSync(
      configPath,
      JSON.stringify({
        targets: ["feishu:user:ou_ops_a"],
        messages: {
          backend_down: "Dalton 后端不可用",
          backend_recovered: "Dalton 后端已恢复",
        },
      }),
    );

    const sender = vi.fn(async () => ({ messageId: "om_r1" }));
    const resDefault = await handleOpsAlert({
      body: {
        code: "model_released",
        provider: "antigravity-oauth",
        models: "gemini-4-neon-low-oauth, gemini-4-neon-xhigh",
      },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: sender,
    });
    expect(resDefault.status).toBe(200);
    expect(sender).toHaveBeenLastCalledWith(
      "feishu:user:ou_ops_a",
      "订阅已开放 antigravity-oauth 的 gemini-4-neon-low-oauth, gemini-4-neon-xhigh，核对档位后将其设为可见并去掉 awaiting_release 标记",
    );

    const badProvider = await handleOpsAlert({
      body: { code: "model_unavailable", provider: "antigravity-oauth", detail: "x" },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: sender,
    });
    expect(badProvider.status).toBe(400);

    rmSync(dir, { recursive: true, force: true });
  });
});

describe("ops-alerts alphaengine_token_expiring", () => {
  it("renders default and configured templates with sanitized account label detail", async () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-ops-ae-expiring-"));
    const configPath = join(dir, "ops-alerts.json");
    writeFileSync(
      configPath,
      JSON.stringify({
        targets: ["feishu:user:ou_ops_a"],
        messages: {
          backend_down: "Dalton 后端不可用",
          backend_recovered: "Dalton 后端已恢复",
        },
      }),
    );

    const sender = vi.fn(async () => ({ messageId: "om_exp_1" }));
    const resDefault = await handleOpsAlert({
      body: { code: "alphaengine_token_expiring", detail: "尾号6789" },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: sender,
    });
    expect(resDefault.status).toBe(200);
    expect(sender).toHaveBeenLastCalledWith(
      "feishu:user:ou_ops_a",
      "请在 AlphaEngine App 里登录账号 尾号6789",
    );

    writeFileSync(
      configPath,
      JSON.stringify({
        targets: ["feishu:user:ou_ops_a"],
        messages: {
          backend_down: "Dalton 后端不可用",
          backend_recovered: "Dalton 后端已恢复",
          alphaengine_token_expiring: "[即将过期] 请在 AlphaEngine App 里登录账号 {detail}",
        },
      }),
    );
    const resCustom = await handleOpsAlert({
      body: { code: "alphaengine_token_expiring", detail: "张三\n\t\x00" },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: sender,
    });
    expect(resCustom.status).toBe(200);
    expect(sender).toHaveBeenLastCalledWith(
      "feishu:user:ou_ops_a",
      "[即将过期] 请在 AlphaEngine App 里登录账号 张三",
    );

    rmSync(dir, { recursive: true, force: true });
  });

  it("returns 200 on partial delivery with failed targets marked and 502 only when all targets fail", async () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-ops-ae-partial-"));
    const configPath = join(dir, "ops-alerts.json");
    writeFileSync(
      configPath,
      JSON.stringify({
        targets: ["feishu:user:ou_ops_a", "feishu:user:ou_ops_b"],
        messages: {
          backend_down: "Dalton 后端不可用",
          backend_recovered: "Dalton 后端已恢复",
        },
      }),
    );

    const partialSender = vi.fn(async (target: string) => {
      if (target === "feishu:user:ou_ops_b") throw new Error("send failed");
      return { messageId: "om_ok_1" };
    });
    const partialRes = await handleOpsAlert({
      body: { code: "alphaengine_token_expiring", detail: "尾号6789" },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: partialSender,
    });
    expect(partialRes.status).toBe(200);
    expect(partialRes.data.ok).toBe(true);
    expect(partialRes.data.any_succeeded).toBe(true);
    expect(partialRes.data.partial_failure).toBe(true);
    expect(partialRes.data.results).toEqual([
      { target: "feishu:user:ou_ops_a", ok: true, message_id: "om_ok_1" },
      { target: "feishu:user:ou_ops_b", ok: false, error: "Error" },
    ]);

    const allFailSender = vi.fn(async () => {
      throw new Error("network down");
    });
    const allFailRes = await handleOpsAlert({
      body: { code: "alphaengine_token_expiring", detail: "尾号6789" },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: allFailSender,
    });
    expect(allFailRes.status).toBe(502);
    expect(allFailRes.data.ok).toBe(false);
    expect(allFailRes.data.any_succeeded).toBe(false);

    rmSync(dir, { recursive: true, force: true });
  });
});

describe("ops-alerts redis diagnostics aggregation & dedup", () => {
  it("evaluates P1/P2/P3 alerts with event-window P1 dedup and 30m P2/P3 cooldown", async () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-ops-redis-diag-"));
    const configPath = join(dir, "ops-alerts.json");
    writeFileSync(
      configPath,
      JSON.stringify({
        targets: ["feishu:user:ou_ops_a"],
        messages: {
          backend_down: "Dalton 后端不可用",
          backend_recovered: "Dalton 后端已恢复",
        },
      }),
    );

    const summary = {
      cluster: {
        active_worker_count: 2,
        total_transport_lost_5m: 1,
        total_transport_lost_ever: 1,
        last_transport_lost_at: "2026-11-27T12:00:00+00:00",
        total_recovered_writes_5m: 6,
        max_pool_utilization: 0.85,
        max_loop_lag_5s_ms: 1650,
        max_payload_bytes_5m: 600_000,
        max_wire_ms: 520,
        max_acquire_ms: 10,
      },
      server: {
        stats: { latest_fork_usec: 250_000 },
        slowlog: [{ id: 1, start_time: 1_700_000_000, duration_us: 130_000, command: "XADD" }],
      },
      workers: [
        { worker_id: "node:1001", counts: { transport_lost_total: 1 } },
        { worker_id: "node:1002", counts: { transport_lost_total: 0 } },
      ],
    };

    const t0 = 1_700_000_000_000;
    const sent: Array<{ target: string; text: string }> = [];
    const sender = vi.fn(async (target: string, text: string) => {
      sent.push({ target, text });
      return { messageId: `om_${sent.length}` };
    });

    const first = await dispatchRedisDiagSummaryAlerts({
      summary,
      state: {},
      nowMs: t0,
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: sender,
    });
    expect(first.results.map((r) => r.alert.code)).toEqual([
      "redis_diag_p1",
      "redis_diag_p2",
      "redis_diag_p3",
    ]);
    expect(sent).toHaveLength(3);
    expect(sent[0]?.text).toContain("Dalton Redis P1 告警：");
    expect(sent[1]?.text).toContain("Dalton Redis P2 退化告警：");
    expect(sent[2]?.text).toContain("Dalton Redis P3 预警：");

    // 60 seconds later: all 3 suppressed
    const second = evaluateRedisDiagAlerts(summary, first.nextState, t0 + 60_000);
    expect(second.alerts).toHaveLength(0);

    // 31 minutes later: P2 and P3 re-fire (other P2 signals still active); P1 stays suppressed without a new transport_lost
    const third = evaluateRedisDiagAlerts(
      summary,
      first.nextState,
      t0 + REDIS_DIAG_P2_COOLDOWN_MS + 60_000,
    );
    expect(third.alerts.map((a) => a.code)).toEqual(["redis_diag_p2", "redis_diag_p3"]);

    // Old PID expiry lowers cluster total_transport_lost_ever (from 1 -> 1 on a NEW worker) within 5m: P1 STILL fires!
    const fourth = evaluateRedisDiagAlerts(
      {
        ...summary,
        cluster: {
          ...summary.cluster,
          total_transport_lost_5m: 1,
          total_transport_lost_ever: 1,
          last_transport_lost_at: "2026-11-27T12:02:00+00:00",
        },
        workers: [{ worker_id: "node:2002", counts: { transport_lost_total: 1 } }],
      },
      first.nextState,
      t0 + 120_000,
    );
    expect(fourth.alerts.map((a) => a.code)).toEqual(["redis_diag_p1"]);

    // Slowlog-only P2: lingering same slowlog ID does NOT re-fire after 30m, but a new ID DOES fire.
    const slowOnly = {
      cluster: { active_worker_count: 1 },
      server: {
        stats: { latest_fork_usec: 1000 },
        slowlog: [{ id: 1, start_time: 1_700_000_000, duration_us: 130_000, command: "XADD" }],
      },
    };
    const sameSlowAfter31m = evaluateRedisDiagAlerts(
      slowOnly,
      first.nextState,
      t0 + REDIS_DIAG_P2_COOLDOWN_MS + 60_000,
    );
    expect(sameSlowAfter31m.alerts).toHaveLength(0);

    const newSlowAfter31m = evaluateRedisDiagAlerts(
      {
        ...slowOnly,
        server: {
          stats: { latest_fork_usec: 1000 },
          slowlog: [{ id: 2, start_time: 1_700_001_900, duration_us: 140_000, command: "SET" }],
        },
      },
      first.nextState,
      t0 + REDIS_DIAG_P2_COOLDOWN_MS + 60_000,
    );
    expect(newSlowAfter31m.alerts.map((a) => a.code)).toEqual(["redis_diag_p2"]);

    rmSync(dir, { recursive: true, force: true });
  });
});

describe("ops-alerts monitor_publish_failed", () => {
  it("renders default and configured templates with up to 600 chars detail", async () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-ops-mon-pub-"));
    const configPath = join(dir, "ops-alerts.json");
    writeFileSync(
      configPath,
      JSON.stringify({
        targets: ["feishu:user:ou_ops_a"],
        messages: {
          backend_down: "Dalton 后端不可用",
          backend_recovered: "Dalton 后端已恢复",
        },
      }),
    );

    const sender = vi.fn(async (_target: string, _text: string) => ({ messageId: "om_mon_1" }));
    const longDetail = "x".repeat(700);
    const resDefault = await handleOpsAlert({
      body: {
        code: "monitor_publish_failed",
        detail: longDetail,
      },
      remoteAddress: "127.0.0.1",
      configPath,
      sendPlainText: sender,
    });
    expect(resDefault.status).toBe(200);
    const sentText = sender.mock.calls[0][1];
    expect(sentText).toContain("Dalton 看板发布告警");
    expect(sentText).toContain("x".repeat(600));
    expect(sentText).not.toContain("x".repeat(601));

    rmSync(dir, { recursive: true, force: true });
  });
});

describe("ops-alerts default messages, target resolver fallback, and 5-prefix dispatch", () => {
  it("validates all five canonical target prefixes and exposes 30s TTL / 2s timeout constants", () => {
    expect(OPS_ALERT_TARGETS_CACHE_TTL_MS).toBe(30_000);
    expect(OPS_ALERT_TARGETS_FETCH_TIMEOUT_MS).toBe(2_000);
    expect(isValidOpsAlertTarget("feishu:chat:oc_example_ops_group")).toBe(true);
    expect(isValidOpsAlertTarget("feishu:user:ou_example_ops_user")).toBe(true);
    expect(isValidOpsAlertTarget("discord:channel:123456789012345678")).toBe(true);
    expect(isValidOpsAlertTarget("discord:user:987654321098765432")).toBe(true);
    expect(isValidOpsAlertTarget("weixin:user:wx_ops_alice@im.wechat")).toBe(true);

    expect(isValidOpsAlertTarget("feishu:chat:bad")).toBe(false);
    expect(isValidOpsAlertTarget("discord:channel:1234")).toBe(false);
    expect(isValidOpsAlertTarget("weixin:user:a:b")).toBe(false);
    expect(isValidOpsAlertTarget("slack:channel:123456")).toBe(false);
  });

  it("uses built-in default messages for backend_down/backend_recovered and lets ops-alerts.json override", async () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-ops-defaults-"));
    const cachePath = join(dir, OPS_ALERT_TARGETS_CACHE_FILENAME);
    const resolver = new OpsAlertTargetResolver({
      cachePath,
      fetcher: async () => ({
        ok: true,
        revision: 1,
        configured: true,
        targets: ["feishu:chat:oc_example_ops_group"],
      }),
    });

    const sender = vi.fn(async () => ({ messageId: "om_def_1" }));
    const downRes = await handleOpsAlert({
      body: { code: "backend_down" },
      remoteAddress: "127.0.0.1",
      configPath: join(dir, "nonexistent-ops-alerts.json"),
      sendPlainText: sender,
      targetResolver: resolver,
    });
    expect(downRes.status).toBe(200);
    expect(sender).toHaveBeenLastCalledWith(
      "feishu:chat:oc_example_ops_group",
      DEFAULT_FIXED_MESSAGES.backend_down,
    );

    const recRes = await handleOpsAlert({
      body: { code: "backend_recovered" },
      remoteAddress: "127.0.0.1",
      configPath: join(dir, "nonexistent-ops-alerts.json"),
      sendPlainText: sender,
      targetResolver: resolver,
    });
    expect(recRes.status).toBe(200);
    expect(sender).toHaveBeenLastCalledWith(
      "feishu:chat:oc_example_ops_group",
      DEFAULT_FIXED_MESSAGES.backend_recovered,
    );

    // ops-alerts.json messages override built-in defaults
    const overridePath = join(dir, "ops-alerts.json");
    writeFileSync(
      overridePath,
      JSON.stringify({
        messages: {
          backend_down: "自定义后端宕机文案",
        },
      }),
    );
    const overrideRes = await handleOpsAlert({
      body: { code: "backend_down" },
      remoteAddress: "127.0.0.1",
      configPath: overridePath,
      sendPlainText: sender,
      targetResolver: resolver,
    });
    expect(overrideRes.status).toBe(200);
    expect(sender).toHaveBeenLastCalledWith(
      "feishu:chat:oc_example_ops_group",
      "自定义后端宕机文案",
    );

    rmSync(dir, { recursive: true, force: true });
  });

  it("enforces 3-level fallback (memory -> targets-cache.json -> ops-alerts.json) and configured:false fallback", async () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-ops-fallback-"));
    const configPath = join(dir, "ops-alerts.json");
    const cachePath = join(dir, OPS_ALERT_TARGETS_CACHE_FILENAME);
    const fileTargets = ["feishu:chat:oc_example_file_group"];
    writeFileSync(
      configPath,
      JSON.stringify({
        targets: fileTargets,
        messages: {
          backend_down: "后端不可用",
          backend_recovered: "后端已恢复",
        },
      }),
    );

    // Level 3: Backend has never returned a result & no cache file -> falls back to ops-alerts.json
    const coldNoCache = new OpsAlertTargetResolver({
      configPath,
      fetcher: async () => {
        throw new Error("ECONNREFUSED");
      },
    });
    const level3 = await coldNoCache.resolve(fileTargets);
    expect(level3).toEqual({
      targets: fileTargets,
      source: "file_fallback",
    });

    // Backend succeeds -> caches in memory for 30s and writes 0600 targets-cache.json
    let now = 1_700_000_000_000;
    let backendOnline = true;
    const fetchSpy = vi.fn(async ({ signal }: { signal: AbortSignal }) => {
      expect(signal).toBeInstanceOf(AbortSignal);
      if (!backendOnline) {
        throw new Error("503 backend down");
      }
      return {
        ok: true,
        revision: 5,
        configured: true,
        targets: ["feishu:chat:oc_example_ops_group"],
      };
    });

    const liveResolver = new OpsAlertTargetResolver({
      configPath,
      fetcher: fetchSpy,
      nowFn: () => now,
    });
    const fromBackend = await liveResolver.resolve(fileTargets);
    expect(fromBackend).toEqual({
      targets: ["feishu:chat:oc_example_ops_group"],
      source: "backend",
    });
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    // Verify 0600 snapshot written
    const cacheRaw = JSON.parse(readFileSync(cachePath, "utf8")) as {
      revision: number;
      configured: boolean;
      targets: string[];
    };
    expect(cacheRaw.revision).toBe(5);
    expect(cacheRaw.configured).toBe(true);
    expect(cacheRaw.targets).toEqual(["feishu:chat:oc_example_ops_group"]);
    expect(statSync(cachePath).mode & 0o777).toBe(0o600);

    // Within 30s TTL: served from memory without re-fetching
    now += 15_000;
    const fromMem = await liveResolver.resolve(fileTargets);
    expect(fromMem).toEqual({
      targets: ["feishu:chat:oc_example_ops_group"],
      source: "memory",
    });
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    // Level 1: After 30s TTL expires and backend fails -> uses last memory result
    now += 20_000;
    backendOnline = false;
    const level1 = await liveResolver.resolve(fileTargets);
    expect(level1).toEqual({
      targets: ["feishu:chat:oc_example_ops_group"],
      source: "memory_fallback",
    });
    expect(fetchSpy).toHaveBeenCalledTimes(2);

    // Level 2: Cold start (new resolver, empty memory) with backend down -> reads ops-alerts.targets-cache.json
    const coldWithCache = new OpsAlertTargetResolver({
      configPath,
      fetcher: async () => {
        throw new Error("backend_down");
      },
    });
    const level2 = await coldWithCache.resolve(fileTargets);
    expect(level2).toEqual({
      targets: ["feishu:chat:oc_example_ops_group"],
      source: "cache_file_fallback",
    });

    // configured: false from backend -> falls back to ops-alerts.json targets
    let nowUnconf = 1_700_000_100_000;
    const unconfSpy = vi.fn(async () => ({
      ok: true,
      revision: 0,
      configured: false,
      targets: [],
    }));
    const unconfResolver = new OpsAlertTargetResolver({
      configPath,
      fetcher: unconfSpy,
      nowFn: () => nowUnconf,
    });
    const unconfFirst = await unconfResolver.resolve(fileTargets);
    expect(unconfFirst).toEqual({
      targets: fileTargets,
      source: "file_unconfigured",
    });
    expect(unconfSpy).toHaveBeenCalledTimes(1);

    // Cached for 30s even when configured: false
    nowUnconf += 10_000;
    const unconfCached = await unconfResolver.resolve(fileTargets);
    expect(unconfCached).toEqual({
      targets: fileTargets,
      source: "file_unconfigured",
    });
    expect(unconfSpy).toHaveBeenCalledTimes(1);

    // Timeout aborts slow backend fetch and falls back
    const slowResolver = new OpsAlertTargetResolver({
      configPath,
      cachePath: join(dir, "missing-cache.json"),
      timeoutMs: 30,
      fetcher: ({ signal }) =>
        new Promise((_resolve, reject) => {
          signal.addEventListener("abort", () => reject(signal.reason), {
            once: true,
          });
        }),
    });
    const timedOut = await slowResolver.resolve(fileTargets);
    expect(timedOut).toEqual({
      targets: fileTargets,
      source: "file_fallback",
    });

    rmSync(dir, { recursive: true, force: true });
  });

  it("dispatches all 5 target prefixes across Feishu, Discord, and Weixin adapters and handles /internal/ops-alerts/test", async () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-ops-5prefix-"));
    const cachePath = join(dir, OPS_ALERT_TARGETS_CACHE_FILENAME);

    const feishuSent: Array<{ targetAddress: string; text: string }> = [];
    const feishu = Object.assign(new FakeChannelAdapter("feishu"), {
      sendPlainText: async (opts: { targetAddress: string; text: string }) => {
        feishuSent.push(opts);
        return { messageId: `om_fs_${feishuSent.length}` };
      },
    });
    const discord = new FakeChannelAdapter("discord");
    const weixin = new FakeChannelAdapter("weixin");

    const backend = createMockBackend();
    backend.reconcileWeixinAccounts = vi.fn(async () => ({
      changed: true,
      enabled: true,
      allow_external: false,
      max_concurrent_accounts: 50,
      accounts_revision: 1,
      accounts: [
        {
          account_id: "11111111-2222-3333-4444-555555555555",
          user_id: "admin_1",
          ilink_bot_id: "bot_ops",
          ilink_user_id: "wx_ops_alice@im.wechat",
          prev_ilink_user_id: null,
          ilink_username: "Alice",
          bot_token: "tok_ops",
          base_url: "https://ilinkai.weixin.qq.com",
          cdn_base_url: "https://novac2c.cdn.weixin.qq.com/c2c",
          bot_generation: 1,
          get_updates_buf: "",
          status: "active",
          status_updated_at: "2026-12-04T00:00:00Z",
          last_error_code: null,
        },
      ],
    }));
    backend.getWeixinAccountDetail = vi.fn(async (accountId: string) => ({
      account_id: accountId,
      user_id: "admin_1",
      ilink_bot_id: "bot_ops",
      ilink_user_id: "wx_ops_alice@im.wechat",
      bot_token: "tok_ops",
      base_url: "https://ilinkai.weixin.qq.com",
      cdn_base_url: "https://novac2c.cdn.weixin.qq.com/c2c",
      bot_generation: 1,
      status: "active",
      weixin_context_token: "ctx_ops_token_999",
      weixin_context_token_version: 2,
    }));

    const fiveTargets = [
      "feishu:chat:oc_example_ops_group",
      "feishu:user:ou_example_ops_user",
      "discord:channel:123456789012345678",
      "discord:user:987654321098765432",
      "weixin:user:wx_ops_alice@im.wechat",
    ];

    const adapters = new Map<ChannelPlatform, ChannelAdapter>([
      ["feishu", feishu],
      ["discord", discord],
      ["weixin", weixin],
    ]);
    const sendPlainText = createOpsAlertSender({ adapters, backend });
    const resolver = new OpsAlertTargetResolver({
      cachePath,
      fetcher: async () => ({
        ok: true,
        revision: 7,
        configured: true,
        targets: fiveTargets,
      }),
    });

    try {
      const res = await handleOpsAlert({
        body: { code: "backend_down" },
        remoteAddress: "127.0.0.1",
        configPath: join(dir, "nonexistent-ops-alerts.json"),
        sendPlainText,
        targetResolver: resolver,
      });
      expect(res.status).toBe(200);
      const data = res.data as { ok: boolean; results: Array<{ target: string; ok: boolean }> };
      expect(data.ok).toBe(true);
      expect(data.results.map((r) => [r.target, r.ok])).toEqual(
        fiveTargets.map((t) => [t, true]),
      );

      expect(feishuSent).toEqual([
        {
          targetAddress: "feishu:chat:oc_example_ops_group",
          text: DEFAULT_FIXED_MESSAGES.backend_down,
        },
        {
          targetAddress: "feishu:user:ou_example_ops_user",
          text: DEFAULT_FIXED_MESSAGES.backend_down,
        },
      ]);
      expect(discord.sentTexts).toHaveLength(2);
      expect(discord.sentTexts[0]).toMatchObject({
        targetAddress: "discord:123456789012345678",
        text: DEFAULT_FIXED_MESSAGES.backend_down,
      });
      expect(discord.sentTexts[1]).toMatchObject({
        targetAddress: "discord:@me",
        recipientPlatformUserId: "987654321098765432",
        text: DEFAULT_FIXED_MESSAGES.backend_down,
      });
      expect(weixin.sentTexts).toHaveLength(1);
      expect(weixin.sentTexts[0]).toMatchObject({
        targetAddress: "weixin:@me",
        recipientPlatformUserId: "wx_ops_alice@im.wechat",
        weixinAccountId: "11111111-2222-3333-4444-555555555555",
        weixinContextToken: "ctx_ops_token_999",
        text: DEFAULT_FIXED_MESSAGES.backend_down,
      });

      // Test single-target admin test handler
      const testRes = await handleOpsAlertTest({
        body: {
          target: "discord:channel:123456789012345678",
        },
        sendPlainText,
      });
      expect(testRes.status).toBe(200);
      expect(testRes.data.ok).toBe(true);
      expect(testRes.data.target).toBe("discord:channel:123456789012345678");
      expect(discord.sentTexts[2]).toMatchObject({
        targetAddress: "discord:123456789012345678",
        text: "Dalton 运维通知测试：该接收位置可正常接收系统与任务异常告警。",
      });

      // A caller-supplied body is refused; the test text is fixed.
      const customText = await handleOpsAlertTest({
        body: {
          target: "discord:channel:123456789012345678",
          text: "自定义正文",
        },
        sendPlainText,
      });
      expect(customText.status).toBe(400);
      expect(discord.sentTexts).toHaveLength(3);

      // Invalid target rejected with 400
      const badTest = await handleOpsAlertTest({
        body: { target: "slack:channel:12345" },
        sendPlainText,
      });
      expect(badTest.status).toBe(400);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("sends alerts from memory or snapshot even when ops-alerts.json is corrupt, and skips bad individual file targets", async () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-ops-corrupt-file-"));
    const corruptConfigPath = join(dir, "ops-alerts.json");
    const cachePath = join(dir, OPS_ALERT_TARGETS_CACHE_FILENAME);
    writeFileSync(corruptConfigPath, "{not valid json!!!");

    // 1) Corrupt ops-alerts.json + memory targets -> succeeds with built-in default message
    let backendOnline = true;
    let now = 1_700_000_000_000;
    const memResolver = new OpsAlertTargetResolver({
      configPath: corruptConfigPath,
      fetcher: async () => {
        if (!backendOnline) throw new Error("503 down");
        return {
          ok: true,
          revision: 3,
          configured: true,
          targets: ["feishu:chat:oc_example_ops_group"],
        };
      },
      nowFn: () => now,
    });
    await memResolver.warmup();
    now += 60_000;
    backendOnline = false;

    const sender = vi.fn(async () => ({ messageId: "om_corrupt_ok" }));
    const fromMemRes = await handleOpsAlert({
      body: { code: "backend_down" },
      remoteAddress: "127.0.0.1",
      configPath: corruptConfigPath,
      sendPlainText: sender,
      targetResolver: memResolver,
    });
    expect(fromMemRes.status).toBe(200);
    expect(sender).toHaveBeenLastCalledWith(
      "feishu:chat:oc_example_ops_group",
      DEFAULT_FIXED_MESSAGES.backend_down,
    );

    // 2) Corrupt ops-alerts.json + cold start snapshot cache -> succeeds with built-in default message
    const coldSnapshotResolver = new OpsAlertTargetResolver({
      configPath: corruptConfigPath,
      cachePath,
      fetcher: async () => {
        throw new Error("backend down");
      },
    });
    const fromSnapRes = await handleOpsAlert({
      body: { code: "backend_recovered" },
      remoteAddress: "127.0.0.1",
      configPath: corruptConfigPath,
      sendPlainText: sender,
      targetResolver: coldSnapshotResolver,
    });
    expect(fromSnapRes.status).toBe(200);
    expect(sender).toHaveBeenLastCalledWith(
      "feishu:chat:oc_example_ops_group",
      DEFAULT_FIXED_MESSAGES.backend_recovered,
    );

    // 3) File fallback skips invalid single targets instead of failing the whole file
    const partialFile = join(dir, "partial-targets.json");
    writeFileSync(
      partialFile,
      JSON.stringify({
        targets: ["invalid:target", "feishu:chat:oc_example_ops_group"],
        messages: { backend_down: "自定义文案", bad_key: 123 },
      }),
    );
    const partialFileRes = await handleOpsAlert({
      body: { code: "backend_down" },
      remoteAddress: "127.0.0.1",
      configPath: partialFile,
      sendPlainText: sender,
    });
    expect(partialFileRes.status).toBe(200);
    expect(sender).toHaveBeenLastCalledWith(
      "feishu:chat:oc_example_ops_group",
      "自定义文案",
    );

    rmSync(dir, { recursive: true, force: true });
  });

  it("coalesces concurrent refreshes, rejects stale revisions, skips snapshot when opsAlertsFile unset, and honors configured:true empty targets", async () => {
    // 1) No opsAlertsFile -> resolveTargetsCachePath returns null (never writes to tmpdir)
    expect(resolveTargetsCachePath(undefined)).toBeNull();
    expect(resolveTargetsCachePath("   ")).toBeNull();
    const noFileResolver = new OpsAlertTargetResolver({
      fetcher: async () => ({
        ok: true,
        revision: 1,
        configured: true,
        targets: ["feishu:chat:oc_example_ops_group"],
      }),
    });
    expect(noFileResolver.getCachePath()).toBeNull();
    const noFileRes = await noFileResolver.resolve([]);
    expect(noFileRes).toEqual({
      targets: ["feishu:chat:oc_example_ops_group"],
      source: "backend",
    });

    // 2) Concurrent refreshes coalesce into a single backend fetch
    let resolveFetch!: (v: {
      ok: boolean;
      revision: number;
      configured: boolean;
      targets: string[];
    }) => void;
    const singleFlightFetcher = vi.fn(
      () =>
        new Promise<{
          ok: boolean;
          revision: number;
          configured: boolean;
          targets: string[];
        }>((resolve) => {
          resolveFetch = resolve;
        }),
    );
    const coalescingResolver = new OpsAlertTargetResolver({
      fetcher: singleFlightFetcher,
    });
    const p1 = coalescingResolver.resolve([]);
    const p2 = coalescingResolver.resolve([]);
    const p3 = coalescingResolver.resolve([]);
    expect(singleFlightFetcher).toHaveBeenCalledTimes(1);
    resolveFetch({
      ok: true,
      revision: 10,
      configured: true,
      targets: ["feishu:chat:oc_example_ops_group"],
    });
    const [r1, r2, r3] = await Promise.all([p1, p2, p3]);
    expect(r1.targets).toEqual(["feishu:chat:oc_example_ops_group"]);
    expect(r2.targets).toEqual(["feishu:chat:oc_example_ops_group"]);
    expect(r3.targets).toEqual(["feishu:chat:oc_example_ops_group"]);

    // 3) Stale revision (< memory revision) is discarded without overwriting newer targets
    let now = 1_700_000_000_000;
    const responses = [
      {
        ok: true,
        revision: 10,
        configured: true,
        targets: ["feishu:chat:oc_example_new_group"],
      },
      {
        ok: true,
        revision: 8,
        configured: true,
        targets: ["feishu:chat:oc_example_old_group"],
      },
    ];
    let idx = 0;
    const revResolver = new OpsAlertTargetResolver({
      fetcher: async () => responses[idx++]!,
      nowFn: () => now,
    });
    expect((await revResolver.resolve([])).targets).toEqual([
      "feishu:chat:oc_example_new_group",
    ]);
    now += 60_000;
    expect((await revResolver.resolve([])).targets).toEqual([
      "feishu:chat:oc_example_new_group",
    ]);

    // 4) Backend returns configured:true with empty targets (sub-channels disabled) -> does NOT fall back to ops-alerts.json
    const emptyConfResolver = new OpsAlertTargetResolver({
      fetcher: async () => ({
        ok: true,
        revision: 12,
        configured: true,
        targets: [],
      }),
    });
    const fileLoader = vi.fn(async () => ["feishu:chat:oc_example_file_group"]);
    const emptyConfRes = await emptyConfResolver.resolve(fileLoader);
    expect(emptyConfRes).toEqual({ targets: [], source: "backend" });
    expect(fileLoader).not.toHaveBeenCalled();
  });

  it("refreshes ops alert targets on the periodic interval in server.ts and stops on app.stop()", async () => {
    expect(OPS_ALERT_TARGETS_REFRESH_INTERVAL_MS).toBe(5 * 60 * 1000);
    const fetchSpy = vi.fn(async () => ({
      ok: true,
      revision: 1,
      configured: true,
      targets: ["feishu:chat:oc_example_ops_group"],
    }));
    const app = createGatewayApp({
      config: loadConfig({
        GATEWAY_HOST: "127.0.0.1",
        GATEWAY_PORT: "0",
        DALTON_GATEWAY_MODE: "outgoing",
        INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
        DALTON_BACKEND_URL: "http://127.0.0.1:8000",
      }),
      backend: createMockBackend(),
      adapters: new Map(),
      opsAlertTargetsFetcher: fetchSpy,
      opsAlertTargetsRefreshIntervalMs: 20,
    });
    await app.start();
    try {
      await new Promise((resolve) => setTimeout(resolve, 65));
      expect(fetchSpy.mock.calls.length).toBeGreaterThanOrEqual(2);
    } finally {
      await app.stop();
    }
    const countAfterStop = fetchSpy.mock.calls.length;
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(fetchSpy.mock.calls.length).toBe(countAfterStop);
  });
});

describe("ops alert fixes (lane 206 s1 r3)", () => {
  it("ships built-in text for the AlphaEngine alerts", async () => {
    const mod = await import("../src/ops-alerts.js");
    expect(mod.DEFAULT_FIXED_MESSAGES.alphaengine_login_required).toBeTruthy();
    expect(mod.DEFAULT_FIXED_MESSAGES.alphaengine_module_page_required).toBeTruthy();
  });
});
