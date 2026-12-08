import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import type { SearchKind } from '@/api/search';
<<<<<<< HEAD
import { isDaltonAuth } from '@/config/daltonAuth'; // DALTON-HOOK(colleague-dispatch)
import { useAllWorkspaces } from '@/hooks/useAllWorkspaces';
import { useSymbolSearch } from '@/hooks/useSymbolSearch';
import { resolveDualName } from '@/lib/displayName';
import { readMarkedTicker, readTypedTicker } from '@/lib/marketUtils';
import type { RecentTicker } from '@/lib/recentTickers';
import { queryWords } from '@/lib/textMatch';
// DALTON-HOOK(colleague-dispatch): palette recent threads follow the sidebar's open and isolation rules
import {
  resolveNavThreadPermissions,
  resolveNavWorkspacePermissions,
} from '@/pages/ChatAgent/components/NavigationRows';
import { recentThreadsQuery, workspaceThreadsQuery } from '@/pages/ChatAgent/utils/threadQueries';
import type { Thread, Workspace } from '@/types/api';
import {
  askRow,
  fileContentRow,
  fileRow,
  memoRow,
  searchFileContentRow,
  threadOfHit,
  threadOfList,
  threadRow,
  tickerRow,
  turnRow,
  type Verbs,
} from './rows';
import { usePaletteAccess } from './useVerbs'; // DALTON-HOOK(colleague-dispatch)
import { searchWithin } from './scope';
import { boostOwnTickers } from './ownTickers';
import { arrangeSearch, daltonDocGroup, findItems, mergeThreads, serverGroup, type Hit } from './search';
import type { LocalSources } from './useLocalSources';
import { useOwnTickers } from './useOwnTickers';
// DALTON-HOOK(global-search): query Dalton memos and workspace file-content hits
import { useConversationSearch, useDaltonDocumentSearch, useSearchPages, type SearchFailure } from './useServerSearch';
import type { PaletteGroup, PaletteItem, PreviewTarget, ViewSpec } from './types';
=======
import { queryWords } from '@/lib/textMatch';
import { useServerPacks } from '@/hooks/useServerPacks';
import { recentThreadsQuery, workspaceThreadsQuery } from '@/pages/ChatAgent/utils/threadQueries';
import { packKind, PACK_KINDS, usePackFinds } from './packKinds';
import { askRow, fileRow, threadOfHit, threadOfList, threadRow, turnRow, type Verbs } from './rows';
import { searchWithin } from './scope';
import { arrangeSearch, findItems, mergeThreads, serverGroup } from './search';
import type { LocalSources } from './useLocalSources';
import { useConversationSearch, useSearchPages, type SearchFailure } from './useServerSearch';
import { isTermLens, type PaletteGroup, type PaletteItem, type PreviewTarget, type ViewSpec } from './types';
>>>>>>> upstream/main

/** How many rows each group of a view of everything shows. */
const CAP = { threads: 5, turns: 4, files: 4, workspaces: 4, skills: 4, places: 5, actions: 4 } as const;
/** One more than a server group shows, so a full group knows it has more. */
const SERVER_LIMIT = Math.max(CAP.threads, CAP.turns, CAP.files) + 1;
/** DALTON-HOOK(global-search): page size fetched from `/api/v1/dalton/search`. */
const DALTON_DOC_LIMIT = 20;
/** How many recent threads the palette reads: the newest shown before a word is typed, and the titles matched at once while the server answers. */
const RECENT_THREADS = 50;
/** How many of them a view of threads shows before a word is typed. */
const RECENT_SHOWN = 10;
const ABOUT_FIRST: readonly SearchKind[] = ['threads'];

/** What a view shows for its query, however it was reached. */
export interface ViewResult {
  groups: PaletteGroup[];
  /** Rows may still arrive above the first, so Enter on it waits. */
  rowsPending: boolean;
  /**
   * Only Ask matched here while the server answers, so rows may still land
   * above it; Enter waits for them, but only for a moment, since a stalled
   * request would otherwise hold it for good.
   */
  serverMayLead: boolean;
  /** Rows are on their way: the field shows it's busy. */
  pending: boolean;
  /** Said above the rows: what went wrong, why there are none, or what to type. */
  note: string | null;
  /** What ⌘↵ hands to the agent. */
  ask: PaletteItem | null;
  /** The words searched for, bolded in the preview. */
  words: string[];
  /** Asks for the next page as the list nears its end; null for a view that is not paged. */
  loadMore: (() => void) | null;
  /** A preview pane beside the rows, and what it shows with no row's preview; null for none. */
  // DALTON-HOOK(global-search): requireTarget hides preview pane in files view when selecting path-only upstream rows
  preview: { fallback?: PreviewTarget; requireTarget?: boolean } | null;
}

/** What one view's rows came to, before the parts every view shares. */
interface Shown {
  groups: PaletteGroup[];
  rowsPending?: boolean;
  serverMayLead?: boolean;
  pending?: boolean;
  failure?: SearchFailure | null;
  /** Kinds the server's answer came back without (it ran out of time on them). */
  // DALTON-HOOK(global-search): allow surfacing non-fatal Dalton document search failure note & timeout warning
  failedKinds?: readonly (SearchKind | 'documents')[];
  contentTimedOut?: boolean;
  hint?: string | null;
  hasDocPreview?: boolean;
}

const group = (id: string, label: string, items: PaletteItem[]): PaletteGroup[] => (items.length > 0 ? [{ id, label, items }] : []);

/** A user's newest threads, everywhere or in one workspace (the list the sidebar reads). */
function useRecentThreads(workspaceId: string | null) {
  const { data, isLoading } = useQuery(
    workspaceId
      ? workspaceThreadsQuery(workspaceId, RECENT_THREADS)
      : recentThreadsQuery(RECENT_THREADS),
  );
  return { threads: data?.threads ?? [], loading: isLoading };
}

/**
 * The rows of one view of the palette. Every source is mounted once and
 * asked only for what the view shows: the newest threads (everywhere or in
 * the view's workspace), each pack's kind, the server's capped search for a
 * view of everything, its pages of one kind for a view of that kind, and
 * what the browser holds (`local`). A kind shows the same whether its prefix
 * asked for it or its group opened it. Local rows answer on every keystroke;
 * Enter waits (`rowsPending`) only for rows that may land above the first
 * the reader saw: what a pack's kind says the words most likely name (the
 * chart of a typed ticker), the recent threads on a cold open, and the
 * server where it is the only source, or where nothing but Ask matched while
 * it answers.
 */
export function useViewResult({ place, lens }: ViewSpec, query: string, v: Verbs, local: LocalSources): ViewResult {
  const { t } = v;
  // A term's view searches for the term, and for what is typed with it.
  const about = isTermLens(lens) ? lens : null;
  const text = about ? `${about.term} ${query}`.trim() : query;
  // One array per query, not per render: the preview pane parses its turn
  // again, and scrolls back to the first match, when its words change.
  const words = useMemo(() => queryWords(text), [text]);
  const searching = words.length > 0;
  const within = searchWithin(place);
  const view = isTermLens(lens) ? 'about' : lens ? lens.kind : place?.kind === 'thread' ? 'thread' : 'all';

  const recent = useRecentThreads(place?.kind === 'workspace' ? place.workspaceId : null);
  const offered = useServerPacks();
  const kinds = usePackFinds({ query, view, inPlace: !!place, verbs: v, offered });
  const capped = useConversationSearch(query, SERVER_LIMIT, view === 'all' && searching, within);
  const threadPages = useSearchPages(text, 'threads', view === 'threads', within);
  // A term's view asks for its threads with its first page of
  // conversations, in one request: its threads never page.
  const turnPages = useSearchPages(text, 'turns', view === 'turns' || view === 'about' || view === 'thread', within, view === 'about' ? ABOUT_FIRST : undefined);
  const filePages = useSearchPages(text, 'files', view === 'files', within);
  // DALTON-HOOK(global-search): root/workspace views use include_content=false; only files/fileContent request content
  const daltonDocsEnabled =
    searching &&
    (view === 'all' || view === 'files' || view === 'memos' || view === 'fileContent') &&
    place?.kind !== 'thread';
  const daltonIncludeContent = view === 'files' || view === 'fileContent';
  const workspaceScopeId = place?.kind === 'workspace' ? place.workspaceId : undefined;
  const daltonDocs = useDaltonDocumentSearch(
    query,
    DALTON_DOC_LIMIT,
    daltonDocsEnabled,
    workspaceScopeId,
    daltonIncludeContent,
  );
  const buildDaltonDocGroups = (shownFileHits: readonly { workspace_id: string; path: string }[], cap?: number) => {
    const shownKeys = new Set(shownFileHits.map((hit) => `${hit.workspace_id}:${hit.path}`));
    const rawMemos = daltonDocs.documents.filter((doc) => doc.kind === 'memo');
    const rawFileContent = daltonDocs.documents.filter(
      (doc) =>
        doc.kind === 'workspace_file' &&
        (!place || place.kind !== 'workspace' || doc.workspace_id === place.workspaceId) &&
        !shownKeys.has(`${doc.workspace_id ?? ''}:${doc.path}`),
    );
    const memoItems = (cap ? rawMemos.slice(0, cap) : rawMemos).map((doc) => memoRow(doc, v));
    const fileContentItems = (cap ? rawFileContent.slice(0, cap) : rawFileContent).map((doc) => fileContentRow(doc, v));
    return {
      memoItems,
      fileContentItems,
      memosMore: !!cap && rawMemos.length > cap,
      fileContentMore: !!cap && rawFileContent.length > cap,
      hasDocPreview: memoItems.some((item) => !!item.preview) || fileContentItems.some((item) => !!item.preview),
    };
  };
  const mergeDaltonFailure = (
    upstreamFailure: SearchFailure | null,
    upstreamFailedKinds: readonly SearchKind[],
  ): { failure: SearchFailure | null; failedKinds: (SearchKind | 'documents')[] } => {
    if (daltonDocs.failure === 'busy') {
      return { failure: upstreamFailure ?? 'busy', failedKinds: [...upstreamFailedKinds] };
    }
    return {
      failure: upstreamFailure,
      failedKinds:
        daltonDocs.failure === 'failed' && !upstreamFailure
          ? [...upstreamFailedKinds, 'documents']
          : [...upstreamFailedKinds],
    };
  };

<<<<<<< HEAD
  // DALTON-HOOK(colleague-dispatch): recent threads follow the sidebar's open and isolation rules
  // DALTON-HOOK(external-share-guard): isolated external threads stay out of recent and stay hidden while loading
  const { access, permissionsLoading, teamWorkspaceById } = usePaletteAccess();
  const { data: workspacesData } = useAllWorkspaces({ sortBy: 'activity', includeHome: true });
  const workspaceById = new Map<string, Workspace>();
  for (const [id, ws] of teamWorkspaceById) workspaceById.set(id, ws);
  for (const ws of workspacesData?.workspaces ?? []) workspaceById.set(ws.workspace_id, ws);
  const threadShown = (thread: Thread) => {
    const ws = workspaceById.get(thread.workspace_id);
    const perms = resolveNavThreadPermissions(
      { ...thread, title: thread.title ?? undefined },
      ws,
      access,
    );
    if (permissionsLoading && (perms.isColleagueWorkspace || perms.isForeignThread || !access.currentUserId || !ws)) {
      return false;
    }
    return perms.canCopyOrOpen && !perms.isIsolatedExternal;
  };
  const visibleRecentThreads = recent.threads.filter(threadShown);
  const recentRows = visibleRecentThreads.map((thread) => threadRow(threadOfList(thread, v), v));
  const recentTickers = (count: number) =>
    local.recentTickers.slice(0, count).map((row) => ({ row, item: tickerRow(row.symbol, '', t('palette.kind.chart'), v) }));
=======
  const recentRows = recent.threads.map((thread) => threadRow(threadOfList(thread, v), v));
  const kindsWaiting = kinds.some((found) => found.waits);
>>>>>>> upstream/main
  const noMatches = (rows: readonly unknown[], pending: boolean, failure: SearchFailure | null = null) =>
    searching && rows.length === 0 && !pending && !failure ? t('palette.noMatches') : null;
  // Before a word is typed, a view of threads (or a workspace) lists its newest.
  const newest = (): Shown => ({
    groups: group('recent', t('palette.group.recent'), recentRows.slice(0, RECENT_SHOWN)),
    pending: recent.loading,
    hint: !recent.loading && recentRows.length === 0 ? t('palette.scope.noThreads') : null,
  });
  // Every thread whose title matches: the recent ones at once, the server's pages after them.
  const allThreads = (served: typeof threadPages.threads) =>
    mergeThreads(
      findItems(recentRows, words, RECENT_THREADS),
      served.map((hit) => threadRow(threadOfHit(hit, v), v)),
      words,
      Infinity,
    ).hits.map((hit) => hit.item);
  const turnRows = (inThread = false) => turnPages.turns.map((hit) => turnRow(hit, v, { inThread }));

  const shown = ((): Shown => {
    switch (view) {
      case 'all': {
        if (!searching && place) return newest();
        if (!searching) {
          // Recent places, newest first: threads and what each pack's kind used lately.
          const mixed = [
<<<<<<< HEAD
            // DALTON-HOOK(colleague-dispatch): keep timestamps aligned with filtered visibleRecentThreads
            ...recentRows.slice(0, 5).map((item, i) => ({ item, at: Date.parse(visibleRecentThreads[i].updated_at ?? '') || 0 })),
            ...recentTickers(RECENT_TICKERS.main).map(({ row, item }) => ({ item, at: row.at })),
=======
            ...recentRows.slice(0, 5).map((item, i) => ({ item, at: Date.parse(recent.threads[i].updated_at ?? '') || 0 })),
            ...kinds.flatMap((found) => found.recent),
>>>>>>> upstream/main
          ].sort((a, b) => b.at - a.at);
          return {
            groups: [
              ...group('recent', t('palette.group.recent'), mixed.slice(0, 6).map((row) => row.item)),
              ...group('actions', t('palette.group.actions'), local.actions.slice(0, 3)),
            ],
          };
        }
        const { answer } = capped;
        const localThreads = findItems(recentRows, words, CAP.threads);
        const threads = mergeThreads(
          localThreads,
          answer.threads.map((hit) => threadRow(threadOfHit(hit, v), v)),
          words,
          CAP.threads,
        );
        const turns = answer.turns.map((hit, rank) => ({ item: turnRow(hit, v), rank }));
        const files = answer.files.map((hit, rank) => ({ item: fileRow(hit, v), rank }));
        const more = {
          threads: threads.more || !!answer.next_cursor.threads,
          turns: turns.length > CAP.turns || !!answer.next_cursor.turns,
          files: files.length > CAP.files || !!answer.next_cursor.files,
        };
        // With nothing but Ask found here, Enter waits for the server's
        // answer rather than asking: what was typed most likely names
        // something it holds. A row found here stays the one Enter takes.
        const onlyAsk = (found: number) => found === 0 && (capped.settling || daltonDocs.settling);
        // DALTON-HOOK(global-search): root & workspace views show Memos (include_content=false) and an on-demand trigger row for File content
        const shownFileHits = answer.files.slice(0, CAP.files);
        const { memoItems, memosMore } = buildDaltonDocGroups(shownFileHits, CAP.files);
        const fileContentTrigger = query.trim().length >= 2 && !capped.settling ? [searchFileContentRow(query, v)] : [];
        const serverShown = mergeDaltonFailure(capped.failure, capped.failedKinds);
        if (place) {
          // A workspace's own threads, conversations and files, each group opening whole.
          const items = { threads: threads.hits, turns: turns.slice(0, CAP.turns), files: files.slice(0, CAP.files) };
          const groups = [
            ...(['threads', 'turns', 'files'] as const).map((kind) =>
              serverGroup(kind, items[kind].map((hit) => hit.item), more[kind], t),
            ),
            daltonDocGroup('memos', memoItems, memosMore, t),
            daltonDocGroup('fileContent', fileContentTrigger, false, t),
          ];
          return {
            groups: groups.filter((g) => g.items.length > 0),
            rowsPending: recent.loading,
            serverMayLead: onlyAsk(localThreads.length),
            ...serverShown,
          };
        }
        const found = {
          threads: threads.hits,
          turns: turns.slice(0, CAP.turns),
          files: files.slice(0, CAP.files),
<<<<<<< HEAD
          // DALTON-HOOK(global-search): include memo hits and on-demand File content trigger row in arrangeSearch
          memos: memoItems,
          fileContent: fileContentTrigger,
          tickers: tickers.hits.slice(0, CAP.tickers),
=======
          kinds: PACK_KINDS.flatMap(({ kind, pack, entry }, i) => (offered.has(pack) ? [{ kind, label: entry.words(t).group, hits: kinds[i].hits }] : [])),
>>>>>>> upstream/main
          workspaces: findItems(local.workspaces, words, CAP.workspaces),
          skills: findItems(local.skills, words, CAP.skills),
          places: findItems([...local.pages, ...local.settings], words, CAP.places),
          actions: findItems(local.actions, words, CAP.actions),
        };
        const here = [localThreads, ...found.kinds.map((kind) => kind.hits), found.workspaces, found.skills, found.places, found.actions];
        return {
<<<<<<< HEAD
          groups: arrangeSearch(found, { ...more, memos: memosMore, fileContent: false }, t),
          rowsPending: (!!tickers.typed && tickers.loading) || recent.loading,
=======
          groups: arrangeSearch(found, more, t),
          rowsPending: kindsWaiting || recent.loading,
>>>>>>> upstream/main
          serverMayLead: onlyAsk(here.reduce((n, hits) => n + hits.length, 0)),
          ...serverShown,
        };
      }
      case 'thread': {
        // What was said in the thread, a page at a time with nothing capped.
        if (!searching) return { groups: [], hint: t('palette.scope.threadHint') };
        const rows = turnRows(true);
        const { settling, pending, failure } = turnPages;
        return { groups: group('turns', t('palette.group.turns'), rows), rowsPending: settling, pending, failure, hint: noMatches(rows, pending, failure) };
      }
      case 'about': {
        // The threads that name it come first and stay at their first page,
        // so a page of conversations added at the end never lands above them.
        const term = about?.term ?? '';
        const aboutKind = about ? packKind(about.of)?.about : undefined;
        const words = aboutKind?.words(term, t);
        return {
          groups: [
            ...(aboutKind && words ? group('about', words.head, [aboutKind.row(term, v)]) : []),
            ...group('threads', words?.threads ?? t('palette.group.threads'), allThreads(turnPages.threads)),
            ...group('turns', t('palette.group.turns'), turnRows()),
          ],
          pending: turnPages.pending,
          failure: turnPages.failure,
          failedKinds: turnPages.failedKinds,
        };
      }
      case 'threads': {
        if (!searching) return newest();
        // The recent threads matched at once lead, so Enter waits for nothing.
        const rows = allThreads(threadPages.threads);
        const { pending, failure } = threadPages;
        return { groups: group('threads', t('palette.group.threads'), rows), pending, failure, hint: noMatches(rows, pending, failure) };
      }
      case 'turns': {
        if (!searching) return { groups: [], hint: t('palette.scope.turnsHint') };
        // The server is their only source, so Enter waits for it.
        const rows = turnRows();
        const { settling, pending, failure } = turnPages;
        return { groups: group('turns', t('palette.group.turns'), rows), rowsPending: settling, pending, failure, hint: noMatches(rows, pending, failure) };
      }
      case 'files': {
        if (!searching) return { groups: [], hint: t('palette.scope.filesHint') };
        // DALTON-HOOK(global-search): `/` prefix & Files view include Memos, deduplicated File content, and timeout note
        const rows = filePages.files.map((hit) => fileRow(hit, v));
        const { memoItems, fileContentItems, hasDocPreview } = buildDaltonDocGroups(filePages.files);
        const groups = [
          ...group('files', t('palette.group.files'), rows),
          ...group('memos', t('palette.group.memos'), memoItems),
          ...group('fileContent', t('palette.group.fileContent'), fileContentItems),
        ];
        const settling = filePages.settling || daltonDocs.settling;
        const pending = filePages.pending || daltonDocs.pending;
        const { failure, failedKinds } = mergeDaltonFailure(filePages.failure, filePages.failedKinds);
        const allItems = [...rows, ...memoItems, ...fileContentItems];
        return {
          groups,
          rowsPending: settling,
          pending,
          failure,
          failedKinds,
          contentTimedOut: daltonDocs.contentTimedOut,
          hasDocPreview,
          hint:
            daltonDocs.contentTimedOut && allItems.length === 0
              ? null
              : noMatches(allItems, pending, failure ?? daltonDocs.failure),
        };
      }
      case 'memos': {
        // DALTON-HOOK(global-search): dedicated drilled-in view showing all personal memo hits
        if (!searching) return { groups: [], hint: t('palette.scope.placeholders.memos') };
        const { memoItems } = buildDaltonDocGroups([]);
        return {
          groups: group('memos', t('palette.group.memos'), memoItems),
          rowsPending: daltonDocs.settling,
          pending: daltonDocs.pending,
          failure: daltonDocs.failure,
          hasDocPreview: memoItems.some((item) => !!item.preview),
          hint: noMatches(memoItems, daltonDocs.pending, daltonDocs.failure),
        };
      }
      case 'fileContent': {
        // DALTON-HOOK(global-search): dedicated drilled-in view requesting include_content=true on demand
        if (!searching) return { groups: [], hint: t('palette.scope.placeholders.fileContent') };
        const { fileContentItems } = buildDaltonDocGroups([]);
        return {
          groups: group('fileContent', t('palette.group.fileContent'), fileContentItems),
          rowsPending: daltonDocs.settling,
          pending: daltonDocs.pending,
          failure: daltonDocs.failure,
          contentTimedOut: daltonDocs.contentTimedOut,
          hasDocPreview: fileContentItems.some((item) => !!item.preview),
          hint:
            daltonDocs.contentTimedOut && fileContentItems.length === 0
              ? null
              : noMatches(fileContentItems, daltonDocs.pending, daltonDocs.failure),
        };
      }
      case 'workspaces': {
        const rows = searching ? findItems(local.workspaces, words, Infinity).map((hit) => hit.item) : local.workspaces;
        return { groups: group('workspaces', t('palette.group.workspaces'), rows), hint: noMatches(rows, false) };
      }
      case 'actions': {
        // The app's actions and pages; settings are found by name.
        const matched = (items: PaletteItem[]) => (searching ? findItems(items, words, Infinity).map((hit) => hit.item) : items);
        const groups = [
          ...group('actions', t('palette.group.actions'), matched(local.actions)),
          ...group('places', t('palette.group.places'), searching ? matched([...local.pages, ...local.settings]) : local.pages),
        ];
        return { groups, hint: groups.length === 0 ? t('palette.noMatches') : null };
      }
      default: {
        // A pack's kind alone: what it used lately until a word is typed.
        const at = PACK_KINDS.findIndex((entry) => entry.kind === view);
        if (at < 0) return { groups: [] };
        const found = kinds[at];
        const words = PACK_KINDS[at].entry.words(t);
        const rows = searching ? found.hits.map((hit) => hit.item) : found.recent.map(({ item }) => item);
        return {
          groups: group(view, searching ? words.group : t('palette.group.recent'), rows),
          rowsPending: found.waits,
          hint: searching ? noMatches(rows, found.loading) : rows.length === 0 ? words.hint : null,
        };
      }
    }
  })();

  // ⌘↵ asks the place's agent, or where new work goes; a prefix says what is
  // being looked for, so it asks nothing. The Ask row is a view of
  // everything's (a place's included) last row.
<<<<<<< HEAD
  // DALTON-HOOK(colleague-dispatch): judge thread-scope Ask from Place ownerUserId and workspace
  // permissions instead of recent.threads. When ownerUserId is missing on a hit, allow own workspaces
  // and conservatively hide Ask in colleague or unresolved workspaces.
  let threadAskBlocked = false;
  if (place?.kind === 'thread') {
    const ws = workspaceById.get(place.workspaceId);
    const wsPerms = resolveNavWorkspacePermissions(ws ?? { workspace_id: place.workspaceId }, access);
    if (place.ownerUserId) {
      const threadPerms = resolveNavThreadPermissions(
        { thread_id: place.threadId, workspace_id: place.workspaceId, user_id: place.ownerUserId },
        ws,
        access,
      );
      threadAskBlocked = !threadPerms.canMutateThread;
    } else if (wsPerms.isColleagueWorkspace || (isDaltonAuth && !ws)) {
      threadAskBlocked = true;
    }
  }
  const ask = lens?.via === 'prefix' || threadAskBlocked ? null : askRow(place, text, v);
  const pages = view === 'threads' ? threadPages : view === 'files' ? filePages : view === 'turns' || view === 'ticker' || view === 'thread' ? turnPages : null;
=======
  const ask = lens?.via === 'prefix' ? null : askRow(place, text, v);
  const pages = view === 'threads' ? threadPages : view === 'files' ? filePages : view === 'turns' || view === 'about' || view === 'thread' ? turnPages : null;
>>>>>>> upstream/main
  const failure = shown.failure ?? null;
  // A kind the server ran out of time on is said once, above the rows; the others still show.
  // DALTON-HOOK(global-search): include content timeout note and keep Ask leading when only trigger row exists
  const kindsNote =
    [
      ...(shown.failedKinds ?? []).map((kind) => t(`palette.kindFailed.${kind}`)),
      ...(shown.contentTimedOut ? [t('palette.contentTimedOut')] : []),
    ].join(' ') || null;
  const askGroup = ask ? [{ id: 'ask', label: t('palette.group.ask'), items: [ask] }] : [];
  const onlyContentTrigger = shown.groups.length > 0 && shown.groups.every((g) => g.id === 'fileContent');
  const groups = lens || !ask ? shown.groups : onlyContentTrigger ? [...askGroup, ...shown.groups] : [...shown.groups, ...askGroup];
  return {
    groups,
    rowsPending: searching && !!shown.rowsPending,
    serverMayLead: searching && !!shown.serverMayLead,
    pending: !!shown.pending,
    note: failure === 'busy' ? t('palette.busy') : failure ? t('palette.searchFailed') : (kindsNote ?? shown.hint ?? null),
    ask,
    words,
    loadMore: pages?.loadMore ?? null,
    // DALTON-HOOK(global-search): show preview in files/memos/fileContent views only when active row has a preview target
    preview:
      view === 'files' || view === 'memos' || view === 'fileContent'
        ? shown.hasDocPreview
          ? { requireTarget: true }
          : null
        : !pages
          ? null
          : { fallback: place?.kind === 'thread' ? { kind: 'thread', threadId: place.threadId } : undefined },
  };
}
