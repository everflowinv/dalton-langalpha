import {
  chmodSync,
  mkdtempSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import {
  createSubsystemLogger,
  type LoggerSink,
} from "../src/shared/logger.js";
import {
  loadFeishuCredentialsFromVault,
  loadSecureGatewayEnvFile,
  VaultBootstrapError,
} from "../src/vault-credentials.js";
import { TEST_SERVICE_TOKEN } from "./helpers.js";

describe("Gateway env-file security and legacy Vault bootstrap", () => {
  it("enforces owner-only regular file and rejects plaintext channel secrets without leaking values", () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-gw-vault-unit-"));
    try {
      const okPath = join(dir, "ok.env");
      writeFileSync(
        okPath,
        `INTERNAL_SERVICE_TOKEN=${TEST_SERVICE_TOKEN}\n`,
        { mode: 0o600 },
      );
      chmodSync(okPath, 0o600);
      expect(
        loadSecureGatewayEnvFile(okPath, {
          forbidPlaintextChannelCredentials: true,
        }),
      ).toEqual({ INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN });

      const loosePath = join(dir, "loose.env");
      writeFileSync(
        loosePath,
        `INTERNAL_SERVICE_TOKEN=${TEST_SERVICE_TOKEN}\n`,
        { mode: 0o644 },
      );
      chmodSync(loosePath, 0o644);
      expect(() => loadSecureGatewayEnvFile(loosePath)).toThrow(
        /owner-only permissions/,
      );

      const linkPath = join(dir, "link.env");
      symlinkSync(okPath, linkPath);
      expect(() => loadSecureGatewayEnvFile(linkPath)).toThrow(
        /symlinks forbidden/,
      );

      const feishuPlainPath = join(dir, "feishu-plain.env");
      const fakeFeishuSecret = "test-secret-not-real-vault-file-0001";
      writeFileSync(
        feishuPlainPath,
        `INTERNAL_SERVICE_TOKEN=${TEST_SERVICE_TOKEN}\nDALTON_FEISHU_APP_SECRET=${fakeFeishuSecret}\n`,
        { mode: 0o600 },
      );
      chmodSync(feishuPlainPath, 0o600);
      let caughtVault: unknown;
      try {
        loadSecureGatewayEnvFile(feishuPlainPath, {
          forbidPlaintextFeishuCredentials: true,
        });
      } catch (err) {
        caughtVault = err;
      }
      expect(caughtVault).toBeInstanceOf(VaultBootstrapError);
      expect((caughtVault as VaultBootstrapError).code).toBe(
        "plaintext_feishu_credentials_forbidden",
      );
      expect((caughtVault as Error).message).not.toContain(fakeFeishuSecret);

      const discordPlainPath = join(dir, "discord-plain.env");
      const fakeDiscordToken = "test-secret-not-real-discord-file-0002";
      writeFileSync(
        discordPlainPath,
        `INTERNAL_SERVICE_TOKEN=${TEST_SERVICE_TOKEN}\nDALTON_DISCORD_BOT_TOKEN=${fakeDiscordToken}\n`,
        { mode: 0o600 },
      );
      chmodSync(discordPlainPath, 0o600);
      let caughtDeploy: unknown;
      try {
        loadSecureGatewayEnvFile(discordPlainPath, {
          forbidPlaintextChannelCredentials: true,
        });
      } catch (err) {
        caughtDeploy = err;
      }
      expect(caughtDeploy).toBeInstanceOf(VaultBootstrapError);
      expect((caughtDeploy as VaultBootstrapError).code).toBe(
        "plaintext_channel_credentials_forbidden",
      );
      expect((caughtDeploy as Error).message).not.toContain(fakeDiscordToken);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("loads legacy Feishu Vault credentials via fetchImpl and redacts secret values from logs", async () => {
    const fakeSecret = "test-secret-not-real-legacy-vault-0003";
    const logs: string[] = [];
    const sink: LoggerSink = {
      info: (line) => logs.push(line),
      warn: (line) => logs.push(line),
      error: (line) => logs.push(line),
    };
    const logger = createSubsystemLogger("test/vault-creds", { sink });

    const loaded = await loadFeishuCredentialsFromVault({
      backendUrl: "http://127.0.0.1:8000",
      serviceToken: TEST_SERVICE_TOKEN,
      logger,
      fetchImpl: async () =>
        new Response(
          JSON.stringify({
            credentials: {
              DALTON_FEISHU_APP_ID: "cli_legacy_vault_1",
              DALTON_FEISHU_APP_SECRET: fakeSecret,
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
    });

    expect(loaded).toEqual({
      appId: "cli_legacy_vault_1",
      appSecret: fakeSecret,
    });
    expect(logs.join("\n")).not.toContain(fakeSecret);
    expect(logs.join("\n")).not.toContain(TEST_SERVICE_TOKEN);

    await expect(
      loadFeishuCredentialsFromVault({
        backendUrl: "http://127.0.0.1:8000",
        serviceToken: TEST_SERVICE_TOKEN,
        fetchImpl: async () => new Response("{}", { status: 401 }),
      }),
    ).rejects.toMatchObject({ code: "vault_auth_failed" });
  });
});
