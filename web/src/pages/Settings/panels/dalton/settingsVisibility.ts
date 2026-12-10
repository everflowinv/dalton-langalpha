// Dalton Settings card & search visibility: the shared context type and every
// `canShowDalton*` predicate the upstream `sections.ts` gates entries with.
// Team Memory switch entry (team-memory-toggle) and Personal vs Team Management
// groups with minTier guards (settings-reorg) read these predicates.
import { hasRequiredCapability } from '@/hooks/useCapabilities';
import {
  canShowDaltonCosSharingCard,
  type DaltonSettingVisibilityContext,
} from './DaltonCosSharingCard';
import { canShowDaltonHomeTeamMemoryCard } from './DaltonHomeTeamMemoryCard';
import { canShowDaltonInviteAdminCard } from './DaltonInvitesCard';
import { canShowDaltonMembersCard } from './DaltonMembersCard';
import { canShowDaltonFeishuScopesCard } from './FeishuReadScopesCard';
import { canShowDaltonWeixinBindCard } from './weixinVisibility';
import { canShowDaltonWakeupsSetting } from './wakeupsVisibility';

/** Discord channels card & search visibility: requires verified admin tier and channel_discord capability. */
export function canShowDaltonDiscordChannelsCard(
  ctx?: DaltonSettingVisibilityContext | null,
): boolean {
  if (!ctx) return false;
  if (!hasRequiredCapability(ctx.capabilities, 'channel_discord')) return false;
  if (ctx.discordChannelsAdmin !== undefined) {
    return ctx.discordChannelsAdmin;
  }
  return ctx.callerTier === 'admin';
}

/** Global ops notification targets card & search visibility: requires admin tier, channel_gateway, and an enabled sub-channel. */
export function canShowDaltonOpsNotifyTargetsCard(
  ctx?: DaltonSettingVisibilityContext | null,
): boolean {
  if (!ctx || ctx.capabilitiesLoading) return false;
  if (ctx.callerTier !== 'admin') return false;
  if (!hasRequiredCapability(ctx.capabilities, 'channel_gateway')) return false;
  return hasRequiredCapability(ctx.capabilities, [
    'channel_feishu',
    'channel_discord',
    'channel_weixin',
  ]);
}

export {
  canShowDaltonCosSharingCard,
  canShowDaltonHomeTeamMemoryCard,
  canShowDaltonInviteAdminCard,
  canShowDaltonMembersCard,
  canShowDaltonFeishuScopesCard,
  canShowDaltonWeixinBindCard,
  canShowDaltonWakeupsSetting,
  type DaltonSettingVisibilityContext,
};
