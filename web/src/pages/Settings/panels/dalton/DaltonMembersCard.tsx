import { useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import {
  apiErrorDetail,
  apiErrorStatus,
  formatApiErrorDetail,
  isForbiddenError,
} from '@/api/errors';
import { isDaltonAuth } from '@/config/daltonAuth';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useLocale } from '@/hooks/useLocale';
import { formatTimestamp } from '@/lib/format';
import { queryKeys } from '@/lib/queryKeys';
import ConfirmDialog from '@/pages/Dashboard/components/ConfirmDialog';
import {
  fetchDaltonMembers,
  updateDaltonMemberTier,
  type DaltonMemberItem,
  type DaltonMemberTier,
} from '@/pages/Settings/utils/daltonApi';
import type { DaltonSettingVisibilityContext } from './DaltonCosSharingCard';
import {
  DaltonInlineNotice,
  DaltonItemRow,
  DaltonKeyValueList,
  DaltonLoadingRow,
  DaltonRefreshButton,
  DaltonSettingsCard,
  DaltonStatusBadge,
  type DaltonStatusTone,
} from '@/components/dalton/primitives';

export function canShowDaltonMembersCard(
  ctx?: DaltonSettingVisibilityContext | null,
): boolean {
  return isDaltonAuth && ctx?.callerTier === 'admin';
}

export const isDaltonMembersSettingVisible = canShowDaltonMembersCard;

const TIER_TONE: Record<DaltonMemberTier, DaltonStatusTone> = {
  admin: 'accent',
  internal: 'success',
  external: 'neutral',
};

const KNOWN_GRANTOR_KEYS: Record<string, string> = {
  env_import: 'settings:dalton.members.sourceEnvImport',
  bootstrap: 'settings:dalton.members.sourceBootstrap',
  member_seed: 'settings:dalton.members.sourceFirstLogin',
  invite_redeem: 'settings:dalton.members.sourceInvite',
  invite: 'settings:dalton.members.sourceInvite',
  cli: 'settings:dalton.members.sourceCli',
};

interface PendingTierChange {
  member: DaltonMemberItem;
  nextTier: DaltonMemberTier;
}

/** Admin-only team member list and per-member access tier editor. */
export function DaltonMembersCard({
  ctx,
}: {
  ctx?: DaltonSettingVisibilityContext | null;
}) {
  const { t } = useTranslation('settings');
  const locale = useLocale();
  const identity = useCallerIdentity();
  const queryClient = useQueryClient();

  const allowed = ctx
    ? isDaltonMembersSettingVisible(ctx)
    : isDaltonAuth && identity.isAdmin;

  const [pendingChange, setPendingChange] = useState<PendingTierChange | null>(null);
  const [savedMessage, setSavedMessage] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const membersQuery = useQuery({
    queryKey: queryKeys.dalton.members(),
    queryFn: fetchDaltonMembers,
    enabled: allowed,
  });

  const members = membersQuery.data?.members ?? [];

  const displayNameById = useMemo(() => {
    const map = new Map<string, string>();
    for (const m of members) {
      map.set(m.user_id, m.display_name || m.name || m.email || m.user_id);
    }
    return map;
  }, [members]);

  const tierLabel = (tier: DaltonMemberTier): string => {
    switch (tier) {
      case 'admin':
        return t('settings:dalton.members.tierAdmin');
      case 'internal':
        return t('settings:dalton.members.tierInternal');
      case 'external':
        return t('settings:dalton.members.tierExternal');
    }
  };

  const grantorLabel = (grantedBy: string | null): string | null => {
    if (!grantedBy) return null;
    const key = KNOWN_GRANTOR_KEYS[grantedBy];
    if (key) return t(key);
    return displayNameById.get(grantedBy) ?? grantedBy;
  };

  const updateMutation = useMutation({
    mutationFn: ({ userId, tier }: { userId: string; tier: DaltonMemberTier }) =>
      updateDaltonMemberTier(userId, tier),
    onSuccess: (res) => {
      const updated = res.member;
      const name = updated.display_name || updated.name || updated.email || updated.user_id;
      setErrorMessage(null);
      setSavedMessage(
        t('settings:dalton.members.savedNotice', {
          name,
          tier: tierLabel(updated.tier),
        }),
      );
      void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.members() });
    },
    onError: (err) => {
      setSavedMessage(null);
      const status = apiErrorStatus(err);
      if (isForbiddenError(err)) {
        void identity.revalidate();
      }
      if (status === 409 || isForbiddenError(err)) {
        const detail = apiErrorDetail(err);
        setErrorMessage(
          detail != null ? formatApiErrorDetail(err) : t('settings:dalton.members.saveFailed'),
        );
        return;
      }
      setErrorMessage(t('settings:dalton.members.saveFailed'));
    },
  });

  if (!allowed) {
    return null;
  }

  const canWrite =
    identity.status === 'ready' && !identity.isConfirming && identity.isAdmin;

  const handleSelectChange = (member: DaltonMemberItem, nextTier: DaltonMemberTier) => {
    if (nextTier === member.tier || !canWrite || updateMutation.isPending) {
      return;
    }
    setSavedMessage(null);
    setErrorMessage(null);
    setPendingChange({ member, nextTier });
  };

  const handleConfirmTierChange = async () => {
    if (!pendingChange) return;
    const latest = identity.getLatestIdentity();
    if (latest.isConfirming || latest.status !== 'ready' || !latest.isAdmin) {
      return;
    }
    const { member, nextTier } = pendingChange;
    try {
      await updateMutation.mutateAsync({ userId: member.user_id, tier: nextTier });
    } catch {
      /* handled in onError */
    }
  };

  const confirmMessage = (change: PendingTierChange | null): string => {
    if (!change) return '';
    const name =
      change.member.display_name ||
      change.member.name ||
      change.member.email ||
      change.member.user_id;
    switch (change.nextTier) {
      case 'external':
        return t('settings:dalton.members.confirmToExternal', { name });
      case 'internal':
        return t('settings:dalton.members.confirmToInternal', { name });
      case 'admin':
        return t('settings:dalton.members.confirmToAdmin', { name });
    }
  };

  return (
    <DaltonSettingsCard
      id="dalton-members"
      testId="dalton-members-card"
      title={t('settings:dalton.members.title')}
      description={t('settings:dalton.members.subtitle')}
      layout="padded"
      bodyClassName="space-y-3"
      action={
        <DaltonRefreshButton
          busy={membersQuery.isFetching}
          label={t('settings:dalton.members.refresh')}
          onClick={() => void membersQuery.refetch()}
          testId="dalton-members-refresh"
        />
      }
    >
      {savedMessage && (
        <DaltonInlineNotice tone="success" testId="dalton-members-saved">
          {savedMessage}
        </DaltonInlineNotice>
      )}
      {errorMessage && (
        <DaltonInlineNotice tone="error" testId="dalton-members-error">
          {errorMessage}
        </DaltonInlineNotice>
      )}

      {membersQuery.isLoading ? (
        <DaltonLoadingRow label={t('settings:dalton.members.loading')} />
      ) : membersQuery.isError ? (
        <DaltonInlineNotice tone="error" testId="dalton-members-load-error">
          {t('settings:dalton.members.loadFailed')}
        </DaltonInlineNotice>
      ) : (
        <DaltonKeyValueList isEmpty={members.length === 0} empty={t('settings:dalton.members.empty')}>
          {members.map((member) => {
            const displayName =
              member.display_name || member.name || member.email || member.user_id;
            const showEmail = Boolean(member.email && member.email !== displayName);
            const sourceText = grantorLabel(member.granted_by);
            const isUpdatingThis =
              updateMutation.isPending && updateMutation.variables?.userId === member.user_id;
            return (
              <DaltonItemRow
                key={member.user_id}
                testId={`dalton-member-row-${member.user_id}`}
                leading={
                  <DaltonStatusBadge
                    tone={TIER_TONE[member.tier] ?? 'neutral'}
                    label={tierLabel(member.tier)}
                  />
                }
                title={
                  <span className="inline-flex flex-wrap items-center gap-2 min-w-0">
                    <span className="max-md:break-words">{displayName}</span>
                    {member.is_credential_holder && (
                      <DaltonStatusBadge
                        tone="neutral"
                        label={t('settings:dalton.members.credentialHolderBadge')}
                      />
                    )}
                  </span>
                }
                meta={
                  <span className="flex flex-wrap gap-x-3 gap-y-0.5">
                    {showEmail && <span>{member.email}</span>}
                    {sourceText && (
                      <span>
                        {t('settings:dalton.members.colSource')}: {sourceText}
                      </span>
                    )}
                    {member.updated_at && (
                      <span>
                        {t('settings:dalton.members.colUpdatedAt')}:{' '}
                        {formatTimestamp(member.updated_at, locale)}
                      </span>
                    )}
                  </span>
                }
                trailing={
                  <select
                    aria-label={t('settings:dalton.members.tierSelectAria', { name: displayName })}
                    data-testid={`dalton-member-tier-${member.user_id}`}
                    value={member.tier}
                    onChange={(e) =>
                      handleSelectChange(member, e.target.value as DaltonMemberTier)
                    }
                    disabled={!canWrite || updateMutation.isPending || isUpdatingThis}
                    className="h-9 md:h-8 max-w-full rounded-md border px-2 text-xs"
                    style={{
                      backgroundColor: 'var(--color-bg-card)',
                      borderColor: 'var(--color-border-muted)',
                      color: 'var(--color-text-primary)',
                    }}
                  >
                    <option value="admin">{t('settings:dalton.members.tierAdmin')}</option>
                    <option value="internal">{t('settings:dalton.members.tierInternal')}</option>
                    <option value="external">{t('settings:dalton.members.tierExternal')}</option>
                  </select>
                }
              />
            );
          })}
        </DaltonKeyValueList>
      )}

      <ConfirmDialog
        open={pendingChange !== null}
        title={t('settings:dalton.members.confirmTitle')}
        message={confirmMessage(pendingChange)}
        confirmLabel={t('settings:dalton.members.confirmAction')}
        cancelLabel={t('settings:dalton.members.cancelAction')}
        confirmDisabled={!canWrite || updateMutation.isPending}
        onConfirm={handleConfirmTierChange}
        onOpenChange={(open) => {
          if (!open) setPendingChange(null);
        }}
      />
    </DaltonSettingsCard>
  );
}
