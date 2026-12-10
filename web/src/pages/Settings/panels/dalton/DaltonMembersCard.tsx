import { useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ChevronDown, ChevronRight } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import {
  apiErrorObject,
  apiErrorStatus,
  isForbiddenError,
} from '@/api/errors';
import { Button } from '@/components/ui/button';
import { isDaltonAuth } from '@/config/daltonAuth';
import { useAuth } from '@/contexts/AuthContext';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useLocale } from '@/hooks/useLocale';
import { formatTimestamp } from '@/lib/format';
import { queryKeys } from '@/lib/queryKeys';
import ConfirmDialog from '@/components/ui/confirm-dialog';
import {
  fetchDaltonMembers,
  removeDaltonMember,
  restoreDaltonMember,
  updateDaltonMemberTier,
  type DaltonMemberItem,
  type DaltonMemberRemovalMode,
  type DaltonMemberTier,
  type DaltonRemovedMemberItem,
} from '@/pages/Settings/utils/daltonApi';
import type { DaltonSettingVisibilityContext } from './DaltonCosSharingCard';
import { MemberRemoveDialog } from './MemberRemoveDialog';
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

const ERROR_CODE_KEYS: Record<string, string> = {
  self: 'settings:dalton.members.errSelf',
  last_admin: 'settings:dalton.members.errLastAdmin',
  credential_holder: 'settings:dalton.members.errCredentialHolder',
  internal_keep_unavailable: 'settings:dalton.members.errInternalKeepUnavailable',
  removal_mode_changed: 'settings:dalton.members.errRemovalModeChanged',
  home_handback_pending: 'settings:dalton.members.errHomeHandbackPending',
  already_removed: 'settings:dalton.members.errAlreadyRemoved',
  record_changed: 'settings:dalton.members.errRecordChanged',
  expired: 'settings:dalton.members.errExpired',
  not_restorable: 'settings:dalton.members.errNotRestorable',
  member_removed: 'settings:dalton.members.errMemberRemoved',
  admin_required: 'settings:dalton.members.errAdminRequired',
  session_auth_required: 'settings:dalton.members.errAdminSessionRequired',
  login_mode_required: 'settings:dalton.members.errAdminSessionRequired',
  admin_session_required: 'settings:dalton.members.errAdminSessionRequired',
};

interface PendingTierChange {
  member: DaltonMemberItem;
  nextTier: DaltonMemberTier;
}

function useSafeCurrentUserId(): string | null {
  try {
    return useAuth().userId ?? null;
  } catch {
    return null;
  }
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
  const currentUserId = useSafeCurrentUserId();
  const queryClient = useQueryClient();

  const allowed = ctx
    ? isDaltonMembersSettingVisible(ctx)
    : isDaltonAuth && identity.isAdmin;

  const [pendingChange, setPendingChange] = useState<PendingTierChange | null>(null);
  const [pendingRemove, setPendingRemove] = useState<DaltonMemberItem | null>(null);
  const [removeDialogSession, setRemoveDialogSession] = useState(0);
  const [removedSectionOpen, setRemovedSectionOpen] = useState(false);
  const [savedMessage, setSavedMessage] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const membersQuery = useQuery({
    queryKey: queryKeys.dalton.members(),
    queryFn: fetchDaltonMembers,
    enabled: allowed,
  });

  const members = useMemo(
    () => membersQuery.data?.members ?? [],
    [membersQuery.data?.members],
  );
  const removedMembers = useMemo(
    () => membersQuery.data?.removed_members ?? [],
    [membersQuery.data?.removed_members],
  );
  const internalTransferEnabled = Boolean(membersQuery.data?.internal_transfer_enabled);

  const adminCount = useMemo(
    () => members.filter((m) => m.tier === 'admin').length,
    [members],
  );

  const { trashedMembers, sealedMembers, transferringMembers } = useMemo(() => {
    const trashed: DaltonRemovedMemberItem[] = [];
    const sealed: DaltonRemovedMemberItem[] = [];
    const transferring: DaltonRemovedMemberItem[] = [];
    for (const item of removedMembers) {
      if (item.phase === 'sealed') {
        sealed.push(item);
      } else if (item.phase === 'transferring') {
        transferring.push(item);
      } else {
        trashed.push(item);
      }
    }
    return {
      trashedMembers: trashed,
      sealedMembers: sealed,
      transferringMembers: transferring,
    };
  }, [removedMembers]);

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

  const handleMutationError = (err: unknown, fallbackKey: string) => {
    setSavedMessage(null);
    const status = apiErrorStatus(err);
    if (isForbiddenError(err)) {
      void identity.revalidate();
    }
    if (status === 409) {
      void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.members() });
    }
    const detailObj = apiErrorObject(err);
    const code = typeof detailObj?.code === 'string' ? detailObj.code : null;
    if (code && code in ERROR_CODE_KEYS) {
      setErrorMessage(t(ERROR_CODE_KEYS[code]));
      return;
    }
    setErrorMessage(t(fallbackKey));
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
    onError: (err) => handleMutationError(err, 'settings:dalton.members.saveFailed'),
  });

  const removeMutation = useMutation({
    mutationFn: ({
      userId,
      keepData,
      expectedMode,
    }: {
      userId: string;
      keepData: boolean;
      expectedMode: DaltonMemberRemovalMode;
    }) => removeDaltonMember(userId, keepData, expectedMode),
    onSuccess: (res) => {
      const removed = res.removed_member;
      const name = removed.display_name || removed.name || removed.email || removed.user_id;
      setPendingRemove(null);
      setErrorMessage(null);
      setRemovedSectionOpen(true);
      setSavedMessage(
        removed.phase === 'sealed'
          ? t('settings:dalton.members.removeSuccessSealed', { name })
          : removed.phase === 'transferring'
            ? t('settings:dalton.members.removeSuccessTransferring', { name })
            : t('settings:dalton.members.removeSuccessTrashed', { name }),
      );
      void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.members() });
    },
    onError: (err) => {
      setPendingRemove(null);
      handleMutationError(err, 'settings:dalton.members.removeFailed');
    },
  });

  const restoreMutation = useMutation({
    mutationFn: ({ userId, removalId }: { userId: string; removalId: string }) =>
      restoreDaltonMember(userId, removalId),
    onSuccess: (res) => {
      const restored = res.member;
      const name = restored.display_name || restored.name || restored.email || restored.user_id;
      setErrorMessage(null);
      setSavedMessage(t('settings:dalton.members.restoreSuccess', { name }));
      void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.members() });
    },
    onError: (err) => handleMutationError(err, 'settings:dalton.members.restoreFailed'),
  });

  if (!allowed) {
    return null;
  }

  const canWrite =
    identity.status === 'ready' && !identity.isConfirming && identity.isAdmin;
  const isMutating =
    updateMutation.isPending || removeMutation.isPending || restoreMutation.isPending;

  const getRemoveDisabledReason = (member: DaltonMemberItem): string | null => {
    if (currentUserId && member.user_id === currentUserId) {
      return t('settings:dalton.members.removeDisabledSelf');
    }
    if (member.is_credential_holder) {
      return t('settings:dalton.members.removeDisabledHolder');
    }
    if (member.tier === 'admin' && adminCount <= 1) {
      return t('settings:dalton.members.removeDisabledLastAdmin');
    }
    return null;
  };

  const handleSelectChange = (member: DaltonMemberItem, nextTier: DaltonMemberTier) => {
    if (nextTier === member.tier || !canWrite || isMutating) {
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

  const handleConfirmRemove = async (
    keepData: boolean,
    expectedMode: DaltonMemberRemovalMode,
  ) => {
    if (!pendingRemove) return;
    const latest = identity.getLatestIdentity();
    if (latest.isConfirming || latest.status !== 'ready' || !latest.isAdmin) {
      return;
    }
    const targetId = pendingRemove.user_id;
    try {
      await removeMutation.mutateAsync({ userId: targetId, keepData, expectedMode });
    } catch {
      /* handled in onError */
    }
  };

  const handleRestore = async (item: DaltonRemovedMemberItem) => {
    if (!canWrite || isMutating || !item.removal_id) return;
    const latest = identity.getLatestIdentity();
    if (latest.isConfirming || latest.status !== 'ready' || !latest.isAdmin) {
      return;
    }
    setSavedMessage(null);
    setErrorMessage(null);
    try {
      await restoreMutation.mutateAsync({
        userId: item.user_id,
        removalId: item.removal_id,
      });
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

  const renderRemovedRow = (item: DaltonRemovedMemberItem) => {
    const displayName = item.display_name || item.name || item.email || item.user_id;
    const showEmail = Boolean(item.email && item.email !== displayName);
    const isRestoringThis =
      restoreMutation.isPending && restoreMutation.variables?.userId === item.user_id;
    const isExpiringSoon =
      item.phase === 'trashed' && item.days_remaining != null && item.days_remaining <= 0;
    const canRestore =
      item.phase === 'sealed' || (item.phase === 'trashed' && !isExpiringSoon);
    const restoreLabel =
      item.phase === 'sealed'
        ? t('settings:dalton.members.restoreMemberAction')
        : t('settings:dalton.members.undoRemoveAction');

    const statusBadge =
      item.phase === 'sealed' ? (
        <DaltonStatusBadge tone="neutral" label={t('settings:dalton.members.phaseSealed')} />
      ) : item.phase === 'purging' ? (
        <DaltonStatusBadge tone="warning" label={t('settings:dalton.members.phasePurging')} />
      ) : item.phase === 'transferring' ? (
        <DaltonStatusBadge tone="accent" label={t('settings:dalton.members.phaseTransferring')} />
      ) : isExpiringSoon ? (
        <DaltonStatusBadge tone="warning" label={t('settings:dalton.members.phaseExpiringSoon')} />
      ) : (
        <DaltonStatusBadge
          tone="warning"
          label={
            item.days_remaining != null
              ? t('settings:dalton.members.daysRemaining', { days: item.days_remaining })
              : t('settings:dalton.members.phaseTrashed')
          }
        />
      );

    return (
      <DaltonItemRow
        key={item.removal_id || item.user_id}
        testId={`dalton-removed-member-row-${item.user_id}`}
        leading={
          <DaltonStatusBadge
            tone={TIER_TONE[item.previous_tier] ?? 'neutral'}
            label={tierLabel(item.previous_tier)}
          />
        }
        title={
          <span className="inline-flex flex-wrap items-center gap-2 min-w-0">
            <span className="max-md:break-words">{displayName}</span>
            {statusBadge}
          </span>
        }
        meta={
          <span className="flex flex-wrap gap-x-3 gap-y-0.5">
            {showEmail && <span>{item.email}</span>}
            {item.removed_at && (
              <span>
                {t('settings:dalton.members.removedAt')}: {formatTimestamp(item.removed_at, locale)}
              </span>
            )}
          </span>
        }
        trailing={
          canRestore ? (
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={!canWrite || isMutating}
              onClick={() => void handleRestore(item)}
              data-testid={`dalton-member-restore-${item.user_id}`}
              className="h-9 md:h-8 text-xs"
            >
              {isRestoringThis ? t('settings:dalton.members.restoringAction') : restoreLabel}
            </Button>
          ) : undefined
        }
      />
    );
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
        <>
          <DaltonKeyValueList isEmpty={members.length === 0} empty={t('settings:dalton.members.empty')}>
            {members.map((member) => {
              const displayName =
                member.display_name || member.name || member.email || member.user_id;
              const showEmail = Boolean(member.email && member.email !== displayName);
              const sourceText = grantorLabel(member.granted_by);
              const isUpdatingThis =
                updateMutation.isPending && updateMutation.variables?.userId === member.user_id;
              const removeDisabledReason = getRemoveDisabledReason(member);
              const removeDisabled = !canWrite || isMutating || Boolean(removeDisabledReason);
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
                    <>
                      <select
                        aria-label={t('settings:dalton.members.tierSelectAria', { name: displayName })}
                        data-testid={`dalton-member-tier-${member.user_id}`}
                        value={member.tier}
                        onChange={(e) =>
                          handleSelectChange(member, e.target.value as DaltonMemberTier)
                        }
                        disabled={!canWrite || isMutating || isUpdatingThis}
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
                      <span title={removeDisabledReason ?? undefined} className="inline-flex">
                        <Button
                          type="button"
                          variant="outline"
                          tone="danger"
                          size="sm"
                          disabled={removeDisabled}
                          title={removeDisabledReason ?? undefined}
                          aria-label={t('settings:dalton.members.removeAria', { name: displayName })}
                          data-testid={`dalton-member-remove-${member.user_id}`}
                          onClick={() => {
                            if (removeDisabled) return;
                            setSavedMessage(null);
                            setErrorMessage(null);
                            setRemoveDialogSession((n) => n + 1);
                            setPendingRemove(member);
                          }}
                          className="h-9 md:h-8 text-xs"
                        >
                          {t('settings:dalton.members.removeAction')}
                        </Button>
                      </span>
                    </>
                  }
                />
              );
            })}
          </DaltonKeyValueList>

          {removedMembers.length > 0 && (
            <div className="pt-1 space-y-2" data-testid="dalton-removed-members-wrapper">
              <button
                type="button"
                aria-expanded={removedSectionOpen}
                data-testid="dalton-removed-members-toggle"
                onClick={() => setRemovedSectionOpen((prev) => !prev)}
                className="flex items-center gap-1.5 text-xs font-medium py-1 hover:opacity-80"
                style={{ color: 'var(--color-text-secondary)' }}
              >
                {removedSectionOpen ? (
                  <ChevronDown className="h-3.5 w-3.5 shrink-0" />
                ) : (
                  <ChevronRight className="h-3.5 w-3.5 shrink-0" />
                )}
                <span>
                  {t('settings:dalton.members.removedSectionTitle', {
                    count: removedMembers.length,
                  })}
                </span>
              </button>

              {removedSectionOpen && (
                <div className="space-y-3" data-testid="dalton-removed-members-section">
                  {trashedMembers.length > 0 && (
                    <div className="space-y-1.5" data-testid="dalton-removed-trash-group">
                      <div
                        className="text-xs font-medium"
                        style={{ color: 'var(--color-text-secondary)' }}
                      >
                        {t('settings:dalton.members.trashGroupTitle')}
                      </div>
                      <DaltonKeyValueList>
                        {trashedMembers.map(renderRemovedRow)}
                      </DaltonKeyValueList>
                    </div>
                  )}

                  {sealedMembers.length > 0 && (
                    <div className="space-y-1.5" data-testid="dalton-removed-sealed-group">
                      <div
                        className="text-xs font-medium"
                        style={{ color: 'var(--color-text-secondary)' }}
                      >
                        {t('settings:dalton.members.sealedGroupTitle')}
                      </div>
                      <DaltonKeyValueList>
                        {sealedMembers.map(renderRemovedRow)}
                      </DaltonKeyValueList>
                    </div>
                  )}

                  {transferringMembers.length > 0 && (
                    <div className="space-y-1.5" data-testid="dalton-removed-transferring-group">
                      <div
                        className="text-xs font-medium"
                        style={{ color: 'var(--color-text-secondary)' }}
                      >
                        {t('settings:dalton.members.transferringGroupTitle')}
                      </div>
                      <DaltonKeyValueList>
                        {transferringMembers.map(renderRemovedRow)}
                      </DaltonKeyValueList>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </>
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

      <MemberRemoveDialog
        key={removeDialogSession}
        member={pendingRemove}
        internalTransferEnabled={internalTransferEnabled}
        busy={removeMutation.isPending}
        confirmDisabled={!canWrite || isMutating}
        onConfirm={handleConfirmRemove}
        onOpenChange={(open) => {
          if (!open && !removeMutation.isPending) setPendingRemove(null);
        }}
      />
    </DaltonSettingsCard>
  );
}
