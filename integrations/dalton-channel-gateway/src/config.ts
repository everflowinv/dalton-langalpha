import { MIN_SERVICE_TOKEN_LENGTH } from "./auth.js";
import {
  createSubsystemLogger,
  type SubsystemLogger,
} from "./shared/logger.js";
import {
  type LoadedDeploymentRuntimeCredentials,
  loadSecureGatewayEnvFile,
} from "./vault-credentials.js";

const DISCORD_SNOWFLAKE_RE = /^[0-9]{1,32}$/;

export type GatewayStartupMode = "incoming" | "outgoing";
export type FeishuCredentialSource = "vault" | "env" | "deployment";

export const DEFAULT_PENDING_FINALIZE_FLUSH_INTERVAL_MS = 30_000;

export interface StatusFeedbackConfig {
  /** Global master switch (`DALTON_STATUS_FEEDBACK_ENABLED`, default `true`). */
  enabled: boolean;
  /** Per-platform switches (`DALTON_<PLATFORM>_STATUS_FEEDBACK_ENABLED`, each default `true`). */
  platforms: {
    feishu: boolean;
    discord: boolean;
    weixin: boolean;
  };
}

export interface GatewayConfig {
  /** Strictly `127.0.0.1` (§0.2, §5.1). */
  host: "127.0.0.1";
  /** Default `8962` (§0.2, §5.1). */
  port: number;
  /** Startup mode: `"incoming"` (default) or `"outgoing"` (notification-only, no inbound listeners/Weixin/startup recovery). */
  mode?: GatewayStartupMode;
  /** Explicit credential source: `"deployment"` (backend runtime-credentials), `"vault"` (legacy startup fetch), or `"env"` (default). */
  feishuCredentialSource?: FeishuCredentialSource;
  /** Shared `INTERNAL_SERVICE_TOKEN` (length >= 32, §1.1). */
  serviceToken: string;
  /** Dedicated Bearer token for `POST /mcp/discord-history` (empty when disabled; length >= 32 and != serviceToken when set). */
  discordHistoryMcpToken?: string;
  /** Whitelisted Discord channel snowflake IDs for `POST /mcp/discord-history` (`DALTON_DISCORD_HISTORY_CHANNELS`). */
  discordHistoryChannels?: ReadonlySet<string>;
  /** Backend base URL, e.g. `http://127.0.0.1:8000`. */
  backendUrl: string;
  /** Frontend web base URL for settings/interrupt links, e.g. `https://app.ginlix.ai` or `http://localhost:5173`. */
  webBaseUrl: string;
  /**
   * Host file for loopback ops alerts (`DALTON_OPS_ALERTS_FILE`).
   * Read from the merged process and env-file configuration. Empty when unset.
   */
  opsAlertsFile?: string;
  /** Whether colleague workspace dispatch is enabled (`DALTON_COLLEAGUE_DISPATCH_ENABLED`). */
  colleagueDispatchEnabled: boolean;
  /**
   * Interval in milliseconds for periodically flushing pending automation run finalizations
   * (`DALTON_PENDING_FINALIZE_FLUSH_INTERVAL_MS`, default `30000`; `0` disables the periodic timer).
   */
  pendingFinalizeFlushIntervalMs?: number;
  /**
   * Processing status feedback switches (global + per-platform, all default `true`).
   * Identical defaults for Everflow and standalone core installs; active handles live
   * strictly in gateway process memory (indicators left behind across a restart are not cleaned up).
   */
  statusFeedback?: StatusFeedbackConfig;
  /** Enabled channel platforms. */
  channels: {
    feishu: {
      enabled: boolean;
      appId: string;
      appSecret: string;
    };
    discord: {
      enabled: boolean;
      botToken: string;
      applicationId: string;
    };
    weixin: {
      enabled: boolean;
      apiBaseUrl: string;
      cdnBaseUrl?: string;
    };
  };
}

function parseBool(value: string | undefined, defaultValue = false): boolean {
  if (value === undefined) return defaultValue;
  const normalized = value.trim().toLowerCase();
  return normalized === "1" || normalized === "true" || normalized === "yes" || normalized === "on";
}

export function loadConfig(
  env: NodeJS.ProcessEnv = process.env,
  logger?: SubsystemLogger,
): GatewayConfig & {
  mode: GatewayStartupMode;
  feishuCredentialSource: FeishuCredentialSource;
  statusFeedback: StatusFeedbackConfig;
  discordHistoryMcpToken: string;
  discordHistoryChannels: ReadonlySet<string>;
} {
  const explicitCredSourceRaw = (env.DALTON_FEISHU_CREDENTIAL_SOURCE ?? "")
    .trim()
    .toLowerCase();
  if (
    explicitCredSourceRaw !== "" &&
    explicitCredSourceRaw !== "vault" &&
    explicitCredSourceRaw !== "env" &&
    explicitCredSourceRaw !== "deployment"
  ) {
    throw new Error(
      `Invalid DALTON_FEISHU_CREDENTIAL_SOURCE "${explicitCredSourceRaw}". Expected "vault", "env", or "deployment".`,
    );
  }

  const envFilePath = (env.DALTON_CHANNEL_GATEWAY_ENV_FILE ?? "").trim();
  const fileValues = envFilePath
    ? loadSecureGatewayEnvFile(envFilePath, {
        forbidPlaintextFeishuCredentials: explicitCredSourceRaw === "vault",
        forbidPlaintextChannelCredentials:
          explicitCredSourceRaw === "deployment",
      })
    : {};

  const mergedEnv: NodeJS.ProcessEnv = { ...fileValues, ...env };

  const mergedCredSourceRaw = (mergedEnv.DALTON_FEISHU_CREDENTIAL_SOURCE ?? "")
    .trim()
    .toLowerCase();
  if (
    mergedCredSourceRaw !== "" &&
    mergedCredSourceRaw !== "vault" &&
    mergedCredSourceRaw !== "env" &&
    mergedCredSourceRaw !== "deployment"
  ) {
    throw new Error(
      `Invalid DALTON_FEISHU_CREDENTIAL_SOURCE "${mergedCredSourceRaw}". Expected "vault", "env", or "deployment".`,
    );
  }
  if (
    mergedCredSourceRaw === "deployment" &&
    explicitCredSourceRaw !== "deployment" &&
    envFilePath
  ) {
    loadSecureGatewayEnvFile(envFilePath, {
      forbidPlaintextChannelCredentials: true,
    });
  } else if (
    mergedCredSourceRaw === "vault" &&
    explicitCredSourceRaw !== "vault" &&
    envFilePath
  ) {
    // Re-check that the env file itself did not carry plaintext Feishu secrets when it enabled Vault mode.
    loadSecureGatewayEnvFile(envFilePath, {
      forbidPlaintextFeishuCredentials: true,
    });
  }

  const requestedHost = (mergedEnv.GATEWAY_HOST ?? "127.0.0.1").trim();
  if (requestedHost !== "127.0.0.1") {
    throw new Error(
      `Security invariant violation: GATEWAY_HOST must be "127.0.0.1" (got "${requestedHost}")`,
    );
  }
  const rawPort = Number.parseInt(mergedEnv.GATEWAY_PORT ?? "8962", 10);
  const port =
    Number.isFinite(rawPort) && rawPort >= 0 && rawPort <= 65535
      ? rawPort
      : 8962;

  const serviceToken = (mergedEnv.INTERNAL_SERVICE_TOKEN ?? "").trim();
  const discordHistoryMcpToken = (
    mergedEnv.DALTON_DISCORD_HISTORY_MCP_TOKEN ?? ""
  ).trim();
  if (discordHistoryMcpToken) {
    if (discordHistoryMcpToken.length < MIN_SERVICE_TOKEN_LENGTH) {
      throw new Error(
        `DALTON_DISCORD_HISTORY_MCP_TOKEN must be at least ${MIN_SERVICE_TOKEN_LENGTH} characters long.`,
      );
    }
    if (discordHistoryMcpToken === serviceToken) {
      throw new Error(
        "DALTON_DISCORD_HISTORY_MCP_TOKEN must not equal INTERNAL_SERVICE_TOKEN.",
      );
    }
  }

  const discordHistoryChannels = new Set<string>();
  const rawDiscordHistoryChannels = mergedEnv.DALTON_DISCORD_HISTORY_CHANNELS ?? "";
  let invalidDiscordHistoryChannelCount = 0;
  for (const segment of rawDiscordHistoryChannels.split(",")) {
    const trimmed = segment.trim();
    if (!trimmed) {
      continue;
    }
    if (DISCORD_SNOWFLAKE_RE.test(trimmed)) {
      discordHistoryChannels.add(trimmed);
    } else {
      invalidDiscordHistoryChannelCount += 1;
    }
  }
  if (invalidDiscordHistoryChannelCount > 0) {
    const configLogger = logger ?? createSubsystemLogger("gateway-config");
    configLogger.warn(
      "Ignoring invalid channel ID fragment(s) in DALTON_DISCORD_HISTORY_CHANNELS",
      { invalidCount: invalidDiscordHistoryChannelCount },
    );
  }
  const backendUrl = (
    mergedEnv.DALTON_BACKEND_URL ??
    mergedEnv.BACKEND_URL ??
    "http://127.0.0.1:8000"
  )
    .trim()
    .replace(/\/+$/, "");
  const webBaseUrl = (mergedEnv.WEB_BASE_URL ?? "http://localhost:5173")
    .trim()
    .replace(/\/+$/, "");

  const rawMode = (
    mergedEnv.DALTON_GATEWAY_MODE ??
    mergedEnv.GATEWAY_MODE ??
    "incoming"
  )
    .trim()
    .toLowerCase();
  if (rawMode !== "incoming" && rawMode !== "outgoing") {
    throw new Error(
      `Invalid gateway mode "${rawMode}". Expected "incoming" or "outgoing".`,
    );
  }
  const mode: GatewayStartupMode = rawMode;

  const rawEnvFeishuAppId = (mergedEnv.DALTON_FEISHU_APP_ID ?? "").trim();
  const rawEnvFeishuAppSecret = (
    mergedEnv.DALTON_FEISHU_APP_SECRET ?? ""
  ).trim();
  const discordBotToken = (mergedEnv.DALTON_DISCORD_BOT_TOKEN ?? "").trim();

  const feishuCredentialSource: FeishuCredentialSource =
    mergedCredSourceRaw === "deployment"
      ? "deployment"
      : mergedCredSourceRaw === "vault"
        ? "vault"
        : "env";

  // In `"vault"` mode, environment Feishu credentials are strictly ignored so failed Vault loads never fall back to env.
  const feishuAppId =
    feishuCredentialSource === "vault" ? "" : rawEnvFeishuAppId;
  const feishuAppSecret =
    feishuCredentialSource === "vault" ? "" : rawEnvFeishuAppSecret;

  const feishuEnabled =
    feishuCredentialSource === "vault"
      ? parseBool(mergedEnv.DALTON_FEISHU_ENABLED, mode === "outgoing")
      : mode === "outgoing" && mergedEnv.DALTON_FEISHU_ENABLED === undefined
        ? Boolean(feishuAppId && feishuAppSecret)
        : parseBool(mergedEnv.DALTON_FEISHU_ENABLED, false);

  const discordEnabled =
    mode === "outgoing" && mergedEnv.DALTON_DISCORD_ENABLED === undefined
      ? Boolean(discordBotToken)
      : parseBool(mergedEnv.DALTON_DISCORD_ENABLED, false);

  const parseDefaultTrueBool = (value: string | undefined): boolean => {
    const trimmed = value?.trim();
    if (!trimmed) return true;
    return parseBool(trimmed, true);
  };

  const statusFeedback: StatusFeedbackConfig = {
    enabled: parseDefaultTrueBool(mergedEnv.DALTON_STATUS_FEEDBACK_ENABLED),
    platforms: {
      feishu: parseDefaultTrueBool(
        mergedEnv.DALTON_FEISHU_STATUS_FEEDBACK_ENABLED,
      ),
      discord: parseDefaultTrueBool(
        mergedEnv.DALTON_DISCORD_STATUS_FEEDBACK_ENABLED,
      ),
      weixin: parseDefaultTrueBool(
        mergedEnv.DALTON_WEIXIN_STATUS_FEEDBACK_ENABLED,
      ),
    },
  };

  const rawPendingFinalizeFlushMs = (
    mergedEnv.DALTON_PENDING_FINALIZE_FLUSH_INTERVAL_MS ?? ""
  ).trim();
  const parsedPendingFinalizeFlushMs = rawPendingFinalizeFlushMs
    ? Number.parseInt(rawPendingFinalizeFlushMs, 10)
    : Number.NaN;
  const pendingFinalizeFlushIntervalMs =
    Number.isFinite(parsedPendingFinalizeFlushMs) &&
    parsedPendingFinalizeFlushMs >= 0
      ? parsedPendingFinalizeFlushMs
      : DEFAULT_PENDING_FINALIZE_FLUSH_INTERVAL_MS;

  return {
    host: "127.0.0.1",
    port,
    mode,
    feishuCredentialSource,
    serviceToken,
    discordHistoryMcpToken,
    discordHistoryChannels,
    backendUrl,
    webBaseUrl,
    opsAlertsFile: (mergedEnv.DALTON_OPS_ALERTS_FILE ?? "").trim(),
    colleagueDispatchEnabled: parseBool(
      mergedEnv.DALTON_COLLEAGUE_DISPATCH_ENABLED,
      true,
    ),
    pendingFinalizeFlushIntervalMs,
    statusFeedback,
    channels: {
      feishu: {
        enabled: feishuEnabled,
        appId: feishuAppId,
        appSecret: feishuAppSecret,
      },
      discord: {
        enabled: discordEnabled,
        botToken: discordBotToken,
        applicationId: (mergedEnv.DALTON_DISCORD_APPLICATION_ID ?? "").trim(),
      },
      weixin: {
        enabled:
          mode === "outgoing"
            ? false
            : parseBool(mergedEnv.DALTON_WEIXIN_ENABLED, false),
        apiBaseUrl: (
          mergedEnv.DALTON_WEIXIN_API_BASE_URL ??
          "https://ilinkai.weixin.qq.com"
        )
          .trim()
          .replace(/\/+$/, ""),
        cdnBaseUrl: (
          mergedEnv.DALTON_WEIXIN_CDN_BASE_URL ??
          "https://novac2c.cdn.weixin.qq.com/c2c"
        )
          .trim()
          .replace(/\/+$/, ""),
      },
    },
  };
}

function hasExplicitEnvValue(env: NodeJS.ProcessEnv, key: string): boolean {
  const raw = env[key];
  return typeof raw === "string" && raw.trim() !== "";
}

/**
 * Overlay backend startup runtime credentials onto a `"deployment"` mode gateway config
 * while preserving explicit gateway process environment variable overrides.
 */
export function applyDeploymentRuntimeCredentials<
  T extends GatewayConfig & {
    mode: GatewayStartupMode;
    feishuCredentialSource: FeishuCredentialSource;
    statusFeedback: StatusFeedbackConfig;
  },
>(
  config: T,
  runtime: LoadedDeploymentRuntimeCredentials,
  explicitEnv: NodeJS.ProcessEnv = {},
  logger?: SubsystemLogger,
): T {
  const hasExplicitFeishuId = hasExplicitEnvValue(
    explicitEnv,
    "DALTON_FEISHU_APP_ID",
  );
  const hasExplicitFeishuSecret = hasExplicitEnvValue(
    explicitEnv,
    "DALTON_FEISHU_APP_SECRET",
  );
  const hasCompleteExplicitFeishuPair =
    hasExplicitFeishuId && hasExplicitFeishuSecret;
  if (hasExplicitFeishuId !== hasExplicitFeishuSecret) {
    logger?.warn(
      "Ignoring partial Feishu process-env credential override; using fetched runtime credentials",
      {
        presentKey: hasExplicitFeishuId
          ? "DALTON_FEISHU_APP_ID"
          : "DALTON_FEISHU_APP_SECRET",
        missingKey: hasExplicitFeishuId
          ? "DALTON_FEISHU_APP_SECRET"
          : "DALTON_FEISHU_APP_ID",
      },
    );
  }

  const hasExplicitDiscordToken = hasExplicitEnvValue(
    explicitEnv,
    "DALTON_DISCORD_BOT_TOKEN",
  );
  const hasExplicitDiscordAppId = hasExplicitEnvValue(
    explicitEnv,
    "DALTON_DISCORD_APPLICATION_ID",
  );
  const hasCompleteExplicitDiscordPair =
    hasExplicitDiscordToken && hasExplicitDiscordAppId;
  if (hasExplicitDiscordToken !== hasExplicitDiscordAppId) {
    logger?.warn(
      "Ignoring partial Discord process-env credential override; using fetched runtime credentials",
      {
        presentKey: hasExplicitDiscordToken
          ? "DALTON_DISCORD_BOT_TOKEN"
          : "DALTON_DISCORD_APPLICATION_ID",
        missingKey: hasExplicitDiscordToken
          ? "DALTON_DISCORD_APPLICATION_ID"
          : "DALTON_DISCORD_BOT_TOKEN",
      },
    );
  }

  const webBaseUrl =
    !hasExplicitEnvValue(explicitEnv, "WEB_BASE_URL") && runtime.webBaseUrl
      ? runtime.webBaseUrl
      : config.webBaseUrl;

  const colleagueDispatchEnabled = hasExplicitEnvValue(
    explicitEnv,
    "DALTON_COLLEAGUE_DISPATCH_ENABLED",
  )
    ? config.colleagueDispatchEnabled
    : runtime.colleagueDispatchEnabled;

  const statusFeedback: StatusFeedbackConfig = {
    enabled: hasExplicitEnvValue(explicitEnv, "DALTON_STATUS_FEEDBACK_ENABLED")
      ? config.statusFeedback.enabled
      : runtime.statusFeedback.enabled,
    platforms: {
      feishu: hasExplicitEnvValue(
        explicitEnv,
        "DALTON_FEISHU_STATUS_FEEDBACK_ENABLED",
      )
        ? config.statusFeedback.platforms.feishu
        : runtime.statusFeedback.platforms.feishu,
      discord: hasExplicitEnvValue(
        explicitEnv,
        "DALTON_DISCORD_STATUS_FEEDBACK_ENABLED",
      )
        ? config.statusFeedback.platforms.discord
        : runtime.statusFeedback.platforms.discord,
      weixin: hasExplicitEnvValue(
        explicitEnv,
        "DALTON_WEIXIN_STATUS_FEEDBACK_ENABLED",
      )
        ? config.statusFeedback.platforms.weixin
        : runtime.statusFeedback.platforms.weixin,
    },
  };

  const feishuEnabled = hasExplicitEnvValue(
    explicitEnv,
    "DALTON_FEISHU_ENABLED",
  )
    ? config.channels.feishu.enabled
    : runtime.feishu.enabled;

  const discordEnabled = hasExplicitEnvValue(
    explicitEnv,
    "DALTON_DISCORD_ENABLED",
  )
    ? config.channels.discord.enabled
    : runtime.discord.enabled;

  const weixinEnabled =
    config.mode === "outgoing"
      ? false
      : hasExplicitEnvValue(explicitEnv, "DALTON_WEIXIN_ENABLED")
        ? config.channels.weixin.enabled
        : runtime.weixin.enabled;

  return {
    ...config,
    webBaseUrl,
    colleagueDispatchEnabled,
    statusFeedback,
    channels: {
      feishu: {
        enabled: feishuEnabled,
        appId: hasCompleteExplicitFeishuPair
          ? config.channels.feishu.appId
          : runtime.feishu.appId,
        appSecret: hasCompleteExplicitFeishuPair
          ? config.channels.feishu.appSecret
          : runtime.feishu.appSecret,
      },
      discord: {
        enabled: discordEnabled,
        botToken: hasCompleteExplicitDiscordPair
          ? config.channels.discord.botToken
          : runtime.discord.botToken,
        applicationId: hasCompleteExplicitDiscordPair
          ? config.channels.discord.applicationId
          : runtime.discord.applicationId,
      },
      weixin: {
        ...config.channels.weixin,
        enabled: weixinEnabled,
      },
    },
  };
}
