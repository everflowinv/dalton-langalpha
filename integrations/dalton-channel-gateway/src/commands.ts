import type { ChannelPlatform } from "./types.js";

export type SessionCommandTargetKind =
  | "home"
  | "workspace_id"
  | "exact_name"
  | "shortcut_name";

export type CoreSessionCommand =
  | "workspace_list"
  | "workspace_switch"
  | "new"
  | "stop";

export type SessionCommand = CoreSessionCommand;

export function isCoreSessionCommand(cmd: string): cmd is CoreSessionCommand {
  return (
    cmd === "workspace_list" ||
    cmd === "workspace_switch" ||
    cmd === "new" ||
    cmd === "stop"
  );
}

export type ParsedSlashCommand =
  | {
      kind: "bind";
      code: string;
      canonicalCommand: string;
    }
  | {
      kind: "unbind";
      canonicalCommand: string;
    }
  | {
      kind: "help";
      canonicalCommand: string;
    }
  | {
      kind: "session";
      cmd: SessionCommand;
      targetKind?: SessionCommandTargetKind;
      workspaceId?: string;
      workspaceQuery?: string;
      commandArg?: string;
      canonicalCommand: string;
    }
  | {
      kind: "invalid";
      reason:
        | "empty_command"
        | "multiline_command"
        | "missing_bind_code"
        | "unexpected_arguments";
      message: string;
    };

const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

// DALTON-HOOK(settings-reorg): point personal channel bind help to Messaging & Channels tab
/** Settings entry where the signed-in user generates a Feishu or Discord bind code. */
export const PERSONAL_CHANNEL_BINDINGS_PATH =
  "/settings?tab=integrations#dalton-channel-bindings";

/** English labels of that entry: Messaging & Channels section, then Feishu & Discord links. */
export const PERSONAL_CHANNEL_BINDINGS_PLACE =
  "Settings → Messaging & Channels → Feishu & Discord account links";

/** Shape of the command `POST /channels/bind-codes` returns. The code is `DLT-` plus two groups of four. */
export const PERSONAL_BIND_COMMAND_SHAPE = "/bind DLT-XXXX-XXXX";

export function personalChannelBindingsUrl(webBaseUrl: string): string {
  return `${webBaseUrl.replace(/\/+$/, "")}${PERSONAL_CHANNEL_BINDINGS_PATH}`;
}

function bindingsPlace(webBaseUrl?: string): string {
  const url = webBaseUrl
    ? personalChannelBindingsUrl(webBaseUrl)
    : PERSONAL_CHANNEL_BINDINGS_PATH;
  return `${PERSONAL_CHANNEL_BINDINGS_PLACE} (${url})`;
}

/** Help when `/bind` has no code. Without a host, the path is relative. */
export function missingBindCodeUsage(webBaseUrl?: string): string {
  return `Usage: \`${PERSONAL_BIND_COMMAND_SHAPE}\` (generate a bind code in ${bindingsPlace(webBaseUrl)}).`;
}

/** Help when a bind code is rejected. Pass the gateway host when one is known. */
export function expiredBindCodeUsage(webBaseUrl?: string): string {
  return `Bind code is invalid or expired. Please generate a new code in ${bindingsPlace(webBaseUrl)}.`;
}

/** Direct-message guidance for linking the caller's account. */
export function notLinkedBindHelp(webBaseUrl: string, platform: string): string {
  return `Your ${platform} account is not linked to Dalton yet. Open ${personalChannelBindingsUrl(webBaseUrl)} to generate a bind code, then send \`${PERSONAL_BIND_COMMAND_SHAPE}\` in a direct message.`;
}

/** `GET /agent/targets` copy for a platform with no identity. */
export function notLinkedTargetMessage(webBaseUrl: string, platform: string): string {
  return `Your ${platform} account is not linked. Open ${personalChannelBindingsUrl(webBaseUrl)} to link it.`;
}

/** Unified command guide returned by `/help` across Feishu, Discord, and Weixin. */
export function formatSlashCommandHelp(): string {
  return [
    "可用指令：",
    "- `/main` — 返回研究总监（Chief of Staff）",
    "- `/workspace` — 查看可访问的工作区列表",
    "- `/workspace <名称>` — 切换工作区的通用方式（支持工作区名称、ID 或 `home`）",
    "- `/<工作区名>` — 快捷切换方式（工作区名与内置指令重名时请用 `/workspace <名称>`）",
    "- `/new` — 在当前工作区新建对话",
    "- `/stop` — 停止当前任务",
    "- `/unbind` — 解除当前账号绑定",
    "- `/help` — 显示本指令说明",
  ].join("\n");
}

/**
 * Formats a safe slash command to switch to `workspaceName`.
 * Delegates directly to `parseSlashCommand` so any workspace name that would
 * collide with a built-in command (e.g. `unbind`, `stop`, `help`, `new`,
 * `main`, `bind`, `workspace`, in any case or with arguments) is rendered as
 * `/workspace <name>` instead of `/<name>`.
 */
export function formatWorkspaceSwitchCommand(workspaceName: string): string {
  const trimmed = workspaceName.trim();
  if (!trimmed) {
    return "/workspace";
  }
  const parsed = parseSlashCommand(`/${trimmed}`);
  if (
    parsed &&
    parsed.kind === "session" &&
    parsed.cmd === "workspace_switch" &&
    parsed.targetKind === "shortcut_name" &&
    parsed.workspaceQuery === trimmed
  ) {
    return `/${trimmed}`;
  }
  return `/workspace ${trimmed}`;
}

/**
 * Trim outer whitespace from candidate command text after the channel adapter
 * has already removed any structured bot mention. Preserves all internal
 * characters (including `@`, `#`, and spaces inside workspace names).
 */
export function normalizeCommandCandidateText(
  rawText: string,
  _chatType: "dm" | "group" = "dm",
): string {
  return (rawText ?? "").trim();
}

/**
 * Parse an inbound message into a structured slash command, or return `null`
 * if the message is normal conversation text (does not begin with `/`).
 *
 * Supported commands:
 * - `/bind <code>`
 * - `/unbind`
 * - `/workspace` or `/workspace list`
 * - `/workspace home`
 * - `/workspace <uuid>`
 * - `/workspace <exact workspace name>`
 * - `/main`
 * - `/new`
 * - `/stop`
 * - `/help`
 * - `/<exact workspace name>` (shortcut for switching to a workspace by exact outer-trimmed name)
 */
export function parseSlashCommand(
  rawText: string,
  chatType: "dm" | "group" = "dm",
  platform?: ChannelPlatform,
): ParsedSlashCommand | null {
  const candidate = normalizeCommandCandidateText(rawText, chatType);
  if (!candidate.startsWith("/")) {
    return null;
  }

  const afterSlash = candidate.slice(1);
  if (/[\r\n]/.test(afterSlash)) {
    return {
      kind: "invalid",
      reason: "multiline_command",
      message:
        "Slash commands must be a single line. Use `/workspace` to list workspaces, `/main` for Chief of Staff, or `/new` to start a new thread.",
    };
  }

  if (afterSlash.length === 0 || /^\s/.test(afterSlash)) {
    return {
      kind: "invalid",
      reason: "empty_command",
      message:
        "Unknown command. Available commands: `/main`, `/<workspace name>`, `/workspace`, `/new`, `/stop`, `/help`, `/bind <CODE>`, `/unbind`.",
    };
  }

  const fullBody = afterSlash.trim();
  const tokenMatch = /^(\S+)(?:\s+([\s\S]*))?$/u.exec(fullBody);
  if (!tokenMatch) {
    return {
      kind: "invalid",
      reason: "empty_command",
      message:
        "Unknown command. Available commands: `/main`, `/<workspace name>`, `/workspace`, `/new`, `/stop`, `/help`, `/bind <CODE>`, `/unbind`.",
    };
  }

  const head = tokenMatch[1]!.toLowerCase();
  const rest = (tokenMatch[2] ?? "").trim();

  if (head === "bind") {
    if (!rest) {
      return {
        kind: "invalid",
        reason: "missing_bind_code",
        message: missingBindCodeUsage(),
      };
    }
    return {
      kind: "bind",
      code: rest,
      canonicalCommand: `/bind ${rest}`,
    };
  }

  if (head === "unbind") {
    if (rest) {
      return {
        kind: "invalid",
        reason: "unexpected_arguments",
        message: `Usage: \`/unbind\` (takes no arguments). To switch to a workspace named "${fullBody}", use \`/workspace ${fullBody}\`.`,
      };
    }
    return {
      kind: "unbind",
      canonicalCommand: "/unbind",
    };
  }

  if (head === "main") {
    if (rest) {
      return {
        kind: "invalid",
        reason: "unexpected_arguments",
        message: `Usage: \`/main\` (takes no arguments). To switch to a workspace named "${fullBody}", use \`/workspace ${fullBody}\`.`,
      };
    }
    return {
      kind: "session",
      cmd: "workspace_switch",
      targetKind: "home",
      workspaceQuery: "home",
      canonicalCommand: "/main",
    };
  }

  if (head === "new") {
    if (rest) {
      return {
        kind: "invalid",
        reason: "unexpected_arguments",
        message: `Usage: \`/new\` (takes no arguments). To switch to a workspace named "${fullBody}", use \`/workspace ${fullBody}\`.`,
      };
    }
    return {
      kind: "session",
      cmd: "new",
      canonicalCommand: "/new",
    };
  }

  if (head === "stop") {
    if (rest) {
      return {
        kind: "invalid",
        reason: "unexpected_arguments",
        message: `Usage: \`/stop\` (takes no arguments). To switch to a workspace named "${fullBody}", use \`/workspace ${fullBody}\`.`,
      };
    }
    return {
      kind: "session",
      cmd: "stop",
      canonicalCommand: "/stop",
    };
  }

  if (head === "help") {
    if (rest) {
      return {
        kind: "invalid",
        reason: "unexpected_arguments",
        message: `Usage: \`/help\` (takes no arguments). To switch to a workspace named "${fullBody}", use \`/workspace ${fullBody}\`.`,
      };
    }
    return {
      kind: "help",
      canonicalCommand: "/help",
    };
  }

  if (head === "workspace") {
    if (!rest || rest.toLowerCase() === "list") {
      return {
        kind: "session",
        cmd: "workspace_list",
        canonicalCommand: "/workspace",
      };
    }
    if (rest.toLowerCase() === "home") {
      return {
        kind: "session",
        cmd: "workspace_switch",
        targetKind: "home",
        workspaceQuery: "home",
        canonicalCommand: "/workspace home",
      };
    }
    if (UUID_RE.test(rest)) {
      const normalizedId = rest.toLowerCase();
      return {
        kind: "session",
        cmd: "workspace_switch",
        targetKind: "workspace_id",
        workspaceId: normalizedId,
        workspaceQuery: normalizedId,
        canonicalCommand: `/workspace ${normalizedId}`,
      };
    }
    return {
      kind: "session",
      cmd: "workspace_switch",
      targetKind: "exact_name",
      workspaceQuery: rest,
      canonicalCommand: `/workspace ${rest}`,
    };
  }

  return {
    kind: "session",
    cmd: "workspace_switch",
    targetKind: "shortcut_name",
    workspaceQuery: fullBody,
    canonicalCommand: `/${fullBody}`,
  };
}
