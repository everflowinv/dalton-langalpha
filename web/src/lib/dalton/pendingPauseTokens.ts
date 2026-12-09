import type { QueryClient } from '@tanstack/react-query';
import { queryKeys } from '@/lib/queryKeys';
import { registerAuthReset } from '@/lib/authResets';

/**
 * Browser-session execution context for the publish dialog (not server
 * state). Holds a publish response's CAS pause token only while the workspace
 * detail cache is empty (for example, while the first detail GET is in flight
 * or when `/credentials/status` fails), so closing and reopening the dialog
 * within this tab still sends the token on the next submit. Removed as soon as
 * workspace detail data is written to the cache, and cleared on sign-out.
 */
const pendingPauseTokens = new Map<string, string>();
const pendingPauseTokenListeners = new Set<() => void>();
const watchedPauseQueryClients = new WeakSet<QueryClient>();

export function detailWorkspaceIdFromKey(key: readonly unknown[]): string | null {
  const prefix = queryKeys.workspaces.details();
  if (key.length !== prefix.length + 1) return null;
  for (let i = 0; i < prefix.length; i += 1) {
    if (key[i] !== prefix[i]) return null;
  }
  const id = key[prefix.length];
  return typeof id === 'string' ? id : null;
}

function notifyPendingPauseTokens(): void {
  pendingPauseTokenListeners.forEach((listener) => listener());
}

export function subscribePendingPauseTokens(listener: () => void): () => void {
  pendingPauseTokenListeners.add(listener);
  return () => pendingPauseTokenListeners.delete(listener);
}

export function deletePendingPauseToken(workspaceId: string): void {
  if (pendingPauseTokens.delete(workspaceId)) {
    notifyPendingPauseTokens();
  }
}

export function getPendingPauseToken(workspaceId: string): string | undefined {
  return pendingPauseTokens.get(workspaceId);
}

function ensureDetailCacheWatcher(qc: QueryClient): void {
  if (watchedPauseQueryClients.has(qc)) return;
  watchedPauseQueryClients.add(qc);
  qc.getQueryCache().subscribe((event) => {
    if (pendingPauseTokens.size === 0) return;
    if (event.type !== 'updated' && event.type !== 'added') return;
    if (event.query.state.data === undefined) return;
    const wsId = detailWorkspaceIdFromKey(event.query.queryKey);
    if (wsId) deletePendingPauseToken(wsId);
  });
}

export function setPendingPauseToken(qc: QueryClient, workspaceId: string, token: string): void {
  ensureDetailCacheWatcher(qc);
  if (pendingPauseTokens.get(workspaceId) === token) return;
  pendingPauseTokens.set(workspaceId, token);
  notifyPendingPauseTokens();
}

registerAuthReset(() => {
  if (pendingPauseTokens.size === 0) return;
  pendingPauseTokens.clear();
  notifyPendingPauseTokens();
});

