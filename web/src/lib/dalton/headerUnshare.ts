import { useContext } from 'react';
import { QueryClient, QueryClientContext, useQuery } from '@tanstack/react-query';
import { queryKeys } from '@/lib/queryKeys';
import {
  getMonitorByArtifact,
  getSharedDocumentByArtifact,
  type MonitorSummary,
  type SharedDocumentSummary,
} from '@/pages/Monitors/api';
import { isHtmlFile } from '@/pages/ChatAgent/utils/filePaths';
import { useArtifactRecord } from '@/hooks/useArtifact';
import { targetFor as artifactTargetFor } from '@/lib/artifactTarget';

const FALLBACK_HEADER_UNSHARE_QUERY_CLIENT = new QueryClient({
  defaultOptions: { queries: { retry: false } },
});

/**
 * File-header stop-share entry: the path it acts on (owners act on the bound
 * artifact document) and whether it should show — an active link, an HTML public
 * monitor, or a non-HTML shared document (`members` / `company` / `public`).
 */
export function useDaltonHeaderUnshare({
  workspaceId,
  accessKind,
  artifactDoc,
  selectedFile,
  root,
  openUnshareOnly,
}: {
  workspaceId: string;
  accessKind: string;
  artifactDoc: string | null | undefined;
  selectedFile: string | null | undefined;
  root: string | null | undefined;
  openUnshareOnly: boolean;
}): { unsharePath: string | null | undefined; unshareShared: boolean } {
  const unsharePath = accessKind === 'owner' && artifactDoc ? artifactDoc : selectedFile;
  const { data: record } = useArtifactRecord(
    openUnshareOnly ? workspaceId : null,
    openUnshareOnly && unsharePath ? artifactTargetFor('file', unsharePath, root) : null,
  );
  const unshareShared = useDaltonHeaderUnshareShared(record, unsharePath, accessKind, openUnshareOnly);
  return { unsharePath, unshareShared };
}

function useDaltonHeaderUnshareShared(
  record: { artifact_id?: string | null; shared?: boolean | null } | null | undefined,
  filePath: string | null | undefined,
  accessKind: string,
  openUnshareOnly: boolean,
): boolean {
  const contextClient = useContext(QueryClientContext);
  const queryClient = contextClient ?? FALLBACK_HEADER_UNSHARE_QUERY_CLIENT;
  const enabled = Boolean(contextClient && openUnshareOnly);
  const isHtml = Boolean(filePath && isHtmlFile(filePath));
  const id = record?.artifact_id ?? '';
  const recordShared = Boolean(record?.shared);

  const { data: monitor } = useQuery<MonitorSummary | null>(
    {
      queryKey: queryKeys.daltonMonitors.byArtifact(id),
      queryFn: () => getMonitorByArtifact(id),
      enabled: Boolean(enabled && id && isHtml),
      retry: false,
    },
    queryClient,
  );

  const { data: sharedDoc } = useQuery<SharedDocumentSummary | null>(
    {
      queryKey: queryKeys.daltonMonitors.sharedDocumentByArtifact(id),
      queryFn: () => getSharedDocumentByArtifact(id),
      enabled: Boolean(enabled && id && !isHtml),
      retry: false,
    },
    queryClient,
  );

  const hasActiveDaltonShare = isHtml
    ? monitor?.visibility === 'public'
    : Boolean(sharedDoc && sharedDoc.visibility !== 'own');

  return accessKind === 'owner'
    ? !recordShared && hasActiveDaltonShare
    : Boolean(recordShared || hasActiveDaltonShare);
}

/**
 * True when the Publish/Unshare dialog should show the "Stop sharing" action:
 * active upstream link, public monitor, or non-HTML shared document (`members`/`company`/`public`).
 */
export function canStopDaltonShare({
  shared,
  activeShare,
  existingSharedDoc,
}: {
  shared: boolean;
  activeShare: Pick<MonitorSummary | SharedDocumentSummary, 'visibility'> | null;
  existingSharedDoc: Pick<SharedDocumentSummary, 'visibility'> | null;
}): boolean {
  return Boolean(
    shared ||
      activeShare?.visibility === 'public' ||
      (existingSharedDoc && existingSharedDoc.visibility !== 'own'),
  );
}
