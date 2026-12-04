import { useTranslation } from 'react-i18next';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useCapabilities } from '@/hooks/useCapabilities';
import { DaltonLoadingRow } from '@/components/dalton/primitives';
import { DaltonDiscordChannelsCard } from './DaltonDiscordChannelsCard';
import { DaltonFeishuGroupsCard } from './DaltonFeishuGroupsCard';
import { DaltonNotifyTargetsCard } from './DaltonNotifyTargetsCard';
import { DaltonOpsNotifyTargetsCard } from './DaltonOpsNotifyTargetsCard';
import { DaltonSystemJobsCard } from './DaltonSystemJobsCard';
import { DaltonWeixinBotCard } from './DaltonWeixinBotCard';

/**
 * Team Management -> Team Channels & Ops panel:
 * - Admin-only: Global ops notification destinations, Team WeChat channel management, Discord report channels, manual notify target override.
 * - Internal+: Feishu team groups, team research system jobs.
 */
export function DaltonTeamOpsPanel() {
  const { t } = useTranslation();
  const { isAdmin } = useCallerIdentity();
  const { hasCapability, isLoading: capsLoading } = useCapabilities();
  const canChannelGateway = hasCapability('channel_gateway');
  const canChannelFeishu = hasCapability('channel_feishu');
  const canChannelDiscord = hasCapability('channel_discord');
  const canChannelWeixin = hasCapability('channel_weixin');
  const canDataJobs = hasCapability('data_jobs');
  const hasAnyChannel = canChannelFeishu || canChannelDiscord || canChannelWeixin;

  if (capsLoading) {
    return <DaltonLoadingRow label={t('dalton.common.loading')} />;
  }

  return (
    <div className="space-y-8">
      {isAdmin && canChannelGateway && hasAnyChannel && <DaltonOpsNotifyTargetsCard />}
      {isAdmin && canChannelWeixin && <DaltonWeixinBotCard />}
      {canChannelFeishu && <DaltonFeishuGroupsCard />}
      {isAdmin && canChannelDiscord && <DaltonDiscordChannelsCard />}
      {canDataJobs && <DaltonSystemJobsCard />}
      {isAdmin && hasAnyChannel && (
        <DaltonNotifyTargetsCard allowManualInput />
      )}
    </div>
  );
}
