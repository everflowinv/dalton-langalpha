/**
 * DALTON-HOOK(artifact-publishing-off): real CommentLayer tests for switching
 * artifact_publishing off/on while a PDF draft has words, and keeping HTML
 * selection "Ask in chat" while hiding the Comment button on read-only surfaces.
 */
import { act, fireEvent, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { runAuthResets } from '@/lib/authResets';
import { renderWithProviders } from '@/test/utils';
import type { ArtifactComment, ArtifactTarget } from '@/types/api';
import type { PageToViewer } from '../../viewers/html/pageProtocol';
import { boxReducer, initialBox, type BoxAction } from '../../viewers/html/comments/boxReducer';
import { readDraft } from '../../viewers/html/comments/commentDrafts';
import { CommentSurfaceContext, type CommentSurface } from '../../viewers/html/comments/commentSurface';
import { DRAFT_ID } from '../../viewers/html/comments/pinPlaces';

const { comments, createComment } = vi.hoisted(() => ({
  comments: { data: [] as ArtifactComment[], isSuccess: true, isFetching: false },
  createComment: vi.fn(),
}));

vi.mock('@/hooks/useArtifact', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useCommentRecord: (_workspaceId: string, target: { kind: string; path: string }) => ({
    artifact: { artifact_id: 'a1', open_comments: 0, latest_seq: 0, shared: false, path: target.path },
    error: null,
    loaded: true,
    hashable: false,
  }),
  useArtifactComments: () => comments,
  useArtifactStatus: () => ({ data: undefined }),
  useArtifactBinding: () => ({ bind: { mutate: vi.fn() } }),
}));

vi.mock('@/pages/ChatAgent/components/viewers/html/comments/useCommentActions', () => ({
  useCommentActions: () => ({
    create: createComment,
    sendState: () => ({ sending: false, pending: null, refusal: null }),
    edit: vi.fn(),
    remove: vi.fn(),
    setStatus: vi.fn(),
    setDelivery: vi.fn(),
    send: vi.fn(),
    reply: vi.fn(),
  }),
}));

import CommentLayer from '../../viewers/html/comments/CommentLayer';

class ImmediateResizeObserver {
  private readonly callback: ResizeObserverCallback;
  constructor(callback: ResizeObserverCallback) {
    this.callback = callback;
  }
  observe(target: Element) {
    this.callback(
      [{ target, contentRect: { width: 800, height: 600 } as DOMRectReadOnly } as ResizeObserverEntry],
      this as unknown as ResizeObserver,
    );
  }
  unobserve() {}
  disconnect() {}
}

let origResizeObserver: typeof ResizeObserver;

beforeEach(() => {
  localStorage.clear();
  comments.data = [];
  createComment.mockReset();
  origResizeObserver = window.ResizeObserver;
  window.ResizeObserver = ImmediateResizeObserver as unknown as typeof ResizeObserver;
});

afterEach(() => {
  window.ResizeObserver = origResizeObserver;
  localStorage.clear();
  runAuthResets();
  vi.restoreAllMocks();
});

function makeExistingComment(): ArtifactComment {
  return {
    comment_id: 'c-existing',
    artifact_id: 'a1',
    number: 1,
    kind: 'file',
    status: 'open',
    delivery: 'note',
    thread_id: null,
    unread: 0,
    read_through: 0,
    created_at: '2026-11-01T00:00:00Z',
    anchor: { kind: 'element', path: '#existing' },
    messages: [
      {
        message_id: 'm1',
        seq: 1,
        author: 'user',
        body: 'Existing note',
        sent_at: null,
        request_key: null,
        thread_id: null,
        created_at: '2026-11-01T00:00:00Z',
      },
    ],
  } as unknown as ArtifactComment;
}

function setupLayer({
  target = { kind: 'file', path: 'report.pdf' } as ArtifactTarget,
  surface = {} as CommentSurface,
  modeTab = 't' as string | null,
  listTab = null as string | null,
  askInChat = undefined as ((quote: { text: string; rect: { left: number; top: number; bottom: number }; path?: string }) => void) | undefined,
} = {}) {
  let send: (message: PageToViewer) => void = () => {};
  const post = vi.fn();
  const baseUi = {
    modeTab,
    listTab,
    focus: null,
    focusHandled: vi.fn(),
    sends: new Map(),
    showDoc: () => () => {},
    setList: vi.fn(),
    setMode: vi.fn(),
    registerWordsTaker: vi.fn(() => () => {}),
    ...(askInChat ? { askInChat } : {}),
  };
  const bridge = {
    session: 's',
    path: target.path,
    ready: true,
    post,
    subscribe: (listener: (message: PageToViewer) => void) => {
      send = listener;
      return () => {};
    },
  };

  const renderElement = (nextSurface: CommentSurface, nextUi = baseUi, viewKey = 'k') => (
    <CommentSurfaceContext value={nextSurface}>
      <CommentLayer
        tabId="t"
        workspaceId="ws"
        target={target}
        bridge={bridge as never}
        view={{ key: viewKey, shown: true } as never}
        active
        ui={nextUi as never}
      />
    </CommentSurfaceContext>
  );

  const view = renderWithProviders(renderElement(surface, baseUi));

  const rerenderLayer = (nextSurface: CommentSurface, uiPatch: Partial<typeof baseUi> = {}, viewKey = 'k') => {
    const nextUi = { ...baseUi, ...uiPatch };
    view.rerender(renderElement(nextSurface, nextUi, viewKey));
  };

  const anchors = () => {
    const last = post.mock.calls.map(([m]) => m).filter((m) => m.type === 'page:anchors').at(-1);
    return ((last?.items ?? []) as { id: string }[]).map((item) => item.id);
  };

  const pick = () => act(() => send({
    type: 'page:pick',
    anchor: { kind: 'element', path: '#p1' },
    rect: { x: 40, y: 80, width: 120, height: 30 },
    title: 'Page 1',
    press: null,
    extend: false,
  } as PageToViewer));

  const selectText = (quote: string) => act(() => send({
    type: 'page:selection',
    selection: {
      anchor: { kind: 'text', quote },
      rect: { x: 40, y: 80, width: 140, height: 22 },
      title: 'Report',
      compose: false,
      press: null,
    },
  } as PageToViewer));

  return { view, rerenderLayer, send, anchors, pick, selectText, post, ui: baseUi };
}

describe('CommentLayer under artifact_publishing switch', () => {
  it('hides an existing PDF comment draft editor when switching read-only, blocks submits, and restores words when re-enabled', () => {
    const { rerenderLayer, pick, anchors } = setupLayer({
      target: { kind: 'file', path: 'report.pdf' },
      surface: {},
      modeTab: 't',
    });

    pick();
    const field = screen.getByRole('textbox');
    fireEvent.change(field, { target: { value: 'Keep this PDF note' } });
    expect(field).toHaveValue('Keep this PDF note');
    expect(anchors()).toContain(DRAFT_ID);

    // Capabilities resolve to artifact_publishing disabled -> read-only cleanup surface and mode exited.
    rerenderLayer({ readOnly: true, allowCleanup: true }, { modeTab: null, listTab: null });
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(document.querySelector('.page-comment-box')).toBeNull();
    expect(anchors()).not.toContain(DRAFT_ID);

    // Opening the comment list while read-only still does not expose a draft editor.
    rerenderLayer({ readOnly: true, allowCleanup: true }, { modeTab: null, listTab: 't' });
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(createComment).not.toHaveBeenCalled();

    // Re-enabling artifact_publishing restores the draft editor with the preserved text.
    rerenderLayer({}, { modeTab: null, listTab: null });
    const restored = screen.getByRole('textbox');
    expect(restored).toHaveValue('Keep this PDF note');
  });

  it('hides a draft waiting in the comment list when switching read-only and restores it when re-enabled', () => {
    comments.data = [makeExistingComment()];

    const { rerenderLayer, pick, send } = setupLayer({
      target: { kind: 'file', path: 'report.pdf' },
      surface: {},
      modeTab: 't',
      listTab: null,
    });

    pick();
    const field = screen.getByRole('textbox');
    fireEvent.change(field, { target: { value: 'Draft moved to list' } });

    // Carry the draft onto a new document key and report its spot missing so useBoxPlacement moves it into the list.
    rerenderLayer({}, { modeTab: 't', listTab: null }, 'k2');
    act(() => send({
      type: 'page:positions',
      items: [{ id: DRAFT_ID, rect: null }],
    } as PageToViewer));
    act(() => send({ type: 'page:settled' } as PageToViewer));

    rerenderLayer({}, { modeTab: null, listTab: 't' }, 'k2');
    const listPanel = screen.getByRole('complementary');
    expect(within(listPanel).getByRole('textbox')).toHaveValue('Draft moved to list');

    // Switching read-only immediately unmounts the DraftCard composer inside the list (no exit-animation remnant).
    rerenderLayer({ readOnly: true, allowCleanup: true }, { modeTab: null, listTab: 't' }, 'k2');
    expect(within(listPanel).queryByRole('textbox')).toBeNull();
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(document.querySelector('textarea')).toBeNull();
    expect(within(listPanel).getByText('Existing note')).toBeInTheDocument();

    // Re-enabling brings the listed draft back with its words intact.
    rerenderLayer({}, { modeTab: null, listTab: 't' }, 'k2');
    expect(within(listPanel).getByRole('textbox')).toHaveValue('Draft moved to list');
  });

  it('unmounts a draft-only comment list composer immediately when switching read-only', () => {
    comments.data = [];

    const { rerenderLayer, pick, send } = setupLayer({
      target: { kind: 'file', path: 'report.pdf' },
      surface: {},
      modeTab: 't',
      listTab: null,
    });

    pick();
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Only listed draft' } });

    rerenderLayer({}, { modeTab: 't', listTab: null }, 'k2');
    act(() => send({
      type: 'page:positions',
      items: [{ id: DRAFT_ID, rect: null }],
    } as PageToViewer));
    act(() => send({ type: 'page:settled' } as PageToViewer));

    rerenderLayer({}, { modeTab: null, listTab: 't' }, 'k2');
    const listPanel = screen.getByRole('complementary');
    expect(within(listPanel).getByRole('textbox')).toHaveValue('Only listed draft');

    rerenderLayer({ readOnly: true, allowCleanup: true }, { modeTab: null, listTab: 't' }, 'k2');
    expect(within(listPanel).queryByRole('textbox')).toBeNull();
    expect(document.querySelector('textarea')).toBeNull();

    rerenderLayer({}, { modeTab: null, listTab: 't' }, 'k2');
    expect(within(listPanel).getByRole('textbox')).toHaveValue('Only listed draft');
  });

  it('keeps a hidden PDF draft and its browser copy when clicking an existing pin while read-only', () => {
    const existing = makeExistingComment();
    comments.data = [existing];

    const { rerenderLayer, pick, send } = setupLayer({
      target: { kind: 'file', path: 'report.pdf' },
      surface: {},
      modeTab: 't',
      listTab: null,
    });

    act(() => send({
      type: 'page:positions',
      items: [{ id: existing.comment_id, rect: { x: 100, y: 140, width: 80, height: 24 } }],
    } as PageToViewer));

    pick();
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Keep across pin click' } });
    expect(readDraft('ws', 'file', 'report.pdf')?.text).toBe('Keep across pin click');

    // Comments switch off while the list is closed -> draft editor hides.
    rerenderLayer({ readOnly: true, allowCleanup: true }, { modeTab: null, listTab: null });
    expect(screen.queryByRole('textbox')).toBeNull();

    // Clicking an existing comment's pin opens its card and sets the hidden draft aside into the list.
    const pin = document.querySelector<HTMLButtonElement>('button[data-comment-pin]');
    expect(pin).not.toBeNull();
    fireEvent.click(pin!);
    expect(screen.getByText('Existing note')).toBeInTheDocument();
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(readDraft('ws', 'file', 'report.pdf')?.text).toBe('Keep across pin click');

    // Re-enabling comments and opening the list restores the draft with its original words.
    rerenderLayer({}, { modeTab: null, listTab: 't' });
    const listPanel = screen.getByRole('complementary');
    const restored = within(listPanel).getByDisplayValue('Keep across pin click');
    expect(restored.tagName).toBe('TEXTAREA');
  });

  it('boxReducer pinPressed moves an open draft with words into listed without clearing its text', () => {
    const actions: BoxAction[] = [
      {
        type: 'pick',
        pick: { anchor: { kind: 'element', path: '#p1' }, rect: { x: 40, y: 80, width: 120, height: 30 }, title: 'Page 1' },
        path: 'report.pdf',
        selected: false,
        extend: false,
      },
      { type: 'write', text: 'Hidden PDF draft' },
      { type: 'pinPressed', id: 'c-existing' },
    ];
    const state = actions.reduce(boxReducer, initialBox({ doc: 's:k', listOpen: false }));

    expect(state.open).toEqual({ kind: 'card', id: 'c-existing' });
    expect(state.listed?.draft.path).toBe('report.pdf');
    expect(state.text).toBe('Hidden PDF draft');
    expect(state.listWanted).toBe(false);
  });

  it('keeps "Ask in chat" in the HTML selection toolbar when artifact_publishing is disabled while hiding Comment', () => {
    const askInChat = vi.fn();
    const { selectText } = setupLayer({
      target: { kind: 'file', path: 'report.html' },
      surface: { readOnly: true, allowCleanup: true },
      modeTab: null,
      askInChat,
    });

    selectText('Revenue grew 18%');

    expect(screen.getByRole('toolbar')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Comment' })).toBeNull();
    const askBtn = screen.getByRole('button', { name: 'Ask in chat' });
    expect(askBtn).toBeInTheDocument();

    fireEvent.click(askBtn);
    expect(askInChat).toHaveBeenCalledTimes(1);
    expect(askInChat).toHaveBeenCalledWith(
      expect.objectContaining({
        text: 'Revenue grew 18%',
        rect: expect.objectContaining({ left: expect.any(Number), top: expect.any(Number), bottom: expect.any(Number) }),
      }),
    );
  });

  it('renders no HTML selection toolbar on read-only surfaces without Ask in chat', () => {
    const { selectText } = setupLayer({
      target: { kind: 'file', path: 'report.html' },
      surface: { readOnly: true },
      modeTab: null,
      askInChat: undefined,
    });

    selectText('Revenue grew 18%');
    expect(screen.queryByRole('toolbar')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Comment' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Ask in chat' })).toBeNull();
  });
});
