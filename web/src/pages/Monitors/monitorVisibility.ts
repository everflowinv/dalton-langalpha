import { apiErrorDetail, apiErrorDetailMessage, apiValidationErrors } from '@/api/errors';
import type { SegmentedOption } from '@/components/ui/segmented-control';
import { useAccount } from '@/hooks/useAccount';
import { useShareOut } from '@/hooks/useSharedWorkspaces';
import { useUser } from '@/hooks/useUser';
import { RULE, allows } from '@/lib/accountRules';
import type { MonitorSummary, MonitorVisibility } from './api';

export function canEditMonitorVisibility(
  monitor: Pick<MonitorSummary, 'source_kind' | 'can_manage' | 'owner_user_id'>,
  currentUserId: string | null | undefined,
  publicMode = false,
): boolean {
  if (publicMode) return false;
  if (monitor.source_kind === 'data_job') return false;
  if (!monitor.can_manage) return false;
  const uid = currentUserId?.trim();
  const ownerId = monitor.owner_user_id?.trim();
  return Boolean(uid && ownerId && uid === ownerId);
}

export function canDeleteMonitor(
  monitor: Pick<MonitorSummary, 'source_kind' | 'can_manage'>,
  publicMode = false,
): boolean {
  if (publicMode) return false;
  if (monitor.source_kind === 'data_job') return false;
  return Boolean(monitor.can_manage);
}

export function extractMonitorErrorDetail(err: unknown): string | null {
  const invalid = apiValidationErrors(err);
  if (invalid.length > 0) {
    return invalid.map((e) => (e.loc ? `${e.loc}: ${e.message}` : e.message)).join('; ');
  }
  const objectMessage = apiErrorDetailMessage(err)?.trim();
  if (objectMessage) return objectMessage;
  const detail = apiErrorDetail(err);
  if (typeof detail === 'string') {
    const trimmed = detail.trim();
    return trimmed ? trimmed : null;
  }
  return null;
}

export function useMonitorPublicAllowed(workspaceId: string | null | undefined): boolean {
  const { user, isLoading, isError } = useUser();
  const { policy, unknown, suspended } = useAccount();
  const shareOut = useShareOut(workspaceId);
  if (isLoading || isError || !user || !policy) {
    return false;
  }
  return !suspended && !unknown && allows(policy, RULE.publicLinks) && shareOut === null;
}

export function getMonitorVisibilityOptions({
  isExternal,
  isAdmin,
  publicAllowed = true,
  t,
}: {
  isExternal: boolean;
  isAdmin: boolean;
  publicAllowed?: boolean;
  t: (key: string) => string;
}): SegmentedOption<MonitorVisibility>[] {
  if (isExternal) {
    return [{ value: 'own', label: t('monitors:visibility.own') }];
  }
  const options: SegmentedOption<MonitorVisibility>[] = [
    { value: 'own', label: t('monitors:visibility.own') },
    { value: 'members', label: t('monitors:visibility.members') },
    { value: 'company', label: t('monitors:visibility.company') },
  ];
  if (isAdmin && publicAllowed) {
    options.push({ value: 'public', label: t('monitors:visibility.public') });
  }
  return options;
}

export function resolveEffectiveMonitorVisibility({
  visibility,
  isExternal,
  isAdmin,
  publicAllowed = true,
}: {
  visibility: MonitorVisibility | null;
  isExternal: boolean;
  isAdmin: boolean;
  publicAllowed?: boolean;
}): MonitorVisibility | null {
  if (isExternal) {
    return 'own';
  }
  if (visibility === null) {
    return null;
  }
  if ((!isAdmin || !publicAllowed) && visibility === 'public') {
    return null;
  }
  return visibility;
}
