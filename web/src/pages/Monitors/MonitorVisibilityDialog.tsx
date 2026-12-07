import React, { useEffect, useRef, useState, type RefObject } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { apiErrorDetail, formatApiErrorDetail, isForbiddenError } from '@/api/errors';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from '@/components/ui/dialog';
import { Loader } from '@/components/ui/loader';
import { toast } from '@/components/ui/use-toast';
import { useAuth } from '@/contexts/AuthContext';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { refreshArtifactRecord } from '@/lib/artifactCache';
import { queryKeys } from '@/lib/queryKeys';
import ConfirmDialog from '@/pages/Dashboard/components/ConfirmDialog';
import {
  getMonitorDetail,
  listCompanyMembers,
  updateMonitor,
  type CompanyMemberOption,
  type MonitorDetail,
  type MonitorSummary,
  type MonitorVisibility,
} from './api';
import { MonitorVisibilityFields } from './MonitorVisibilityFields';
import {
  canEditMonitorVisibility,
  resolveEffectiveMonitorVisibility,
  useMonitorPublicAllowed,
} from './monitorVisibility';

function sameMemberSet(a: readonly string[], b: readonly string[]): boolean {
  const setA = new Set(a);
  const setB = new Set(b);
  if (setA.size !== setB.size) return false;
  for (const id of setA) {
    if (!setB.has(id)) return false;
  }
  return true;
}

export interface MonitorVisibilityDialogProps {
  open: boolean;
  monitor: MonitorSummary | null;
  onClose: () => void;
  onUpdated?: (detail: MonitorDetail) => void;
}

export function MonitorVisibilityDialog({
  open,
  monitor,
  onClose,
  onUpdated,
}: MonitorVisibilityDialogProps): React.ReactElement {
  const busyRef = useRef(false);
  const isOpen = open && monitor !== null;

  return (
    <Dialog
      open={isOpen}
      onOpenChange={(nextOpen) => {
        if (!nextOpen && !busyRef.current) {
          onClose();
        }
      }}
    >
      <DialogContent
        className="sm:max-w-md"
        style={{
          backgroundColor: 'var(--color-shell-float, var(--color-bg-page))',
          borderColor: 'var(--color-shell-edge, var(--color-border-muted))',
        }}
      >
        {isOpen && (
          <MonitorVisibilityForm
            key={monitor.monitor_id}
            open={isOpen}
            monitor={monitor}
            busyRef={busyRef}
            onClose={onClose}
            onUpdated={onUpdated}
          />
        )}
      </DialogContent>
    </Dialog>
  );
}

function MonitorVisibilityForm({
  open,
  monitor,
  busyRef,
  onClose,
  onUpdated,
}: {
  open: boolean;
  monitor: MonitorSummary;
  busyRef: RefObject<boolean>;
  onClose: () => void;
  onUpdated?: (detail: MonitorDetail) => void;
}): React.ReactElement {
  const { t } = useTranslation();
  const qc = useQueryClient();
  const { userId } = useAuth();
  const identity = useCallerIdentity({ revalidateOnOpen: true, open });

  const [loadAttempt, setLoadAttempt] = useState(0);
  const [detailState, setDetailState] = useState<{
    attempt: number;
    status: 'loading' | 'ready' | 'error';
    monitor: MonitorSummary | null;
  }>({ attempt: 0, status: 'loading', monitor: null });

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    void getMonitorDetail(monitor.slug)
      .then((detail) => {
        if (cancelled) return;
        qc.setQueryData<MonitorDetail>(queryKeys.daltonMonitors.detail(monitor.slug), detail);
        setDetailState({ attempt: loadAttempt, status: 'ready', monitor: detail.monitor });
      })
      .catch(() => {
        if (cancelled) return;
        setDetailState({ attempt: loadAttempt, status: 'error', monitor: null });
      });
    return () => {
      cancelled = true;
    };
  }, [open, monitor.slug, loadAttempt, qc]);

  const detailLoading = detailState.attempt !== loadAttempt || detailState.status === 'loading';
  const detailError = detailState.attempt === loadAttempt && detailState.status === 'error';
  const freshMonitor =
    detailState.attempt === loadAttempt && detailState.status === 'ready'
      ? detailState.monitor
      : null;

  const isExternal = identity.isExternal;
  const isAdmin = identity.canPublishPublic;
  const isIdentityBlocked = identity.status !== 'ready' || identity.isConfirming;
  const publicLinksAllowed = useMonitorPublicAllowed(
    freshMonitor?.workspace_id ?? monitor.workspace_id,
  );
  const canEditFresh = freshMonitor !== null && canEditMonitorVisibility(freshMonitor, userId);

  const [visibilityDraft, setVisibilityDraft] = useState<MonitorVisibility | null>(null);
  const [membersDraft, setMembersDraft] = useState<string[] | null>(null);
  const [saving, setSaving] = useState(false);
  const [publicConfirmOpen, setPublicConfirmOpen] = useState(false);
  const [publicReselectRequired, setPublicReselectRequired] = useState(false);

  const prevReadyTierRef = useRef<string | null>(identity.status === 'ready' ? identity.tier : null);
  useEffect(() => {
    if (identity.status !== 'ready') {
      setPublicConfirmOpen(false);
      return;
    }
    const prevTier = prevReadyTierRef.current;
    prevReadyTierRef.current = identity.tier;
    if (prevTier === 'admin' && identity.tier === 'internal') {
      setPublicConfirmOpen(false);
      if (visibilityDraft === 'public' || freshMonitor?.visibility === 'public') {
        setVisibilityDraft(null);
        setPublicReselectRequired(true);
      }
    } else if (identity.tier === 'external') {
      setPublicConfirmOpen(false);
      setPublicReselectRequired(false);
      setMembersDraft(null);
      if (visibilityDraft !== null && visibilityDraft !== 'own') {
        setVisibilityDraft(null);
      }
    } else if (identity.tier === 'admin') {
      setPublicReselectRequired(false);
    }
  }, [identity.status, identity.tier, visibilityDraft, freshMonitor?.visibility]);

  useEffect(() => {
    busyRef.current = saving;
  }, [saving, busyRef]);

  const rawVisibility: MonitorVisibility | null =
    freshMonitor === null
      ? null
      : publicReselectRequired && visibilityDraft === null
        ? null
        : (visibilityDraft ?? freshMonitor.visibility);
  const effectiveVisibility =
    freshMonitor === null
      ? null
      : resolveEffectiveMonitorVisibility({
          visibility: rawVisibility,
          isExternal,
          isAdmin,
          publicAllowed: publicLinksAllowed,
        });
  const effectiveMembers = membersDraft ?? freshMonitor?.member_user_ids ?? [];

  const companyMembersQuery = useQuery<CompanyMemberOption[]>({
    queryKey: queryKeys.daltonMonitors.companyMembers(),
    queryFn: listCompanyMembers,
    enabled:
      open &&
      freshMonitor !== null &&
      canEditFresh &&
      identity.status === 'ready' &&
      !isExternal &&
      effectiveVisibility === 'members',
    staleTime: 60_000,
  });

  const membersInvalid = effectiveVisibility === 'members' && effectiveMembers.length === 0;
  const hasChanges =
    freshMonitor !== null &&
    effectiveVisibility !== null &&
    (effectiveVisibility !== freshMonitor.visibility ||
      (effectiveVisibility === 'members' &&
        !sameMemberSet(effectiveMembers, freshMonitor.member_user_ids ?? [])));

  const canSave =
    !saving &&
    !isIdentityBlocked &&
    !detailLoading &&
    !detailError &&
    canEditFresh &&
    effectiveVisibility !== null &&
    !membersInvalid &&
    hasChanges;

  const handleVisibilityChange = (next: MonitorVisibility) => {
    setVisibilityDraft(next);
    setPublicReselectRequired(false);
  };

  const handleToggleMember = (memberId: string) => {
    const latest = identity.getLatestIdentity();
    if (
      saving ||
      !canEditFresh ||
      latest.isConfirming ||
      latest.status !== 'ready' ||
      latest.isExternal
    ) {
      return;
    }
    const next = effectiveMembers.includes(memberId)
      ? effectiveMembers.filter((id) => id !== memberId)
      : [...effectiveMembers, memberId];
    setMembersDraft(next);
  };

  const executeSave = async () => {
    const latest = identity.getLatestIdentity();
    if (latest.isConfirming || latest.status !== 'ready') return;
    if (!freshMonitor || !canSave || effectiveVisibility === null) return;
    if (latest.isExternal && effectiveVisibility !== 'own') return;
    if (effectiveVisibility === 'public' && (!latest.canPublishPublic || !publicLinksAllowed)) return;

    setSaving(true);
    try {
      const updated = await updateMonitor(freshMonitor.slug, {
        visibility: effectiveVisibility,
        member_user_ids: effectiveVisibility === 'members' ? effectiveMembers : [],
      });
      qc.setQueryData<MonitorDetail>(queryKeys.daltonMonitors.detail(freshMonitor.slug), updated);
      qc.setQueryData<MonitorSummary[]>(queryKeys.daltonMonitors.list(), (prev) =>
        prev?.map((item) => (item.monitor_id === updated.monitor.monitor_id ? updated.monitor : item)),
      );
      const artifactId = updated.monitor.artifact_id ?? freshMonitor.artifact_id;
      const workspaceId = updated.monitor.workspace_id ?? freshMonitor.workspace_id;
      if (artifactId) {
        qc.setQueryData(queryKeys.daltonMonitors.byArtifact(artifactId), updated.monitor);
        refreshArtifactRecord(qc, { artifactId, workspaceId: workspaceId ?? undefined });
      } else if (workspaceId) {
        void qc.invalidateQueries({ queryKey: queryKeys.artifacts.pathsIn(workspaceId) });
        void qc.invalidateQueries({ queryKey: queryKeys.shareLinks.byWorkspace(workspaceId) });
      }
      void qc.invalidateQueries({ queryKey: queryKeys.daltonMonitors.all });
      toast({ description: t('monitors:visibilityDialog.savedToast') });
      onUpdated?.(updated);
      onClose();
    } catch (err) {
      if (isForbiddenError(err)) {
        void identity.revalidate();
      }
      const description =
        isForbiddenError(err) && apiErrorDetail(err) != null
          ? formatApiErrorDetail(err)
          : t('monitors:visibilityDialog.saveFailed');
      toast({ description, variant: 'destructive' });
    } finally {
      setSaving(false);
    }
  };

  const handleSave = () => {
    const latest = identity.getLatestIdentity();
    if (latest.isConfirming || latest.status !== 'ready') return;
    if (!freshMonitor || !canSave || effectiveVisibility === null) return;
    if (effectiveVisibility === 'public' && freshMonitor.visibility !== 'public') {
      if (!latest.canPublishPublic || !publicLinksAllowed) return;
      setPublicConfirmOpen(true);
      return;
    }
    void executeSave();
  };

  const displayTitle = freshMonitor?.title ?? monitor.title;

  return (
    <>
      <DialogTitle
        className="flex min-w-0 pr-6 text-base font-semibold"
        style={{ color: 'var(--color-text-primary)' }}
      >
        <span className="truncate">{t('monitors:visibilityDialog.title')}</span>
      </DialogTitle>
      <DialogDescription className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
        {t('monitors:visibilityDialog.description', { title: displayTitle })}
      </DialogDescription>

      <div className="flex flex-col gap-4 pt-1">
        {identity.isConfirming && (
          <div
            role="status"
            className="flex items-center gap-2 rounded-md border px-3 py-2 text-xs"
            style={{ borderColor: 'var(--color-border-muted)', color: 'var(--color-text-secondary)' }}
          >
            <Loader size={12} className="text-(--color-text-tertiary)" />
            <span>{t('monitors:dialog.confirmingIdentity')}</span>
          </div>
        )}
        {!identity.isConfirming && identity.status === 'error' && (
          <div
            role="alert"
            className="flex items-center justify-between gap-2 rounded-md border px-3 py-2 text-xs"
            style={{ borderColor: 'var(--color-border-muted)', color: 'var(--color-warning)' }}
          >
            <span>{t('monitors:dialog.identityFailed')}</span>
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-6 px-2 text-xs"
              onClick={() => void identity.revalidate()}
            >
              {t('common.retry')}
            </Button>
          </div>
        )}

        <div
          className="flex flex-col gap-3 rounded-lg border p-3"
          style={{ borderColor: 'var(--color-border-muted)', backgroundColor: 'var(--color-bg-card)' }}
        >
          {detailLoading ? (
            <div className="flex items-center gap-2 py-2 text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
              <Loader size={14} />
              <span>{t('common.loading')}</span>
            </div>
          ) : detailError || !freshMonitor ? (
            <div
              role="alert"
              className="flex items-center justify-between gap-2 text-xs"
              style={{ color: 'var(--color-warning)' }}
            >
              <span>{t('monitors:loadFailed')}</span>
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="h-6 px-2 text-xs"
                onClick={() => setLoadAttempt((n) => n + 1)}
              >
                {t('common.retry')}
              </Button>
            </div>
          ) : (
            <MonitorVisibilityFields
              value={effectiveVisibility}
              onChange={handleVisibilityChange}
              selectedMembers={effectiveMembers}
              onToggleMember={handleToggleMember}
              companyMembers={companyMembersQuery.data ?? []}
              companyMembersLoading={companyMembersQuery.isLoading}
              companyMembersError={companyMembersQuery.isError}
              onRetryCompanyMembers={() => void companyMembersQuery.refetch()}
              isExternal={isExternal}
              isAdmin={isAdmin}
              publicAllowed={publicLinksAllowed}
              disabled={saving || isIdentityBlocked || !canEditFresh}
              membersInvalid={membersInvalid}
              visibilityNotices={
                <>
                  {publicReselectRequired && effectiveVisibility === null && (
                    <p className="text-[0.6875rem]" role="note" style={{ color: 'var(--color-warning)' }}>
                      {t('monitors:dialog.adminDowngradedReselectHint')}
                    </p>
                  )}
                  {identity.isInternal &&
                    (!isAdmin || !publicLinksAllowed) &&
                    !publicReselectRequired &&
                    freshMonitor.visibility === 'public' &&
                    effectiveVisibility === null && (
                      <p className="text-[0.6875rem]" role="note" style={{ color: 'var(--color-warning)' }}>
                        {t('monitors:dialog.nonAdminPublicDowngradeHint')}
                      </p>
                    )}
                </>
              }
            />
          )}
        </div>

        <div className="flex items-center justify-end gap-2 pt-1">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => {
              if (!saving) onClose();
            }}
            disabled={saving}
          >
            {t('common.cancel')}
          </Button>
          <Button
            type="button"
            size="sm"
            className="gap-1.5"
            onClick={handleSave}
            disabled={!canSave}
          >
            {saving && <Loader size={14} style={{ color: 'inherit' }} />}
            {t('monitors:visibilityDialog.save')}
          </Button>
        </div>
      </div>

      <ConfirmDialog
        open={publicConfirmOpen}
        onOpenChange={setPublicConfirmOpen}
        title={t('monitors:dialog.publicConfirmTitle')}
        message={t('monitors:dialog.publicConfirmMessage')}
        confirmLabel={t('monitors:dialog.publicConfirmButton')}
        confirmDisabled={isIdentityBlocked || saving}
        onConfirm={executeSave}
      />
    </>
  );
}
