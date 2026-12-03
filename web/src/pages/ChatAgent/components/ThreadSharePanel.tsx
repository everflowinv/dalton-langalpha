import { useState, useCallback, type ElementType } from 'react';
import { Copy, Check, ExternalLink, Link2, Lock, FileText } from 'lucide-react'; // DALTON-HOOK(share-redaction)
import { useTranslation } from 'react-i18next';
// DALTON-HOOK(share-redaction): publishing boundary & hidden item count summary
import { ShareBoundaryNotice } from '@/components/dalton/RedactedSharePlaceholders';
import { apiErrorDetail, formatApiErrorDetail, isForbiddenError } from '@/api/errors'; // DALTON-HOOK(external-share-guard)
import { Loader } from '@/components/ui/loader'; // DALTON-HOOK(external-share-guard)
import { toast } from '@/components/ui/use-toast';
import { copyText } from '@/lib/clipboard';
import { shortMonthDay } from '@/lib/format';
import { useCopyShareLink } from '@/hooks/useCopyShareLink';
import { useLocale } from '@/hooks/useLocale';
import { useArtifactPublishing } from '@/hooks/useArtifact';
import { useSharedLinks, useShareLinkMutations } from '@/hooks/useShareLink';
// DALTON-HOOK(external-share-guard): unified caller identity with open/focus/403 revalidation
import { useCallerIdentity, type CallerIdentity } from '@/hooks/useCallerIdentity';
import { queryKeys } from '@/lib/queryKeys';
import { useQueryClient } from '@tanstack/react-query';
import {
  saveThreadSharing,
  useThreadShareStatus,
  type ThreadShareUpdateBody,
} from '../hooks/useThreadShareStatus';
import type { ShareLink, ThreadSharePermissions } from '../../../types/api';
import { useAccount } from '@/hooks/useAccount';
import { useLinkStanding } from '@/hooks/useLinkStanding';
import { LinkRuleNote } from '@/components/organization/LinkRuleNote';
import { AudiencePicker } from '@/components/organization/AudiencePicker';
import { LibraryPublishRow } from '@/components/organization/LibraryPublishRow';
import type { ShareAudience } from '@/types/api';

function sharedLinkName(link: ShareLink): string {
  return link.title || link.path?.split('/').pop() || link.code;
}

/** Every link the workspace has made public, each with Copy and Stop. */
function SharedInWorkspace({
  workspaceId,
  identity,
}: {
  workspaceId: string;
  // DALTON-HOOK(external-share-guard): share panel's unified identity controls copy visibility and 403 revalidation
  identity: CallerIdentity;
}) {
  const { t } = useTranslation();
  const locale = useLocale();
  const queryClient = useQueryClient();
  const { data: links } = useSharedLinks(workspaceId);
  const { patch } = useShareLinkMutations(workspaceId);
  const { unshare } = useArtifactPublishing();
  const { copy, copiedCode } = useCopyShareLink();

  if (!links?.length) return null;

  const canCopyLinks = identity.status === 'ready' && identity.canActAsOwner && !identity.isExternal;
  const isConfirming = identity.isConfirming;

  const failed = (err: unknown) => {
    console.error('[ShareButton] Stop sharing failed:', err);
    if (isForbiddenError(err)) {
      void identity.revalidate();
    }
    const description =
      isForbiddenError(err) && apiErrorDetail(err) != null
        ? formatApiErrorDetail(err)
        : t('shareLink.shareFailed');
    toast({ description, variant: 'destructive' });
  };
  const copyLink = (code: string) => {
    const latest = identity.getLatestIdentity();
    if (latest.isConfirming || latest.status !== 'ready' || latest.isExternal || !latest.canActAsOwner) return;
    void copy(code);
  };
  // A file's link is its artifact's, whose unshare also refreshes the record
  // a file tab or the Publish dialog shows.
  // DALTON-HOOK(monitors): stopping a file link uniquely calls POST /artifacts/{id}/unshare and invalidates artifacts, shareLinks, and daltonMonitors caches
  const stopSharing = (link: ShareLink) => {
    if (link.kind === 'file' && link.artifact_id) {
      unshare.mutate(link.artifact_id, {
        onSuccess: () => {
          void queryClient.invalidateQueries({ queryKey: queryKeys.daltonMonitors.all });
          void queryClient.invalidateQueries({ queryKey: queryKeys.artifacts.pathsIn(workspaceId) });
          void queryClient.invalidateQueries({ queryKey: queryKeys.shareLinks.byWorkspace(workspaceId) });
        },
        onError: failed,
      });
    } else {
      patch.mutate({ code: link.code, patch: { shared: false } }, { onError: failed });
    }
  };

  return (
    <div className="pt-3 mt-3 border-t space-y-2" style={{ borderColor: 'var(--color-border-muted)' }}>
      <div className="flex items-center justify-between">
        <p className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
          {t('share.sharedInWorkspace')}
        </p>
        <span className="text-xs tabular-nums" style={{ color: 'var(--color-text-quaternary)' }}>{links.length}</span>
      </div>
      <ul className="max-h-48 overflow-y-auto space-y-1">
        {links.map((link) => (
          <li key={link.code} className="flex items-center gap-2 min-w-0">
            <FileText className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--color-icon-muted)' }} />
            <div className="flex-1 min-w-0">
              <p className="text-xs truncate" style={{ color: 'var(--color-text-primary)' }} title={link.path ?? undefined}>
                {sharedLinkName(link)}
              </p>
              {link.shared_at && (
                <p className="text-[0.6875rem]" style={{ color: 'var(--color-text-tertiary)' }}>
                  {t('share.sharedOn', { date: shortMonthDay(new Date(link.shared_at), locale) })}
                </p>
              )}
            </div>
            {canCopyLinks && (
              <button
                type="button"
                onClick={() => copyLink(link.code)}
                disabled={isConfirming}
                className="p-1 rounded-md shrink-0 disabled:opacity-50"
                style={{ color: copiedCode === link.code ? 'var(--color-success)' : 'var(--color-text-secondary)' }}
                title={t('share.copyLink')}
                aria-label={t('share.copyLink')}
              >
                {copiedCode === link.code ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
              </button>
            )}
            <button
              type="button"
              onClick={() => stopSharing(link)}
              disabled={patch.isPending || unshare.isPending}
              className="text-xs px-1.5 py-0.5 rounded-md shrink-0 disabled:opacity-50 hover:underline"
              style={{ color: 'var(--color-text-secondary)' }}
            >
              {t('share.stop')}
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}

interface ThreadSharePanelProps {
  threadId: string;
  /** The workspace whose shared files the panel lists; null hides the list. */
  workspaceId?: string | null;
  /** DALTON-HOOK(external-share-guard): drive open/visibility/focus revalidation when hosted in a popover or dialog. */
  open?: boolean;
  /** What the heading renders as: a dialog passes its title so the dialog is named by it. */
  Heading?: ElementType;
}

/**
 * A thread's public link: the share toggle, the URL to copy, and what visitors
 * may open. The status is the thread's one cached entry, read again as the
 * panel opens, so a host mounts it only while it is shown (the chat header's
 * popover, the sidebar's share dialog), keyed by the thread.
 */
export function ThreadSharePanel({
  threadId,
  workspaceId = null,
  open = true,
  Heading = 'span',
}: ThreadSharePanelProps) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  const [updating, setUpdating] = useState(false);
  const { orgT } = useAccount();

  const queryClient = useQueryClient();
  // DALTON-HOOK(external-share-guard): unified caller identity with open/focus/403 revalidation
  const identity = useCallerIdentity({ revalidateOnOpen: true, open });
  const isExternal = identity.isExternal;
  const isIdentityBlocked = identity.status !== 'ready' || identity.isConfirming;
  // DALTON-HOOK(share-redaction): fetch redaction_summary only while panel is open
  const { data: shareState, isPending, isError, refetch } = useThreadShareStatus(threadId, {
    refetchOnMount: 'always',
    includeSummary: open,
  });

  const isShared = shareState?.is_shared === true;
  const permissions = shareState?.permissions || {};
  // A rule against public links refuses turning one on, never turning one
  // off: a link shared before it stays, paused, and opens again unchanged
  // once the rule lifts.
  const standing = useLinkStanding(workspaceId, {
    surface: 'thread',
    linkOn: isShared,
    audience: permissions.audience,
    audiences: shareState?.audiences,
  });
  const { membersOnly, lockedOut, keptIn, state } = standing;
  const paused = state === 'paused';
  // DALTON-HOOK(external-share-guard): derive effective audience and file-permission visibility for two-tier sharing
  const effectiveAudience: ShareAudience = isExternal
    ? 'public'
    : permissions.audience === 'organization' || membersOnly
      ? 'organization'
      : 'public';
  const isOrgAudience = effectiveAudience === 'organization';
  const effectiveAllowFiles = isOrgAudience && permissions.allow_files === true;
  const effectiveAllowDownload = effectiveAllowFiles && permissions.allow_download === true;
  const showFilePermissions = !isExternal && isOrgAudience;
  const canOperateThreadShare = identity.canActAsOwner || isExternal;

  const save = useCallback(async (body: ThreadShareUpdateBody) => {
    setUpdating(true);
    try {
      await saveThreadSharing(queryClient, threadId, body);
    } catch (e) {
      console.error('Failed to update sharing:', e);
      if (isForbiddenError(e)) {
        void identity.revalidate();
      }
      const description =
        isForbiddenError(e) && apiErrorDetail(e) != null
          ? formatApiErrorDetail(e)
          : t('share.updateFailed');
      toast({ description, variant: 'destructive' });
    } finally {
      setUpdating(false);
    }
  }, [queryClient, threadId, identity, t]);

  // DALTON-HOOK(external-share-guard): stopping a share sends `{ is_shared: false }` without `permissions`;
  // enabling enforces public-only (no files) for external members, and public (no files) vs organization (files default on) for internal members
  const handleToggleShare = (enabled: boolean) => {
    if (!enabled) {
      return save({ is_shared: false });
    }
    const latest = identity.getLatestIdentity();
    if (latest.isConfirming || latest.status !== 'ready') {
      return;
    }
    if (latest.isExternal) {
      return save({
        is_shared: true,
        permissions: { audience: 'public', allow_files: false, allow_download: false },
      });
    }
    if (!latest.canActAsOwner) {
      return;
    }
    const rawPerms = shareState?.permissions || { allow_files: false, allow_download: false };
    const toMembers = standing.turnsOnToMembers;
    if (latest.isMultiUserAuth) {
      const targetAudience: ShareAudience =
        toMembers || rawPerms.audience === 'organization' ? 'organization' : 'public';
      if (targetAudience === 'organization') {
        const switchedToMembers = rawPerms.audience !== 'organization';
        const allowFiles = switchedToMembers ? true : (rawPerms.allow_files ?? true);
        const allowDownload = switchedToMembers ? true : (allowFiles && (rawPerms.allow_download ?? true));
        return save({
          is_shared: true,
          permissions: {
            ...rawPerms,
            audience: 'organization',
            allow_files: allowFiles,
            allow_download: allowDownload,
          },
        });
      }
      return save({
        is_shared: true,
        permissions: {
          ...rawPerms,
          audience: 'public',
          allow_files: false,
          allow_download: false,
        },
      });
    }
    return save({ is_shared: true, permissions: toMembers ? { ...rawPerms, audience: 'organization' } : rawPerms });
  };

  // DALTON-HOOK(external-share-guard): switching to organization defaults files+download on; switching to public disables both; external members are limited to public
  const handleAudience = (audience: ShareAudience) => {
    const latest = identity.getLatestIdentity();
    if (latest.isConfirming || latest.status !== 'ready') {
      return;
    }
    if (latest.isExternal) {
      if (audience !== 'public') {
        return;
      }
      return save({
        is_shared: shareState?.is_shared === true,
        permissions: { ...shareState?.permissions, audience: 'public', allow_files: false, allow_download: false },
      });
    }
    if (!latest.canActAsOwner) {
      return;
    }
    const nextPerms: ThreadSharePermissions =
      audience === 'organization'
        ? { ...shareState?.permissions, audience: 'organization', allow_files: true, allow_download: true }
        : { ...shareState?.permissions, audience: 'public', allow_files: false, allow_download: false };
    return save({
      is_shared: shareState?.is_shared === true,
      permissions: nextPerms,
    });
  };

  // DALTON-HOOK(external-share-guard): internal/admin members may toggle file permissions only on organization-audience shares, before or after enabling the link
  const handlePermissionChange = (key: keyof ThreadSharePermissions, value: boolean) => {
    const latest = identity.getLatestIdentity();
    if (
      latest.isConfirming ||
      latest.status !== 'ready' ||
      latest.isExternal ||
      !latest.canActAsOwner
    ) {
      return;
    }
    if (!isOrgAudience) {
      return;
    }
    const newPerms: ThreadSharePermissions = {
      ...shareState?.permissions,
      audience: 'organization',
      [key]: value,
    };
    // If disabling files, also disable download
    if (key === 'allow_files' && !value) {
      newPerms.allow_download = false;
    }
    return save({ is_shared: shareState?.is_shared === true, permissions: newPerms });
  };

  // DALTON-HOOK(external-share-guard): verify latest identity synchronously before copying thread share link
  const handleCopy = useCallback(() => {
    const latest = identity.getLatestIdentity();
    if (latest.isConfirming || latest.status !== 'ready' || (!latest.canActAsOwner && !latest.isExternal)) return;
    if (!shareState?.share_url) return;
    const fullUrl = `${window.location.origin}${shareState.share_url}`;
    copyText(fullUrl).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    }, (e) => {
      console.error('Failed to copy share link:', e);
      toast({ description: t('filePanel:shareLinkFailed'), variant: 'destructive' });
    });
  }, [identity, shareState, t]);


  if (isPending) {
    return (
      <div className="px-4 py-6 text-center">
        <Heading className="sr-only">{t('share.shareConversation')}</Heading>
        <span className="text-sm" style={{ color: 'var(--color-text-tertiary)' }}>{t('common.loading')}</span>
      </div>
    );
  }

  // Without the status the toggle would show a guess, and turning it on would
  // send default permissions over the thread's own.
  if (isError && !shareState) {
    return (
      <div className="px-4 py-6 text-center space-y-2">
        <Heading className="sr-only">{t('share.shareConversation')}</Heading>
        <p className="text-sm" style={{ color: 'var(--color-text-tertiary)' }}>{t('share.statusLoadFailed')}</p>
        <button
          type="button"
          onClick={() => void refetch()}
          className="text-xs hover:underline"
          style={{ color: 'var(--color-text-secondary)' }}
        >
          {t('common.retry')}
        </button>
      </div>
    );
  }

  // DALTON-HOOK(external-share-guard): external members see a public-only audience picker; internal/admin see both tiers
  const audiencePicker = isExternal && identity.status === 'ready' ? (
    <AudiencePicker
      value="public"
      publicAllowed={!lockedOut}
      hideMembers
      disabled={updating || lockedOut || isIdentityBlocked}
      onChange={(audience) => void handleAudience(audience)}
    />
  ) : !isExternal && identity.canActAsOwner && standing.picker ? (
    <AudiencePicker
      {...standing.picker}
      disabled={updating || lockedOut || isIdentityBlocked}
      onChange={(audience) => void handleAudience(audience)}
    />
  ) : null;

  const toggleDisabled = updating || lockedOut || (!isShared && isIdentityBlocked);
  // DALTON-HOOK(external-share-guard): hide share URL box while confirming or when caller identity is unavailable
  const canShowShareUrl =
    identity.status === 'ready' && !identity.isConfirming && canOperateThreadShare;
  // DALTON-HOOK(external-share-guard): render file checkboxes immediately on organization audience (before and after enabling)
  const filePermissionCheckboxes = showFilePermissions ? (
    <div className="space-y-2 pt-1">
      <p className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
        {t('share.permissions')}
      </p>
      <label className="flex items-center gap-2 cursor-pointer">
        <input
          type="checkbox"
          checked={effectiveAllowFiles}
          onChange={(e) => handlePermissionChange('allow_files', e.target.checked)}
          disabled={updating || lockedOut || isIdentityBlocked}
          className="rounded border-gray-300"
        />
        <span className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
          {t('share.allowFileBrowsing')}
        </span>
      </label>
      {effectiveAllowFiles && (
        <label className="flex items-center gap-2 cursor-pointer ml-4">
          <input
            type="checkbox"
            checked={effectiveAllowDownload}
            onChange={(e) => handlePermissionChange('allow_download', e.target.checked)}
            disabled={updating || lockedOut || isIdentityBlocked}
            className="rounded border-gray-300"
          />
          <span className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
            {t('share.allowFileDownload')}
          </span>
        </label>
      )}
    </div>
  ) : null;

  return (
    <div className="p-4 space-y-3">
      {/* DALTON-HOOK(external-share-guard): show live permission confirmation or retryable error notice */}
      {identity.isConfirming && (
        <div
          role="status"
          className="flex items-center gap-2 rounded-md border px-2.5 py-1.5 text-xs"
          style={{ borderColor: 'var(--color-border-muted)', color: 'var(--color-text-secondary)' }}
        >
          <Loader size={12} className="text-(--color-text-tertiary)" />
          <span>{t('share.confirmingIdentity')}</span>
        </div>
      )}
      {!identity.isConfirming && identity.status === 'error' && (
        <div
          role="alert"
          className="flex items-center justify-between gap-2 rounded-md border px-2.5 py-1.5 text-xs"
          style={{ borderColor: 'var(--color-border-muted)', color: 'var(--color-warning)' }}
        >
          <span>{t('share.identityFailed')}</span>
          <button
            type="button"
            onClick={() => void identity.revalidate()}
            className="shrink-0 hover:underline"
            style={{ color: 'var(--color-text-secondary)' }}
          >
            {t('common.retry')}
          </button>
        </div>
      )}

      {/* Header */}
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-2">
          {isShared ? (
            <Link2 className="h-4 w-4" style={{ color: paused ? 'var(--color-text-tertiary)' : 'var(--color-accent-primary)' }} />
          ) : (
            <Lock className="h-4 w-4" style={{ color: 'var(--color-text-tertiary)' }} />
          )}
          <Heading className="text-sm font-medium" style={{ color: 'var(--color-text-primary)' }}>
            {paused ? t('organization.share.paused')
              : isShared && isOrgAudience ? t('organization.share.membersLinkEnabled')
                : isShared ? t('share.publicLinkEnabled') : t('share.shareConversation')}
          </Heading>
        </div>
        {/* Toggle — DALTON-HOOK(external-share-guard): external members may toggle public thread sharing; stopping stays clickable while confirming/error */}
        {(isShared || state !== 'blocked') && (
          <button
            type="button"
            role="switch"
            aria-checked={isShared}
            aria-label={t('share.shareConversation')}
            onClick={() => handleToggleShare(!isShared)}
            disabled={toggleDisabled}
            className="tap-target relative inline-flex h-5 w-9 shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors disabled:cursor-not-allowed"
            style={{
              backgroundColor: isShared ? 'var(--color-accent-primary)' : 'var(--color-border-muted)',
              opacity: toggleDisabled ? 0.5 : 1,
            }}
          >
            <span
              className="pointer-events-none inline-block h-4 w-4 transform rounded-full bg-white shadow-sm ring-0 transition"
              style={{ transform: isShared ? 'translateX(16px)' : 'translateX(0)' }}
            />
          </button>
        )}
      </div>

      {!isShared && (
        <>
          <LinkRuleNote note={standing.note} />
          {audiencePicker}
          {/* DALTON-HOOK(external-share-guard): show file checkboxes as soon as organization audience is selected, before enabling the link */}
          {showFilePermissions && !lockedOut && canOperateThreadShare ? (
            filePermissionCheckboxes
          ) : (
            <>
              {isExternal && (
                <p className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                  {t('share.externalPublicOnlyHint')}
                </p>
              )}
              {!isExternal && !isOrgAudience && (
                <p className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                  {t('share.publicFilesExcludedHint')}
                </p>
              )}
            </>
          )}
          {/* DALTON-HOOK(share-redaction): show publishing boundary & hidden item counts before enabling share */}
          <ShareBoundaryNotice allowFiles={effectiveAllowFiles} summary={shareState?.redaction_summary} />
        </>
      )}

      {isShared && shareState && (
        <>
          {/* Share URL — DALTON-HOOK(external-share-guard): hide URL/copy until identity is ready; disable copy while confirming */}
          {canShowShareUrl && (
          <div className="flex items-center gap-2">
            <div
              className="flex-1 flex items-center px-3 py-1.5 rounded-md text-xs truncate"
              style={{
                backgroundColor: 'var(--color-bg-input)',
                color: 'var(--color-text-secondary)',
              }}
            >
              <span className="truncate">
                {window.location.origin}{shareState.share_url}
              </span>
            </div>
            <button
              onClick={handleCopy}
              disabled={isIdentityBlocked}
              className="p-1.5 rounded-md transition-colors shrink-0 disabled:opacity-50"
              style={{ color: copied ? 'var(--color-success)' : 'var(--color-text-secondary)' }}
              onMouseEnter={(e) => { if (!isIdentityBlocked) e.currentTarget.style.backgroundColor = 'var(--color-border-muted)'; }}
              onMouseLeave={(e) => { e.currentTarget.style.backgroundColor = ''; }}
              title={t('share.copyLink')}
            >
              {copied ? <Check className="h-4 w-4" /> : <Copy className="h-4 w-4" />}
            </button>
          </div>
          )}
          {/* DALTON-HOOK(share-redaction): audience-specific preview link (visitor view for public, member view for organization) */}
          {canShowShareUrl && !paused && shareState.share_url && (() => {
            const previewUrl = isOrgAudience
              ? shareState.share_url
              : `${shareState.share_url}${shareState.share_url.includes('?') ? '&' : '?'}as=visitor`;
            return (
              <a
                href={previewUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1.5 text-xs hover:underline"
                style={{ color: 'var(--color-accent-primary)' }}
              >
                <ExternalLink className="h-3.5 w-3.5 shrink-0" />
                <span>{isOrgAudience ? t('share.previewMemberView') : t('share.previewVisitorView')}</span>
              </a>
            );
          })()}

          {paused && <LinkRuleNote note={standing.note} />}
          {audiencePicker}
          {/* DALTON-HOOK(external-share-guard): show file checkboxes only on organization audience for internal/admin; show text-only notice on public audience */}
          {!paused && canOperateThreadShare && (
          <>
          {/* Permissions */}
          <div className="space-y-2 pt-1">
            {showFilePermissions ? (
              filePermissionCheckboxes
            ) : (
              <p className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                {isExternal ? t('share.externalPublicOnlyHint') : t('share.publicFilesExcludedHint')}
              </p>
            )}
            {/* DALTON-HOOK(share-redaction): fixed publishing boundary and DB-only hidden item counts */}
            <ShareBoundaryNotice allowFiles={effectiveAllowFiles} summary={shareState.redaction_summary} />
          </div>

          {/* Info: under "no one" the workspace's line says who opens it. */}
          {!keptIn && (
          <p className="text-xs pt-1" style={{ color: 'var(--color-text-tertiary)' }}>
            {isOrgAudience ? orgT('organization.share.membersCanView') : t('share.anyoneWithLink')}
          </p>
          )}
          <LinkRuleNote note={standing.note} />
          {/* DALTON-HOOK(external-share-guard): hide organization library publish row for external callers or while identity is unconfirmed */}
          {!isExternal && identity.status === 'ready' && identity.canActAsOwner && (
            <LibraryPublishRow
              target={{ kind: 'thread', threadId }}
              linkOn={isShared}
              hint={t('organization.library.publishThreadHint')}
            />
          )}
          </>
          )}
        </>
      )}
      {/* DALTON-HOOK(external-share-guard): pass unified identity to workspace shared links list */}
      {workspaceId && <SharedInWorkspace workspaceId={workspaceId} identity={identity} />}
    </div>
  );
}
