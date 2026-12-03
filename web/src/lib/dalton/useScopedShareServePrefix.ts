import { useCallback, useEffect, useState } from 'react';
import { workspaceRelativePath } from '@/pages/ChatAgent/utils/agentPaths';
import { mintSharedServeGrant } from '@/pages/SharedChat/api';

const THREAD_GRANT_SERVE_PREFIX_RE = /\/api\/v1\/public\/shared\/(t1\.[^/]+)\/files\/serve\/?$/;
const SCOPED_RENEW_MARGIN_MS = 2 * 60_000;
const MIN_RENEW_DELAY_MS = 10_000;

export function extractMemberThreadGrantFromServePrefix(prefix: string | null | undefined): string | null {
  if (!prefix) return null;
  const match = THREAD_GRANT_SERVE_PREFIX_RE.exec(prefix);
  if (!match) return null;
  try {
    return decodeURIComponent(match[1]);
  } catch {
    return match[1];
  }
}

export interface ScopedShareServePrefixResult {
  prefix: string | undefined;
  /** True when the caller supplied a `t1.` prefix that requires a directory-scoped `tf1.` grant. */
  scoped: boolean;
  error: Error | null;
  retry: () => void;
}

interface ScopedState {
  key: string;
  prefix?: string;
  error: Error | null;
}

/**
 * Resolve a directory-scoped 10-minute `tf1.` serve prefix when rendering an HTML
 * file under an organization member `t1.` share prefix. Non-`t1.` prefixes pass
 * through synchronously with no network request and no QueryClient requirement.
 */
export function useScopedShareServePrefix(
  prefix: string | null | undefined,
  filePath: string | null | undefined,
  root?: string | null,
): ScopedShareServePrefixResult {
  const threadGrant = extractMemberThreadGrantFromServePrefix(prefix);
  const relPath = filePath ? workspaceRelativePath(filePath, root) : '';
  const needsScoped = Boolean(threadGrant && relPath);
  const cacheKey = needsScoped ? `${threadGrant}\0${relPath}` : '';

  const [state, setState] = useState<ScopedState>({ key: '', error: null });
  const [attempt, setAttempt] = useState(0);

  const retry = useCallback(() => {
    setAttempt((n) => n + 1);
  }, []);

  useEffect(() => {
    if (!needsScoped || !threadGrant || !relPath) return;
    let cancelled = false;
    let renewTimer: ReturnType<typeof setTimeout> | null = null;
    const controller = new AbortController();

    const load = async () => {
      try {
        const res = await mintSharedServeGrant(threadGrant, relPath, { signal: controller.signal });
        if (cancelled) return;
        setState({ key: cacheKey, prefix: res.prefix, error: null });
        const ttlMs = Math.max(res.expires_in * 1000 - SCOPED_RENEW_MARGIN_MS, MIN_RENEW_DELAY_MS);
        renewTimer = setTimeout(() => {
          if (!cancelled) void load();
        }, ttlMs);
      } catch (err: unknown) {
        if (cancelled || controller.signal.aborted) return;
        const error = err instanceof Error ? err : new Error('Failed to mint shared HTML serve grant');
        setState((prev) =>
          prev.key === cacheKey && prev.prefix
            ? prev
            : { key: cacheKey, prefix: undefined, error },
        );
      }
    };

    void load();
    return () => {
      cancelled = true;
      controller.abort();
      if (renewTimer !== null) clearTimeout(renewTimer);
    };
  }, [needsScoped, threadGrant, relPath, cacheKey, attempt]);

  if (!needsScoped) {
    return {
      prefix: threadGrant ? undefined : (prefix ?? undefined),
      scoped: Boolean(threadGrant),
      error: null,
      retry,
    };
  }

  const active = state.key === cacheKey ? state : null;
  return {
    prefix: active?.prefix,
    scoped: true,
    error: !active?.prefix ? (active?.error ?? null) : null,
    retry,
  };
}
