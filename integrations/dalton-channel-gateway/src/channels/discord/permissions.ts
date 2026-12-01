/**
 * Pure BigInt Discord channel permission calculator (Discord API v10).
 *
 * Uses arbitrary-precision BigInt bit operations (`1n << ...`) to avoid
 * JavaScript's 32-bit bitwise truncation on high bits such as
 * `MANAGE_THREADS` (1n << 34n), `CREATE_PUBLIC_THREADS` (1n << 35n),
 * and `SEND_MESSAGES_IN_THREADS` (1n << 38n).
 */

export const DISCORD_PERM = {
  ADMINISTRATOR: 1n << 3n,
  VIEW_CHANNEL: 1n << 10n,
  SEND_MESSAGES: 1n << 11n,
  READ_MESSAGE_HISTORY: 1n << 16n,
  MANAGE_THREADS: 1n << 34n,
  CREATE_PUBLIC_THREADS: 1n << 35n,
  SEND_MESSAGES_IN_THREADS: 1n << 38n,
} as const;

export const DISCORD_ALL_PERMISSIONS = (1n << 64n) - 1n;

export const DISCORD_OVERWRITE_TYPE_ROLE = 0;
export const DISCORD_OVERWRITE_TYPE_MEMBER = 1;

export interface DiscordRoleLike {
  readonly id: string;
  readonly permissions: string | bigint;
}

export interface DiscordPermissionOverwriteLike {
  readonly id: string;
  readonly type: number;
  readonly allow: string | bigint;
  readonly deny: string | bigint;
}

export interface ComputeDiscordChannelPermissionsParams {
  readonly guildId: string;
  readonly guildOwnerId?: string | null;
  readonly guildRoles: readonly DiscordRoleLike[];
  readonly userId: string;
  readonly memberRoleIds: readonly string[];
  readonly channelOverwrites?: readonly DiscordPermissionOverwriteLike[];
  /** Guild member ISO8601 `communication_disabled_until` timestamp, if currently timed out. */
  readonly communicationDisabledUntil?: string | null;
  /** Optional reference clock in ms (defaults to `Date.now()`) for timeout evaluation. */
  readonly nowMs?: number;
}

export function isDiscordMemberTimedOut(
  communicationDisabledUntil?: string | null,
  nowMs: number = Date.now(),
): boolean {
  if (typeof communicationDisabledUntil !== "string") return false;
  const trimmed = communicationDisabledUntil.trim();
  if (!trimmed) return false;
  const untilMs = Date.parse(trimmed);
  return Number.isFinite(untilMs) && untilMs > nowMs;
}

export function parseDiscordPermissionBits(raw: unknown): bigint {
  if (typeof raw === "bigint") {
    return raw >= 0n ? raw : 0n;
  }
  if (typeof raw === "number") {
    if (!Number.isSafeInteger(raw) || raw < 0) return 0n;
    return BigInt(raw);
  }
  if (typeof raw === "string") {
    const trimmed = raw.trim();
    if (!/^\d+$/.test(trimmed)) return 0n;
    try {
      return BigInt(trimmed);
    } catch {
      return 0n;
    }
  }
  return 0n;
}

/**
 * Computes effective Discord channel permissions using Discord API v10 rules:
 * 1. Guild owner or any guild role containing `ADMINISTRATOR` (1n << 3n) -> all bits.
 * 2. Base = `@everyone` role OR all member roles.
 * 3. Apply `@everyone` channel overwrite `(p & ~deny) | allow`.
 * 4. Aggregate all matching role channel overwrites (`roleAllow`, `roleDeny`) and
 *    apply once `(p & ~roleDeny) | roleAllow` so channel role denies override guild role allows.
 * 5. Apply member-specific channel overwrite `(p & ~deny) | allow`.
 * 6. If `VIEW_CHANNEL` (1n << 10n) is missing, return `0n`.
 */
export function computeDiscordChannelPermissions(
  params: ComputeDiscordChannelPermissionsParams,
): bigint {
  const guildId = params.guildId.trim();
  const userId = params.userId.trim();
  if (!guildId || !userId) return 0n;

  const ownerId = params.guildOwnerId?.trim() || "";
  if (ownerId && ownerId === userId) {
    return DISCORD_ALL_PERMISSIONS;
  }

  const roleMap = new Map<string, bigint>();
  for (const role of params.guildRoles) {
    const id = typeof role.id === "string" ? role.id.trim() : "";
    if (!id) continue;
    roleMap.set(id, parseDiscordPermissionBits(role.permissions));
  }

  let permissions = roleMap.get(guildId) ?? 0n;
  const memberRoleSet = new Set<string>();
  for (const rawRoleId of params.memberRoleIds) {
    const roleId = typeof rawRoleId === "string" ? rawRoleId.trim() : "";
    if (!roleId) continue;
    memberRoleSet.add(roleId);
    const bits = roleMap.get(roleId);
    if (bits !== undefined) {
      permissions |= bits;
    }
  }

  if ((permissions & DISCORD_PERM.ADMINISTRATOR) !== 0n) {
    return DISCORD_ALL_PERMISSIONS;
  }

  const overwrites = params.channelOverwrites ?? [];
  if (overwrites.length > 0) {
    const everyoneOverwrite = overwrites.find(
      (ow) => ow.id === guildId && ow.type === DISCORD_OVERWRITE_TYPE_ROLE,
    );
    if (everyoneOverwrite) {
      const deny = parseDiscordPermissionBits(everyoneOverwrite.deny);
      const allow = parseDiscordPermissionBits(everyoneOverwrite.allow);
      permissions = (permissions & ~deny) | allow;
    }

    let roleAllow = 0n;
    let roleDeny = 0n;
    for (const ow of overwrites) {
      if (
        ow.type === DISCORD_OVERWRITE_TYPE_ROLE &&
        ow.id !== guildId &&
        memberRoleSet.has(ow.id)
      ) {
        roleAllow |= parseDiscordPermissionBits(ow.allow);
        roleDeny |= parseDiscordPermissionBits(ow.deny);
      }
    }
    if (roleDeny !== 0n || roleAllow !== 0n) {
      permissions = (permissions & ~roleDeny) | roleAllow;
    }

    const memberOverwrite = overwrites.find(
      (ow) => ow.id === userId && ow.type === DISCORD_OVERWRITE_TYPE_MEMBER,
    );
    if (memberOverwrite) {
      const deny = parseDiscordPermissionBits(memberOverwrite.deny);
      const allow = parseDiscordPermissionBits(memberOverwrite.allow);
      permissions = (permissions & ~deny) | allow;
    }
  }

  if ((permissions & DISCORD_PERM.VIEW_CHANNEL) === 0n) {
    return 0n;
  }

  if (
    isDiscordMemberTimedOut(params.communicationDisabledUntil, params.nowMs)
  ) {
    // Discord timeout rule: non-owner / non-administrator timed-out members keep only
    // VIEW_CHANNEL and READ_MESSAGE_HISTORY from their effective channel permissions.
    permissions &= DISCORD_PERM.VIEW_CHANNEL | DISCORD_PERM.READ_MESSAGE_HISTORY;
  }

  return permissions;
}

export function hasDiscordPermissions(
  effective: bigint,
  required: bigint,
): boolean {
  return (effective & required) === required;
}

export const DISCORD_REQUIRED_READ_SOURCE_PERMS =
  DISCORD_PERM.VIEW_CHANNEL | DISCORD_PERM.READ_MESSAGE_HISTORY;

export const DISCORD_REQUIRED_PUBLIC_THREAD_DEST_PERMS =
  DISCORD_PERM.VIEW_CHANNEL |
  DISCORD_PERM.SEND_MESSAGES |
  DISCORD_PERM.CREATE_PUBLIC_THREADS |
  DISCORD_PERM.SEND_MESSAGES_IN_THREADS;

export function canReadDiscordChannelHistory(effective: bigint): boolean {
  return hasDiscordPermissions(effective, DISCORD_REQUIRED_READ_SOURCE_PERMS);
}

export function canCreateAndPostPublicThread(effective: bigint): boolean {
  return hasDiscordPermissions(
    effective,
    DISCORD_REQUIRED_PUBLIC_THREAD_DEST_PERMS,
  );
}

export function canAccessPrivateThreadWithoutMembership(params: {
  guildOwnerId?: string | null;
  userId: string;
  effectiveParentPermissions: bigint;
}): boolean {
  const ownerId = params.guildOwnerId?.trim() || "";
  if (ownerId && ownerId === params.userId.trim()) {
    return true;
  }
  return (
    (params.effectiveParentPermissions &
      (DISCORD_PERM.ADMINISTRATOR | DISCORD_PERM.MANAGE_THREADS)) !==
    0n
  );
}
