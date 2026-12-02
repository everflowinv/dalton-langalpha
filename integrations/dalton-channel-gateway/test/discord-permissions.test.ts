import { describe, expect, it } from "vitest";
import {
  canAccessPrivateThreadWithoutMembership,
  canCreateAndPostPublicThread,
  canReadDiscordChannelHistory,
  computeDiscordChannelPermissions,
  DISCORD_ALL_PERMISSIONS,
  DISCORD_OVERWRITE_TYPE_MEMBER,
  DISCORD_OVERWRITE_TYPE_ROLE,
  DISCORD_PERM,
} from "../src/channels/discord/permissions.js";
import { RequestClient } from "../src/channels/discord/rest.js";
import { getDiscordChannel } from "../src/channels/discord/threading.js";

const GUILD_ID = "111111111111111111";
const OWNER_ID = "100000000000000001";
const USER_ID = "200000000000000002";
const ROLE_ANALYST = "300000000000000001";
const ROLE_RESTRICTED = "300000000000000002";
const ROLE_ADMIN = "300000000000000003";

describe("Discord BigInt permission computation (permissions.ts)", () => {
  it("computes high (>32-bit) permissions without 32-bit truncation", () => {
    const highBits =
      DISCORD_PERM.VIEW_CHANNEL |
      DISCORD_PERM.SEND_MESSAGES |
      DISCORD_PERM.MANAGE_THREADS |
      DISCORD_PERM.CREATE_PUBLIC_THREADS |
      DISCORD_PERM.SEND_MESSAGES_IN_THREADS;

    const perms = computeDiscordChannelPermissions({
      guildId: GUILD_ID,
      guildOwnerId: OWNER_ID,
      guildRoles: [
        { id: GUILD_ID, permissions: "0" },
        { id: ROLE_ANALYST, permissions: highBits.toString() },
      ],
      userId: USER_ID,
      memberRoleIds: [ROLE_ANALYST],
    });

    expect(perms).toBe(highBits);
    expect(canCreateAndPostPublicThread(perms)).toBe(true);
    expect(
      canAccessPrivateThreadWithoutMembership({
        guildOwnerId: OWNER_ID,
        userId: USER_ID,
        effectiveParentPermissions: perms,
      }),
    ).toBe(true);
  });

  it("overrides guild-level role allow with channel-level role deny, and lets another channel role allow win", () => {
    const guildAllow =
      DISCORD_PERM.VIEW_CHANNEL |
      DISCORD_PERM.READ_MESSAGE_HISTORY |
      DISCORD_PERM.SEND_MESSAGES |
      DISCORD_PERM.CREATE_PUBLIC_THREADS |
      DISCORD_PERM.SEND_MESSAGES_IN_THREADS;

    // Guild role grants READ_MESSAGE_HISTORY, but channel role overwrite denies it
    const deniedPerms = computeDiscordChannelPermissions({
      guildId: GUILD_ID,
      guildOwnerId: OWNER_ID,
      guildRoles: [
        { id: GUILD_ID, permissions: "0" },
        { id: ROLE_ANALYST, permissions: guildAllow.toString() },
      ],
      userId: USER_ID,
      memberRoleIds: [ROLE_ANALYST],
      channelOverwrites: [
        {
          id: ROLE_ANALYST,
          type: DISCORD_OVERWRITE_TYPE_ROLE,
          allow: "0",
          deny: DISCORD_PERM.READ_MESSAGE_HISTORY.toString(),
        },
      ],
    });
    expect(canReadDiscordChannelHistory(deniedPerms)).toBe(false);
    expect(canCreateAndPostPublicThread(deniedPerms)).toBe(true);

    // If user also has a second role with explicit channel allow for READ_MESSAGE_HISTORY,
    // aggregated roleAllow is applied after aggregated roleDeny -> allowed.
    const reAllowedPerms = computeDiscordChannelPermissions({
      guildId: GUILD_ID,
      guildOwnerId: OWNER_ID,
      guildRoles: [
        { id: GUILD_ID, permissions: "0" },
        { id: ROLE_ANALYST, permissions: guildAllow.toString() },
        { id: ROLE_RESTRICTED, permissions: "0" },
      ],
      userId: USER_ID,
      memberRoleIds: [ROLE_ANALYST, ROLE_RESTRICTED],
      channelOverwrites: [
        {
          id: ROLE_ANALYST,
          type: DISCORD_OVERWRITE_TYPE_ROLE,
          allow: "0",
          deny: DISCORD_PERM.READ_MESSAGE_HISTORY.toString(),
        },
        {
          id: ROLE_RESTRICTED,
          type: DISCORD_OVERWRITE_TYPE_ROLE,
          allow: DISCORD_PERM.READ_MESSAGE_HISTORY.toString(),
          deny: "0",
        },
      ],
    });
    expect(canReadDiscordChannelHistory(reAllowedPerms)).toBe(true);
  });

  it("zeroes all permissions when VIEW_CHANNEL is missing, while member overwrite or owner/ADMINISTRATOR bypasses", () => {
    const noView = computeDiscordChannelPermissions({
      guildId: GUILD_ID,
      guildOwnerId: OWNER_ID,
      guildRoles: [
        {
          id: GUILD_ID,
          permissions: (
            DISCORD_PERM.READ_MESSAGE_HISTORY |
            DISCORD_PERM.SEND_MESSAGES |
            DISCORD_PERM.CREATE_PUBLIC_THREADS
          ).toString(),
        },
      ],
      userId: USER_ID,
      memberRoleIds: [],
    });
    expect(noView).toBe(0n);

    // Member overwrite restores VIEW_CHANNEL
    const memberRestored = computeDiscordChannelPermissions({
      guildId: GUILD_ID,
      guildOwnerId: OWNER_ID,
      guildRoles: [
        {
          id: GUILD_ID,
          permissions: DISCORD_PERM.READ_MESSAGE_HISTORY.toString(),
        },
      ],
      userId: USER_ID,
      memberRoleIds: [],
      channelOverwrites: [
        {
          id: USER_ID,
          type: DISCORD_OVERWRITE_TYPE_MEMBER,
          allow: DISCORD_PERM.VIEW_CHANNEL.toString(),
          deny: "0",
        },
      ],
    });
    expect(canReadDiscordChannelHistory(memberRestored)).toBe(true);

    // Owner and ADMINISTRATOR bypass channel denies
    const ownerPerms = computeDiscordChannelPermissions({
      guildId: GUILD_ID,
      guildOwnerId: OWNER_ID,
      guildRoles: [{ id: GUILD_ID, permissions: "0" }],
      userId: OWNER_ID,
      memberRoleIds: [],
      channelOverwrites: [
        {
          id: GUILD_ID,
          type: DISCORD_OVERWRITE_TYPE_ROLE,
          allow: "0",
          deny: DISCORD_PERM.VIEW_CHANNEL.toString(),
        },
      ],
    });
    expect(ownerPerms).toBe(DISCORD_ALL_PERMISSIONS);

    const adminPerms = computeDiscordChannelPermissions({
      guildId: GUILD_ID,
      guildOwnerId: OWNER_ID,
      guildRoles: [
        { id: GUILD_ID, permissions: "0" },
        { id: ROLE_ADMIN, permissions: DISCORD_PERM.ADMINISTRATOR.toString() },
      ],
      userId: USER_ID,
      memberRoleIds: [ROLE_ADMIN],
      channelOverwrites: [
        {
          id: USER_ID,
          type: DISCORD_OVERWRITE_TYPE_MEMBER,
          allow: "0",
          deny: DISCORD_PERM.VIEW_CHANNEL.toString(),
        },
      ],
    });
    expect(adminPerms).toBe(DISCORD_ALL_PERMISSIONS);
  });

  it("restricts timed-out members (communication_disabled_until) to VIEW_CHANNEL and READ_MESSAGE_HISTORY except owner and ADMINISTRATOR", () => {
    const nowMs = Date.parse("2026-12-01T12:00:00.000Z");
    const activeTimeout = "2026-12-01T12:30:00.000Z";
    const expiredTimeout = "2026-12-01T11:30:00.000Z";
    const fullBits =
      DISCORD_PERM.VIEW_CHANNEL |
      DISCORD_PERM.READ_MESSAGE_HISTORY |
      DISCORD_PERM.SEND_MESSAGES |
      DISCORD_PERM.MANAGE_THREADS |
      DISCORD_PERM.CREATE_PUBLIC_THREADS |
      DISCORD_PERM.SEND_MESSAGES_IN_THREADS;

    const timedOutPerms = computeDiscordChannelPermissions({
      guildId: GUILD_ID,
      guildOwnerId: OWNER_ID,
      guildRoles: [
        { id: GUILD_ID, permissions: "0" },
        { id: ROLE_ANALYST, permissions: fullBits.toString() },
      ],
      userId: USER_ID,
      memberRoleIds: [ROLE_ANALYST],
      communicationDisabledUntil: activeTimeout,
      nowMs,
    });
    expect(timedOutPerms).toBe(
      DISCORD_PERM.VIEW_CHANNEL | DISCORD_PERM.READ_MESSAGE_HISTORY,
    );
    expect(canReadDiscordChannelHistory(timedOutPerms)).toBe(true);
    expect(canCreateAndPostPublicThread(timedOutPerms)).toBe(false);
    expect(
      canAccessPrivateThreadWithoutMembership({
        guildOwnerId: OWNER_ID,
        userId: USER_ID,
        effectiveParentPermissions: timedOutPerms,
      }),
    ).toBe(false);

    // Expired timeout restores full permissions
    const expiredPerms = computeDiscordChannelPermissions({
      guildId: GUILD_ID,
      guildOwnerId: OWNER_ID,
      guildRoles: [
        { id: GUILD_ID, permissions: "0" },
        { id: ROLE_ANALYST, permissions: fullBits.toString() },
      ],
      userId: USER_ID,
      memberRoleIds: [ROLE_ANALYST],
      communicationDisabledUntil: expiredTimeout,
      nowMs,
    });
    expect(canCreateAndPostPublicThread(expiredPerms)).toBe(true);

    // Owner and ADMINISTRATOR remain exempt even if communication_disabled_until is set
    const ownerTimedOut = computeDiscordChannelPermissions({
      guildId: GUILD_ID,
      guildOwnerId: OWNER_ID,
      guildRoles: [{ id: GUILD_ID, permissions: "0" }],
      userId: OWNER_ID,
      memberRoleIds: [],
      communicationDisabledUntil: activeTimeout,
      nowMs,
    });
    expect(ownerTimedOut).toBe(DISCORD_ALL_PERMISSIONS);

    const adminTimedOut = computeDiscordChannelPermissions({
      guildId: GUILD_ID,
      guildOwnerId: OWNER_ID,
      guildRoles: [
        { id: GUILD_ID, permissions: "0" },
        { id: ROLE_ADMIN, permissions: DISCORD_PERM.ADMINISTRATOR.toString() },
      ],
      userId: USER_ID,
      memberRoleIds: [ROLE_ADMIN],
      communicationDisabledUntil: activeTimeout,
      nowMs,
    });
    expect(adminTimedOut).toBe(DISCORD_ALL_PERMISSIONS);
  });

  it("preserves permission_overwrites and recipients in getDiscordChannel", async () => {
    const rest = new RequestClient("test-bot-token", {
      fetchImpl: async (url) => {
        if (url.endsWith("/channels/ch_text")) {
          return new Response(
            JSON.stringify({
              id: "ch_text",
              type: 0,
              guild_id: GUILD_ID,
              name: "research",
              permission_overwrites: [
                { id: ROLE_ANALYST, type: 0, allow: "1024", deny: "65536" },
              ],
            }),
            { status: 200, headers: { "content-type": "application/json" } },
          );
        }
        return new Response(
          JSON.stringify({
            id: "ch_dm",
            type: 1,
            recipients: [{ id: USER_ID, username: "alice" }],
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      },
    });

    const textCh = await getDiscordChannel(rest, "ch_text");
    expect(textCh.permission_overwrites).toEqual([
      { id: ROLE_ANALYST, type: 0, allow: "1024", deny: "65536" },
    ]);

    const dmCh = await getDiscordChannel(rest, "ch_dm");
    expect(dmCh.recipients).toEqual([{ id: USER_ID, username: "alice" }]);
  });
});
