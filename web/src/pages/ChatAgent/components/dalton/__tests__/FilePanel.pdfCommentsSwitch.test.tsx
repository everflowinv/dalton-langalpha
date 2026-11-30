/**
 * DALTON-HOOK(artifact-publishing-off): PDF point-and-click comment write entry
 * and pick mode follow deployment `artifactCommentsEnabled`, while historical
 * comment reading and delete cleanup remain available when `artifact_publishing`
 * is disabled.
 */
import { describe, it, expect, vi, beforeEach, afterEach, afterAll } from 'vitest';
import { fireEvent, screen } from '@testing-library/react';
import { renderWithProviders } from '@/test/utils';
import type { ArtifactComment } from '@/types/api';

const caps = vi.hoisted(() => ({ artifactCommentsEnabled: true }));

vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  return {
    ...actual,
    useCapabilities: () => ({
      ...actual.useCapabilities(),
      artifactCommentsEnabled: caps.artifactCommentsEnabled,
    }),
  };
});

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => ({
    tier: 'internal',
    status: 'ready',
    authMode: 'local',
    isPlatform: false,
    isExternal: false,
    isAdmin: false,
    isInternal: true,
    isConfirming: false,
    canActAsOwner: true,
    revalidate: async () => {},
  }),
}));

vi.mock('@/pages/ChatAgent/utils/api', async (importOriginal) => {
  const orig = await importOriginal<typeof import('@/pages/ChatAgent/utils/api')>();
  const bytes = new Uint8Array([0x25, 0x50, 0x44, 0x46, 0x2d]).buffer;
  return {
    ...orig,
    readWorkspaceFile: vi.fn(),
    readWorkspaceFileFull: vi.fn(),
    writeWorkspaceFile: vi.fn(),
    downloadWorkspaceFileAsArrayBuffer: vi.fn(async () => ({ buffer: bytes, from: orig.LIVE })),
    openWorkspaceFileRanged: vi.fn(async () => ({ buffer: bytes, from: orig.LIVE })),
    triggerFileDownload: vi.fn(),
    resolveWorkspaceFile: vi.fn(),
    getPreviewUrl: vi.fn(),
  };
});

vi.mock('@/hooks/useWorkspace', () => ({ useWorkspace: () => ({ data: { status: 'running', name: 'ws' } }) }));
vi.mock('@/contexts/ThemeContext', () => ({ useTheme: () => ({ theme: 'dark' }) }));
vi.mock('@/hooks/useShareLink', () => ({ useShareLink: () => ({ data: undefined }) }));
vi.mock('@/hooks/useArtifact', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useArtifact')>();
  return {
    ...actual,
    useArtifactRecord: () => ({
      data: {
        artifact_id: 'art-pdf-1',
        workspace_id: 'ws',
        kind: 'file',
        path: 'report.pdf',
        open_comments: 1,
        unread: 0,
        latest_seq: 0,
        shared: false,
      },
      isError: false,
      isSuccess: true,
      error: null,
    }),
    useArtifactComments: () => ({
      data: [],
      isError: false,
      isSuccess: true,
      isFetching: false,
      error: null,
    }),
  };
});

vi.mock('@/pages/ChatAgent/components/FilePanelMemo', () => ({
  memoMimeForName: () => null,
  useAddToMemo: () => vi.fn(),
  useWorkspaceMemoIndex: () => new Map(),
  useMemoStaleCheck: () => ({ status: null, sandboxText: null, refresh: () => {} }),
  MemoStaleBanner: () => null,
  MemoDiffModal: () => null,
}));
vi.mock('@/pages/ChatAgent/components/SandboxSettingsPanel', () => ({ SandboxSettingsContent: () => null }));
vi.mock('@/pages/ChatAgent/components/viewers/PdfViewer', () => ({
  default: ({ comments }: { comments?: { ui: { modeTab: string | null } } | null }) => (
    <div data-testid="pdf-viewer-stub" data-mode-tab={comments?.ui.modeTab ?? ''} />
  ),
}));
vi.mock('@/lib/threadLifecycle/store', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useThreadFlags: () => ({ isRunning: false, status: 'idle' }),
}));

import FilePanel from '@/pages/ChatAgent/components/FilePanel';
import { fileTarget } from '@/pages/ChatAgent/components/filePanel/types';
import { LazyCommentLayer } from '@/pages/ChatAgent/components/viewers/html/comments/lazyCommentLayer';
import { CommentCard } from '@/pages/ChatAgent/components/viewers/html/comments/CommentCard';
import { CommentLayerContext, type CommentLayerValue } from '@/pages/ChatAgent/components/viewers/html/comments/commentLayerContext';
import { CommentSurfaceContext, type CommentSurface } from '@/pages/ChatAgent/components/viewers/html/comments/commentSurface';

beforeEach(() => {
  localStorage.clear();
  caps.artifactCommentsEnabled = true;
});
afterEach(() => {
  vi.restoreAllMocks();
});
afterAll(() => LazyCommentLayer.preload());

const HISTORICAL_COMMENT = {
  comment_id: 'c-hist-1',
  artifact_id: 'art-pdf-1',
  number: 1,
  kind: 'file',
  status: 'open',
  delivery: 'note',
  thread_id: null,
  unread: 0,
  read_through: 0,
  created_at: '2026-11-01T00:00:00Z',
  anchor: { kind: 'text', quote: 'Revenue grew 18%', page: 1 },
  messages: [
    {
      message_id: 'm-1',
      seq: 1,
      author: 'user',
      body: 'Historical PDF note',
      sent_at: null,
      request_key: null,
      thread_id: null,
      created_at: '2026-11-01T00:00:00Z',
    },
  ],
} as unknown as ArtifactComment;

function renderCard(surface: CommentSurface) {
  const layer = {
    actions: {
      sendState: () => ({ sending: false, pending: null, refusal: null }),
      edit: vi.fn().mockResolvedValue(undefined),
      remove: vi.fn().mockResolvedValue(undefined),
      setStatus: vi.fn().mockResolvedValue(undefined),
      setDelivery: vi.fn().mockResolvedValue(undefined),
      send: vi.fn().mockResolvedValue(undefined),
      reply: vi.fn().mockResolvedValue(undefined),
    },
    besideThreadId: null,
    destinations: { targetFor: () => null },
    runningFor: () => false,
  } as unknown as CommentLayerValue;
  renderWithProviders(
    <CommentSurfaceContext value={surface}>
      <CommentLayerContext value={layer}>
        <CommentCard
          comment={HISTORICAL_COMMENT}
          outdated={false}
          open
          onDeleted={vi.fn()}
          place={{ kind: 'over' }}
        />
      </CommentLayerContext>
    </CommentSurfaceContext>,
  );
  return { layer };
}

describe('FilePanel PDF comments under artifact_publishing switch', () => {
  it('shows the PDF point-and-click Comment entry when artifact_publishing is enabled', async () => {
    caps.artifactCommentsEnabled = true;
    renderWithProviders(
      <FilePanel
        workspaceId="ws"
        onClose={() => {}}
        files={['report.pdf']}
        target={fileTarget('report.pdf', {}, 1)}
        onTargetHandled={() => {}}
      />,
    );

    await screen.findByTestId('pdf-viewer-stub');
    const modeBtn = await screen.findByRole('button', { name: 'Comment' });
    expect(modeBtn).toBeInTheDocument();
    expect(modeBtn).toHaveAttribute('aria-pressed', 'false');

    fireEvent.click(modeBtn);
    expect(modeBtn).toHaveAttribute('aria-pressed', 'true');
  });

  it('hides the PDF point-and-click Comment entry when artifact_publishing is disabled, while keeping historical comment list access', async () => {
    caps.artifactCommentsEnabled = false;
    renderWithProviders(
      <FilePanel
        workspaceId="ws"
        onClose={() => {}}
        files={['report.pdf']}
        target={fileTarget('report.pdf', {}, 1)}
        onTargetHandled={() => {}}
      />,
    );

    const viewer = await screen.findByTestId('pdf-viewer-stub');
    // Historical comment list button remains available for reading/cleanup.
    const listBtn = document.querySelector('.page-comment-list-btn');
    expect(listBtn).not.toBeNull();
    // Point-and-click Comment mode entry is hidden.
    expect(screen.queryByRole('button', { name: 'Comment' })).toBeNull();
    expect(document.querySelector('.page-comment-mode-btn')).toBeNull();

    // Keyboard shortcut 'c' cannot enter point-and-click mode.
    fireEvent.keyDown(document, { key: 'c' });
    expect(viewer).toHaveAttribute('data-mode-tab', '');
  });

  it('allows reading and deleting historical comments on cleanup-only surfaces while hiding write actions', async () => {
    renderCard({ readOnly: true, allowCleanup: true });

    expect(screen.getByText('Historical PDF note')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Resolve' })).toBeNull();
    expect(screen.queryByRole('textbox')).toBeNull();

    const moreBtn = screen.getByRole('button', { name: 'More actions' });
    fireEvent.pointerDown(moreBtn, { button: 0, pointerType: 'mouse' });
    const items = await screen.findAllByRole('menuitem');
    expect(items.map((el) => el.textContent?.trim())).toEqual(['Delete']);
  });

  it('keeps upstream read-only cards (without allowCleanup) free of menu actions', () => {
    renderCard({ readOnly: true });

    expect(screen.getByText('Historical PDF note')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Resolve' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'More actions' })).toBeNull();
  });
});
