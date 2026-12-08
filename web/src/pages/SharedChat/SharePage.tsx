import React, { Suspense, useEffect, useState } from 'react'; // DALTON-HOOK(share-redaction)
import { useParams, useSearchParams } from 'react-router';
import { useQuery } from '@tanstack/react-query';
import { Loader } from '@/components/ui/loader';
import { GRANT_RENEW_MARGIN_MS, MIN_RENEW_INTERVAL_MS, msUntilRenewal } from '@/lib/expiry';
import { queryKeys } from '@/lib/queryKeys';
import { useAuth } from '../../contexts/AuthContext';
import { apiErrorObject, apiErrorStatus, retryUnlessClientError } from '@/api/errors'; // DALTON-HOOK(colleague-access)
import { isHtmlFile } from '../ChatAgent/utils/filePaths';
import { getSharedMetadata, type ShareMetadata } from './api';
import ShareUnavailable from './ShareUnavailable';
import SharedAppView from './SharedAppView';
import { withCopy } from '@/i18n';
// DALTON-HOOK(share-redaction): revocation unmount and initial-revalidation gate helpers
import {
  advanceShareRevalidationGate,
  createShareRevalidationGate,
  getStaleThreadFilesGate,
  isShareRevalidated,
  shouldUnmountShareView,
} from '@/lib/dalton/shareFileGuard';

// A file or app page never loads the chat replay, and an app page never loads
// the file viewers.
// DALTON-HOOK(monitors): SharedChatView and OwnerArtifactView reach PublishDialog ('monitors')
const SharedChatView = React.lazy(withCopy(() => import('./SharedChatView'), [
<<<<<<< HEAD
  'automation', 'customDashboard', 'dashboard', 'filePanel', 'mcp', 'monitors', 'orders', 'pageViewer', 'plugins', 'publish', 'toolArtifact', 'vault',
=======
  'automation', 'filePanel', 'mcp', 'pageViewer', 'plugins', 'publish', 'toolArtifact', 'vault', ...__PACK_COPY_SHARED_CHAT__,
>>>>>>> upstream/main
]));
const SharedFileView = React.lazy(withCopy(() => import('./SharedFileView'), [
  'filePanel', 'pageViewer', 'toolArtifact',
]));
const SharedPageView = React.lazy(withCopy(() => import('./SharedPageView'), ['filePanel']));
// The owner's own HTML file, live with comments; their other files read as a visitor's do.
const OwnerArtifactView = React.lazy(withCopy(() => import('./OwnerArtifactView'), [
  'filePanel', 'monitors', 'pageViewer', 'publish',
]));

/** An app's signed URL lasts an hour; swapping it reloads the running app, so only near the end. */
const APP_URL_MARGIN_MS = 5 * 60_000;

/** How long until the page's credential is due for renewal, or null for a link that has none. */
function renewalDelay({ data, dataUpdatedAt }: { data?: ShareMetadata; dataUpdatedAt: number }): number | null {
  if (data?.kind === 'app') return msUntilRenewal(data.expires_in, dataUpdatedAt, APP_URL_MARGIN_MS);
  if (data?.kind === 'file') return msUntilRenewal(data.expires_in, dataUpdatedAt, GRANT_RENEW_MARGIN_MS);
  // A member's grant on a thread link; a link open to anyone carries none.
  if (data?.kind === 'thread' && data.grant && data.expires_in != null) {
    return msUntilRenewal(data.expires_in, dataUpdatedAt, GRANT_RENEW_MARGIN_MS);
  }
  return null;
}

/**
 * A visitor's link is read again whenever its tab comes back, once the last
 * read is a minute old: an Update since moves the view to the new version,
 * and a link stopped since takes the page away. Neither reloads the version
 * on screen otherwise, since the view keeps its frame across a new grant.
 */
function followsLink(data?: ShareMetadata): boolean {
  return data?.kind === 'file' && data.access === 'public';
}

// DALTON-HOOK(share-redaction): public thread links carry no member grant and revalidate on focus/reconnect/visibility
function isPublicThreadShare(data?: ShareMetadata): boolean {
  return data?.kind === 'thread' && !data.grant;
}

function titleOf(data: ShareMetadata): string {
  switch (data.kind) {
    case 'thread':
      return data.title || data.workspace_name;
    case 'file':
      return data.access === 'public' ? data.title || data.name : data.name;
    case 'app':
      return data.title;
    default:
      data satisfies never;
      return '';
  }
}

function Loading() {
  return (
    <div className="flex items-center justify-center min-h-screen" style={{ backgroundColor: 'var(--color-bg-page)' }}>
      <Loader size={24} className="text-(--color-text-tertiary)" />
    </div>
  );
}

/**
 * `/s/` (chats) and `/a/` (files and apps). One metadata read decides what
 * the code is and the page hands off to the view for it, so either prefix
 * opens any code. The read waits for the session, because the owner of a
 * private link is only told apart from a visitor by the bearer.
 */
export default function SharePage(): React.ReactElement {
  const { shareToken = '' } = useParams<{ shareToken: string }>();
  const [search] = useSearchParams();
  const asVisitor = search.get('as') === 'visitor';
  // An app opened at a page other than its entry: an old preview URL's suffix.
  const path = search.get('path');
  const { isInitialized, userId } = useAuth();

  const metadata = useQuery({
    // The answer depends on who asks. A sign-in that reaches this tab from the
    // OAuth popup or another tab keeps the page mounted, so without the viewer
    // in the key a signed-out 404 would stay on screen with its Sign in gone.
    queryKey: queryKeys.share.metadata(shareToken, userId, asVisitor, path),
    queryFn: () => getSharedMetadata(shareToken, { asVisitor, path }),
    enabled: !!shareToken && isInitialized,
    // DALTON-HOOK(share-redaction): always revalidate share metadata on mount; public thread links revalidate on focus/reconnect while org grant links keep renewal-only schedule
    staleTime: 0,
    refetchOnMount: 'always',
    refetchInterval: (query) => {
      const delay = renewalDelay(query.state);
      return delay === null ? false : Math.max(delay, MIN_RENEW_INTERVAL_MS);
    },
    // The interval sleeps with a hidden tab, so one that comes back past its
    // renewal asks at once rather than on the next tick. Any earlier read
    // would mint a new grant and reload the page the owner is reading.
    refetchOnWindowFocus: (query) => isPublicThreadShare(query.state.data) || followsLink(query.state.data) || renewalDelay(query.state) === 0,
    refetchOnReconnect: (query) => isPublicThreadShare(query.state.data) || followsLink(query.state.data) || renewalDelay(query.state) === 0,
    // DALTON-HOOK(colleague-access): skip auto-retry on 503 auto_publish_paused so visitor sees readable pause copy immediately
    retry: (failureCount, err) => {
      if (apiErrorStatus(err) === 503 && apiErrorObject(err)?.code === 'auto_publish_paused') {
        return false;
      }
      return retryUnlessClientError(failureCount, err);
    },
  });

  const title = metadata.data ? titleOf(metadata.data) : '';
  useEffect(() => {
    if (!title) return;
    const previous = document.title;
    document.title = title;
    return () => { document.title = previous; };
  }, [title]);

  // DALTON-HOOK(share-redaction): revalidate public thread shares on visibilitychange and hold stale cached allow_files=true behind <Loading /> until initial revalidation settles
  const isPublicThread = isPublicThreadShare(metadata.data);
  const refetchMetadata = metadata.refetch;
  useEffect(() => {
    if (!isPublicThread) return;
    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible') {
        void refetchMetadata({ cancelRefetch: false });
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => document.removeEventListener('visibilitychange', onVisibilityChange);
  }, [isPublicThread, refetchMetadata]);

  // DALTON-HOOK(share-redaction): require a fresh successful revalidation on this mount before painting cached allow_files=true
  const mountKey = `${shareToken}:${userId ?? ''}:${asVisitor}:${path ?? ''}`;
  const { isFetching, isSuccess, isError, dataUpdatedAt } = metadata;
  const [mountGate, setMountGate] = useState(() =>
    createShareRevalidationGate(mountKey, { isFetching, isSuccess, isError, dataUpdatedAt }),
  );
  const hasRevalidated = isShareRevalidated(mountGate, mountKey, { isFetching, isSuccess, isError, dataUpdatedAt });
  useEffect(() => {
    setMountGate((prev) =>
      advanceShareRevalidationGate(prev, mountKey, { isFetching, isSuccess, isError, dataUpdatedAt }),
    );
  }, [mountKey, isFetching, isSuccess, isError, dataUpdatedAt]);

  // A failed refetch keeps the last answer, and the page it drew keeps working
  // until that answer's own credential lapses. A visitor's link answering 404
  // is a stop, not a failure: its files already refuse the grant on screen.
  const data = metadata.data;
  const gone = metadata.isError && apiErrorStatus(metadata.error) === 404;
  // A link that opens to members only, asked for signed out.
  const membersOnly = metadata.isError && apiErrorStatus(metadata.error) === 401
    && apiErrorObject(metadata.error)?.type === 'members_only';
  // DALTON-HOOK(colleague-access): legacy shared link paused pending owner confirmation (HTTP 503)
  const paused = metadata.isError && apiErrorStatus(metadata.error) === 503
    && apiErrorObject(metadata.error)?.code === 'auto_publish_paused';
  // DALTON-HOOK(share-redaction): unmount shared thread and public file views on 404 or 401 members_only
  if (!data || shouldUnmountShareView(data, gone || membersOnly)) {
    if (!metadata.isError) return <Loading />;
    if (gone) return <ShareUnavailable />;
    if (membersOnly) return <ShareUnavailable variant="membersOnly" />;
    if (paused) {
      return (
        <ShareUnavailable
          variant="paused"
          onRetry={() => void metadata.refetch()}
        />
      );
    }
    return <ShareUnavailable variant="failed" onRetry={() => void metadata.refetch()} />;
  }

  // DALTON-HOOK(share-redaction): gate stale cached allow_files=true until initial mount revalidation succeeds
  const staleGate = getStaleThreadFilesGate(data, { isFetching, isError }, hasRevalidated);
  if (staleGate === 'loading') return <Loading />;
  if (staleGate === 'failed') {
    return <ShareUnavailable variant="failed" onRetry={() => void metadata.refetch()} />;
  }

  switch (data.kind) {
    case 'thread':
      return (
        <Suspense fallback={<Loading />}>
          <SharedChatView
            key={shareToken}
            shareToken={shareToken}
            access={data.grant}
            metadata={data}
            refreshStamp={metadata.dataUpdatedAt}
            onPermissionForbidden={() => void metadata.refetch({ cancelRefetch: false })}
          />
        </Suspense>
      );
    case 'file':
      return (
        <Suspense fallback={<Loading />}>
          {data.access === 'public'
            ? (
              <SharedPageView
                key={shareToken}
                code={shareToken}
                metadata={data}
                onStale={() => void metadata.refetch({ cancelRefetch: false })}
              />
            )
            : isHtmlFile(data.path)
              ? <OwnerArtifactView key={shareToken} code={shareToken} metadata={data} />
              : <SharedFileView key={shareToken} code={shareToken} metadata={data} />}
        </Suspense>
      );
    case 'app':
      return <SharedAppView key={shareToken} code={shareToken} metadata={data} />;
    default:
      // A kind from a newer server than this tab: say so rather than crash.
      data satisfies never;
      return <ShareUnavailable variant="failed" onRetry={() => window.location.reload()} />;
  }
}
