import React, { useContext, useRef, useState } from 'react';
import { QueryClient, QueryClientContext, useQuery } from '@tanstack/react-query'; // DALTON-HOOK(monitors)
// DALTON-HOOK(external-share-guard): Link2Off for the external member's stop-only entry
import { Code2, Download, Eye, ExternalLink, FileDown, Link2, Link2Off, Pencil, Pin, PinOff, Settings2, X, Undo2, Redo2, FileDiff, FileText, Check, Clipboard } from 'lucide-react';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubTrigger,
  DropdownMenuSubContent,
} from '@/components/ui/dropdown-menu';
import { toast } from '@/components/ui/use-toast';
import { copyText } from '@/lib/clipboard';
import { useTranslation } from 'react-i18next';
import { useIsMobile } from '@/hooks/useIsMobile'; // DALTON-HOOK(mobile-web)
import { cn } from '@/lib/utils';
import { fileExtension, isHtmlFile } from '../utils/filePaths';
import { useDownloadState, workspaceDownloadKey } from '../utils/downloadNotice';
import { exportServedPdf, isWeChatBrowser } from './viewers/html/useHtmlActions'; // DALTON-HOOK(mobile-web)
import { isShareDownloadHandled } from '@/lib/dalton/shareFileGuard'; // DALTON-HOOK(share-redaction)
import { useServedHtml } from './viewers/html/useServedHtml';
import { artifactPathKey, useArtifactBinding, useArtifactRecord } from '@/hooks/useArtifact'; // DALTON-HOOK(mobile-web)
import { targetFor as artifactTargetFor } from '@/lib/artifactTarget';
// DALTON-HOOK(monitors): inspect bound monitor visibility so historical public monitors show stop-share entry
import { queryKeys } from '@/lib/queryKeys';
import { getMonitorByArtifact, type MonitorSummary } from '@/pages/Monitors/api';
import { useWorkspaceFolders } from '../contexts/WorkspaceContext';
import { sameTarget, threadOf } from './artifactComments/destinations';
import { useArtifactCommentSender } from './artifactComments/sendContext';
import { useCommentDestinations } from './artifactComments/useCommentDestinations';
import type { PanelAccess } from './filePanel/types';
import type { ArtifactVersionView } from './filePanel/useArtifactVersionView'; // DALTON-HOOK(mobile-web)
import type { CommentUi } from './viewers/html/comments/useCommentUi'; // DALTON-HOOK(mobile-web)
import type { HtmlFrameDocState } from './viewers/html/pageProtocol'; // DALTON-HOOK(mobile-web)
import { MobileHtmlOverflowMenu } from '@/components/dalton/MobileHtmlOverflowMenu'; // DALTON-HOOK(mobile-web)

export const PDF_SCALE_CHOICES = [0.8, 1, 1.25]; // DALTON-HOOK(mobile-web): exported for the mobile More menu
// DALTON-HOOK(monitors): inert fallback client for tests that render FileHeaderActions without QueryClientProvider
const FALLBACK_MONITOR_QUERY_CLIENT = new QueryClient({
  defaultOptions: { queries: { enabled: false, retry: false } },
});

// --- File type detection helpers ---

/** The one extension and HTML readers; re-exported so this module's callers keep one import. */
export { fileExtension as getFileExtension, isHtmlFile };

export function isMarkdownFile(filePath: string, mime: string | null): boolean {
  return fileExtension(filePath) === 'md' || (mime?.includes('markdown') ?? false);
}

export function isTextMime(mime: string | null): boolean {
  if (!mime) return false;
  if (mime.startsWith('text/')) return true;
  if (['application/json', 'application/yaml', 'application/xml', 'application/javascript', 'application/typescript'].some(t => mime.includes(t))) return true;
  if (mime.includes('markdown')) return true;
  return false;
}

// --- Props ---

interface FileHeaderActionsProps {
  selectedFile: string | null;
  isEditing: boolean;
  workspaceId: string;
  fileContent: string | null;
  fileMime: string | null;
  canEdit: boolean;
  onStartEdit: () => void;
  onOpenExportModal: () => void;
  triggerDownloadFn: (workspaceId: string, filePath: string) => Promise<void>;
  /** Whether this viewer may save the bytes. A copy-link share grants
   *  `allow_files` without `allow_download`, and every item in the menu below
   *  writes a file to disk, so the whole menu goes rather than leaving a
   *  trigger over an empty list. Copy-to-clipboard goes with it: the menu is
   *  labelled and iconed for downloading, and the viewer can still select the
   *  text it is reading. */
  canDownload?: boolean;
  readFileFullFn: (workspaceId: string, filePath: string) => Promise<{ content: string }>;
  /** Who the panel is for, which decides how an HTML file is served and opened.
   *  DALTON-HOOK(team-sharing): a readOnly panel with `mirror` (a teammate's
   *  workspace) also skips the owner's file grant inside `useServedHtml`. */
  access: PanelAccess;
  /** Opens the panel's Publish dialog on a file; left out where the panel is not the owner's. */
  openPublish?: ((path: string) => void) | null;
  /**
   * DALTON-HOOK(external-share-guard): an external member gets no publish
   * entry, but a link they already made public can still be stopped — the
   * old ShareLinkDialog allowed exactly that. Set only where the caller is
   * an external member; the button appears just for a shared record.
   */
  openUnshareOnly?: ((path: string) => void) | null;
  /**
   * The document an HTML file's frame shows, which a link inside it can make
   * another file: its menu says where that one's comments go, as the comment
   * box and toolbar do. Null while the file's viewer is not up.
   */
  artifactDoc?: string | null;
  // DALTON-HOOK(mobile-web): unified HTML frame document state machine (pending/current/bridged_root/linked/unbridged)
  htmlDocState?: HtmlFrameDocState | null;
  // DALTON-HOOK(mobile-web): open a linked in-frame HTML report as its own tab from desktop or mobile header
  onOpenDocAsTab?: ((path: string) => void) | null;
  /** An HTML file's view: its markup rather than its page, and the switch between them. */
  htmlSource?: boolean;
  onToggleHtmlSource?: (() => void) | null;
  // Edit mode callbacks
  editorRef: React.RefObject<any>;
  canUndo: boolean;
  canRedo: boolean;
  hasUnsavedChanges: boolean;
  showDiff: boolean;
  setShowDiff: (fn: (d: boolean) => boolean) => void;
  isSaving: boolean;
  saveError: string | null;
  onSave: () => void;
  onCancelEdit: () => void;
  // DALTON-HOOK(mobile-web): owner HTML tools folded into the mobile More menu so the 390px crumb row holds only path + More
  mobileHtmlTools?: MobileHtmlTools | null;
}

// DALTON-HOOK(mobile-web): contract for HTML comment, dashboard-pin, readAt, and version actions inside the mobile More menu
export interface MobileHtmlTools {
  tabId: string;
  ui: CommentUi;
  threadId?: string | null;
  versionView?: ArtifactVersionView | null;
  modeDisabled?: boolean;
  readAt?: number | null;
}

// DALTON-HOOK(mobile-web): single source of truth for header action visibility shared by
// the desktop toolbar/crumbs and the mobile HTML overflow menu (desktop has it <=> mobile has it).
export interface HeaderActionFlags {
  showToggleHtmlSource: boolean;
  showUnshareOnly: boolean;
  showPublish: boolean;
  showOwnerArtifactMenu: boolean;
  showOpenUrl: boolean;
  showDownload: boolean;
  showEdit: boolean;
  showCommentTools: boolean;
  showPinDashboard: boolean;
  showArtifactCrumbs: boolean;
}

function resolveHeaderActionFlags({
  isHtml,
  access,
  onToggleHtmlSource,
  openUnshareOnly,
  unshareShared,
  openPublish,
  openUrl,
  canDownload,
  canEdit,
  mobileHtmlTools,
  // DALTON-HOOK(mobile-web): suppress file-level actions on linked/unbridged HTML frames
  suppressFileActions = false,
  isUnbridgedHtmlDoc = false,
}: {
  isHtml: boolean;
  access: PanelAccess;
  onToggleHtmlSource: (() => void) | null;
  openUnshareOnly: ((path: string) => void) | null;
  unshareShared: boolean;
  openPublish: ((path: string) => void) | null;
  openUrl: string | undefined;
  canDownload: boolean;
  canEdit: boolean;
  mobileHtmlTools: MobileHtmlTools | null;
  suppressFileActions?: boolean;
  isUnbridgedHtmlDoc?: boolean;
}): HeaderActionFlags {
  const showPublish = Boolean(openPublish) && !suppressFileActions;
  const showOwnerArtifactMenu = showPublish && isHtml && access.kind === 'owner';
  const showCommentTools = Boolean(mobileHtmlTools) && !isUnbridgedHtmlDoc;
  return {
    showToggleHtmlSource: isHtml && Boolean(onToggleHtmlSource) && !suppressFileActions,
    showUnshareOnly: Boolean(openUnshareOnly && unshareShared) && !suppressFileActions,
    showPublish,
    showOwnerArtifactMenu,
    showOpenUrl: Boolean(openUrl),
    showDownload: canDownload && !suppressFileActions,
    showEdit: canEdit && !suppressFileActions,
    // Matches useFileComments.tsx: tools renders CommentTools + PinPageButton when `path && ui`;
    // crumbs renders ArtifactCrumbs when `path && openPublish`.
    showCommentTools,
    showPinDashboard: showCommentTools && !suppressFileActions,
    showArtifactCrumbs: showCommentTools && showPublish && Boolean(mobileHtmlTools?.versionView) && !suppressFileActions,
  };
}

// --- Component ---

function FileHeaderActions({
  selectedFile,
  isEditing,
  workspaceId,
  fileContent: _fileContent,
  fileMime,
  canEdit,
  onStartEdit,
  onOpenExportModal,
  triggerDownloadFn,
  canDownload = true,
  readFileFullFn,
  access,
  openPublish = null,
  // DALTON-HOOK(external-share-guard): stop-only entry for external members
  openUnshareOnly = null,
  artifactDoc = null,
  htmlDocState = null, // DALTON-HOOK(mobile-web)
  onOpenDocAsTab = null, // DALTON-HOOK(mobile-web)
  htmlSource = false,
  onToggleHtmlSource = null,
  editorRef,
  canUndo,
  canRedo,
  hasUnsavedChanges,
  showDiff,
  setShowDiff,
  isSaving,
  saveError,
  onSave,
  onCancelEdit,
  mobileHtmlTools = null, // DALTON-HOOK(mobile-web)
}: FileHeaderActionsProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile(); // DALTON-HOOK(mobile-web)
  const downloadPending = useDownloadState(
    selectedFile ? workspaceDownloadKey(workspaceId, selectedFile) : null,
  ) !== 'idle';
  const [copied, setCopied] = useState(false);
  // Server PDF renders take seconds; ignore re-entry while one is in flight.
  const pdfInFlight = useRef(false);
  const [pdfScale, setPdfScale] = useState(1);
  const [pdfPageNumbers, setPdfPageNumbers] = useState(false);
  const [pdfBranding, setPdfBranding] = useState(true);

  const served = useServedHtml(
    workspaceId,
    selectedFile && isHtmlFile(selectedFile) ? selectedFile : null,
    access,
  );
  // DALTON-HOOK(external-share-guard): the record behind the selected file,
  // read when the stop-share entry can show (non-owners for any public share, or owners for historical public monitors).
  const contextClient = useContext(QueryClientContext);
  const monitorQueryClient = contextClient ?? FALLBACK_MONITOR_QUERY_CLIENT;
  const root = useWorkspaceFolders()?.rootDir;
  const unsharePath = access.kind === 'owner' && artifactDoc ? artifactDoc : selectedFile;
  const { data: unshareRecord } = useArtifactRecord(
    openUnshareOnly ? workspaceId : null,
    openUnshareOnly && unsharePath ? artifactTargetFor('file', unsharePath, root) : null,
  );
  // DALTON-HOOK(monitors): also surface stop-share entry when a historical public monitor is attached even if artifact.shared is false
  const { data: unshareMonitor } = useQuery<MonitorSummary | null>(
    {
      queryKey: queryKeys.daltonMonitors.byArtifact(unshareRecord?.artifact_id ?? ''),
      queryFn: () => getMonitorByArtifact(unshareRecord!.artifact_id),
      enabled: Boolean(contextClient && openUnshareOnly && unshareRecord?.artifact_id),
      retry: false,
    },
    monitorQueryClient,
  );

  const handleExportHtmlPdf = async () => {
    if (!selectedFile || pdfInFlight.current) return;
    if (!served.plainUrl) {
      toast({ description: t('filePanel:pdfFailed') });
      return;
    }
    pdfInFlight.current = true;
    try {
      await exportServedPdf({
        filePath: selectedFile,
        servedUrl: served.plainUrl,
        openUrl: served.openUrl,
        printHint: t('filePanel:pdfPrintHint'),
        generatingHint: t('filePanel:pdfGenerating'),
        // DALTON-HOOK(mobile-web): pass WeChat external-browser download guidance
        wechatHint: t('filePanel:wechatOpenInBrowserHint'),
        scale: pdfScale,
        pageNumbers: pdfPageNumbers,
        branding: pdfBranding,
      });
    } finally {
      pdfInFlight.current = false;
    }
  };

  const handleCopy = async () => {
    if (!selectedFile) return;
    try {
      // Fetch full content to avoid copying truncated text for large files
      const { content } = await readFileFullFn(workspaceId, selectedFile);
      await copyText(content);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      toast({ description: t('filePanel:copyFailed'), variant: 'destructive' });
    }
  };

  if (!selectedFile) return null;

  // --- Edit mode ---
  if (isEditing) {
    return (
      <>
        {saveError && (
          <span className="text-xs truncate" style={{ color: 'var(--color-icon-danger)', maxWidth: 120 }} title={saveError}>
            {saveError}
          </span>
        )}
        <button
          onClick={() => editorRef.current?.trigger('toolbar', 'undo', null)}
          className="file-panel-icon-btn"
          title={t('filePanel:undo')}
          disabled={!canUndo}
        >
          <Undo2 className="h-4 w-4" />
        </button>
        <button
          onClick={() => editorRef.current?.trigger('toolbar', 'redo', null)}
          className="file-panel-icon-btn"
          title={t('filePanel:redo')}
          disabled={!canRedo}
        >
          <Redo2 className="h-4 w-4" />
        </button>
        {hasUnsavedChanges && (
          <button
            onClick={() => setShowDiff(d => !d)}
            className={`file-panel-icon-btn ${showDiff ? 'file-panel-icon-btn-active' : ''}`}
            title={showDiff ? t('filePanel:hideDiff') : t('filePanel:showDiff')}
          >
            <FileDiff className="h-4 w-4" />
          </button>
        )}
        <button
          onClick={onSave}
          className="file-panel-icon-btn"
          title={t('filePanel:save')}
          disabled={!hasUnsavedChanges || isSaving}
        >
          <Check className={`h-4 w-4 ${isSaving ? 'animate-pulse' : ''}`} />
        </button>
        <button
          onClick={onCancelEdit}
          className="file-panel-icon-btn"
          title={t('filePanel:cancelEditing')}
        >
          <X className="h-4 w-4" />
        </button>
      </>
    );
  }

  // --- View mode ---

  // One handler for every save in this menu. Four sites carried this same body
  // before, which is four places a new one could copy without the guard above.
  // DALTON-HOOK(mobile-web): prompt to open in external browser when downloading inside WeChat built-in browser
  const download = () => {
    if (isWeChatBrowser()) {
      toast({ description: t('filePanel:wechatOpenInBrowserHint') });
      return;
    }
    triggerDownloadFn(workspaceId, selectedFile).catch((err: unknown) => {
      if (isShareDownloadHandled(err)) return; // DALTON-HOOK(share-redaction)
      console.error('[FileHeaderActions] Download failed:', err);
      // A save is the whole interaction: nothing opens, nothing navigates, and the
      // browser shows no file. Without this the menu item is indistinguishable
      // from a dead one. A toast rather than an inline error, because the document
      // the reader is looking at is still fine and should stay on screen.
      toast({ description: t('filePanel:downloadFailed'), variant: 'destructive' });
    });
  };

  const isMd = isMarkdownFile(selectedFile, fileMime);
  const isHtml = isHtmlFile(selectedFile);
  const isText = isTextMime(fileMime);
  // DALTON-HOOK(mobile-web): unify desktop & mobile HTML action gating around HtmlFrameDocState
  const activeHtmlDocState = isHtml && !htmlSource ? htmlDocState : null;
  const isPendingHtmlDoc = activeHtmlDocState?.kind === 'pending';
  const isUnbridgedHtmlDoc = activeHtmlDocState?.kind === 'unbridged';
  const isLinkedHtmlDoc = activeHtmlDocState
    ? activeHtmlDocState.kind === 'linked'
    : Boolean(
        isMobile &&
        isHtml &&
        !htmlSource &&
        artifactDoc &&
        artifactPathKey(artifactDoc, root) !== artifactPathKey(selectedFile, root),
      );
  const linkedDocPath =
    activeHtmlDocState?.kind === 'linked'
      ? activeHtmlDocState.path
      : isLinkedHtmlDoc
        ? artifactDoc
        : null;
  // Never fall back to tab A's served.openUrl when the frame is linked or unbridged (currentUrl: null)
  const openUrl = !isHtml
    ? undefined
    : isUnbridgedHtmlDoc
      ? (activeHtmlDocState?.kind === 'unbridged' ? activeHtmlDocState.currentUrl ?? undefined : undefined)
      : isLinkedHtmlDoc
        ? undefined
        : served.openUrl;

  const renderDropdownItems = () => {
    if (isMd) {
      // Markdown file: Download as PDF + Download as Markdown
      return (
        <>
          <DropdownMenuItem onSelect={() => onOpenExportModal()}>
            <FileText className="h-3.5 w-3.5" />
            {t('filePanel:downloadAsPdf')}
          </DropdownMenuItem>
          <DropdownMenuItem onSelect={download} disabled={downloadPending}>
            <Download className="h-3.5 w-3.5" />
            {t('filePanel:downloadAsMarkdown')}
          </DropdownMenuItem>
        </>
      );
    }

    if (isHtml) {
      // HTML file: this menu owns Download + Save-as-PDF; the view actions
      // (source, open in new tab) sit beside it in the header.
      // PDF options toggle component state via preventDefault so the menu
      // stays open while the user composes the export.
      return (
        <>
          <DropdownMenuItem onSelect={download} disabled={downloadPending}>
            <Download className="h-3.5 w-3.5" />
            {t('filePanel:download')}
          </DropdownMenuItem>
          <DropdownMenuItem onSelect={() => void handleExportHtmlPdf()}>
            <FileDown className="h-3.5 w-3.5" />
            {t('filePanel:saveAsPdf')}
          </DropdownMenuItem>
          <DropdownMenuSub>
            <DropdownMenuSubTrigger>
              <Settings2 className="h-3.5 w-3.5" />
              {t('filePanel:pdfOptions')}
            </DropdownMenuSubTrigger>
            <DropdownMenuSubContent>
              <DropdownMenuItem
                onSelect={(e) => {
                  e.preventDefault();
                  setPdfBranding((v) => !v);
                }}
              >
                <Check className={cn('h-3.5 w-3.5', !pdfBranding && 'invisible')} />
                {t('filePanel:pdfBranding')}
              </DropdownMenuItem>
              <DropdownMenuItem
                onSelect={(e) => {
                  e.preventDefault();
                  setPdfPageNumbers((v) => !v);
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
                    setPdfScale(scale);
                  }}
                >
                  <Check className={cn('h-3.5 w-3.5', pdfScale !== scale && 'invisible')} />
                  {Math.round(scale * 100)}%
                </DropdownMenuItem>
              ))}
            </DropdownMenuSubContent>
          </DropdownMenuSub>
        </>
      );
    }

    if (isText) {
      // Non-markdown text file: Download + Copy to clipboard
      return (
        <>
          <DropdownMenuItem onSelect={download} disabled={downloadPending}>
            <Download className="h-3.5 w-3.5" />
            {t('filePanel:download')}
          </DropdownMenuItem>
          <DropdownMenuItem onSelect={handleCopy}>
            {copied
              ? <Check className="h-3.5 w-3.5" style={{ color: 'var(--color-success)' }} />
              : <Clipboard className="h-3.5 w-3.5" />
            }
            {copied
              ? (t('filePanel:copiedToClipboard') ?? 'Copied!')
              : (t('filePanel:copyToClipboard') ?? 'Copy to clipboard')
            }
          </DropdownMenuItem>
        </>
      );
    }

    // Binary file: Download only
    return (
      <DropdownMenuItem onSelect={download} disabled={downloadPending}>
        <Download className="h-3.5 w-3.5" />
        {t('filePanel:download')}
      </DropdownMenuItem>
    );
  };

  // DALTON-HOOK(monitors): include historical public monitors alongside active public artifact links;
  // for owner panels show the dedicated stop-share entry when artifact.shared is false but a historical public monitor exists.
  const hasHistoricalPublicMonitor =
    !unshareRecord?.shared && unshareMonitor?.visibility === 'public';
  // DALTON-HOOK(mobile-web): compute visibility flags once and share them across both desktop toolbar and mobile HTML overflow menu
  const suppressFileActions = isLinkedHtmlDoc || isUnbridgedHtmlDoc;
  const actions = resolveHeaderActionFlags({
    isHtml,
    access,
    onToggleHtmlSource,
    openUnshareOnly,
    unshareShared:
      access.kind === 'owner'
        ? hasHistoricalPublicMonitor
        : Boolean(unshareRecord?.shared || unshareMonitor?.visibility === 'public'),
    openPublish,
    openUrl,
    canDownload,
    canEdit,
    mobileHtmlTools,
    suppressFileActions,
    isUnbridgedHtmlDoc,
  });
  const hasHtmlOverflowActions =
    isMobile &&
    isHtml &&
    Boolean(
      (isLinkedHtmlDoc && linkedDocPath && onOpenDocAsTab) ||
      actions.showCommentTools ||
      actions.showPublish ||
      actions.showUnshareOnly ||
      actions.showToggleHtmlSource ||
      actions.showOpenUrl ||
      actions.showDownload ||
      actions.showEdit,
    );

  return (
    <>
      {/* DALTON-HOOK(mobile-web): forward linkedDocPath and pending state to mobile overflow menu */}
      {hasHtmlOverflowActions ? (
        <MobileHtmlOverflowMenu
          workspaceId={workspaceId}
          selectedFile={selectedFile}
          linkedDocPath={linkedDocPath}
          isPendingHtmlDoc={isPendingHtmlDoc}
          onOpenDocAsTab={onOpenDocAsTab}
          access={access}
          actions={actions}
          openPublish={openPublish}
          openUnshareOnly={openUnshareOnly}
          htmlSource={htmlSource}
          onToggleHtmlSource={onToggleHtmlSource}
          openUrl={openUrl ?? null}
          onStartEdit={onStartEdit}
          download={download}
          downloadPending={downloadPending}
          onExportHtmlPdf={handleExportHtmlPdf}
          pdfBranding={pdfBranding}
          onTogglePdfBranding={() => setPdfBranding((v) => !v)}
          pdfPageNumbers={pdfPageNumbers}
          onTogglePdfPageNumbers={() => setPdfPageNumbers((v) => !v)}
          pdfScale={pdfScale}
          onSelectPdfScale={setPdfScale}
          mobileHtmlTools={mobileHtmlTools}
        />
      ) : (
        /* DALTON-HOOK(mobile-web): desktop flat HTML action toolbar sharing the same `actions` flags as mobile */
        <>
          {/* DALTON-HOOK(mobile-web): when viewing an in-frame linked report B on desktop, offer "Open in its own tab" */}
          {isLinkedHtmlDoc && linkedDocPath && onOpenDocAsTab && (
            <button
              type="button"
              onClick={() => onOpenDocAsTab(linkedDocPath)}
              className="file-panel-icon-btn"
              title={t('filePanel:openReportInTab')}
              aria-label={t('filePanel:openReportInTab')}
              data-testid="file-header-open-doc-tab"
            >
              <ExternalLink className="h-4 w-4" />
            </button>
          )}
          {/* One switch for the two views, showing where it goes. */}
          {actions.showToggleHtmlSource && onToggleHtmlSource && (
            <button
              onClick={onToggleHtmlSource}
              className="file-panel-icon-btn"
              title={htmlSource ? t('filePanel:viewPreview') : t('filePanel:viewSource')}
              aria-label={htmlSource ? t('filePanel:viewPreview') : t('filePanel:viewSource')}
            >
              {htmlSource ? <Eye className="h-4 w-4" /> : <Code2 className="h-4 w-4" />}
            </button>
          )}
          {/* DALTON-HOOK(external-share-guard): stop an already-public link or historical public monitor. */}
          {actions.showUnshareOnly && openUnshareOnly && (
            <button
              onClick={() => openUnshareOnly(unsharePath ?? selectedFile)}
              className="file-panel-icon-btn"
              title={t('artifact.unshareOnly')}
              aria-label={t('artifact.unshareOnly')}
              disabled={isPendingHtmlDoc}
            >
              <Link2Off className="h-4 w-4" />
            </button>
          )}
          {/* An HTML file takes comments for owner panels, so its menu also says where they go. */}
          {/* DALTON-HOOK(monitors): non-owner own-workspace panels (external members) open PublishDialog directly */}
          {actions.showPublish && openPublish && (actions.showOwnerArtifactMenu ? (
            <ArtifactMenu
              workspaceId={workspaceId}
              path={artifactDoc ?? selectedFile}
              onPublish={openPublish}
              disabled={isPendingHtmlDoc}
            />
          ) : (
            <button
              onClick={() => openPublish(selectedFile)}
              className="file-panel-icon-btn"
              title={t('artifact.publish')}
              aria-label={t('artifact.publish')}
              disabled={isPendingHtmlDoc}
            >
              <Link2 className="h-4 w-4" />
            </button>
          ))}
          {/* The file's own page in a new tab: its /a/ link, as the server names
              it, for the owner; the share's served bytes on a share. Never the
              grant URL, which expires. */}
          {actions.showOpenUrl && openUrl && (
            <button
              onClick={() => window.open(openUrl, '_blank', 'noopener,noreferrer')}
              className="file-panel-icon-btn"
              title={t('filePanel:openInNewTab')}
              aria-label={t('filePanel:openInNewTab')}
              disabled={isPendingHtmlDoc}
            >
              <ExternalLink className="h-4 w-4" />
            </button>
          )}
          {actions.showDownload && (
            <DropdownMenu modal={false}>
              <DropdownMenuTrigger asChild>
                <button
                  // DALTON-HOOK(mobile-web): expand coarse-pointer touch target on non-HTML file header actions
                  className="file-panel-icon-btn tap-target"
                  aria-label={t('filePanel:downloadOptions') ?? 'Download options'}
                  disabled={isPendingHtmlDoc}
                >
                  <Download className="h-4 w-4" />
                </button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end" sideOffset={4}>
                {renderDropdownItems()}
              </DropdownMenuContent>
            </DropdownMenu>
          )}

          {actions.showEdit && (
            <button
              onClick={onStartEdit}
              className="file-panel-icon-btn tap-target"
              title={t('filePanel:editFile')}
              disabled={isPendingHtmlDoc}
            >
              <Pencil className="h-4 w-4" />
            </button>
          )}
        </>
      )}
      {/* DALTON-HOOK(mobile-web): end mobile HTML overflow branch */}
    </>
  );
}

// DALTON-HOOK(mobile-web): shared owner ArtifactMenu state (goesLine, bind/unbind visibility & mutations)
// consumed by both desktop ArtifactMenu and mobile MobileHtmlOverflowMenu.
export function useArtifactMenuState({
  workspaceId,
  path,
  enabled = true,
  fallbackArtifact = null,
}: {
  workspaceId: string;
  path: string;
  enabled?: boolean;
  fallbackArtifact?: import('@/types/api').Artifact | null;
}) {
  const { t } = useTranslation();
  const contextClient = useContext(QueryClientContext);
  const monitorQueryClient = contextClient ?? FALLBACK_MONITOR_QUERY_CLIENT;
  const root = useWorkspaceFolders()?.rootDir;
  const target = artifactTargetFor('file', path, root);
  const { data: queriedArtifact } = useArtifactRecord(enabled ? workspaceId : null, enabled ? target : null);
  const artifact = queriedArtifact ?? fallbackArtifact;
  const artifactId = artifact?.artifact_id ?? null;
  // DALTON-HOOK(monitors): read attached monitor so owner Manage label recognizes historical public monitors even when artifact.shared is false
  const { data: artifactMonitor } = useQuery<MonitorSummary | null>(
    {
      queryKey: queryKeys.daltonMonitors.byArtifact(artifactId ?? ''),
      queryFn: () => getMonitorByArtifact(artifactId!),
      enabled: Boolean(contextClient && enabled && artifactId),
      retry: false,
    },
    monitorQueryClient,
  );
  const hasPublicMonitor = artifactMonitor?.visibility === 'public';
  const sender = useArtifactCommentSender();
  const { beside } = sender;
  const besideThreadId = threadOf(beside);
  const { choices, canBind, targetFor } = useCommentDestinations(
    enabled ? workspaceId : '',
    target,
  );
  const { bind, unbind } = useArtifactBinding();

  const goesTo = choices.find((c) => c.isDefault) ?? null;
  const goesLine = !goesTo
    ? null
    : sameTarget(beside, goesTo.target)
      ? t('artifact.commentsGoHere')
      : !('threadId' in goesTo.target)
        ? t('artifact.commentsGoNew')
        : t('artifact.commentsGoTo', { thread: goesTo.label });
  const bound = artifact?.bound_thread_id ?? null;
  // DALTON-HOOK(mobile-web): shared bind/unbind visibility and mutation handlers for desktop & mobile HTML menus
  const showBind = Boolean(canBind && besideThreadId);
  const showUnbind = Boolean(bound && artifactId);

  const onBind = () => {
    if (!besideThreadId) return;
    bind.mutate(
      { workspaceId, target, threadId: besideThreadId },
      { onError: () => toast({ description: t('pageViewer:comments.bindFailed'), variant: 'destructive' }) },
    );
  };
  const onUnbind = () => {
    if (!artifactId) return;
    unbind.mutate(artifactId, {
      onError: () => toast({ description: t('artifact.unbindFailed'), variant: 'destructive' }),
    });
  };

  return {
    artifact,
    artifactId,
    hasPublicMonitor,
    sender,
    targetFor,
    goesLine,
    showBind,
    showUnbind,
    onBind,
    onUnbind,
  };
}

/**
 * An HTML file's Publish, and where its comments go: the default the comment
 * box would send to (`useCommentDestinations`), said once the server has
 * answered for the file. Binding to the thread beside makes it the file's
 * destination from anywhere, the standalone view included, until it is
 * unbound. `path` is the document the frame shows, so after a link inside it
 * the menu is about the file being commented on, not the one the tab opened.
 */
function ArtifactMenu({ workspaceId, path, onPublish, disabled = false }: {
  workspaceId: string;
  path: string;
  onPublish: (path: string) => void;
  // DALTON-HOOK(mobile-web): disable publish/bind menu trigger while framed HTML doc identity is pending
  disabled?: boolean;
}): React.ReactElement {
  const { t } = useTranslation();
  // DALTON-HOOK(mobile-web): reuse shared ArtifactMenu state hook with MobileHtmlOverflowMenu
  const menu = useArtifactMenuState({ workspaceId, path });

  return (
    <DropdownMenu modal={false}>
      <DropdownMenuTrigger asChild>
        <button className="file-panel-icon-btn" title={t('artifact.publish')} aria-label={t('artifact.publish')} disabled={disabled}>
          <Link2 className="h-4 w-4" />
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" sideOffset={4} className="min-w-56 max-w-72">
        <DropdownMenuItem onSelect={() => onPublish(path)}>
          <Link2 className="h-3.5 w-3.5" />
          {/* DALTON-HOOK(monitors): show Manage label for active shares and historical public monitors */}
          {menu.artifact?.shared || menu.hasPublicMonitor ? t('artifact.manage') : t('artifact.publishEllipsis')}
        </DropdownMenuItem>
        {(menu.goesLine || menu.showBind || menu.showUnbind) && <DropdownMenuSeparator />}
        {menu.goesLine && (
          <DropdownMenuLabel className="truncate text-xs font-normal" style={{ color: 'var(--color-text-tertiary)' }}>
            {menu.goesLine}
          </DropdownMenuLabel>
        )}
        {menu.showBind && (
          <DropdownMenuItem onSelect={menu.onBind}>
            <Pin className="h-3.5 w-3.5" />
            {t('pageViewer:comments.bindHere')}
          </DropdownMenuItem>
        )}
        {menu.showUnbind && (
          <DropdownMenuItem onSelect={menu.onUnbind}>
            <PinOff className="h-3.5 w-3.5" />
            {t('artifact.unbind')}
          </DropdownMenuItem>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

export default FileHeaderActions;
