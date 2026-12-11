import type { TFunction } from 'i18next';
import type { AutomationHistoryEntry } from '@/types/automation';

/**
 * Localized label for a modification-history entry's approval source when
 * approved via a channel button, or null otherwise.
 */
export function formatHistoryApprovalSource(
  entry: Pick<AutomationHistoryEntry, 'approved_via'> | null | undefined,
  t: TFunction,
): string | null {
  if (entry?.approved_via === 'channel_button') {
    return t('automation:historyApprovedViaChannelButton');
  }
  return null;
}

/**
 * Localized notice when an HITL confirmation was already settled from another
 * client (`already_settled_in_channel` / `already_settled`).
 */
export function channelSettledRefusalNotice(
  errorInfo: Record<string, unknown> | undefined,
  t: (key: string) => string,
): string | null {
  const code = typeof errorInfo?.code === 'string' ? errorInfo.code : '';
  if (code === 'already_settled_in_channel' || code === 'already_settled') {
    return t('automation:channelApprovalAlreadySettled');
  }
  return null;
}
