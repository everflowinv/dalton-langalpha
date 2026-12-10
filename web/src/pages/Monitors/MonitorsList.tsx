import React, { useMemo, useState } from 'react';
import { Link, useNavigate } from 'react-router';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, ChevronDown, Clock, ExternalLink, FileText, Link2Off, RefreshCw, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { SidebarReveal } from '@/components/Sidebar/SidebarReveal';
import { toast } from '@/components/ui/use-toast';
import { ListEmpty, ListError, ListSkeleton, MetaText, SectionHeader, TagBadge } from '@/components/mcp/McpPrimitives';
import { useAuth } from '@/contexts/AuthContext';
import { useCapabilities } from '@/hooks/useCapabilities';
import { CapabilitiesUnread } from '@/components/dalton/CapabilitiesUnread';
import { useLocale } from '@/hooks/useLocale';
import { formatTimestamp } from '@/lib/format';
import { queryKeys } from '@/lib/queryKeys';
import ConfirmDialog from '@/components/ui/confirm-dialog';
import { unshareArtifact } from '@/pages/ChatAgent/utils/api/artifacts';
import { isHtmlFile } from '@/pages/ChatAgent/utils/filePaths';
import {
  deleteMonitor,
  listMonitors,
  listSharedDocuments,
  MONITOR_CATEGORIES,
  type MonitorCategory,
  type MonitorSummary,
  type SharedDocumentSummary,
} from './api';
import { MonitorVisibilityDialog } from './MonitorVisibilityDialog';
import {
  canDeleteMonitor,
  canEditMonitorVisibility,
  extractMonitorErrorDetail,
} from './monitorVisibility';
import './Monitors.css';
import '../Automations/Automations.css';

export function MonitorsList(): React.ReactElement {
  const { t } = useTranslation();
  const locale = useLocale();
  const navigate = useNavigate();
  const { userId } = useAuth();
  const queryClient = useQueryClient();
  const { hasCapability, isLoading: capsLoading } = useCapabilities();
  const dataJobsEnabled = hasCapability('data_jobs');
  const [revokeTarget, setRevokeTarget] = useState<SharedDocumentSummary | null>(null);
  const [revokingId, setRevokingId] = useState<string | null>(null);
  const [visibilityTarget, setVisibilityTarget] = useState<MonitorSummary | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<MonitorSummary | null>(null);
  const [deletingSlug, setDeletingSlug] = useState<string | null>(null);
  const { data, isLoading, isError, isFetching, refetch } = useQuery<MonitorSummary[]>({
    queryKey: queryKeys.daltonMonitors.list(),
    queryFn: listMonitors,
    staleTime: 30_000,
  });
  const sharedDocsQuery = useQuery<SharedDocumentSummary[]>({
    queryKey: queryKeys.daltonMonitors.sharedDocuments(),
    queryFn: listSharedDocuments,
    staleTime: 30_000,
  });

  const grouped = useMemo(() => {
    const map = new Map<MonitorCategory, MonitorSummary[]>();
    for (const cat of MONITOR_CATEGORIES) map.set(cat, []);
    for (const item of data ?? []) {
      if (!dataJobsEnabled && item.source_kind === 'data_job') continue;
      if (item.source_kind === 'workspace' && item.entry_path && !isHtmlFile(item.entry_path)) continue;
      const cat = MONITOR_CATEGORIES.includes(item.category) ? item.category : 'other';
      map.get(cat)!.push(item);
    }
    return MONITOR_CATEGORIES
      .map((cat) => ({ category: cat, items: map.get(cat) ?? [] }))
      .filter((group) => group.items.length > 0);
  }, [data, dataJobsEnabled]);

  const { sharedByMe, sharedWithMe } = useMemo(() => {
    const mine: SharedDocumentSummary[] = [];
    const others: SharedDocumentSummary[] = [];
    for (const doc of sharedDocsQuery.data ?? []) {
      if (doc.visibility === 'own' || (doc.entry_path && isHtmlFile(doc.entry_path)) || !doc.url) {
        continue;
      }
      const owned = typeof doc.is_owner === 'boolean'
        ? doc.is_owner
        : Boolean(userId && doc.owner_user_id === userId);
      if (owned) mine.push(doc);
      else others.push(doc);
    }
    return { sharedByMe: mine, sharedWithMe: others };
  }, [sharedDocsQuery.data, userId]);

  const hasSharedDocs = sharedByMe.length > 0 || sharedWithMe.length > 0;

  const handleConfirmRevoke = async () => {
    if (!revokeTarget) return;
    const target = revokeTarget;
    setRevokingId(target.artifact_id);
    try {
      await unshareArtifact(target.artifact_id);
      queryClient.setQueryData<SharedDocumentSummary[]>(
        queryKeys.daltonMonitors.sharedDocuments(),
        (prev) => (prev ?? []).filter((item) => item.artifact_id !== target.artifact_id),
      );
      void queryClient.invalidateQueries({ queryKey: queryKeys.daltonMonitors.all });
      if (target.workspace_id) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.artifacts.pathsIn(target.workspace_id) });
        void queryClient.invalidateQueries({ queryKey: queryKeys.shareLinks.byWorkspace(target.workspace_id) });
      }
      toast({ description: t('monitors:sharedDocuments.stopSharingSuccess') });
    } catch {
      toast({
        description: t('monitors:sharedDocuments.stopSharingFailed'),
        variant: 'destructive',
      });
    } finally {
      setRevokingId(null);
      setRevokeTarget(null);
    }
  };

  const handleConfirmDelete = async () => {
    if (!deleteTarget) return;
    const target = deleteTarget;
    setDeletingSlug(target.slug);
    try {
      await deleteMonitor(target.slug);
      queryClient.setQueryData<MonitorSummary[]>(
        queryKeys.daltonMonitors.list(),
        (prev) => (prev ?? []).filter((item) => item.monitor_id !== target.monitor_id),
      );
      queryClient.removeQueries({ queryKey: queryKeys.daltonMonitors.detail(target.slug) });
      if (target.artifact_id) {
        queryClient.setQueryData(queryKeys.daltonMonitors.byArtifact(target.artifact_id), null);
      }
      if (target.workspace_id) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.artifacts.pathsIn(target.workspace_id) });
        void queryClient.invalidateQueries({ queryKey: queryKeys.shareLinks.byWorkspace(target.workspace_id) });
      }
      void queryClient.invalidateQueries({ queryKey: queryKeys.daltonMonitors.all });
      toast({ description: t('monitors:deleteDialog.deletedToast') });
    } catch (err) {
      toast({
        description: extractMonitorErrorDetail(err) ?? t('monitors:deleteDialog.deleteFailed'),
        variant: 'destructive',
      });
    } finally {
      setDeletingSlug(null);
      setDeleteTarget(null);
    }
  };

  const renderSharedDocRow = (doc: SharedDocumentSummary, allowRevoke: boolean) => {
    const ownerLabel = doc.owner_name || doc.owner_email || doc.owner_user_id;
    const updatedTime = formatTimestamp(doc.updated_at, locale);
    const visibilityLabel = t(`monitors:sharedDocuments.visibility.${doc.visibility}`, {
      defaultValue: t(`monitors:visibility.${doc.visibility}`),
    });
    const isRevoking = revokingId === doc.artifact_id;

    return (
      <li
        key={doc.artifact_id}
        className="flex flex-col gap-2 px-4 py-3 sm:flex-row sm:items-center sm:justify-between"
        style={{ borderColor: 'var(--color-border-subtle)' }}
      >
        <div className="flex min-w-0 flex-1 items-start gap-2.5">
          <FileText
            className="mt-0.5 h-4 w-4 shrink-0"
            style={{ color: 'var(--color-text-tertiary)' }}
          />
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-2">
              <span
                className="truncate text-sm font-medium"
                style={{ color: 'var(--color-text-primary)' }}
                title={doc.entry_path}
              >
                {doc.file_name}
              </span>
              <TagBadge soft>{visibilityLabel}</TagBadge>
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-x-4 gap-y-0.5">
              <MetaText>
                {t('monitors:sharedDocuments.sharedBy', { owner: ownerLabel })}
              </MetaText>
              <MetaText>
                {t('monitors:sharedDocuments.updatedAt', { time: updatedTime })}
              </MetaText>
            </div>
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-2 self-start sm:self-center">
          <a
            href={doc.url}
            target="_blank"
            rel="noopener noreferrer"
            className="tap-target inline-flex h-8 shrink-0 items-center gap-1.5 rounded-md border px-2.5 text-xs font-medium transition-colors hover:bg-(--color-bg-hover)"
            style={{
              borderColor: 'var(--color-border-muted)',
              color: 'var(--color-text-primary)',
            }}
          >
            <ExternalLink className="h-3.5 w-3.5" />
            {t('monitors:sharedDocuments.openLink')}
          </a>
          {allowRevoke && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="tap-target h-8 gap-1.5 px-2.5 text-xs"
              disabled={isRevoking}
              onClick={() => setRevokeTarget(doc)}
            >
              <Link2Off className="h-3.5 w-3.5" />
              {t('monitors:sharedDocuments.stopSharing')}
            </Button>
          )}
        </div>
      </li>
    );
  };

  const refreshing = isFetching || sharedDocsQuery.isFetching;
  const handleRefresh = () => {
    void refetch();
    void sharedDocsQuery.refetch();
  };

  return (
    <div className="monitors-page automations-page">
      <div className="chrome-drag-strip" aria-hidden="true" />
      <div className="automations-frame">
        <header className="automations-header" style={{ flexWrap: 'nowrap' }}>
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-3">
              <SidebarReveal />
              <h1 className="title-font automations-title">
                {t('monitors:title')}
              </h1>
            </div>
            <p className="automations-tagline">
              {t('monitors:subtitle')}
            </p>
          </div>
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="tap-target h-8 gap-1.5 text-xs shrink-0"
            onClick={handleRefresh}
            disabled={refreshing}
          >
            <RefreshCw className={`h-3.5 w-3.5${refreshing ? ' animate-spin' : ''}`} />
            {t('monitors:refresh')}
          </Button>
        </header>
      </div>

      <div className="automations-body">
        <div className="automations-scroll">
          <div className="automations-frame flex flex-col gap-7">

          <CapabilitiesUnread ns="monitors" />
          {isLoading || capsLoading ? (
            <ListSkeleton rows={4} />
          ) : isError ? (
            <ListError onRetry={handleRefresh}>
              {t('monitors:loadFailed')}
            </ListError>
          ) : grouped.length === 0 ? (
            <ListEmpty>
              <p className="font-medium" style={{ color: 'var(--color-text-secondary)' }}>
                {t('monitors:emptyTitle')}
              </p>
              <p className="mt-1 text-xs">{t('monitors:emptyDesc')}</p>
            </ListEmpty>
          ) : (
            <div className="flex flex-col gap-7">
              {grouped.map((group) => (
                <section key={group.category} aria-label={t(`monitors:categories.${group.category}`)}>
                  <SectionHeader>
                    {t(`monitors:categories.${group.category}`)} ({group.items.length})
                  </SectionHeader>
                  <div className="mt-2.5 grid grid-cols-1 gap-3 md:grid-cols-2 lg:grid-cols-3">
                    {group.items.map((item) => {
                      const ownerLabel = item.owner_name || item.owner_email || item.owner_user_id;
                      const pageTime = formatTimestamp(item.updated_at, locale);
                      const dataTime = item.data_as_of ? formatTimestamp(item.data_as_of, locale) : null;
                      const canEditVisibility = canEditMonitorVisibility(item, userId);
                      const canDelete = canDeleteMonitor(item);
                      const targetPath = `/monitors/${encodeURIComponent(item.slug)}`;
                      return (
                        <div
                          key={item.monitor_id}
                          data-testid={`monitor-card-${item.slug}`}
                          onClick={(e) => {
                            const target = e.target as HTMLElement | null;
                            if (target?.closest('a, button')) return;
                            navigate(targetPath);
                          }}
                          className="monitor-card shell-box relative flex cursor-pointer flex-col justify-between gap-3 rounded-lg p-4 transition-colors hover:bg-(--color-bg-hover)"
                          style={{
                            backgroundColor: 'var(--color-shell-fill, var(--color-bg-card))',
                            borderColor: 'var(--color-shell-edge, var(--color-border-muted))',
                          }}
                        >
                          <div className="flex items-start justify-between gap-2 min-w-0">
                            <Link
                              to={targetPath}
                              className='min-w-0 flex-1 text-left outline-hidden after:absolute after:inset-0 after:rounded-lg after:content-[""] focus-visible:after:ring-2 focus-visible:after:ring-inset focus-visible:after:ring-(--color-focus-ring)'
                              style={{ color: 'var(--color-text-primary)' }}
                            >
                              <span className="line-clamp-2 text-sm font-medium leading-snug">
                                {item.title}
                              </span>
                            </Link>
                            <div className="flex shrink-0 items-center gap-1.5">
                              {canEditVisibility ? (
                                <button
                                  type="button"
                                  data-testid={`monitor-card-visibility-${item.slug}`}
                                  onClick={() => setVisibilityTarget(item)}
                                  title={t('monitors:visibilityDialog.trigger')}
                                  aria-label={t('monitors:visibilityDialog.editAria', {
                                    title: item.title,
                                    visibility: t(`monitors:visibility.${item.visibility}`),
                                  })}
                                  className="tap-target relative z-10 inline-flex shrink-0 items-center gap-1 rounded border px-1.5 py-0.5 text-[0.625rem] font-medium transition-colors hover:bg-(--color-bg-hover)"
                                  style={{
                                    borderColor: 'var(--color-border-muted)',
                                    backgroundColor: 'var(--tag-badge-fill, var(--color-bg-tag))',
                                    color: 'var(--color-text-secondary)',
                                  }}
                                >
                                  <span>{t(`monitors:visibility.${item.visibility}`)}</span>
                                  <ChevronDown className="h-2.5 w-2.5 shrink-0 opacity-75" />
                                </button>
                              ) : (
                                <TagBadge soft>
                                  {t(`monitors:visibility.${item.visibility}`)}
                                </TagBadge>
                              )}
                            </div>
                          </div>

                          <div className={canDelete ? 'flex flex-col gap-1 pr-6' : 'flex flex-col gap-1'}>
                            <MetaText>{t('monitors:ownerLabel', { owner: ownerLabel })}</MetaText>
                            <MetaText>{t('monitors:pageUpdatedAt', { time: pageTime })}</MetaText>
                            {dataTime && (
                              <MetaText>{t('monitors:dataUpdatedAt', { time: dataTime })}</MetaText>
                            )}
                            {item.source_kind === 'data_job' && (
                              <MetaText>{t('monitors:visibilityManagedByDataJob')}</MetaText>
                            )}
                            {item.source_lag_waiting ? (
                              <span
                                data-testid={`monitor-card-waiting-source-${item.slug}`}
                                className="inline-flex items-center gap-1 text-[0.6875rem]"
                                style={{ color: 'var(--color-warning)' }}
                              >
                                <Clock className="h-3 w-3 shrink-0" />
                                {item.source_lag_next_retry_time
                                  ? t('monitors:waitingForSourceWithRetry', {
                                      time: item.source_lag_next_retry_time,
                                    })
                                  : t('monitors:waitingForSource')}
                              </span>
                            ) : (
                              item.last_publish_error &&
                              item.last_publish_failed_at && (
                                <span
                                  className="inline-flex items-center gap-1 text-[0.6875rem]"
                                  style={{ color: 'var(--color-warning)' }}
                                >
                                  <AlertTriangle className="h-3 w-3 shrink-0" />
                                  {t('monitors:lastPublishFailed', {
                                    time: formatTimestamp(item.last_publish_failed_at, locale),
                                  })}
                                </span>
                              )
                            )}
                          </div>
                          {canDelete && (
                            <button
                              type="button"
                              data-testid={`monitor-card-delete-${item.slug}`}
                              onClick={() => setDeleteTarget(item)}
                              title={t('monitors:deleteDialog.deleteAria', {
                                title: item.title,
                              })}
                              aria-label={t('monitors:deleteDialog.deleteAria', {
                                title: item.title,
                              })}
                              className="monitor-card-remove"
                            >
                              <X size={12} />
                            </button>
                          )}
                        </div>
                      );
                    })}
                  </div>
                </section>
              ))}
            </div>
          )}

          {hasSharedDocs && (
            <section
              aria-label={t('monitors:sharedDocuments.title')}
              data-testid="shared-documents-section"
              className="flex flex-col gap-5 pt-2"
            >
              <SectionHeader>
                {t('monitors:sharedDocuments.title')} ({sharedByMe.length + sharedWithMe.length})
              </SectionHeader>

              {sharedByMe.length > 0 && (
                <div data-testid="shared-documents-by-me" className="flex flex-col gap-2">
                  <h3
                    className="text-xs font-semibold uppercase tracking-wide"
                    style={{ color: 'var(--color-text-secondary)' }}
                  >
                    {t('monitors:sharedDocuments.sharedByMe')} ({sharedByMe.length})
                  </h3>
                  <ul
                    className="shell-box divide-y rounded-lg"
                    style={{
                      backgroundColor: 'var(--color-shell-fill, var(--color-bg-card))',
                      borderColor: 'var(--color-shell-edge, var(--color-border-muted))',
                    }}
                  >
                    {sharedByMe.map((doc) => renderSharedDocRow(doc, true))}
                  </ul>
                </div>
              )}

              {sharedWithMe.length > 0 && (
                <div data-testid="shared-documents-with-me" className="flex flex-col gap-2">
                  <h3
                    className="text-xs font-semibold uppercase tracking-wide"
                    style={{ color: 'var(--color-text-secondary)' }}
                  >
                    {t('monitors:sharedDocuments.sharedWithMe')} ({sharedWithMe.length})
                  </h3>
                  <ul
                    className="shell-box divide-y rounded-lg"
                    style={{
                      backgroundColor: 'var(--color-shell-fill, var(--color-bg-card))',
                      borderColor: 'var(--color-shell-edge, var(--color-border-muted))',
                    }}
                  >
                    {sharedWithMe.map((doc) => renderSharedDocRow(doc, false))}
                  </ul>
                </div>
              )}
            </section>
          )}
          </div>
        </div>
      </div>

      <MonitorVisibilityDialog
        open={visibilityTarget !== null}
        monitor={visibilityTarget}
        onClose={() => setVisibilityTarget(null)}
      />

      <ConfirmDialog
        open={revokeTarget !== null}
        onOpenChange={(open) => {
          if (!open && revokingId === null) setRevokeTarget(null);
        }}
        title={t('monitors:sharedDocuments.stopSharingConfirmTitle')}
        message={t('monitors:sharedDocuments.stopSharingConfirmMessage', {
          name: revokeTarget?.file_name ?? '',
        })}
        confirmLabel={t('monitors:sharedDocuments.stopSharingConfirmButton')}
        confirmDisabled={revokingId !== null}
        onConfirm={handleConfirmRevoke}
      />

      <ConfirmDialog
        open={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open && deletingSlug === null) setDeleteTarget(null);
        }}
        title={t('monitors:deleteDialog.title')}
        message={t('monitors:deleteDialog.message', {
          title: deleteTarget?.title ?? '',
        })}
        confirmLabel={
          deletingSlug !== null
            ? t('monitors:deleteDialog.confirming')
            : t('monitors:deleteDialog.confirm')
        }
        confirmDisabled={deletingSlug !== null}
        onConfirm={handleConfirmDelete}
      />
    </div>
  );
}
