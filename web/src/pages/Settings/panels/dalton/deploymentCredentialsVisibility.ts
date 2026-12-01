import { hasRequiredCapability } from '@/hooks/useCapabilities';
import type { DaltonSettingVisibilityContext } from './DaltonCosSharingCard';

/**
 * Append channel-specific search terms to the Deployment Credentials entry strictly
 * when the corresponding capability is active so Core default search stays neutral.
 */
export function buildDeploymentCredentialsSearchKeywords(
  baseKeywords: string,
  ctx?: DaltonSettingVisibilityContext | null,
): string {
  const extra: string[] = [];
  const hasChannelGateway = hasRequiredCapability(ctx?.capabilities, 'channel_gateway');
  const hasFeishu = hasRequiredCapability(ctx?.capabilities, 'channel_feishu');
  const hasDiscord = hasRequiredCapability(ctx?.capabilities, 'channel_discord');
  const hasWeixin = hasRequiredCapability(ctx?.capabilities, 'channel_weixin');
  if (hasChannelGateway) {
    extra.push('渠道 渠道网关 消息渠道 飞书机器人 feishu Discord discord 微信 weixin wechat channel gateway');
  } else {
    if (hasFeishu || hasDiscord || hasWeixin) {
      extra.push('渠道 渠道网关 channel gateway');
    }
    if (hasFeishu) {
      extra.push('飞书 feishu 飞书机器人');
    }
    if (hasDiscord) {
      extra.push('Discord discord');
    }
    if (hasWeixin) {
      extra.push('微信 weixin wechat');
    }
  }
  return extra.length > 0 ? `${baseKeywords} ${extra.join(' ')}`.trim() : baseKeywords;
}
