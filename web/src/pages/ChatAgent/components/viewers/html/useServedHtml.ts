import { useArtifactRecord, useOwnedArtifact } from '@/hooks/useArtifact';
import { targetFor } from '@/lib/artifactTarget';
import { useWorkspaceFileGrant } from '@/hooks/useWorkspaceFileGrant';
import { useScopedShareServePrefix } from '@/lib/dalton/useScopedShareServePrefix'; // DALTON-HOOK(external-share-guard)
import { useWorkspaceFolders } from '../../../contexts/WorkspaceContext';
import type { PanelAccess } from '../../filePanel/types';
import { buildServeUrl } from './wsfilesUrl';

export interface ServedHtml {
  /** Byte-faithful, what the PDF render is fetched from. Absent until the prefix is known. */
  plainUrl?: string;
  /** What "open in new tab" and the print fallback open. */
  openUrl?: string;
  /** The owner's grant could not be minted, so nothing will load until `retry`. */
  error: Error | null;
  retry: () => void;
}

/**
 * The URLs one HTML file is served under, for the panel `access` describes.
 *
 * The owner's ride the workspace's signed grant, and a new tab opens the
 * file's own `/a/` page instead, since the served URL carries the grant; that
 * page is the file's record, made here if it has none (`useOwnedArtifact`). A
 * read-only look at a sibling's file is served the same way but makes no
 * record, so it offers the page only for a file that already has one. A
 * share passes the prefix its page was handed, which is already scoped to
 * what it shares, so the served URL is what opens there. A null `filePath`
 * asks for nothing.
 */
export function useServedHtml(
  workspaceId: string | null | undefined,
  filePath: string | null,
  access: PanelAccess,
): ServedHtml {
  const sharePrefix = access.kind === 'share' ? access.servePrefix : null;
  // DALTON-HOOK(team-sharing): a teammate's mirror panel never mints the
  // owner's file grant — the endpoint is owner-only and would only 403.
  const granted = !sharePrefix && !!filePath && !(access.kind === 'readOnly' && access.mirror);
  const grant = useWorkspaceFileGrant(granted ? workspaceId : null);
  const root = useWorkspaceFolders()?.rootDir;
  // DALTON-HOOK(external-share-guard): resolve per-HTML directory-scoped `tf1.` prefix for open-in-new-tab without exposing `t1.`
  const scopedShare = useScopedShareServePrefix(sharePrefix, filePath, root);
  const target = filePath ? targetFor('file', filePath, root) : null;
  const owned = useOwnedArtifact(access.kind === 'owner' ? workspaceId : null, target);
  const found = useArtifactRecord(access.kind === 'readOnly' ? workspaceId : null, target);
  const record = owned.record ?? found.data ?? undefined;

  const prefix = sharePrefix ?? grant.data?.prefix;
  const plainUrl = prefix && filePath ? buildServeUrl(prefix, filePath, { root }) : undefined;
  const openUrl = sharePrefix
    ? (scopedShare.prefix && filePath ? buildServeUrl(scopedShare.prefix, filePath, { root }) : undefined)
    : record?.url;

  return {
    plainUrl,
    openUrl,
    // A failed renewal keeps the grant it already had, and the frame keeps
    // loading under it; only a grant that never arrived is an error to show.
    error: granted && !grant.data ? grant.error ?? null : null,
    retry: () => void grant.refetch(),
  };
}
