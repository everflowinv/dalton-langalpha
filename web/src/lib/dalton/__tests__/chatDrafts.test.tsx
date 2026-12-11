import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createRef } from 'react';
import { MemoryRouter } from 'react-router';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import ChatInput, { type ChatInputHandle, type ChatInputProps } from '@/components/ui/chat-input';
import ChatInputCard from '@/pages/Dashboard/components/ChatInputCard';
import { queryKeys } from '@/lib/queryKeys';
import { quoteToken } from '@/components/ui/chat-input.quoteTokens';
import type { QuoteMention } from '@/components/ui/chat-input.types';
import {
  INFLIGHT_COPY_TTL_MS,
  INFLIGHT_STORAGE_PREFIX,
  appendInFlightCopy,
  loadInFlightCopies,
  pruneExpiredInFlightCopies,
  settleSendResult,
} from '../chatDrafts';
import { flushDrafts, readDraft, scheduleDraftSave } from '@/lib/composerDrafts';

const SAVE_DEBOUNCE_MS = 300;

// DALTON-HOOK(composer-drafts): the box's draft lives in upstream's store
// (`lib/composerDrafts`); the composer keeps only the sends still out. These
// read and seed that store, by place, for the signed-in (local) user.
const load = (draftKey: string, _userId?: string): string => readDraft(draftKey)?.text ?? '';
const save = (
  draftKey: string,
  text: string,
  _userId?: string,
  _now?: number,
  options?: { parts?: { quotes?: QuoteMention[] } },
): void => {
  scheduleDraftSave(draftKey, { text, mentions: options?.parts?.quotes ?? [], commands: [], files: [] });
  flushDrafts();
};
/** Upstream's draft under `draftKey`: its text, its quotes and its files' names. */
const storedDraft = (draftKey: string) => {
  const draft = readDraft(draftKey);
  return {
    text: draft?.text,
    quotes: draft?.mentions.filter((m): m is QuoteMention => m.kind === 'quote'),
    files: draft?.files.map((f) => f.name),
  };
};
/** Empties upstream's store and its parsed copy between tests. */
const resetSharedDrafts = () => {
  flushDrafts();
  localStorage.clear();
  window.dispatchEvent(new StorageEvent('storage', { key: null }));
};

const mockGetHomeWorkspace = vi.fn().mockResolvedValue({ workspace_id: 'ws-home' });

// The storage account a test may switch to; null keeps the real one.
const storageWho = vi.hoisted(() => ({ current: null as string | null }));
vi.mock('@/lib/userStorage', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/userStorage')>();
  return {
    ...actual,
    storageUser: () => storageWho.current ?? actual.storageUser(),
    useStorageUser: () => {
      const real = actual.useStorageUser();
      return storageWho.current ?? real;
    },
  };
});

// DALTON-HOOK(chat-large-upload): small composer attachments now stage via #782 uploadAttachment rather than FileReader
const pendingStages = vi.hoisted(
  () => [] as Array<{ resolve: (id: string) => void; reject: (err: unknown) => void }>,
);
const stageSeqRef = vi.hoisted(() => ({ current: 0 }));
const mockUploadAttachment = vi.hoisted(() => vi.fn());
const mockDiscardAttachment = vi.hoisted(() => vi.fn());

vi.mock('@/pages/ChatAgent/utils/attachmentUpload', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/pages/ChatAgent/utils/attachmentUpload')>();
  return {
    ...actual,
    uploadAttachment: mockUploadAttachment,
    stageAttachment: mockUploadAttachment,
    discardAttachment: mockDiscardAttachment,
  };
});

vi.mock('@/pages/ChatAgent/utils/api', () => ({
  getSkills: vi.fn().mockResolvedValue([]),
  getModelMetadata: vi.fn().mockResolvedValue({}),
  getHomeWorkspace: (...args: unknown[]) => mockGetHomeWorkspace(...args),
}));

vi.mock('@/hooks/useWorkspaces', () => ({
  useWorkspaces: () => ({ data: { workspaces: [] }, isLoading: false }),
}));

vi.mock('@/hooks/usePreferences', () => ({
  usePreferences: () => ({ preferences: undefined, isLoaded: true, isLoading: false }),
}));

vi.mock('@/components/ui/use-toast', () => ({
  useToast: () => ({ toast: vi.fn() }),
  toast: vi.fn(),
}));

function createQueryClient(userId?: string) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  if (userId) {
    queryClient.setQueryData(queryKeys.user.me(), { user_id: userId });
  }
  return queryClient;
}

function renderComposer(
  props: Partial<ChatInputProps> = {},
  options: { userId?: string; queryClient?: QueryClient; ref?: React.Ref<ChatInputHandle> } = {},
) {
  const queryClient = options.queryClient ?? createQueryClient(options.userId);
  const onSend = props.onSend ?? vi.fn<ChatInputProps['onSend']>().mockReturnValue(true);
  const ref = options.ref ?? createRef<ChatInputHandle>();

  const utils = render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <ChatInput ref={ref} onSend={onSend} {...props} />
      </MemoryRouter>
    </QueryClientProvider>,
  );

  const getTextarea = () => screen.getAllByRole('textbox')[0] as HTMLTextAreaElement;

  const rerenderComposer = (nextProps: Partial<ChatInputProps>) => {
    utils.rerender(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <ChatInput ref={ref} onSend={nextProps.onSend ?? onSend} {...props} {...nextProps} />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  };

  return {
    ...utils,
    onSend,
    queryClient,
    ref,
    getTextarea,
    rerenderComposer,
  };
}

describe('chatDrafts storage module & ChatInput composer drafts', () => {
  beforeEach(() => {
    resetSharedDrafts();
    mockGetHomeWorkspace.mockReset();
    mockGetHomeWorkspace.mockResolvedValue({ workspace_id: 'ws-home' });
    Element.prototype.scrollIntoView = vi.fn();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    resetSharedDrafts();
  });

  it('restores original text into the input and preserves the draft when onSend returns false or a rejected Promise', async () => {
    // 1. onSend returns false (sync or resolved false)
    const onSendFalse = vi.fn<ChatInputProps['onSend']>().mockReturnValue(false);
    const view1 = renderComposer({ draftKey: 'market:main', onSend: onSendFalse }, { userId: 'u-1' });

    fireEvent.change(view1.getTextarea(), {
      target: { value: 'question when workspace is missing', selectionStart: 34 },
    });
    fireEvent.click(screen.getByLabelText('Send message'));

    expect(onSendFalse).toHaveBeenCalledTimes(1);
    expect(view1.getTextarea().value).toBe('question when workspace is missing');
    expect(load('market:main', 'u-1')).toBe('question when workspace is missing');
    view1.unmount();

    // 2. onSend returns a Promise that resolves to false
    const onSendAsyncFalse = vi.fn<ChatInputProps['onSend']>().mockResolvedValue(false);
    const view2 = renderComposer({ draftKey: 'market:main', onSend: onSendAsyncFalse }, { userId: 'u-1' });
    expect(view2.getTextarea().value).toBe('question when workspace is missing');
    fireEvent.click(screen.getByLabelText('Send message'));

    await waitFor(() => {
      expect(view2.getTextarea().value).toBe('question when workspace is missing');
    });
    expect(load('market:main', 'u-1')).toBe('question when workspace is missing');
    view2.unmount();

    // 3. onSend returns a rejected Promise
    const onSendReject = vi.fn<ChatInputProps['onSend']>().mockRejectedValue(new Error('network error'));
    const view3 = renderComposer({ draftKey: 'market:main', onSend: onSendReject }, { userId: 'u-1' });
    fireEvent.change(view3.getTextarea(), {
      target: { value: 'question that rejects on send', selectionStart: 29 },
    });
    fireEvent.click(screen.getByLabelText('Send message'));

    await waitFor(() => {
      expect(view3.getTextarea().value).toBe('question that rejects on send');
    });
    expect(load('market:main', 'u-1')).toBe('question that rejects on send');
    view3.unmount();

    // 4. onSend returns undefined (missing return in wrapper) -> treated as failure, draft preserved
    const onSendUndefined = vi.fn<ChatInputProps['onSend']>().mockReturnValue(undefined);
    const view4 = renderComposer({ draftKey: 'thread:t-undef', onSend: onSendUndefined }, { userId: 'u-1' });
    fireEvent.change(view4.getTextarea(), {
      target: { value: 'draft when wrapper omits return', selectionStart: 31 },
    });
    fireEvent.click(screen.getByLabelText('Send message'));

    expect(onSendUndefined).toHaveBeenCalledTimes(1);
    expect(view4.getTextarea().value).toBe('draft when wrapper omits return');
    expect(load('thread:t-undef', 'u-1')).toBe('draft when wrapper omits return');
    view4.unmount();
  });

  it('preserves thread composer draft on budget rejection (402/429) or network failure, and clears it only on successful send', async () => {
    // Simulate ChatView's handleSendWithAttachments -> stableSendMessage -> handleSendMessage chain
    let nextOutcome: 'budget_402' | 'rate_429' | 'network_err' | 'ok' = 'budget_402';
    const simulatedThreadSend = vi.fn(async (send?: Parameters<ChatInputProps['onSend']>[0]): Promise<boolean> => {
      try {
        if (nextOutcome === 'budget_402') {
          throw Object.assign(new Error('Monthly token budget exceeded'), {
            status: 402,
            errorInfo: { code: 'budget_exceeded', message: 'Monthly token budget exceeded' },
          });
        }
        if (nextOutcome === 'rate_429') {
          throw Object.assign(new Error('Rate limit exceeded'), {
            status: 429,
            rateLimitInfo: { code: 'rate_limited' },
          });
        }
        if (nextOutcome === 'network_err') {
          throw new TypeError('Failed to fetch');
        }
        // The server took the turn: acceptance rides before the boolean.
        send?.modelOptions.onAccepted?.();
        return true;
      } catch {
        // Mirrors useChatMessages.ts catch branch returning false on 402/429/network failure
        return false;
      }
    });

    const handleSendWithAttachments: ChatInputProps['onSend'] = (send) => simulatedThreadSend(send);
    const view = renderComposer(
      { draftKey: 'thread:t-budget', onSend: handleSendWithAttachments },
      { userId: 'u-1' },
    );

    fireEvent.change(view.getTextarea(), {
      target: { value: 'deep dive on NVDA Q4 gross margin drivers', selectionStart: 41 },
    });

    // 1. Budget admission rejection (HTTP 402) -> draft preserved in input and localStorage
    fireEvent.click(screen.getByLabelText('Send message'));
    await waitFor(() => {
      expect(view.getTextarea().value).toBe('deep dive on NVDA Q4 gross margin drivers');
    });
    expect(load('thread:t-budget', 'u-1')).toBe('deep dive on NVDA Q4 gross margin drivers');

    // 2. Rate-limit / quota rejection (HTTP 429) -> draft still preserved
    nextOutcome = 'rate_429';
    fireEvent.click(screen.getByLabelText('Send message'));
    await waitFor(() => {
      expect(view.getTextarea().value).toBe('deep dive on NVDA Q4 gross margin drivers');
    });
    expect(load('thread:t-budget', 'u-1')).toBe('deep dive on NVDA Q4 gross margin drivers');

    // 3. Network failure -> draft still preserved
    nextOutcome = 'network_err';
    fireEvent.click(screen.getByLabelText('Send message'));
    await waitFor(() => {
      expect(view.getTextarea().value).toBe('deep dive on NVDA Q4 gross margin drivers');
    });
    expect(load('thread:t-budget', 'u-1')).toBe('deep dive on NVDA Q4 gross margin drivers');

    // 4. Subsequent send succeeds -> input stays cleared and stored draft is removed
    nextOutcome = 'ok';
    fireEvent.click(screen.getByLabelText('Send message'));
    await waitFor(() => {
      expect(load('thread:t-budget', 'u-1')).toBe('');
    });
    expect(view.getTextarea().value).toBe('');
    view.unmount();
  });

  it('settleSendResult only treats explicit true (sync or resolved) as success', async () => {
    const outcomes: boolean[] = [];
    const makePending = () => ({
      acceptSend: () => {},
      finalizeSend: (ok: boolean) => outcomes.push(ok),
      // B15: the handle's handoff and forced restore; unused by these outcomes.
      handOffToResend: () => {},
      restoreSend: () => {},
      markHostReturned: () => {},
    });

    settleSendResult(makePending(), () => true);
    settleSendResult(makePending(), () => false);
    settleSendResult(makePending(), () => undefined);
    settleSendResult(makePending(), () => Promise.resolve(true));
    settleSendResult(makePending(), () => Promise.resolve(false));
    settleSendResult(makePending(), () => Promise.resolve(undefined));
    settleSendResult(makePending(), () => Promise.reject(new Error('boom')));

    await waitFor(() => {
      expect(outcomes).toHaveLength(7);
    });
    expect(outcomes).toEqual([true, false, false, true, false, false, false]);
  });

  it('a superseded send settles without touching the newer send\'s stored draft or input', async () => {
    // A streams forever (its promise never settles by itself); B is a steer
    // sent mid-stream on the same draft key. A completing afterwards — in
    // success or failure — must not delete or restore over B. A send the
    // server takes reports acceptance before its boolean resolves.
    const resolvers: Array<(v: boolean) => void> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      (send) => new Promise<boolean>((resolve) => {
        resolvers.push((v: boolean) => {
          if (v) send.modelOptions.onAccepted?.();
          resolve(v);
        });
      }),
    );
    const view = renderComposer({ draftKey: 'thread:supersede', onSend }, { userId: 'u-1' });

    // Send A
    fireEvent.change(view.getTextarea(), { target: { value: 'first message', selectionStart: 13 } });
    fireEvent.click(screen.getByLabelText('Send message'));
    expect(view.getTextarea().value).toBe('');
    expect(loadInFlightCopies('thread:supersede', 'u-1')[0]?.text).toBe('first message');

    // Send B while A is still streaming: B appends its OWN copy — A's still
    // stands beside it (its verdict is unknown), so B's is found by text.
    fireEvent.change(view.getTextarea(), { target: { value: 'second steer', selectionStart: 11 } });
    fireEvent.click(screen.getByLabelText('Send message'));
    expect(loadInFlightCopies('thread:supersede', 'u-1').map((c) => c.text)).toContain('second steer');

    // A's turn completes — before the fix this deleted B's stored copy. A's
    // acceptance now clears A's own copy alone, superseded or not.
    await act(async () => {
      resolvers[0](true);
    });
    expect(loadInFlightCopies('thread:supersede', 'u-1').map((c) => c.text)).toEqual(['second steer']);

    // B's turn completes — its own settle clears its own copy.
    await act(async () => {
      resolvers[1](true);
    });
    expect(load('thread:supersede', 'u-1')).toBe('');
    expect(loadInFlightCopies('thread:supersede', 'u-1')).toHaveLength(0);
    expect(view.getTextarea().value).toBe('');
    view.unmount();

    // The failure twin: A' superseded and failed must not restore A's text
    // into an input that B' owns, and must not overwrite B' in storage.
    const resolvers2: Array<(v: boolean) => void> = [];
    const onSend2 = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      () => new Promise<boolean>((resolve) => { resolvers2.push(resolve); }),
    );
    const view2 = renderComposer({ draftKey: 'thread:supersede2', onSend: onSend2 }, { userId: 'u-1' });
    fireEvent.change(view2.getTextarea(), { target: { value: 'first again', selectionStart: 11 } });
    fireEvent.click(screen.getByLabelText('Send message'));
    fireEvent.change(view2.getTextarea(), { target: { value: 'steer again', selectionStart: 10 } });
    fireEvent.click(screen.getByLabelText('Send message'));
    await act(async () => {
      resolvers2[0](false);
    });
    // Round 9 rule: A' was superseded and definitely not taken, so it comes
    // back into the box (it is the user's words, not a "may have been sent"
    // offer) and its copy goes; B' is still out, so B''s copy stands.
    expect(view2.getTextarea().value).toBe('first again');
    expect(loadInFlightCopies('thread:supersede2', 'u-1').map((c) => c.text)).toEqual(['steer again']);
    view2.unmount();
  });

  it('an older send stays superseded after the newer send on its key has already settled', async () => {
    const resolvers: Array<(v: boolean) => void> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      () => new Promise<boolean>((resolve) => { resolvers.push(resolve); }),
    );
    const view = renderComposer({ draftKey: 'thread:gen', onSend }, { userId: 'u-1' });
    fireEvent.change(view.getTextarea(), { target: { value: 'older A', selectionStart: 7 } });
    fireEvent.click(screen.getByLabelText('Send message'));
    fireEvent.change(view.getTextarea(), { target: { value: 'newer B', selectionStart: 7 } });
    fireEvent.click(screen.getByLabelText('Send message'));

    // B fails first: its copy comes back into the box and the live draft, and
    // B's copy entry goes. A is still out — its copy stands until its verdict.
    await act(async () => {
      resolvers[1](false);
    });
    expect(load('thread:gen', 'u-1')).toBe('newer B');
    expect(loadInFlightCopies('thread:gen', 'u-1').map((c) => c.text)).toEqual(['older A']);

    // A then succeeds: superseded, so it touches neither B's box nor B's
    // draft — but its acceptance clears its OWN copy, and nothing lingers.
    await act(async () => {
      resolvers[0](true);
    });
    expect(load('thread:gen', 'u-1')).toBe('newer B');
    expect(loadInFlightCopies('thread:gen', 'u-1')).toHaveLength(0);
    expect(view.getTextarea().value).toBe('newer B');
    view.unmount();
  });

  it('a send superseded only by a send on another key still clears its own key', async () => {
    // The market panel's key moves from its workspace form to the new thread's
    // once the thread exists; a send on the new key must not strand the first.
    // The first send is accepted (the real path reports it), which clears its
    // own key alone.
    const resolvers: Array<(v: boolean) => void> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      (send) => new Promise<boolean>((resolve) => {
        resolvers.push((v: boolean) => {
          if (v) send.modelOptions.onAccepted?.();
          resolve(v);
        });
      }),
    );
    const view = renderComposer({ draftKey: 'market:panel:ws-1:NVDA', onSend }, { userId: 'u-1' });
    fireEvent.change(view.getTextarea(), { target: { value: 'first on old key', selectionStart: 16 } });
    fireEvent.click(screen.getByLabelText('Send message'));
    // The unresolved send's copy stands under its own key; the live draft is gone with the box.
    expect(load('market:panel:ws-1:NVDA', 'u-1')).toBe('');
    expect(loadInFlightCopies('market:panel:ws-1:NVDA', 'u-1')[0]?.text).toBe('first on old key');

    view.rerenderComposer({ draftKey: 'market:panel:th-9', onSend });
    fireEvent.change(view.getTextarea(), { target: { value: 'second on new key', selectionStart: 17 } });
    fireEvent.click(screen.getByLabelText('Send message'));

    await act(async () => {
      resolvers[0](true);
    });
    expect(load('market:panel:ws-1:NVDA', 'u-1')).toBe('');
    expect(loadInFlightCopies('market:panel:ws-1:NVDA', 'u-1')).toHaveLength(0);
    expect(loadInFlightCopies('market:panel:th-9', 'u-1')[0]?.text).toBe('second on new key');
    view.unmount();
  });

  it('acceptSend settles the draft as sent before the stream ends, and a later failure does not restore it', async () => {
    // The wiring useChatMessages provides: onAccepted fires when the server
    // takes the send (run_id metadata), long before the stream promise
    // resolves. The draft must be gone by then, so a reload mid-stream never
    // restores a sent message; the eventual return value is only a fallback.
    let resolveStream!: (v: boolean) => void;
    const seenAccepted: Array<boolean | undefined> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      (send) => {
        seenAccepted.push(typeof send.modelOptions.onAccepted === 'function');
        send.modelOptions.onAccepted?.();
        return new Promise<boolean>((resolve) => { resolveStream = resolve; });
      },
    );
    const view = renderComposer({ draftKey: 'thread:accept', onSend }, { userId: 'u-1' });

    fireEvent.change(view.getTextarea(), { target: { value: 'long running analysis', selectionStart: 21 } });
    fireEvent.click(screen.getByLabelText('Send message'));

    // The stream is still running (promise pending), but acceptance already
    // settled the send: storage cleared, input cleared.
    expect(seenAccepted).toEqual([true]);
    expect(load('thread:accept', 'u-1')).toBe('');
    expect(view.getTextarea().value).toBe('');

    // The stream later reports failure (e.g. a post-acceptance transport
    // error surfaced as false): acceptance already settled — nothing comes back.
    await act(async () => {
      resolveStream(false);
    });
    expect(load('thread:accept', 'u-1')).toBe('');
    expect(view.getTextarea().value).toBe('');
    view.unmount();
  });

  it('preserves follow-up text typed while awaiting a send that later fails across unmount and remount', async () => {
    let resolveSend!: (val: boolean) => void;
    const onSendPending = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      () => new Promise<boolean>((resolve) => { resolveSend = resolve; }),
    );

    const view = renderComposer({ draftKey: 'thread:pending-fail', onSend: onSendPending }, { userId: 'u-1' });
    fireEvent.change(view.getTextarea(), {
      target: { value: 'original sent message', selectionStart: 21 },
    });
    fireEvent.click(screen.getByLabelText('Send message'));
    expect(view.getTextarea().value).toBe('');

    // User types follow-up while send is still in flight
    fireEvent.change(view.getTextarea(), {
      target: { value: 'continuation typed while waiting', selectionStart: 32 },
    });

    // Send fails
    await act(async () => {
      resolveSend(false);
    });

    const expectedMerged = 'original sent message\n\ncontinuation typed while waiting';
    expect(view.getTextarea().value).toBe(expectedMerged);
    expect(load('thread:pending-fail', 'u-1')).toBe(expectedMerged);

    // Unmount and remount -> merged text with continuation is still preserved
    view.unmount();
    const remounted = renderComposer({ draftKey: 'thread:pending-fail' }, { userId: 'u-1' });
    expect(remounted.getTextarea().value).toBe(expectedMerged);
    remounted.unmount();
  });

  it('restores text and keeps draft when Dashboard ChatInputCard fails to resolve workspace', async () => {
    mockGetHomeWorkspace.mockResolvedValue({ workspace_id: '' });
    const queryClient = createQueryClient('u-1');

    const { unmount } = render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <ChatInputCard />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const textarea = screen.getAllByRole('textbox')[0] as HTMLTextAreaElement;
    fireEvent.change(textarea, {
      target: { value: 'dashboard prompt with failing workspace', selectionStart: 39 },
    });
    fireEvent.click(screen.getByLabelText('Send message'));

    await waitFor(() => {
      expect(textarea.value).toBe('dashboard prompt with failing workspace');
    });
    expect(load('new:dashboard', 'u-1')).toBe('dashboard prompt with failing workspace');
    unmount();
  });

  it('gives priority to external prefill (prefillMessage) over a stored draft', () => {
    save('market:main', 'older stored draft', 'u-1');
    const onClearPrefill = vi.fn();

    const view = renderComposer(
      {
        draftKey: 'market:main',
        prefillMessage: 'Analyze NVDA earnings',
        onClearPrefill,
      },
      { userId: 'u-1' },
    );

    expect(view.getTextarea().value).toBe('Analyze NVDA earnings');
    expect(onClearPrefill).toHaveBeenCalledTimes(1);

    // Parent clears prefillMessage prop after onClearPrefill -> prefill text remains, not overwritten by old draft
    view.rerenderComposer({
      draftKey: 'market:main',
      prefillMessage: '',
      onClearPrefill,
    });
    expect(view.getTextarea().value).toBe('Analyze NVDA earnings');
  });

  it('drops corrupt in-flight copy entries validated with Zod', () => {
    const corruptKey = `${INFLIGHT_STORAGE_PREFIX}anon:thread:corrupt`;
    localStorage.setItem(corruptKey, JSON.stringify([{ id: 123, text: 456, savedAt: 'bad' }]));
    expect(loadInFlightCopies('thread:corrupt', 'anon')).toEqual([]);
    expect(localStorage.getItem(corruptKey)).toBeNull();
  });

  it('prunes in-flight copies older than 7 days on mount without touching fresh copies', () => {
    const now = Date.now();
    const eightDaysAgo = now - INFLIGHT_COPY_TTL_MS - 24 * 60 * 60 * 1000;
    const abandonedKey = `${INFLIGHT_STORAGE_PREFIX}u-1:thread:abandoned`;
    const mixedKey = `${INFLIGHT_STORAGE_PREFIX}u-1:thread:mixed`;
    const recentKey = `${INFLIGHT_STORAGE_PREFIX}u-1:thread:recent`;

    localStorage.setItem(
      abandonedKey,
      JSON.stringify([{ id: 'old-1', text: 'stale send from 8 days ago', savedAt: eightDaysAgo }]),
    );
    localStorage.setItem(
      mixedKey,
      JSON.stringify([
        { id: 'old-2', text: 'expired copy in mixed slot', savedAt: eightDaysAgo },
        { id: 'fresh-2', text: 'fresh copy in mixed slot', savedAt: now },
      ]),
    );
    localStorage.setItem(
      recentKey,
      JSON.stringify([{ id: 'fresh-1', text: 'recent unresolved send', savedAt: now }]),
    );

    // Opening another conversation sweeps expired in-flight copies across localStorage.
    const view = renderComposer({ draftKey: 'thread:other' }, { userId: 'u-1' });
    expect(localStorage.getItem(abandonedKey)).toBeNull();
    expect(loadInFlightCopies('thread:mixed', 'u-1').map((c) => c.text)).toEqual(['fresh copy in mixed slot']);
    expect(loadInFlightCopies('thread:recent', 'u-1').map((c) => c.text)).toEqual(['recent unresolved send']);
    expect(pruneExpiredInFlightCopies(now)).toBe(0);
    view.unmount();
  });

  it('degrades silently without throwing when localStorage throws errors', () => {
    const getItemSpy = vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new DOMException('Blocked', 'SecurityError');
    });
    const setItemSpy = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new DOMException('Quota exceeded', 'QuotaExceededError');
    });
    const removeItemSpy = vi.spyOn(Storage.prototype, 'removeItem').mockImplementation(() => {
      throw new DOMException('Blocked', 'SecurityError');
    });

    expect(() => loadInFlightCopies('thread:err', 'u-1')).not.toThrow();
    expect(loadInFlightCopies('thread:err', 'u-1')).toEqual([]);
    expect(() => appendInFlightCopy('thread:err', 'some text', 'u-1')).not.toThrow();
    expect(appendInFlightCopy('thread:err', 'some text', 'u-1')).toBeNull();

    expect(() => {
      const view = renderComposer({ draftKey: 'thread:err' }, { userId: 'u-1' });
      fireEvent.change(view.getTextarea(), {
        target: { value: 'typing with broken storage', selectionStart: 26 },
      });
      view.rerenderComposer({ draftKey: 'thread:err-2' });
      view.unmount();
    }).not.toThrow();

    getItemSpy.mockRestore();
    setItemSpy.mockRestore();
    removeItemSpy.mockRestore();
  });

  it('offers an unresolved send\'s copy above the box after a reload: put back, drop, or send beside it', async () => {
    const noticeText =
      'Your last send may already have gone through. Check the conversation before sending it again.';

    // 1. Ordinary draft (typed, never sent) -> no offer on mount or after remount
    const ordinary = renderComposer({ draftKey: 'thread:ordinary' }, { userId: 'u-1' });
    fireEvent.change(ordinary.getTextarea(), {
      target: { value: 'ordinary unsent draft', selectionStart: 21 },
    });
    expect(screen.queryByTestId('in-flight-draft-notice')).toBeNull();
    ordinary.unmount();

    const ordinaryRemounted = renderComposer({ draftKey: 'thread:ordinary' }, { userId: 'u-1' });
    expect(ordinaryRemounted.getTextarea().value).toBe('ordinary unsent draft');
    expect(screen.queryByTestId('in-flight-draft-notice')).toBeNull();
    ordinaryRemounted.unmount();

    // 2. A send whose verdict never arrived: the reload keeps the box's live
    // draft (here empty) and offers the copy above it — never merged in.
    const pendingSend = new Promise<boolean>(() => {});
    const onSendPending = vi.fn<ChatInputProps['onSend']>().mockReturnValue(pendingSend);
    const sentView = renderComposer(
      { draftKey: 'thread:in-flight-edit', onSend: onSendPending },
      { userId: 'u-1' },
    );
    fireEvent.change(sentView.getTextarea(), {
      target: { value: 'message sent before reload', selectionStart: 26 },
    });
    fireEvent.click(screen.getByLabelText('Send message'));
    expect(sentView.getTextarea().value).toBe('');
    expect(screen.queryByTestId('in-flight-draft-notice')).toBeNull();
    sentView.unmount();

    const offered = renderComposer(
      { draftKey: 'thread:in-flight-edit' },
      { userId: 'u-1' },
    );
    // The box is empty (nothing was typed since); the offer stands above it.
    expect(offered.getTextarea().value).toBe('');
    expect(screen.getByTestId('in-flight-draft-notice').textContent).toContain(noticeText);
    expect(screen.getByTestId('in-flight-draft-text').textContent).toBe('message sent before reload');
    offered.unmount();

    // 3. "Put back" seats the copy into the box — ahead of whatever is typed
    // since — and removes the offer; the live draft that lands is what a
    // reload keeps.
    const offeredWithTyping = renderComposer(
      { draftKey: 'thread:in-flight-edit' },
      { userId: 'u-1' },
    );
    fireEvent.change(offeredWithTyping.getTextarea(), {
      target: { value: 'typed meanwhile', selectionStart: 14 },
    });
    expect(screen.getByTestId('in-flight-draft-notice').textContent).toContain(noticeText);
    fireEvent.click(screen.getByTestId('in-flight-draft-restore'));
    expect(screen.queryByTestId('in-flight-draft-notice')).toBeNull();
    expect(offeredWithTyping.getTextarea().value).toBe('message sent before reload\n\ntyped meanwhile');
    offeredWithTyping.unmount();

    const afterRestore = renderComposer({ draftKey: 'thread:in-flight-edit' }, { userId: 'u-1' });
    expect(afterRestore.getTextarea().value).toBe('message sent before reload\n\ntyped meanwhile');
    expect(screen.queryByTestId('in-flight-draft-notice')).toBeNull();
    afterRestore.unmount();

    // 4. "Discard" drops the copy: the offer and the stored copy both go,
    // the live draft stays as typed.
    const pending2 = new Promise<boolean>(() => {});
    const sentAgain = renderComposer(
      { draftKey: 'thread:in-flight-discard', onSend: vi.fn<ChatInputProps['onSend']>().mockReturnValue(pending2) },
      { userId: 'u-1' },
    );
    fireEvent.change(sentAgain.getTextarea(), {
      target: { value: 'gone without an answer', selectionStart: 22 },
    });
    fireEvent.click(screen.getByLabelText('Send message'));
    sentAgain.unmount();

    const toDiscard = renderComposer({ draftKey: 'thread:in-flight-discard' }, { userId: 'u-1' });
    expect(screen.getByTestId('in-flight-draft-notice').textContent).toContain(noticeText);
    fireEvent.click(screen.getByTestId('in-flight-draft-discard'));
    expect(screen.queryByTestId('in-flight-draft-notice')).toBeNull();
    expect(toDiscard.getTextarea().value).toBe('');
    toDiscard.unmount();

    const afterDiscard = renderComposer({ draftKey: 'thread:in-flight-discard' }, { userId: 'u-1' });
    expect(afterDiscard.getTextarea().value).toBe('');
    expect(screen.queryByTestId('in-flight-draft-notice')).toBeNull();
    afterDiscard.unmount();

    // 5. Sending beside the offer (the box's own draft) accepts the new send
    // alone; the offer keeps standing until the user answers it.
    const pending3 = new Promise<boolean>(() => {});
    const besideView = renderComposer(
      { draftKey: 'thread:in-flight-beside', onSend: vi.fn<ChatInputProps['onSend']>().mockReturnValue(pending3) },
      { userId: 'u-1' },
    );
    fireEvent.change(besideView.getTextarea(), {
      target: { value: 'first, unresolved', selectionStart: 18 },
    });
    fireEvent.click(screen.getByLabelText('Send message'));
    besideView.unmount();

    const beside = renderComposer(
      { draftKey: 'thread:in-flight-beside', onSend: vi.fn<ChatInputProps['onSend']>().mockReturnValue(pending3) },
      { userId: 'u-1' },
    );
    fireEvent.change(beside.getTextarea(), {
      target: { value: 'second thought', selectionStart: 13 },
    });
    expect(screen.getByTestId('in-flight-draft-notice').textContent).toContain(noticeText);
    beside.unmount();
  });
});

// sync3 B15: the stored draft is v2 — beside its text it keeps the quote chips
// the text still holds (token included) and whether attachments stood beside
// them. A v1 entry is the draft's earlier, text-only self: it restores as
// plain text until a v2 save replaces it. Attachments are never persisted; a
// restore that had them says to add them again instead of leaving placeholder
// words in the draft.
describe('chatDrafts v2 — quotes and the attachments-lost notice', () => {
  const ANALYST = { kind: 'message', speaker: 'Analyst' } as const;

  /** A QuoteMention exactly as the composer mints it, on the token it would. */
  const heldQuote = (snippet: string): QuoteMention => ({
    kind: 'quote',
    token: quoteToken(snippet, []),
    snippet,
    from: ANALYST,
  });

  /** Stages an attachment through the composer's hidden file input. */
  const attachFile = (view: ReturnType<typeof renderComposer>, name = 'page.txt') => {
    const input = view.container.querySelector<HTMLInputElement>('input[type="file"]')!;
    fireEvent.change(input, {
      target: { files: [new File(['x'], name, { type: 'text/plain' })] },
    });
  };

  /** Stages an attachment with a controlled #782 uploadAttachment promise the test drives. */
  const attachFileWithControlledStage = (
    view: ReturnType<typeof renderComposer>,
    name = 'page.txt',
  ) => {
    attachFile(view, name);
    const entry = pendingStages.at(-1);
    return async () => {
      stageSeqRef.current += 1;
      const id = `att-draft-${stageSeqRef.current}`;
      await act(async () => {
        entry?.resolve(id);
        await Promise.resolve();
        await Promise.resolve();
      });
    };
  };

  /** Stages an attachment and resolves its upload so it is ready to send. */
  const attachReadyFile = async (view: ReturnType<typeof renderComposer>, name = 'page.txt') => {
    await attachFileWithControlledStage(view, name)();
  };

  beforeEach(() => {
    pendingStages.length = 0;
    stageSeqRef.current = 0;
    mockUploadAttachment.mockImplementation((_file: File, opts?: { signal?: AbortSignal }) =>
      new Promise<string>((resolve, reject) => {
        const entry = { resolve, reject };
        pendingStages.push(entry);
        opts?.signal?.addEventListener('abort', () => {
          reject(new DOMException('Aborted', 'AbortError'));
        });
      }),
    );
    resetSharedDrafts();
    Element.prototype.scrollIntoView = vi.fn();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    resetSharedDrafts();
  });

  it('files still being read block sending until read completes, then travel with the send and keep the draft notice after unmount', async () => {
    const resolvers: Array<(v: boolean) => void> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      (send) => new Promise<boolean>((resolve) => {
        resolvers.push((v: boolean) => {
          if (v === false) send.modelOptions.onReturnedUnsent?.();
          resolve(v);
        });
      }),
    );
    const ref = createRef<ChatInputHandle>();
    const view = renderComposer({ draftKey: 'thread:t-host-unread', onSend }, { userId: 'u-1', ref });
    const finishStage = attachFileWithControlledStage(view, 'page.txt');
    fireEvent.change(view.getTextarea(), { target: { value: 'sent before the file was read', selectionStart: 29 } });
    // While staging has not finished, sending is blocked.
    expect(screen.getByLabelText('Send message')).toBeDisabled();
    fireEvent.click(screen.getByLabelText('Send message'));
    expect(onSend).not.toHaveBeenCalled();

    // Once staging completes, the send proceeds with the attachment.
    await finishStage();
    expect(screen.getByLabelText('Send message')).not.toBeDisabled();
    fireEvent.click(screen.getByLabelText('Send message'));
    expect(onSend).toHaveBeenCalledTimes(1);
    const sent = onSend.mock.calls[0][0];
    expect(sent.files).toHaveLength(1);
    await act(async () => {
      resolvers[0](false);
    });
    act(() => {
      ref.current!.giveBack(sent.text, sent.files);
    });
    await waitFor(() => expect(screen.getByText('page.txt')).toBeTruthy());
    fireEvent.change(view.getTextarea(), { target: { value: 'sent before the file was read!', selectionStart: 30 } });
    view.unmount();

    // The given-back file rides the draft (upstream keeps files).
    expect(storedDraft('thread:t-host-unread').files).toEqual(['page.txt']);
  });

  it('a send the host takes back with its files leaves no attachments-again notice once the user removes them', async () => {
    // The host takes the refused send back (onReturnedUnsent) and its giveBack
    // returns the real files beside the words, so nothing is lost: removing
    // them is the user's choice, and the reopened draft must not ask to re-add.
    const resolvers: Array<(v: boolean) => void> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      (send) => new Promise<boolean>((resolve) => {
        resolvers.push((v: boolean) => {
          if (v === false) send.modelOptions.onReturnedUnsent?.();
          resolve(v);
        });
      }),
    );
    const ref = createRef<ChatInputHandle>();
    const view = renderComposer({ draftKey: 'thread:t-host-files', onSend }, { userId: 'u-1', ref });
    await attachReadyFile(view, 'page.txt');
    fireEvent.change(view.getTextarea(), { target: { value: 'went with a file', selectionStart: 16 } });
    fireEvent.click(screen.getByLabelText('Send message'));
    const sent = onSend.mock.calls[0][0];
    expect(sent.files).toHaveLength(1);

    await act(async () => {
      resolvers[0](false);
    });
    act(() => {
      ref.current!.giveBack(sent.text, sent.files);
    });
    await waitFor(() => expect(screen.getByText('page.txt')).toBeTruthy());

    fireEvent.click(screen.getAllByLabelText('Remove')[0]);
    await waitFor(() => expect(screen.queryByText('page.txt')).toBeNull());
    fireEvent.change(view.getTextarea(), { target: { value: 'went without it', selectionStart: 15 } });
    view.unmount();

    const stored = storedDraft('thread:t-host-files');
    expect(stored.text).toBe('went without it');
    const reopened = renderComposer({ draftKey: 'thread:t-host-files' }, { userId: 'u-1' });
    expect(screen.queryByTestId('attachments-lost-notice')).toBeNull();
    reopened.unmount();
  });

  it('a failed send of a draft with a quote and attachments restores text, chip and notice in place, and a resend carries the quote whole', async () => {
    const onSend = vi.fn<ChatInputProps['onSend']>().mockReturnValue(false);
    const ref = createRef<ChatInputHandle>();
    const view = renderComposer({ draftKey: 'thread:t-fail', onSend }, { userId: 'u-1', ref });

    act(() => {
      ref.current!.addContext({ kind: 'quote', snippet: 'Margins slipped', from: ANALYST });
    });
    const withToken = view.getTextarea().value;
    fireEvent.change(view.getTextarea(), {
      target: { value: `${withToken}why?`, selectionStart: (withToken + 'why?').length },
    });
    await attachReadyFile(view, 'exhibit.txt');
    fireEvent.click(screen.getByLabelText('Send message'));
    expect(onSend).toHaveBeenCalledTimes(1);

    // The refused send puts its whole self straight back: the text on its
    // token, the chip on the token, and the notice that the attachment did
    // not survive — no reload needed for any of it.
    expect(view.getTextarea().value).toBe(`${withToken}why?`);
    expect(document.querySelectorAll('.draft-token-quote')).toHaveLength(1);
    expect(screen.getByTestId('attachments-lost-notice')).toBeTruthy();

    // Sending it again, right here, carries the quote's body and source —
    // not the token's clipped preview words.
    fireEvent.click(screen.getByLabelText('Send message'));
    expect(onSend).toHaveBeenCalledTimes(2);
    expect(onSend.mock.calls[1][0].message).toContain(
      '<quote source="Analyst">Margins slipped</quote>',
    );
    expect(onSend.mock.calls[1][0].message).toContain('why?');

    // What a reload restores is the draft as it was sent, chip too.
    view.unmount();
    const reopened = renderComposer({ draftKey: 'thread:t-fail', onSend }, { userId: 'u-1' });
    expect(reopened.getTextarea().value).toBe(`${withToken}why?`);
    expect(document.querySelectorAll('.draft-token-quote')).toHaveLength(1);
    reopened.unmount();
  });

  it('a failed send whose quote meets a same-started quote added since seats each once, paired with its own words', async () => {
    const resolvers: Array<(v: boolean) => void> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      () => new Promise<boolean>((resolve) => { resolvers.push(resolve); }),
    );
    const ref = createRef<ChatInputHandle>();
    const view = renderComposer({ draftKey: 'thread:t-collide', onSend }, { userId: 'u-1', ref });

    act(() => {
      ref.current!.addContext({ kind: 'quote', snippet: 'Revenue grew by a lot', from: ANALYST });
    });
    fireEvent.click(screen.getByLabelText('Send message'));
    expect(view.getTextarea().value).toBe('');

    // While the send is out, another quote starting with the same words —
    // the composer, empty again, gives it the same token.
    act(() => {
      ref.current!.addContext({ kind: 'quote', snippet: 'Revenue grew by a little', from: ANALYST });
    });
    const typedSince = view.getTextarea().value;
    expect(typedSince).toContain('\u2060');

    await act(async () => {
      resolvers[0](false);
    });

    // The returning quote is renumbered against the one that took its words:
    // two chips, and a send spells each body exactly once.
    expect(view.getTextarea().value).not.toBe(typedSince);
    expect(document.querySelectorAll('.draft-token-quote')).toHaveLength(2);
    fireEvent.click(screen.getByLabelText('Send message'));
    const resent = onSend.mock.calls[1][0].message;
    expect(resent.match(/<quote source="Analyst">Revenue grew by a lot<\/quote>/g)).toHaveLength(1);
    expect(resent.match(/<quote source="Analyst">Revenue grew by a little<\/quote>/g)).toHaveLength(1);
    view.unmount();
  });

  it('a host that takes refused sends back owns the restore: the settle keeps only the stored draft, and its giveBack seats it once', async () => {
    // The host's real shape: it reports taking the send back (onReturnedUnsent,
    // what the chat fires with its returnedDraft) before the false resolves.
    const resolvers: Array<(v: boolean) => void> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      (send) => new Promise<boolean>((resolve) => {
        resolvers.push((v: boolean) => {
          if (v === false) send.modelOptions.onReturnedUnsent?.();
          resolve(v);
        });
      }),
    );
    const ref = createRef<ChatInputHandle>();
    const view = renderComposer(
      { draftKey: 'thread:t-docked', onSend },
      { userId: 'u-1', ref },
    );

    act(() => {
      ref.current!.addContext({ kind: 'quote', snippet: 'Margins slipped', from: ANALYST });
    });
    fireEvent.click(screen.getByLabelText('Send message'));
    const sentDraft = onSend.mock.calls[0][0];
    expect(view.getTextarea().value).toBe('');

    act(() => {
      ref.current!.addContext({ kind: 'quote', snippet: 'Margins held', from: ANALYST });
    });
    const typedSince = view.getTextarea().value;

    await act(async () => {
      resolvers[0](false);
    });

    // The settle wrote nothing into the input: still only what was typed
    // since, one chip of its own — the host's giveBack owns the send's return.
    expect(view.getTextarea().value).toBe(typedSince);
    expect(document.querySelectorAll('.draft-token-quote')).toHaveLength(1);
    // The copy is gone, and (round-7 item 2) the stored draft already holds
    // copy + typed-since merged — synchronously, with no gap before the
    // giveBack; the giveBack's withGivenBack dedup keeps the box clean.
    expect(load('thread:t-docked', 'u-1')).toBe(`${sentDraft.text}\n\n${typedSince}`);
    expect(loadInFlightCopies('thread:t-docked', 'u-1')).toHaveLength(0);

    // The host seats the returned draft the way the chat does; no text or
    // chip lands twice.
    act(() => {
      ref.current!.giveBack(sentDraft.text, [], { mentions: sentDraft.mentions, commands: sentDraft.commands });
    });
    expect(document.querySelectorAll('.draft-token-quote')).toHaveLength(2);
    fireEvent.click(screen.getByLabelText('Send message'));
    const resent = onSend.mock.calls[1][0].message;
    expect(resent.match(/<quote source="Analyst">Margins slipped<\/quote>/g)).toHaveLength(1);
    expect(resent.match(/<quote source="Analyst">Margins held<\/quote>/g)).toHaveLength(1);
    view.unmount();
  });

  it('a host that never takes the send back — a stop — leaves the restore to the composer, even docked', async () => {
    // The docked host returns refused sends through its giveBack, but a stop
    // produces no returnedDraft: the host reports nothing, so the composer
    // restores its own send whole — text, chip and notice in place.
    const resolvers: Array<(v: boolean) => void> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      () => new Promise<boolean>((resolve) => { resolvers.push(resolve); }),
    );
    const ref = createRef<ChatInputHandle>();
    const view = renderComposer({ draftKey: 'thread:t-dockstop', onSend }, { userId: 'u-1', ref });

    act(() => {
      ref.current!.addContext({ kind: 'quote', snippet: 'Margins slipped', from: ANALYST });
    });
    const withToken = view.getTextarea().value;
    await attachReadyFile(view, 'exhibit.txt');
    fireEvent.click(screen.getByLabelText('Send message'));
    expect(view.getTextarea().value).toBe('');

    await act(async () => {
      resolvers[0](false);
    });

    // Restored in place, once: the token text, the chip on it, the notice.
    expect(view.getTextarea().value).toBe(withToken);
    expect(document.querySelectorAll('.draft-token-quote')).toHaveLength(1);
    expect(screen.getByTestId('attachments-lost-notice')).toBeTruthy();
    view.unmount();
  });

  it('a real same-token collision in the docked flow seats the returned quote once, paired with its own words', async () => {
    // Two quotes whose first 38 width-characters match clip to the SAME token
    // (quoteToken's cap), which is the real collision. The host takes the
    // refused send back; its giveBack renumbers the returning quote against
    // the one typed since, and each spells out exactly once, with its own body.
    const sameStart = 'Margins slipped three percent in the fourth quarter of the trading year, and';
    const snippetA = `${sameStart} the outlook dimmed`;
    const snippetB = `${sameStart} the outlook brightened`;
    const resolvers: Array<(v: boolean) => void> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      (send) => new Promise<boolean>((resolve) => {
        resolvers.push((v: boolean) => {
          if (v === false) send.modelOptions.onReturnedUnsent?.();
          resolve(v);
        });
      }),
    );
    const ref = createRef<ChatInputHandle>();
    const view = renderComposer({ draftKey: 'thread:t-38', onSend }, { userId: 'u-1', ref });

    act(() => {
      ref.current!.addContext({ kind: 'quote', snippet: snippetA, from: ANALYST });
    });
    fireEvent.click(screen.getByLabelText('Send message'));
    const sentDraft = onSend.mock.calls[0][0];
    expect(view.getTextarea().value).toBe('');

    act(() => {
      ref.current!.addContext({ kind: 'quote', snippet: snippetB, from: ANALYST });
    });
    const typedSince = view.getTextarea().value;
    // Same opening words, so the empty composer minted the same token.
    expect(typedSince.trim()).toBe(sentDraft.text.trim());

    await act(async () => {
      resolvers[0](false);
    });

    // The settle wrote nothing into the input; the host owns the return, so
    // the copy is removed and the live draft holds what was typed since.
    expect(view.getTextarea().value).toBe(typedSince);
    // Known limitation (accepted by lead): the two quotes mint the SAME
    // token, so what was typed since reads exactly like the sent text — the
    // stored draft keeps only that one copy, and a reload restores one of
    // the two quotes. The giveBack below re-seats both in the input.
    expect(load('thread:t-38', 'u-1')).toContain(sentDraft.text.trim());
    expect(loadInFlightCopies('thread:t-38', 'u-1')).toHaveLength(0);

    // The host's giveBack seats the returned quote renumbered: two chips, and
    // a send spells each body exactly once with its own ending.
    act(() => {
      ref.current!.giveBack(sentDraft.text, [], { mentions: sentDraft.mentions, commands: sentDraft.commands });
    });
    expect(document.querySelectorAll('.draft-token-quote')).toHaveLength(2);
    fireEvent.click(screen.getByLabelText('Send message'));
    const resent = onSend.mock.calls[1][0].message;
    expect(resent.match(/<quote source="Analyst">[^<]*the outlook dimmed<\/quote>/g)).toHaveLength(1);
    expect(resent.match(/<quote source="Analyst">[^<]*the outlook brightened<\/quote>/g)).toHaveLength(1);
    view.unmount();
  });

  it('keeps the attachments-again notice through the edits that follow a restore', async () => {
    vi.useFakeTimers();
    const onSend = vi.fn<ChatInputProps['onSend']>().mockReturnValue(false);
    const view = renderComposer({ draftKey: 'thread:t-att-keep', onSend }, { userId: 'u-1' });

    fireEvent.change(view.getTextarea(), {
      target: { value: 'draft with a file', selectionStart: 16 },
    });
    await attachReadyFile(view, 'page.txt');
    fireEvent.click(screen.getByLabelText('Send message'));
    expect(screen.getByTestId('attachments-lost-notice')).toBeTruthy();

    // Typing more after the restore saves the merged draft — the notice
    // stays through the edit.
    fireEvent.change(view.getTextarea(), {
      target: { value: 'draft with a file, edited', selectionStart: 24 },
    });
    act(() => {
      vi.advanceTimersByTime(SAVE_DEBOUNCE_MS);
    });
    expect(storedDraft('thread:t-att-keep').text).toBe('draft with a file, edited');
    expect(screen.getByTestId('attachments-lost-notice')).toBeTruthy();

    view.unmount();
    vi.useRealTimers();
  });

  it('a not-taken send seats its copy back ahead of what was typed since, and the copy is gone', async () => {
    // The send's own storage entry keeps what went out; the live draft keeps
    // what was typed since. A definite not-taken seats the copy back into the
    // box FIRST, merged once, and removes the separate entry.
    const resolvers: Array<(v: boolean) => void> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      () => new Promise<boolean>((resolve) => { resolvers.push(resolve); }),
    );
    const view = renderComposer({ draftKey: 'thread:t-putback', onSend }, { userId: 'u-1' });
    fireEvent.change(view.getTextarea(), { target: { value: 'sent words', selectionStart: 10 } });
    fireEvent.click(screen.getByLabelText('Send message'));
    expect(view.getTextarea().value).toBe('');
    expect(loadInFlightCopies('thread:t-putback', 'u-1')[0]?.text).toBe('sent words');
    expect(load('thread:t-putback', 'u-1')).toBe('');

    fireEvent.change(view.getTextarea(), { target: { value: 'typed meanwhile', selectionStart: 14 } });
    expect(loadInFlightCopies('thread:t-putback', 'u-1')[0]?.text).toBe('sent words');

    await act(async () => {
      resolvers[0](false);
    });

    // Both, in order: the sent words first, the typed-since after; the copy
    // entry is gone and the live draft holds the merged text.
    expect(view.getTextarea().value).toBe('sent words\n\ntyped meanwhile');
    expect(loadInFlightCopies('thread:t-putback', 'u-1')).toHaveLength(0);
    view.unmount();
    const reopened = renderComposer({ draftKey: 'thread:t-putback' }, { userId: 'u-1' });
    expect(reopened.getTextarea().value).toBe('sent words\n\ntyped meanwhile');
    expect(screen.queryByTestId('in-flight-draft-notice')).toBeNull();
    reopened.unmount();
  });

  it('clearing what was typed since never deletes the unresolved send\'s copy — a reload offers it', () => {
    vi.useFakeTimers();
    const pending = new Promise<boolean>(() => {});
    const onSend = vi.fn<ChatInputProps['onSend']>().mockReturnValue(pending);
    const view = renderComposer({ draftKey: 'thread:t-cleared', onSend }, { userId: 'u-1' });
    fireEvent.change(view.getTextarea(), { target: { value: 'sent and unresolved', selectionStart: 19 } });
    fireEvent.click(screen.getByLabelText('Send message'));
    expect(view.getTextarea().value).toBe('');

    // The user types a next thought and deletes it again: the live draft is
    // gone, but the send's copy — under its own key — is untouched.
    fireEvent.change(view.getTextarea(), { target: { value: 'fleeting thought', selectionStart: 16 } });
    act(() => {
      vi.advanceTimersByTime(SAVE_DEBOUNCE_MS);
    });
    fireEvent.change(view.getTextarea(), { target: { value: '', selectionStart: 0 } });
    act(() => {
      vi.advanceTimersByTime(SAVE_DEBOUNCE_MS);
    });
    expect(load('thread:t-cleared', 'u-1')).toBe('');
    expect(loadInFlightCopies('thread:t-cleared', 'u-1')[0]?.text).toBe('sent and unresolved');
    view.unmount();

    // The reload offers the copy above an empty box.
    const reopened = renderComposer({ draftKey: 'thread:t-cleared' }, { userId: 'u-1' });
    expect(reopened.getTextarea().value).toBe('');
    expect(screen.getByTestId('in-flight-draft-notice').textContent).toContain('may already have gone through');
    expect(screen.getByTestId('in-flight-draft-text').textContent).toBe('sent and unresolved');
    reopened.unmount();
    vi.useRealTimers();
  });

  it('moves the unresolved send\'s copy and the typed continuation together when new:<ws> resolves to a thread', () => {
    vi.useFakeTimers();
    const pending = new Promise<boolean>(() => {});
    const onSend = vi.fn<ChatInputProps['onSend']>().mockReturnValue(pending);
    const view = renderComposer({ draftKey: 'new:ws-7', onSend }, { userId: 'u-1' });
    fireEvent.change(view.getTextarea(), { target: { value: 'the opening question', selectionStart: 20 } });
    fireEvent.click(screen.getByLabelText('Send message'));
    expect(view.getTextarea().value).toBe('');

    // A follow-up typed while the thread id settles.
    fireEvent.change(view.getTextarea(), { target: { value: 'typed before the id settled', selectionStart: 29 } });
    act(() => {
      vi.advanceTimersByTime(SAVE_DEBOUNCE_MS);
    });

    // The key resolves: both the copy and the live continuation move.
    view.rerenderComposer({ draftKey: 'thread:t-resolved', onSend });
    expect(loadInFlightCopies('new:ws-7', 'u-1')).toHaveLength(0);
    expect(loadInFlightCopies('thread:t-resolved', 'u-1')[0]?.text).toBe('the opening question');
    expect(view.getTextarea().value).toBe('typed before the id settled');
    expect(load('thread:t-resolved', 'u-1')).toBe('typed before the id settled');
    view.unmount();

    // A reload offers the send's copy beside the typed continuation.
    const reopened = renderComposer({ draftKey: 'thread:t-resolved' }, { userId: 'u-1' });
    expect(reopened.getTextarea().value).toBe('typed before the id settled');
    expect(screen.getByTestId('in-flight-draft-text').textContent).toBe('the opening question');
    reopened.unmount();
    vi.useRealTimers();
  });

  it('a new send appends its own copy: the offer standing in the banner survives it and settles independently', async () => {
    // A reload offers copy A; the user types B and sends it without answering
    // the offer. B gets its OWN copy — A keeps standing. B's acceptance
    // removes B's copy alone.
    const resolvers: Array<(v: boolean) => void> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      (send) => new Promise<boolean>((resolve) => {
        resolvers.push((v: boolean) => {
          if (v) send.modelOptions.onAccepted?.();
          resolve(v);
        });
      }),
    );
    // Send A on an earlier page; its verdict never arrives.
    const first = renderComposer({ draftKey: 'thread:t-two', onSend }, { userId: 'u-1' });
    fireEvent.change(first.getTextarea(), { target: { value: 'send A', selectionStart: 7 } });
    fireEvent.click(screen.getByLabelText('Send message'));
    first.unmount();
    expect(loadInFlightCopies('thread:t-two', 'u-1')).toHaveLength(1);

    // Reload: A is offered above the box. Type B and send it.
    const view = renderComposer({ draftKey: 'thread:t-two', onSend }, { userId: 'u-1' });
    expect(screen.getByTestId('in-flight-draft-text').textContent).toBe('send A');
    fireEvent.change(view.getTextarea(), { target: { value: 'send B', selectionStart: 7 } });
    fireEvent.click(screen.getByLabelText('Send message'));
    // B appended its own copy; the offer for A still stands.
    expect(loadInFlightCopies('thread:t-two', 'u-1').map((c) => c.text)).toEqual(['send A', 'send B']);
    expect(screen.getByTestId('in-flight-draft-text').textContent).toBe('send A');

    // B is taken: B's copy goes, A keeps standing — in storage and offered.
    await act(async () => {
      resolvers[1](true);
    });
    expect(loadInFlightCopies('thread:t-two', 'u-1').map((c) => c.text)).toEqual(['send A']);
    expect(screen.getByTestId('in-flight-draft-text').textContent).toBe('send A');
    view.unmount();
  });

  it('a docked not-taken seats the words into the SEND key at once — no gap, no waiting for the giveBack', async () => {
    // The host reports taking the refused send back. Even before its giveBack
    // lands, the stored draft for the send's key holds copy + typed-since,
    // synchronously — a refresh at this instant finds the words.
    const resolvers: Array<(v: boolean) => void> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      (send) => new Promise<boolean>((resolve) => {
        resolvers.push((v: boolean) => {
          if (v === false) send.modelOptions.onReturnedUnsent?.();
          resolve(v);
        });
      }),
    );
    const view = renderComposer({ draftKey: 'thread:t-gap', onSend }, { userId: 'u-1' });
    fireEvent.change(view.getTextarea(), { target: { value: 'the refused words', selectionStart: 16 } });
    fireEvent.click(screen.getByLabelText('Send message'));
    fireEvent.change(view.getTextarea(), { target: { value: 'typed meanwhile', selectionStart: 14 } });

    await act(async () => {
      resolvers[0](false);
    });
    // Immediately — no debounce, no giveBack yet: the send's key holds both,
    // and the box keeps only what was typed since for the host's giveBack.
    expect(load('thread:t-gap', 'u-1')).toBe('the refused words\n\ntyped meanwhile');
    expect(loadInFlightCopies('thread:t-gap', 'u-1')).toHaveLength(0);
    expect(view.getTextarea().value).toBe('typed meanwhile');
    view.unmount();
  });

  it('a not-taken keep saves the quotes added while the send was out, beside the sent ones', async () => {
    // Plain-text send A; quote B added while it is out; A is not taken. The
    // synchronous save must carry BOTH — A's own quote (from its parts) and
    // B (from the box as it stands) — or a reload would lose B's body.
    const resolvers: Array<(v: boolean) => void> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      () => new Promise<boolean>((resolve) => { resolvers.push(resolve); }),
    );
    const ref = createRef<ChatInputHandle>();
    const view = renderComposer({ draftKey: 'thread:t-mixed', onSend }, { userId: 'u-1', ref });

    act(() => {
      ref.current!.addContext({ kind: 'quote', snippet: 'Revenue grew by a lot', from: ANALYST });
    });
    fireEvent.click(screen.getByLabelText('Send message'));

    // While the send is out, another quote joins the (empty) box.
    act(() => {
      ref.current!.addContext({ kind: 'quote', snippet: 'Margins slipped', from: ANALYST });
    });

    await act(async () => {
      resolvers[0](false);
    });

    // Immediately: the stored draft's quotes carry both bodies.
    const stored = storedDraft('thread:t-mixed');
    expect(stored.quotes?.map((q) => q.snippet)).toEqual(
      expect.arrayContaining(['Revenue grew by a lot', 'Margins slipped']),
    );
    view.unmount();
  });

  it('a migration leaves nothing behind on the resolved new:<ws> key', () => {
    vi.useFakeTimers();
    const pending = new Promise<boolean>(() => {});
    const onSend = vi.fn<ChatInputProps['onSend']>().mockReturnValue(pending);
    const view = renderComposer({ draftKey: 'new:ws-9', onSend }, { userId: 'u-1' });
    fireEvent.change(view.getTextarea(), { target: { value: 'the opening question', selectionStart: 20 } });
    fireEvent.click(screen.getByLabelText('Send message'));
    // The follow-up lands in storage on the old key before the id settles.
    fireEvent.change(view.getTextarea(), { target: { value: 'follow-up flushed early', selectionStart: 24 } });
    act(() => {
      vi.advanceTimersByTime(SAVE_DEBOUNCE_MS);
    });
    expect(load('new:ws-9', 'u-1')).toBe('follow-up flushed early');

    view.rerenderComposer({ draftKey: 'thread:t-clean', onSend });
    // The follow-up moved to the thread's key; the resolved key keeps
    // neither a live draft nor a copy.
    expect(load('thread:t-clean', 'u-1')).toBe('follow-up flushed early');
    expect(load('new:ws-9', 'u-1')).toBe('');
    expect(loadInFlightCopies('new:ws-9', 'u-1')).toHaveLength(0);
    expect(loadInFlightCopies('thread:t-clean', 'u-1').map((c) => c.text)).toEqual(['the opening question']);
    view.unmount();
    vi.useRealTimers();
  });

  it('keeps every unresolved send\'s copy — six sends, six copies, none dropped', async () => {
    // No cap: a sixth unresolved send must not push the oldest copy out of
    // storage (round-9 item 4). The banner folds past three, but everything
    // stays stored and reachable.
    const pending = new Promise<boolean>(() => {});
    const onSend = vi.fn<ChatInputProps['onSend']>().mockReturnValue(pending);
    const view = renderComposer({ draftKey: 'thread:t-six', onSend }, { userId: 'u-1' });
    for (let n = 1; n <= 6; n += 1) {
      fireEvent.change(view.getTextarea(), { target: { value: `send number ${n}`, selectionStart: 13 } });
      fireEvent.click(screen.getByLabelText('Send message'));
    }
    const copies = loadInFlightCopies('thread:t-six', 'u-1');
    expect(copies.map((c) => c.text)).toEqual([
      'send number 1', 'send number 2', 'send number 3',
      'send number 4', 'send number 5', 'send number 6',
    ]);
    // A reload offers every one of them; the banner folds past three — three
    // entries shown, an expander counting the rest — and the copy behind
    // every offer is in storage.
    view.unmount();
    const reopened = renderComposer({ draftKey: 'thread:t-six' }, { userId: 'u-1' });
    expect(screen.getAllByTestId('in-flight-draft-entry')).toHaveLength(3);
    expect(screen.getByTestId('in-flight-draft-expand').textContent).toContain('3');
    fireEvent.click(screen.getByTestId('in-flight-draft-expand'));
    expect(screen.getAllByTestId('in-flight-draft-entry')).toHaveLength(6);
    reopened.unmount();
  });

  it('an older send\'s restore keeps the newer send\'s attachments-again notice standing', async () => {
    // Round-10 item 4: send A without attachments, send B with one; B is not
    // taken first (notice on), then A is not taken beside it. A's restore
    // must not clear B's notice — on the box or in what a save keeps.
    vi.useFakeTimers();
    const resolvers: Array<(v: boolean) => void> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      () => new Promise<boolean>((resolve) => { resolvers.push(resolve); }),
    );
    const view = renderComposer({ draftKey: 'thread:t-notice', onSend }, { userId: 'u-1' });

    fireEvent.change(view.getTextarea(), { target: { value: 'send A plain', selectionStart: 13 } });
    fireEvent.click(screen.getByLabelText('Send message'));
    fireEvent.change(view.getTextarea(), { target: { value: 'send B with file', selectionStart: 17 } });
    await attachReadyFile(view, 'exhibit.txt');
    fireEvent.click(screen.getByLabelText('Send message'));

    // B (newer) not taken: its words and its attachment notice come back.
    await act(async () => {
      resolvers[1](false);
    });
    expect(screen.getByTestId('attachments-lost-notice')).toBeTruthy();

    // A (older, superseded) not taken: seated ahead, and the notice stays.
    await act(async () => {
      resolvers[0](false);
    });
    expect(view.getTextarea().value).toContain('send A plain');
    expect(view.getTextarea().value).toContain('send B with file');
    expect(screen.getByTestId('attachments-lost-notice')).toBeTruthy();

    view.unmount();
    vi.useRealTimers();
  });

  it('a host-owned return saves the quotes added while the send was out, before its giveBack lands', async () => {
    // Round-10 item 5: docked send, a DIFFERENT-opening quote joins the box
    // while it is out, the host reports taking the return. The synchronous
    // save must carry the added quote's body beside the sent words — read at
    // once, before the giveBack's debounce.
    const resolvers: Array<(v: boolean) => void> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      (send) => new Promise<boolean>((resolve) => {
        resolvers.push((v: boolean) => {
          if (v === false) send.modelOptions.onReturnedUnsent?.();
          resolve(v);
        });
      }),
    );
    const ref = createRef<ChatInputHandle>();
    const view = renderComposer({ draftKey: 'thread:t-hostq', onSend }, { userId: 'u-1', ref });
    fireEvent.change(view.getTextarea(), { target: { value: 'the refused words', selectionStart: 16 } });
    fireEvent.click(screen.getByLabelText('Send message'));

    // While the send is out, a quote with a DIFFERENT opening joins the box.
    act(() => {
      ref.current!.addContext({ kind: 'quote', snippet: 'Margins slipped three percent', from: ANALYST });
    });

    await act(async () => {
      resolvers[0](false);
    });
    // Immediately — no debounce, no giveBack yet: the stored draft's quotes
    // carry the added quote's body (and the send's words are in the text).
    const stored = storedDraft('thread:t-hostq');
    expect(stored.text).toContain('the refused words');
    expect(stored.quotes?.map((q) => q.snippet)).toContain('Margins slipped three percent');
    expect(loadInFlightCopies('thread:t-hostq', 'u-1')).toHaveLength(0);
    // The host's giveBack owns the box: untouched by the settle.
    expect(view.getTextarea().value).not.toContain('the refused words');
    view.unmount();
  });

  describe('IME composition holds rewrites from outside the user\'s typing', () => {
    // A value written under an open composition makes the IME insert its open
    // segment again on every key (the text repeats without end), so these wait.
    const compose = (el: HTMLTextAreaElement, value: string) => {
      fireEvent.compositionStart(el);
      fireEvent.change(el, { target: { value, selectionStart: value.length } });
    };
    const endComposition = async (el: HTMLTextAreaElement, value: string) => {
      fireEvent.change(el, { target: { value, selectionStart: value.length } });
      fireEvent.compositionEnd(el);
      await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
    };

    it('a send that fails mid-composition restores its text only after the composition ends', async () => {
      let resolveSend!: (val: boolean) => void;
      const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
        () => new Promise<boolean>((resolve) => { resolveSend = resolve; }),
      );
      const view = renderComposer({ draftKey: 'thread:ime-fail', onSend }, { userId: 'u-1' });
      fireEvent.change(view.getTextarea(), { target: { value: '刚才任务中断了', selectionStart: 7 } });
      fireEvent.click(screen.getByLabelText('Send message'));

      compose(view.getTextarea(), '你ji');
      await act(async () => { resolveSend(false); });
      // Untouched while the IME owns the textarea.
      expect(view.getTextarea().value).toBe('你ji');

      await endComposition(view.getTextarea(), '你继续');
      expect(view.getTextarea().value).toBe('刚才任务中断了\n\n你继续');
      expect(load('thread:ime-fail', 'u-1')).toBe('刚才任务中断了\n\n你继续');
      view.unmount();
    });

    it('a failed send held by a composition still lands in the draft when the composer unmounts first', async () => {
      let resolveSend!: (val: boolean) => void;
      const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
        () => new Promise<boolean>((resolve) => { resolveSend = resolve; }),
      );
      const view = renderComposer({ draftKey: 'thread:ime-unmount', onSend }, { userId: 'u-1' });
      fireEvent.change(view.getTextarea(), { target: { value: 'sent text', selectionStart: 9 } });
      fireEvent.click(screen.getByLabelText('Send message'));
      compose(view.getTextarea(), 'typed');
      await act(async () => { resolveSend(false); });

      view.unmount();
      expect(load('thread:ime-unmount', 'u-1')).toBe('sent text\n\ntyped');
      const remounted = renderComposer({ draftKey: 'thread:ime-unmount' }, { userId: 'u-1' });
      expect(remounted.getTextarea().value).toBe('sent text\n\ntyped');
      remounted.unmount();
    });

    it('a send that fails after the composer unmounted mid-composition still restores its text into the draft', async () => {
      let resolveSend!: (val: boolean) => void;
      const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
        () => new Promise<boolean>((resolve) => { resolveSend = resolve; }),
      );
      const view = renderComposer({ draftKey: 'thread:ime-late-fail', onSend }, { userId: 'u-1' });
      fireEvent.change(view.getTextarea(), { target: { value: 'sent A', selectionStart: 6 } });
      fireEvent.click(screen.getByLabelText('Send message'));
      compose(view.getTextarea(), 'typed B');
      view.unmount();

      await act(async () => { resolveSend(false); });
      expect(load('thread:ime-late-fail', 'u-1')).toBe('sent A\n\ntyped B');
    });

    it('handed-back text waits for the composition and is not repeated', async () => {
      const ref = React.createRef<ChatInputHandle>();
      const view = renderComposer({ draftKey: 'thread:ime-giveback', ref } as Partial<ChatInputProps>, { userId: 'u-1' });
      compose(view.getTextarea(), '刚才rw');
      act(() => { ref.current!.giveBack('补充：多讲敏感性分析'); });
      expect(view.getTextarea().value).toBe('刚才rw');

      await endComposition(view.getTextarea(), '刚才任务');
      expect(view.getTextarea().value).toBe('刚才任务\n\n补充：多讲敏感性分析');
      // Later keys add only what is typed.
      fireEvent.change(view.getTextarea(), { target: { value: '刚才任务\n\n补充：多讲敏感性分析。', selectionStart: 22 } });
      expect(view.getTextarea().value).toBe('刚才任务\n\n补充：多讲敏感性分析。');
      view.unmount();
    });

    it('a write arriving right after the composition ends runs after the ones held during it', async () => {
      const ref = React.createRef<ChatInputHandle>();
      const view = renderComposer({ draftKey: 'thread:ime-order', ref } as Partial<ChatInputProps>, { userId: 'u-1' });
      compose(view.getTextarea(), 'abc');
      act(() => { ref.current!.giveBack('first'); });
      fireEvent.change(view.getTextarea(), { target: { value: 'abc', selectionStart: 3 } });
      fireEvent.compositionEnd(view.getTextarea());
      act(() => { ref.current!.giveBack('later'); });
      await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
      expect(view.getTextarea().value).toBe('abc\n\nfirst\n\nlater');
      view.unmount();
    });

    it('typing outside a composition runs writes a lost compositionend left waiting', async () => {
      const ref = React.createRef<ChatInputHandle>();
      const view = renderComposer({ draftKey: 'thread:ime-lost-end', ref } as Partial<ChatInputProps>, { userId: 'u-1' });
      compose(view.getTextarea(), 'abc');
      act(() => { ref.current!.giveBack('returned'); });
      // No compositionend arrives; the next keystroke's input event says it is
      // outside any composition.
      const el = view.getTextarea();
      act(() => {
        Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(el, 'abcd');
        el.dispatchEvent(new InputEvent('input', { bubbles: true, isComposing: false }));
      });
      await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
      expect(view.getTextarea().value).toBe('abcd\n\nreturned');
      view.unmount();
    });

    it('restoring an anon in-flight copy during a composition writes the draft under the user that loads before compositionend and removes the anon copy', async () => {
      const quote = heldQuote('Revenue grew by a lot');
      appendInFlightCopy('thread:ime-restore-anon', `${quote.token}anon send copy`, 'anon', {
        quotes: [quote],
      });
      const queryClient = createQueryClient();
      queryClient.setQueryDefaults(queryKeys.user.me(), { queryFn: () => new Promise(() => {}) });
      const view = renderComposer({ draftKey: 'thread:ime-restore-anon' }, { queryClient });

      expect(screen.getByTestId('in-flight-draft-text').textContent).toBe(`${quote.token}anon send copy`);
      compose(view.getTextarea(), '正在输入');
      fireEvent.click(screen.getByTestId('in-flight-draft-restore'));
      expect(view.getTextarea().value).toBe('正在输入');

      await act(async () => {
        queryClient.setQueryData(queryKeys.user.me(), { user_id: 'u-1' });
        await new Promise((r) => setTimeout(r, 20));
      });

      await endComposition(view.getTextarea(), '输入完成');
      expect(view.getTextarea().value).toBe(`${quote.token}anon send copy\n\n输入完成`);
      expect(load('thread:ime-restore-anon', 'u-1')).toBe(`${quote.token}anon send copy\n\n输入完成`);
      expect(loadInFlightCopies('thread:ime-restore-anon', 'anon')).toHaveLength(0);
      expect(loadInFlightCopies('thread:ime-restore-anon', 'u-1')).toHaveLength(0);
      expect(document.querySelectorAll('.draft-token-quote')).toHaveLength(1);
      view.unmount();
    });
  });

  it('replacing a returned quote with a same-token quote before a plain send returns keeps the new quote body on later failure and resend', async () => {
    const snippetA = 'Revenue grew by a lot\nfirst quote body';
    const snippetB = 'Revenue grew by a lot\nsecond quote body';
    const resolvers: Array<(v: boolean) => void> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      () => new Promise<boolean>((resolve) => { resolvers.push(resolve); }),
    );
    const ref = createRef<ChatInputHandle>();
    const view = renderComposer({ draftKey: 'thread:t-replace-quote', onSend }, { userId: 'u-1', ref });

    // Send 0: plain send that will return later.
    fireEvent.change(view.getTextarea(), { target: { value: 'plain send', selectionStart: 10 } });
    fireEvent.click(screen.getByLabelText('Send message'));

    // Send 1: carries quote A and fails first.
    act(() => {
      ref.current!.addContext({ kind: 'quote', snippet: snippetA, from: ANALYST });
    });
    const tokenA = view.getTextarea().value;
    fireEvent.click(screen.getByLabelText('Send message'));
    await act(async () => {
      resolvers[1](false);
    });
    expect(view.getTextarea().value).toBe(tokenA);

    // User deletes quote A and adds quote B (same first line -> same token, different body).
    fireEvent.change(view.getTextarea(), { target: { value: '', selectionStart: 0 } });
    act(() => {
      ref.current!.addContext({ kind: 'quote', snippet: snippetB, from: ANALYST });
    });
    const tokenB = view.getTextarea().value;
    expect(tokenB).toBe(tokenA);

    // Now the plain send (Send 0) returns; it must not re-inject deleted quote A into mentions.
    await act(async () => {
      resolvers[0](false);
    });
    expect(document.querySelectorAll('.draft-token-quote')).toHaveLength(1);

    // Send 2 fails and restores; quote B must still have its own body, not quote A's.
    fireEvent.click(screen.getByLabelText('Send message'));
    expect(onSend.mock.calls[2][0].message).toContain(
      '<quote source="Analyst">Revenue grew by a lot\nsecond quote body</quote>',
    );
    expect(onSend.mock.calls[2][0].message).not.toContain('first quote body');
    await act(async () => {
      resolvers[2](false);
    });
    expect(document.querySelectorAll('.draft-token-quote')).toHaveLength(1);

    fireEvent.click(screen.getByLabelText('Send message'));
    expect(onSend.mock.calls[3][0].message).toContain(
      '<quote source="Analyst">Revenue grew by a lot\nsecond quote body</quote>',
    );
    expect(onSend.mock.calls[3][0].message).not.toContain('first quote body');
    view.unmount();
  });

  it('a plain send returning while a live attachment is staged does not show the attachments-lost notice after the user removes that attachment', async () => {
    vi.useFakeTimers();
    const resolvers: Array<(v: boolean) => void> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      () => new Promise<boolean>((resolve) => { resolvers.push(resolve); }),
    );
    const view = renderComposer({ draftKey: 'thread:t-live-att', onSend }, { userId: 'u-1' });

    // Send without attachments.
    fireEvent.change(view.getTextarea(), { target: { value: 'plain send without files', selectionStart: 24 } });
    fireEvent.click(screen.getByLabelText('Send message'));

    // While waiting, user stages a new attachment.
    attachFile(view, 'staged-while-waiting.txt');
    expect(screen.getByText('staged-while-waiting.txt')).toBeTruthy();

    // The plain send fails and returns.
    await act(async () => {
      resolvers[0](false);
    });
    expect(view.getTextarea().value).toBe('plain send without files');
    expect(screen.queryByTestId('attachments-lost-notice')).toBeNull();

    // User removes the staged attachment: no attachments-lost notice should appear, now or after save/reload.
    fireEvent.click(screen.getByLabelText('Remove'));
    expect(screen.queryByTestId('attachments-lost-notice')).toBeNull();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(SAVE_DEBOUNCE_MS);
    });
    const stored = storedDraft('thread:t-live-att');
    expect(stored.text).toBe('plain send without files');

    view.unmount();
    const reopened = renderComposer({ draftKey: 'thread:t-live-att' }, { userId: 'u-1' });
    expect(screen.queryByTestId('attachments-lost-notice')).toBeNull();
    reopened.unmount();
    vi.useRealTimers();
  });

});

// DALTON-HOOK(composer-drafts): upstream's store keeps the box; the composer
// keeps each send's copy until the server takes it. A send drops the draft at
// once, so the words live in exactly one place at a time: the copy while the
// send is out, then the box (and its draft) if it comes back.
describe('upstream drafts beside the sends still out', () => {
  const KEY = 'thread:t-shared';
  const copies = () => loadInFlightCopies(KEY, 'u-1').map((c) => c.text);

  beforeEach(() => {
    resetSharedDrafts();
    Element.prototype.scrollIntoView = vi.fn();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    resetSharedDrafts();
  });

  /** Types `text` and sends it through `onSend`, returning the send it made. */
  const typeAndSend = (view: ReturnType<typeof renderComposer>, text: string) => {
    fireEvent.change(view.getTextarea(), { target: { value: text, selectionStart: text.length } });
    fireEvent.click(screen.getByLabelText('Send message'));
  };

  /** Reads upstream's persisted `composerDrafts` record straight from localStorage, bypassing the in-memory pending queue. */
  const rawStoredComposerDraft = (draftKey: string): { text?: string } | undefined => {
    for (let i = 0; i < localStorage.length; i += 1) {
      const k = localStorage.key(i);
      if (!k || !k.endsWith('composerDrafts')) continue;
      const raw = localStorage.getItem(k);
      if (!raw) continue;
      const parsed = JSON.parse(raw) as { drafts?: Record<string, { text?: string }> };
      if (parsed.drafts && draftKey in parsed.drafts) return parsed.drafts[draftKey];
    }
    return undefined;
  };

  it('keeps the box in upstream\'s store, and a send moves the words from the draft to its copy', () => {
    const first = renderComposer({ draftKey: KEY }, { userId: 'u-1' });
    fireEvent.change(first.getTextarea(), { target: { value: 'half a question', selectionStart: 15 } });
    first.unmount();
    expect(load(KEY)).toBe('half a question');
    expect(rawStoredComposerDraft(KEY)?.text).toBe('half a question');

    const onSend = vi.fn<ChatInputProps['onSend']>().mockReturnValue(new Promise<boolean>(() => {}));
    const second = renderComposer({ draftKey: KEY, onSend }, { userId: 'u-1' });
    expect(second.getTextarea().value).toBe('half a question');
    fireEvent.click(screen.getByLabelText('Send message'));

    expect(second.getTextarea().value).toBe('');
    expect(load(KEY)).toBe('');
    expect(copies()).toEqual(['half a question']);
    // Even without unmount/pagehide (hard crash), raw localStorage already drops the upstream draft and holds only the copy.
    expect(rawStoredComposerDraft(KEY)).toBeUndefined();
    expect(localStorage.getItem(`${INFLIGHT_STORAGE_PREFIX}u-1:${KEY}`)).toContain('half a question');
    second.unmount();
  });

  it('a failed send comes back into the box and its draft once, and its copy goes', async () => {
    const onSend = vi.fn<ChatInputProps['onSend']>().mockResolvedValue(false);
    const view = renderComposer({ draftKey: KEY, onSend }, { userId: 'u-1' });
    typeAndSend(view, 'refused question');
    await act(async () => {});

    expect(view.getTextarea().value).toBe('refused question');
    expect(load(KEY)).toBe('refused question');
    expect(copies()).toEqual([]);
    view.unmount();

    const reopened = renderComposer({ draftKey: KEY }, { userId: 'u-1' });
    expect(reopened.getTextarea().value).toBe('refused question');
    expect(screen.queryByTestId('in-flight-draft-notice')).toBeNull();
    reopened.unmount();
  });

  it('a reload mid-send offers the copy beside an empty box, and putting it back seats it once', () => {
    const onSend = vi.fn<ChatInputProps['onSend']>().mockReturnValue(new Promise<boolean>(() => {}));
    const sent = renderComposer({ draftKey: KEY, onSend }, { userId: 'u-1' });
    typeAndSend(sent, 'question before reload');
    sent.unmount();

    const reloaded = renderComposer({ draftKey: KEY }, { userId: 'u-1' });
    expect(reloaded.getTextarea().value).toBe('');
    expect(screen.getAllByTestId('in-flight-draft-text').map((el) => el.textContent)).toEqual(['question before reload']);
    for (const testId of ['in-flight-draft-restore', 'in-flight-draft-discard']) {
      const cls = screen.getByTestId(testId).className;
      expect(cls).toContain('h-9');
      expect(cls).toContain('md:h-7');
      expect(cls).not.toContain('tap-target');
      expect(cls).not.toContain('whitespace-nowrap');
    }

    fireEvent.click(screen.getByTestId('in-flight-draft-restore'));
    expect(reloaded.getTextarea().value).toBe('question before reload');
    expect(screen.queryByTestId('in-flight-draft-notice')).toBeNull();
    expect(copies()).toEqual([]);
    reloaded.unmount();

    expect(load(KEY)).toBe('question before reload');
    const again = renderComposer({ draftKey: KEY }, { userId: 'u-1' });
    expect(again.getTextarea().value).toBe('question before reload');
    expect(screen.queryByTestId('in-flight-draft-notice')).toBeNull();
    again.unmount();
  });

  it('an automatic resend that is taken leaves nothing behind; one that gives up puts the words back once', async () => {
    const sends: Array<Parameters<ChatInputProps['onSend']>[0]> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation((send) => {
      sends.push(send);
      // The drop hands the send to its own resend: the first promise settles nothing.
      send.modelOptions.onHandedOff?.();
      return Promise.resolve(true);
    });
    const view = renderComposer({ draftKey: KEY, onSend }, { userId: 'u-1' });

    typeAndSend(view, 'resent and taken');
    await act(async () => {});
    expect(copies()).toEqual(['resent and taken']);
    act(() => sends[0].modelOptions.onAccepted?.());
    expect(copies()).toEqual([]);
    expect(view.getTextarea().value).toBe('');
    expect(load(KEY)).toBe('');

    typeAndSend(view, 'resent and given up');
    await act(async () => {});
    act(() => sends[1].modelOptions.onNotTaken?.());
    expect(view.getTextarea().value).toBe('resent and given up');
    expect(load(KEY)).toBe('resent and given up');
    expect(copies()).toEqual([]);
    view.unmount();
  });

  /** A send the test settles by hand; `returned` has the host take a refusal back. */
  const heldSends = (returned = false) => {
    const resolvers: Array<(v: boolean) => void> = [];
    const onSend = vi.fn<ChatInputProps['onSend']>().mockImplementation(
      (send) => new Promise<boolean>((resolve) => {
        resolvers.push((v: boolean) => {
          if (v === false && returned) send.modelOptions.onReturnedUnsent?.();
          resolve(v);
        });
      }),
    );
    return { onSend, resolvers };
  };
  const QUOTER = { kind: 'message', speaker: 'Analyst' } as const;

  it('a send from a session left behind that fails goes back to that session\'s draft, once', async () => {
    const A = 'thread:t-left';
    const { onSend, resolvers } = heldSends();
    const view = renderComposer({ draftKey: A, onSend }, { userId: 'u-1' });
    typeAndSend(view, 'asked in A');
    view.rerenderComposer({ draftKey: null });
    view.rerenderComposer({ draftKey: 'thread:t-other' });

    await act(async () => { resolvers[0](false); });
    expect(view.getTextarea().value).toBe('');
    expect(load(A)).toBe('asked in A');
    expect(loadInFlightCopies(A, 'u-1')).toEqual([]);

    view.rerenderComposer({ draftKey: null });
    view.rerenderComposer({ draftKey: A });
    expect(view.getTextarea().value).toBe('asked in A');
    expect(screen.queryByTestId('in-flight-draft-notice')).toBeNull();
    view.unmount();
  });

  it('a late failure keeps the draft written since, quote included, beside the sent words', async () => {
    const A = 'thread:t-late';
    const { onSend, resolvers } = heldSends();
    const ref = createRef<ChatInputHandle>();
    const view = renderComposer({ draftKey: A, onSend }, { userId: 'u-1', ref });
    typeAndSend(view, 'first words');
    act(() => {
      ref.current!.addContext({ kind: 'quote', snippet: 'Revenue held up', from: QUOTER });
    });
    fireEvent.change(view.getTextarea(), {
      target: { value: `${view.getTextarea().value} follow-up`, selectionStart: view.getTextarea().value.length + 10 },
    });
    view.rerenderComposer({ draftKey: null });

    await act(async () => { resolvers[0](false); });
    const stored = storedDraft(A);
    expect(stored.text?.startsWith('first words\n\n')).toBe(true);
    expect(stored.text).toContain('follow-up');
    expect(stored.quotes?.map((q) => q.snippet)).toEqual(['Revenue held up']);
    expect(loadInFlightCopies(A, 'u-1')).toEqual([]);
    view.unmount();
  });

  it('several sends refused during a composition come back after it ends, each once', async () => {
    const { onSend, resolvers } = heldSends();
    const view = renderComposer({ draftKey: KEY, onSend }, { userId: 'u-1' });
    typeAndSend(view, 'one');
    typeAndSend(view, 'two');
    expect(copies()).toEqual(['one', 'two']);

    fireEvent.compositionStart(view.getTextarea());
    fireEvent.change(view.getTextarea(), { target: { value: 'ni', selectionStart: 2 } });
    await act(async () => { resolvers[0](false); });
    await act(async () => { resolvers[1](false); });
    expect(view.getTextarea().value).toBe('ni');

    fireEvent.change(view.getTextarea(), { target: { value: '你', selectionStart: 1 } });
    fireEvent.compositionEnd(view.getTextarea());
    await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
    const box = view.getTextarea().value;
    expect(box.split('one').length - 1).toBe(1);
    expect(box.split('two').length - 1).toBe(1);
    expect(box.split('你').length - 1).toBe(1);
    expect(load(KEY)).toBe(box);
    expect(copies()).toEqual([]);
    view.unmount();
  });

  it('keeps the draft while the send\'s own copy cannot be stored, until the send settles', async () => {
    const setItem = Storage.prototype.setItem;
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (this: Storage, key: string, value: string) {
      if (key.startsWith('dalton.chatInFlight')) throw new DOMException('full', 'QuotaExceededError');
      setItem.call(this, key, value);
    });
    const { onSend, resolvers } = heldSends();
    const view = renderComposer({ draftKey: KEY, onSend }, { userId: 'u-1' });
    typeAndSend(view, 'nowhere to keep it');
    expect(view.getTextarea().value).toBe('');
    expect(copies()).toEqual([]);
    expect(load(KEY)).toBe('nowhere to keep it');

    await act(async () => { resolvers[0](true); });
    expect(load(KEY)).toBe('');
    view.unmount();
  });

  it('clears a held draft on acceptance even after the composer unmounts, unless overwritten', async () => {
    const setItem = Storage.prototype.setItem;
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (this: Storage, key: string, value: string) {
      if (key.startsWith('dalton.chatInFlight')) throw new DOMException('full', 'QuotaExceededError');
      setItem.call(this, key, value);
    });
    const { onSend, resolvers } = heldSends();
    const view = renderComposer({ draftKey: KEY, onSend }, { userId: 'u-1' });
    typeAndSend(view, 'held across unmount');
    view.unmount();
    expect(load(KEY)).toBe('held across unmount');

    await act(async () => { resolvers[0](true); });
    expect(load(KEY)).toBe('');
  });

  it('keeps a newly updated draft (same text + new attachment) when a held send confirms late', async () => {
    mockUploadAttachment.mockResolvedValue('att-new');
    const setItem = Storage.prototype.setItem;
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (this: Storage, key: string, value: string) {
      if (key.startsWith('dalton.chatInFlight')) throw new DOMException('full', 'QuotaExceededError');
      setItem.call(this, key, value);
    });
    const { onSend, resolvers } = heldSends();
    const first = renderComposer({ draftKey: KEY, onSend }, { userId: 'u-1' });
    typeAndSend(first, 'kept with new file');
    first.unmount();
    expect(load(KEY)).toBe('kept with new file');

    // Return before acceptance, keep the same text, attach a file, and leave again.
    const second = renderComposer({ draftKey: KEY }, { userId: 'u-1' });
    expect(second.getTextarea().value).toBe('kept with new file');
    const fileInput = second.container.querySelector<HTMLInputElement>('input[type="file"]')!;
    fireEvent.change(fileInput, { target: { files: [new File(['x'], 'new-note.txt', { type: 'text/plain' })] } });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    await waitFor(() => expect(storedDraft(KEY).files).toEqual(['new-note.txt']));
    second.unmount();

    // Late acceptance of the earlier text-only send must not wipe out the updated draft.
    await act(async () => { resolvers[0](true); });
    expect(storedDraft(KEY).text).toBe('kept with new file');
    expect(storedDraft(KEY).files).toEqual(['new-note.txt']);
  });

  it('clears both storage and a remounted box when a held send confirms after returning to the same key', async () => {
    const setItem = Storage.prototype.setItem;
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (this: Storage, key: string, value: string) {
      if (key.startsWith('dalton.chatInFlight')) throw new DOMException('full', 'QuotaExceededError');
      setItem.call(this, key, value);
    });
    const { onSend, resolvers } = heldSends();
    const first = renderComposer({ draftKey: KEY, onSend }, { userId: 'u-1' });
    typeAndSend(first, 'sent before returning');
    first.unmount();

    // User returns to the same draftKey before acceptance; upstream fills the held text back.
    const returned = renderComposer({ draftKey: KEY }, { userId: 'u-1' });
    expect(returned.getTextarea().value).toBe('sent before returning');

    // Acceptance clears the held draft and empties the remounted box so it is not re-saved.
    await act(async () => { resolvers[0](true); });
    expect(returned.getTextarea().value).toBe('');
    expect(load(KEY)).toBe('');
    returned.unmount();
    expect(load(KEY)).toBe('');
  });

  it('keeps the send\'s copy when the refused words cannot be stored in the draft', async () => {
    const { onSend, resolvers } = heldSends();
    const view = renderComposer({ draftKey: KEY, onSend }, { userId: 'u-1' });
    typeAndSend(view, 'store refuses this');
    expect(copies()).toEqual(['store refuses this']);

    const setItem = Storage.prototype.setItem;
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (this: Storage, key: string, value: string) {
      // Upstream's store sits under the signed-in user's prefix.
      if (key.endsWith('composerDrafts')) throw new DOMException('full', 'QuotaExceededError');
      setItem.call(this, key, value);
    });
    await act(async () => { resolvers[0](false); });
    expect(view.getTextarea().value).toBe('store refuses this');
    expect(copies()).toEqual(['store refuses this']);
    view.unmount();
  });

  it('a send the host takes back while its view is hidden keeps its copy until the host hands it back', async () => {
    const { onSend, resolvers } = heldSends(true);
    const ref = createRef<ChatInputHandle>();
    const view = renderComposer({ draftKey: KEY, onSend }, { userId: 'u-1', ref });
    typeAndSend(view, 'taken back hidden');
    const sent = onSend.mock.calls[0][0];
    view.rerenderComposer({ draftKey: null });

    await act(async () => { resolvers[0](false); });
    expect(copies()).toEqual(['taken back hidden']);

    view.rerenderComposer({ draftKey: KEY });
    expect(screen.queryByTestId('in-flight-draft-notice')).toBeNull();
    act(() => { ref.current!.giveBack(sent.text, sent.files); });
    await act(async () => { await new Promise((r) => setTimeout(r, 0)); });
    expect(view.getTextarea().value).toBe('taken back hidden');
    expect(load(KEY)).toBe('taken back hidden');
    expect(copies()).toEqual([]);
    view.unmount();
  });

  it('a new chat\'s first send keeps its copy under the thread named after the box let go', () => {
    const NEW = 'new:ws-gap';
    const THREAD = 'thread:t-gap';
    const onSend = vi.fn<ChatInputProps['onSend']>().mockReturnValue(new Promise<boolean>(() => {}));
    const view = renderComposer({ draftKey: NEW, onSend }, { userId: 'u-1' });
    typeAndSend(view, 'first message');
    view.rerenderComposer({ draftKey: null });
    view.rerenderComposer({ draftKey: THREAD });
    expect(loadInFlightCopies(NEW, 'u-1')).toEqual([]);
    expect(loadInFlightCopies(THREAD, 'u-1').map((c) => c.text)).toEqual(['first message']);
    view.unmount();
  });

  it('a send settled after another storage account signs in stays the sender\'s', async () => {
    const { onSend, resolvers } = heldSends();
    const view = renderComposer({ draftKey: KEY, onSend }, { userId: 'u-1' });
    typeAndSend(view, 'belongs to u-1');
    typeAndSend(view, 'also u-1');
    storageWho.current = 'someone-else';
    try {
      await act(async () => { resolvers[0](false); });
      expect(view.getTextarea().value).not.toContain('belongs to u-1');
      // An acceptance arriving now deletes nothing either.
      act(() => onSend.mock.calls[1][0].modelOptions.onAccepted?.());
      expect(copies()).toEqual(['belongs to u-1', 'also u-1']);
    } finally {
      storageWho.current = null;
    }
    view.unmount();
  });

  it('a send of files alone clears its draft as it goes, as upstream does', async () => {
    mockUploadAttachment.mockResolvedValue('att-only');
    const onSend = vi.fn<ChatInputProps['onSend']>().mockReturnValue(new Promise<boolean>(() => {}));
    const view = renderComposer({ draftKey: KEY, onSend }, { userId: 'u-1' });
    const input = view.container.querySelector<HTMLInputElement>('input[type="file"]')!;
    fireEvent.change(input, { target: { files: [new File(['x'], 'only.txt', { type: 'text/plain' })] } });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    await waitFor(() => expect(storedDraft(KEY).files).toEqual(['only.txt']));

    fireEvent.click(screen.getByLabelText('Send message'));
    expect(onSend).toHaveBeenCalledTimes(1);
    expect(readDraft(KEY)).toBeNull();
    expect(copies()).toEqual([]);
    view.unmount();
  });

  it('a late failure from a composer since unmounted joins the draft written in its place, not its old box', async () => {
    // The market panel's way: each conversation mounts its own composer.
    const A = 'thread:t-remount-a';
    const { onSend, resolvers } = heldSends();
    const first = renderComposer({ draftKey: A, onSend }, { userId: 'u-1' });
    typeAndSend(first, 'sent from A');
    fireEvent.change(first.getTextarea(), { target: { value: 'old box text', selectionStart: 12 } });
    first.unmount();

    const other = renderComposer({ draftKey: 'thread:t-remount-b' }, { userId: 'u-1' });
    other.unmount();

    const back = renderComposer({ draftKey: A }, { userId: 'u-1' });
    fireEvent.change(back.getTextarea(), { target: { value: 'new draft in A', selectionStart: 14 } });

    await act(async () => { resolvers[0](false); });
    expect(load(A)).toBe('sent from A\n\nnew draft in A');
    expect(loadInFlightCopies(A, 'u-1')).toEqual([]);
    back.unmount();
  });

  it('writes made while a send\'s copy cannot be stored still save', async () => {
    const setItem = Storage.prototype.setItem;
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (this: Storage, key: string, value: string) {
      if (key.startsWith('dalton.chatInFlight')) throw new DOMException('full', 'QuotaExceededError');
      setItem.call(this, key, value);
    });
    const onSend = vi.fn<ChatInputProps['onSend']>().mockReturnValue(new Promise<boolean>(() => {}));
    const view = renderComposer({ draftKey: KEY, onSend }, { userId: 'u-1' });
    typeAndSend(view, 'held words');
    expect(load(KEY)).toBe('held words');
    fireEvent.change(view.getTextarea(), { target: { value: 'next one', selectionStart: 8 } });
    expect(load(KEY)).toBe('next one');
    view.unmount();
  });

  describe('a composition open as the view is hidden', () => {
    const compose = (el: HTMLTextAreaElement, value: string) => {
      fireEvent.compositionStart(el);
      fireEvent.change(el, { target: { value, selectionStart: value.length } });
    };

    it('text handed back during it joins the draft the view left, not an emptied box', () => {
      const A = 'thread:ime-hidden-give';
      const ref = createRef<ChatInputHandle>();
      const view = renderComposer({ draftKey: A }, { userId: 'u-1', ref });
      fireEvent.change(view.getTextarea(), { target: { value: 'typed so far', selectionStart: 12 } });
      compose(view.getTextarea(), 'typed so far x');
      act(() => { ref.current!.giveBack('returned steer'); });

      view.rerenderComposer({ draftKey: null });
      expect(load(A)).toBe('typed so far x\n\nreturned steer');
      view.unmount();
    });

    it('a send refused during it joins the draft the view left, not an emptied box', async () => {
      const A = 'thread:ime-hidden-send';
      const { onSend, resolvers } = heldSends();
      const view = renderComposer({ draftKey: A, onSend }, { userId: 'u-1' });
      typeAndSend(view, 'sent words');
      compose(view.getTextarea(), '正在输入');
      await act(async () => { resolvers[0](false); });
      expect(view.getTextarea().value).toBe('正在输入');

      view.rerenderComposer({ draftKey: null });
      expect(load(A)).toBe('sent words\n\n正在输入');
      expect(loadInFlightCopies(A, 'u-1')).toEqual([]);
      view.unmount();
    });
  });

  it('names the draft\'s files whose bytes did not come back', async () => {
    scheduleDraftSave(KEY, {
      text: 'see the deck',
      mentions: [],
      commands: [],
      files: [{ id: 'gone-1', name: 'big-deck.pdf', type: 'application/pdf', mime: 'application/pdf', size: 80 * 1024 * 1024, lastModified: 1 }],
    });
    flushDrafts();
    const view = renderComposer({ draftKey: KEY }, { userId: 'u-1' });
    expect(view.getTextarea().value).toBe('see the deck');
    const notice = await screen.findByTestId('attachments-lost-notice');
    expect(notice.textContent).toContain('big-deck.pdf');
    view.unmount();
  });
});
