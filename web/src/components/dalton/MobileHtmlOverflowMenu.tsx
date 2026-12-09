/**
 * Complete mobile HTML overflow menu: owner ArtifactMenu, comment / send-all,
 * dashboard pin, versions / update, and file actions. FileHeaderActions renders
 * it on mobile; visibility comes from the same HeaderActionFlags as desktop.
 */
import React, { useEffect, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { ArrowUp, Check, ChevronDown, Code2, Download, Eye, ExternalLink, FileDown, History, House, Link2, Link2Off, MessageSquare, MessageSquarePlus, MoreHorizontal, Pencil, Pin, PinOff, RefreshCw, Settings2 } from 'lucide-react';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
} from '@/components/ui/dropdown-menu';
import { useTranslation } from 'react-i18next';
import { useLocale } from '@/hooks/useLocale';
import { ALL, refreshArtifactComments } from '@/lib/artifactCache';
import { usePinPageAsDashboard } from '@/lib/dashboards';
import { shortMonthDay } from '@/lib/format';
import { cn } from '@/lib/utils';
import { sharedSeq, useArtifactComments, useArtifactRecord } from '@/hooks/useArtifact';
import { targetFor as artifactTargetFor } from '@/lib/artifactTarget';
import { useWorkspaceFolders } from '@/pages/ChatAgent/contexts/WorkspaceContext';
import { openComments } from '@/pages/ChatAgent/components/artifactComments/commentModel';
import { queuedBatches, refusalReason, sendBatches } from '@/pages/ChatAgent/components/artifactComments/commentSends';
import { useCommentDestinations } from '@/pages/ChatAgent/components/artifactComments/useCommentDestinations';
import { useArtifactCrumbsState } from '@/pages/ChatAgent/components/filePanel/ArtifactCrumbs';
import type { PanelAccess } from '@/pages/ChatAgent/components/filePanel/types';
import { OUTCOME_MS, summarizeSendAllOutcome } from '@/pages/ChatAgent/components/viewers/html/comments/CommentTools';
import { useCommentSurface } from '@/pages/ChatAgent/components/viewers/html/comments/commentSurface';
import {
  PDF_SCALE_CHOICES,
  useArtifactMenuState,
  type HeaderActionFlags,
  type MobileHtmlTools,
} from '@/pages/ChatAgent/components/FileHeaderActions';

const MOBILE_LIVE_VERSION = 'live';

export function MobileHtmlOverflowMenu({
  workspaceId,
  selectedFile,
  linkedDocPath,
  isPendingHtmlDoc,
  onOpenDocAsTab,
  access,
  actions,
  openPublish,
  openUnshareOnly,
  htmlSource,
  onToggleHtmlSource,
  openUrl,
  onStartEdit,
  download,
  downloadPending,
  onExportHtmlPdf,
  pdfBranding,
  onTogglePdfBranding,
  pdfPageNumbers,
  onTogglePdfPageNumbers,
  pdfScale,
  onSelectPdfScale,
  mobileHtmlTools,
}: {
  workspaceId: string;
  selectedFile: string;
  // DALTON-HOOK(mobile-web): linked document path and pending flag derived from HtmlFrameDocState
  linkedDocPath: string | null;
  isPendingHtmlDoc: boolean;
  onOpenDocAsTab: ((path: string) => void) | null;
  access: PanelAccess;
  actions: HeaderActionFlags;
  openPublish: ((path: string) => void) | null;
  openUnshareOnly: ((path: string) => void) | null;
  htmlSource: boolean;
  onToggleHtmlSource: (() => void) | null;
  openUrl: string | null;
  onStartEdit: () => void;
  download: () => void;
  downloadPending: boolean;
  onExportHtmlPdf: () => Promise<void>;
  pdfBranding: boolean;
  onTogglePdfBranding: () => void;
  pdfPageNumbers: boolean;
  onTogglePdfPageNumbers: () => void;
  pdfScale: number;
  onSelectPdfScale: (scale: number) => void;
  mobileHtmlTools: MobileHtmlTools | null;
}): React.ReactElement {
  const { t } = useTranslation();
  const locale = useLocale();
  const queryClient = useQueryClient();
  const root = useWorkspaceFolders()?.rootDir;
  const isOwner = access.kind === 'owner';
  // DALTON-HOOK(mobile-web): reuse linkedDocPath resolved from unified HtmlFrameDocState
  const isLinkedDoc = Boolean(linkedDocPath);
  const commentDocPath = isLinkedDoc && linkedDocPath ? linkedDocPath : selectedFile;

  const versionView = !isLinkedDoc ? (mobileHtmlTools?.versionView ?? null) : null;
  const menu = useArtifactMenuState({
    workspaceId,
    path: selectedFile,
    enabled: isOwner && !isLinkedDoc,
    fallbackArtifact: versionView?.record ?? null,
  });
  const commentDocTarget = artifactTargetFor('file', commentDocPath, root);
  const { data: linkedArtifact } = useArtifactRecord(
    isOwner && isLinkedDoc ? workspaceId : null,
    isLinkedDoc ? commentDocTarget : null,
  );
  const artifact = !isLinkedDoc ? menu.artifact : null;
  const commentArtifactId = isLinkedDoc ? (linkedArtifact?.artifact_id ?? null) : menu.artifactId;
  const { targetFor: commentTargetFor } = useCommentDestinations(
    isOwner && isLinkedDoc ? workspaceId : '',
    commentDocTarget,
  );
  const commentsQuery = useArtifactComments(mobileHtmlTools ? commentArtifactId : null);
  const comments = commentsQuery.data ?? [];
  const openCount = openComments(comments).length;
  const queued = comments.filter((c) => c.status === 'open' && c.delivery === 'queued' && !c.thread_hidden);
  const [sendingAll, setSendingAll] = useState(false);
  const [sendAllNotice, setSendAllNotice] = useState('');
  const [versionsOpen, setVersionsOpen] = useState(false);
  const [pdfOptionsOpen, setPdfOptionsOpen] = useState(false);
  const pickedVersionRef = useRef(false);

  useEffect(() => {
    if (!sendAllNotice) return;
    const timer = window.setTimeout(() => setSendAllNotice(''), OUTCOME_MS);
    return () => window.clearTimeout(timer);
  }, [sendAllNotice]);

  const pin = usePinPageAsDashboard(
    selectedFile,
    { workspaceId, threadId: mobileHtmlTools?.threadId ?? null },
    root,
  );

  // DALTON-HOOK(mobile-web): reuse desktop ArtifactCrumbs state & in-place Update handler verbatim
  const viewingVersion = versionView?.version ?? null;
  const updatedTo = versionView?.updatedTo ?? null;
  const announcing = updatedTo !== null;
  const crumbs = useArtifactCrumbsState({
    artifact,
    version: viewingVersion,
    onReview: () => openPublish?.(selectedFile),
    readAt: mobileHtmlTools?.readAt ?? null,
    enabled: Boolean(!isLinkedDoc && actions.showArtifactCrumbs && versionView),
    updateDisabled: isPendingHtmlDoc,
  });
  const latestSeq = crumbs.latest;
  const shared = crumbs.shared;
  const visitorsAt = sharedSeq(artifact);
  const refused = crumbs.refused;
  const changed = crumbs.changed;
  const versionList = versionView?.versions ?? [];

  const versionFaceLabel = viewingVersion === null
    ? visitorsAt > 0
      ? t('artifact.publishedVersion', { seq: visitorsAt })
      : shared ? t('publish:published') : t('artifact.unsharedVersion', { seq: latestSeq })
    : announcing
      ? t('filePanel:pageUpdated', { seq: viewingVersion })
      : t('filePanel:pageVersion', { seq: viewingVersion });
  const baseVersionAria = viewingVersion === null
    ? t('artifact.liveStatusName', { status: versionFaceLabel })
    : announcing
      ? versionFaceLabel
      : t('filePanel:pageVersionName', { seq: viewingVersion });
  const versionStatusNote = refused
    ? t('artifact.legacyRefused')
    : changed
      ? t('artifact.changedSince')
      : null;
  const versionStatusFullNote = refused
    ? t('publish:legacyRefused')
    : changed
      ? t('publish:changedSince', { seq: visitorsAt > 0 ? visitorsAt : latestSeq })
      : null;
  const versionTriggerAriaLabel = [
    t('filePanel:pageVersions'),
    baseVersionAria,
    versionStatusNote,
  ].filter(Boolean).join(' · ');

  // DALTON-HOOK(mobile-web): comment mode, list state, and Send All handler with live-region announcement
  // DALTON-HOOK(artifact-publishing-off): hide write/send items in mobile menu when comments are deployment-disabled
  const { readOnly: commentSurfaceReadOnly, allowCleanup: commentSurfaceAllowCleanup } = useCommentSurface();
  const hideCommentWrites = commentSurfaceReadOnly === true && commentSurfaceAllowCleanup === true;
  const commentMode = !commentSurfaceReadOnly && mobileHtmlTools ? mobileHtmlTools.ui.modeTab === mobileHtmlTools.tabId : false;
  const commentListOpen = mobileHtmlTools ? mobileHtmlTools.ui.listTab === mobileHtmlTools.tabId : false;
  const handleSendAll = () => {
    if (sendingAll || !mobileHtmlTools || !commentArtifactId) return;
    const waiting = queued
      .filter((c) => mobileHtmlTools.ui.sends.get(c.comment_id)?.phase !== 'sending')
      .map((c) => ({ ...c, workspace_id: workspaceId }));
    const batches = queuedBatches(waiting, isLinkedDoc ? commentTargetFor : menu.targetFor);
    if (batches.length === 0) return;
    setSendingAll(true);
    setSendAllNotice('');
    void sendBatches(batches, {
      sender: menu.sender,
      sends: mobileHtmlTools.ui.sends,
      reasonOf: (err) => refusalReason(t, err, true),
    }).then((outcomes) => {
      setSendingAll(false);
      const summary = summarizeSendAllOutcome(t, locale, outcomes, menu.sender);
      setSendAllNotice([summary.sent, summary.refused].filter(Boolean).join(' · '));
      refreshArtifactComments(queryClient, [{ artifactId: commentArtifactId, workspaceId }], ALL);
    });
  };

  const hasVersionSection = Boolean(!isLinkedDoc && versionView && crumbs.visible);
  const hasOwnerPublishSection = Boolean(!isLinkedDoc && (actions.showPublish || actions.showUnshareOnly));
  const hasSecondarySection = Boolean(!isLinkedDoc && (actions.showToggleHtmlSource || actions.showOpenUrl || actions.showEdit || actions.showDownload));

  return (
    <>
      {/* DALTON-HOOK(mobile-web): keep ArtifactCrumbs UpdateReview mounted outside DropdownMenuContent so closing the menu on click still finishes in-place publish */}
      {crumbs.reviewNode}
      {/* DALTON-HOOK(mobile-web): persistent sr-only status announcements for Send All outcome and version updates */}
      <span className="sr-only" role="status" data-testid="file-header-mobile-send-all-status">{sendAllNotice}</span>
      <span className="sr-only" role="status" data-testid="file-header-mobile-version-status">{announcing ? versionFaceLabel : ''}</span>
      <DropdownMenu
        modal={false}
        onOpenChange={(open) => {
          if (!open) {
            setVersionsOpen(false);
            setPdfOptionsOpen(false);
          }
        }}
      >
        <DropdownMenuTrigger asChild>
          {/* DALTON-HOOK(mobile-web): single mobile HTML More trigger with data-artifact-version-picker so opening Versions keeps an active comment draft */}
          <button
            type="button"
            className="file-panel-icon-btn tap-target"
            aria-label={t('common.more')}
            title={t('common.more')}
            data-testid="file-header-mobile-more"
            data-artifact-version-picker={mobileHtmlTools ? '' : undefined}
          >
            <MoreHorizontal className="h-4 w-4" />
          </button>
        </DropdownMenuTrigger>
        <DropdownMenuContent
          align="end"
          sideOffset={4}
          className="min-w-56 max-w-[min(18rem,calc(100vw-1rem))] max-h-[min(70dvh,30rem)] overflow-y-auto"
          data-testid="file-header-mobile-more-menu"
          data-artifact-version-picker={mobileHtmlTools ? '' : undefined}
          onCloseAutoFocus={(e) => {
            if (!pickedVersionRef.current) return;
            pickedVersionRef.current = false;
            const field = document.querySelector<HTMLTextAreaElement>('textarea[data-page-draft]');
            if (!field) return;
            e.preventDefault();
            field.focus({ preventScroll: true });
            field.setSelectionRange(field.value.length, field.value.length);
          }}
        >
          {/* DALTON-HOOK(mobile-web): when viewing an in-frame linked report B inside tab A, offer only "Open in its own tab" + comments */}
          {isLinkedDoc && linkedDocPath && (
            <>
              {onOpenDocAsTab && (
                <DropdownMenuItem
                  onSelect={() => onOpenDocAsTab(linkedDocPath)}
                  data-testid="file-header-mobile-open-doc-tab"
                >
                  <ExternalLink className="h-3.5 w-3.5" />
                  <span className="flex-1">{t('filePanel:openReportInTab')}</span>
                </DropdownMenuItem>
              )}
              {onOpenDocAsTab && actions.showCommentTools && mobileHtmlTools && <DropdownMenuSeparator />}
            </>
          )}

          {actions.showCommentTools && mobileHtmlTools && (
            <>
              {/* DALTON-HOOK(artifact-publishing-off): hide point-and-click comment entry when deployment switch is off */}
              {!hideCommentWrites && (
                <DropdownMenuItem
                  disabled={mobileHtmlTools.modeDisabled || commentSurfaceReadOnly}
                  onSelect={() => mobileHtmlTools.ui.setMode(mobileHtmlTools.tabId, !commentMode)}
                  data-testid="file-header-mobile-comment"
                >
                  <MessageSquarePlus className="h-3.5 w-3.5" />
                  <span className="flex-1">{t('pageViewer:comments.comment')}</span>
                  {commentMode && <Check className="h-3.5 w-3.5" />}
                </DropdownMenuItem>
              )}
              <DropdownMenuItem
                onSelect={() => mobileHtmlTools.ui.setList(mobileHtmlTools.tabId, !commentListOpen)}
                data-testid="file-header-mobile-comment-list"
              >
                <MessageSquare className="h-3.5 w-3.5" />
                <span className="flex-1">
                  {openCount > 0 ? `${t('pageViewer:comments.listTitle')} (${openCount})` : t('pageViewer:comments.listTitle')}
                </span>
                {commentListOpen && <Check className="h-3.5 w-3.5" />}
              </DropdownMenuItem>
              {/* DALTON-HOOK(mobile-web): batch-send queued comments from mobile More menu */}
              {!commentSurfaceReadOnly && queued.length > 0 && (
                <DropdownMenuItem
                  disabled={sendingAll}
                  onSelect={handleSendAll}
                  data-testid="file-header-mobile-send-all"
                >
                  <ArrowUp className="h-3.5 w-3.5" />
                  <span className="flex-1">
                    {sendingAll
                      ? t('pageViewer:comments.sending')
                      : `${t('pageViewer:comments.sendAll')} (${queued.length})`}
                  </span>
                </DropdownMenuItem>
              )}
              {!isLinkedDoc && actions.showPinDashboard && (
                <DropdownMenuItem
                  disabled={pin.pending || isPendingHtmlDoc}
                  onSelect={pin.pinIt}
                  data-testid="file-header-mobile-pin-dashboard"
                >
                  <House className="h-3.5 w-3.5" style={pin.pinned ? { color: 'var(--color-accent-primary)' } : undefined} />
                  <span className="flex-1">
                    {pin.pinned ? t('customDashboard:isDashboard') : t('customDashboard:setAsDashboard')}
                  </span>
                  {pin.pinned && <Check className="h-3.5 w-3.5" />}
                </DropdownMenuItem>
              )}
              {(hasVersionSection || hasOwnerPublishSection || hasSecondarySection) && <DropdownMenuSeparator />}
            </>
          )}

          {/* DALTON-HOOK(mobile-web): inline-expandable version picker & desktop-shared Update action inside mobile More menu (never overflows 390px) */}
          {hasVersionSection && versionView && (
            <>
              {crumbs.showUpdate && openPublish && (
                <DropdownMenuItem
                  disabled={crumbs.updatePending || isPendingHtmlDoc}
                  onSelect={isPendingHtmlDoc ? undefined : crumbs.onUpdate}
                  data-testid="file-header-mobile-update"
                  title={versionStatusFullNote ?? undefined}
                >
                  <RefreshCw className="h-3.5 w-3.5 shrink-0" style={refused ? { color: 'var(--color-warning)' } : undefined} />
                  <span className="flex min-w-0 flex-1 flex-col">
                    <span>{t('artifact.update')}</span>
                    {versionStatusNote && (
                      <span
                        className="truncate text-xs"
                        style={{ color: refused ? 'var(--color-warning)' : 'var(--color-text-tertiary)' }}
                      >
                        {versionStatusNote}
                      </span>
                    )}
                  </span>
                </DropdownMenuItem>
              )}
              {crumbs.showVersions && (
                <>
                  <DropdownMenuItem
                    data-testid="file-header-mobile-versions"
                    data-artifact-version-picker=""
                    aria-expanded={versionsOpen}
                    aria-label={versionTriggerAriaLabel}
                    title={versionStatusFullNote ?? baseVersionAria}
                    onSelect={(e) => {
                      e.preventDefault();
                      setVersionsOpen((open) => !open);
                    }}
                  >
                    <History className="h-3.5 w-3.5 shrink-0" />
                    <span className="flex min-w-0 flex-1 flex-col">
                      <span className="truncate">{t('filePanel:pageVersions')}</span>
                      <span className="truncate text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                        {versionFaceLabel}
                        {versionStatusNote ? ` · ${versionStatusNote}` : ''}
                      </span>
                    </span>
                    <ChevronDown
                      className={cn('h-3.5 w-3.5 shrink-0 transition-transform', versionsOpen && 'rotate-180')}
                      aria-hidden="true"
                    />
                  </DropdownMenuItem>
                  {versionsOpen && (
                    <div
                      data-testid="file-header-mobile-versions-list"
                      data-artifact-version-picker=""
                      className="my-1 ml-2 border-l pl-1"
                      style={{ borderColor: 'var(--color-border-muted)' }}
                    >
                      <DropdownMenuRadioGroup
                        value={viewingVersion === null ? MOBILE_LIVE_VERSION : String(viewingVersion)}
                        onValueChange={(v) => {
                          pickedVersionRef.current = true;
                          versionView.pick(v === MOBILE_LIVE_VERSION ? null : Number(v));
                        }}
                      >
                        <DropdownMenuRadioItem value={MOBILE_LIVE_VERSION} className="items-start">
                          <Check className="mt-0.5 h-3.5 w-3.5 shrink-0" style={{ opacity: viewingVersion === null ? 1 : 0 }} aria-hidden="true" />
                          <span className="flex min-w-0 flex-col">
                            <span>{t('artifact.live')}</span>
                            <span className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>{t('artifact.liveHint')}</span>
                          </span>
                        </DropdownMenuRadioItem>
                        {versionList.length > 0 && <DropdownMenuSeparator />}
                        {versionList.map((v) => (
                          <DropdownMenuRadioItem
                            key={v.seq}
                            value={String(v.seq)}
                            className="items-start"
                          >
                            <Check className="mt-0.5 h-3.5 w-3.5 shrink-0" style={{ opacity: v.seq === viewingVersion ? 1 : 0 }} aria-hidden="true" />
                            <span className="flex min-w-0 flex-1 flex-col">
                              <span className="flex flex-wrap items-center gap-1.5">
                                <span>{t('filePanel:pageVersion', { seq: v.seq })}</span>
                                {v.seq === latestSeq && (
                                  <span className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>{t('filePanel:pageLatest')}</span>
                                )}
                                {v.seq === visitorsAt && visitorsAt !== latestSeq && (
                                  <span className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>{t('filePanel:pageShared')}</span>
                                )}
                                <span className="ml-auto pl-2 text-xs tabular-nums" style={{ color: 'var(--color-text-tertiary)' }}>
                                  {shortMonthDay(new Date(v.published_at), locale)}
                                </span>
                              </span>
                              {v.label && (
                                <span className="truncate text-xs" style={{ color: 'var(--color-text-tertiary)' }} title={v.label}>{v.label}</span>
                              )}
                            </span>
                          </DropdownMenuRadioItem>
                        ))}
                      </DropdownMenuRadioGroup>
                    </div>
                  )}
                </>
              )}
              {(hasOwnerPublishSection || hasSecondarySection) && <DropdownMenuSeparator />}
            </>
          )}

          {/* DALTON-HOOK(mobile-web): owner ArtifactMenu publish & thread binding/unbinding (same visibility flags & state as desktop) */}
          {!isLinkedDoc && actions.showPublish && openPublish && (
            <DropdownMenuItem disabled={isPendingHtmlDoc} onSelect={() => openPublish(selectedFile)} data-testid="file-header-mobile-publish">
              <Link2 className="h-3.5 w-3.5" />
              {actions.showOwnerArtifactMenu && (menu.artifact?.shared || menu.hasPublicMonitor) ? t('artifact.manage') : t('artifact.publishEllipsis')}
            </DropdownMenuItem>
          )}
          {!isLinkedDoc && actions.showOwnerArtifactMenu && menu.goesLine && (
            <DropdownMenuLabel className="truncate text-xs font-normal" style={{ color: 'var(--color-text-tertiary)' }}>
              {menu.goesLine}
            </DropdownMenuLabel>
          )}
          {!isLinkedDoc && actions.showOwnerArtifactMenu && menu.showBind && (
            <DropdownMenuItem
              disabled={isPendingHtmlDoc}
              data-testid="file-header-mobile-bind"
              onSelect={menu.onBind}
            >
              <Pin className="h-3.5 w-3.5" />
              {t('pageViewer:comments.bindHere')}
            </DropdownMenuItem>
          )}
          {!isLinkedDoc && actions.showOwnerArtifactMenu && menu.showUnbind && (
            <DropdownMenuItem
              disabled={isPendingHtmlDoc}
              data-testid="file-header-mobile-unbind"
              onSelect={menu.onUnbind}
            >
              <PinOff className="h-3.5 w-3.5" />
              {t('artifact.unbind')}
            </DropdownMenuItem>
          )}
          {!isLinkedDoc && actions.showUnshareOnly && openUnshareOnly && (
            <DropdownMenuItem disabled={isPendingHtmlDoc} onSelect={() => openUnshareOnly(selectedFile)} data-testid="file-header-mobile-unshare">
              <Link2Off className="h-3.5 w-3.5" />
              {t('artifact.unshareOnly')}
            </DropdownMenuItem>
          )}
          {hasOwnerPublishSection && hasSecondarySection && <DropdownMenuSeparator />}

          {/* DALTON-HOOK(mobile-web): secondary HTML actions (same visibility flags as desktop) */}
          {!isLinkedDoc && actions.showToggleHtmlSource && onToggleHtmlSource && (
            <DropdownMenuItem onSelect={onToggleHtmlSource} data-testid="file-header-mobile-source">
              {htmlSource ? <Eye className="h-3.5 w-3.5" /> : <Code2 className="h-3.5 w-3.5" />}
              {htmlSource ? t('filePanel:viewPreview') : t('filePanel:viewSource')}
            </DropdownMenuItem>
          )}
          {!isLinkedDoc && actions.showOpenUrl && openUrl && (
            <DropdownMenuItem
              disabled={isPendingHtmlDoc}
              onSelect={() => window.open(openUrl, '_blank', 'noopener,noreferrer')}
              data-testid="file-header-mobile-open-url"
            >
              <ExternalLink className="h-3.5 w-3.5" />
              {t('filePanel:openInNewTab')}
            </DropdownMenuItem>
          )}
          {!isLinkedDoc && actions.showEdit && (
            <DropdownMenuItem disabled={isPendingHtmlDoc} onSelect={onStartEdit} data-testid="file-header-mobile-edit">
              <Pencil className="h-3.5 w-3.5" />
              {t('filePanel:editFile')}
            </DropdownMenuItem>
          )}
          {!isLinkedDoc && actions.showDownload && (actions.showToggleHtmlSource || actions.showOpenUrl || actions.showEdit) && <DropdownMenuSeparator />}
          {!isLinkedDoc && actions.showDownload && (
            <>
              {/* DALTON-HOOK(mobile-web): disable download and PDF export while HTML frame doc state is pending */}
              <DropdownMenuItem onSelect={download} disabled={downloadPending || isPendingHtmlDoc} data-testid="file-header-mobile-download">
                <Download className="h-3.5 w-3.5" />
                {t('filePanel:download')}
              </DropdownMenuItem>
              <DropdownMenuItem disabled={isPendingHtmlDoc} onSelect={() => void onExportHtmlPdf()} data-testid="file-header-mobile-save-pdf">
                <FileDown className="h-3.5 w-3.5" />
                {t('filePanel:saveAsPdf')}
              </DropdownMenuItem>
              <DropdownMenuItem
                data-testid="file-header-mobile-pdf-options"
                aria-expanded={pdfOptionsOpen}
                onSelect={(e) => {
                  e.preventDefault();
                  setPdfOptionsOpen((open) => !open);
                }}
              >
                <Settings2 className="h-3.5 w-3.5 shrink-0" />
                <span className="flex-1">{t('filePanel:pdfOptions')}</span>
                <ChevronDown
                  className={cn('h-3.5 w-3.5 shrink-0 transition-transform', pdfOptionsOpen && 'rotate-180')}
                  aria-hidden="true"
                />
              </DropdownMenuItem>
              {pdfOptionsOpen && (
                <div
                  data-testid="file-header-mobile-pdf-options-list"
                  className="my-1 ml-2 border-l pl-1"
                  style={{ borderColor: 'var(--color-border-muted)' }}
                >
                  <DropdownMenuItem
                    onSelect={(e) => {
                      e.preventDefault();
                      onTogglePdfBranding();
                    }}
                  >
                    <Check className={cn('h-3.5 w-3.5', !pdfBranding && 'invisible')} />
                    {t('filePanel:pdfBranding')}
                  </DropdownMenuItem>
                  <DropdownMenuItem
                    onSelect={(e) => {
                      e.preventDefault();
                      onTogglePdfPageNumbers();
                    }}
                  >
                    <Check className={cn('h-3.5 w-3.5', !pdfPageNumbers && 'invisible')} />
                    {t('filePanel:pdfPageNumbers')}
                  </DropdownMenuItem>
                  <DropdownMenuSeparator />
                  <DropdownMenuLabel>{t('filePanel:pdfScale')}</DropdownMenuLabel>
                  {PDF_SCALE_CHOICES.map((scale) => (
                    <DropdownMenuItem
                      key={scale}
                      onSelect={(e) => {
                        e.preventDefault();
                        onSelectPdfScale(scale);
                      }}
                    >
                      <Check className={cn('h-3.5 w-3.5', pdfScale !== scale && 'invisible')} />
                      {Math.round(scale * 100)}%
                    </DropdownMenuItem>
                  ))}
                </div>
              )}
            </>
          )}
        </DropdownMenuContent>
      </DropdownMenu>
    </>
  );
}
