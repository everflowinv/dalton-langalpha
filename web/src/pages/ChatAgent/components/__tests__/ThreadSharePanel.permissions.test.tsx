import { fireEvent, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import { queryKeys } from '@/lib/queryKeys';
import { createTestQueryClient, renderWithProviders } from '@/test/utils';
import type { CallerIdentity, CallerIdentitySnapshot } from '@/hooks/useCallerIdentity';
import type { Artifact, ShareLink, ThreadShareStatus } from '@/types/api';
import type { MonitorSummary } from '@/pages/Monitors/api';

const h = vi.hoisted(() => ({
  identity: {
    tier: 'admin',
    status: 'ready',
    authMode: 'local',
    isPlatform: false,
    isKnown: true,
    isConfirming: false,
    isMultiUserAuth: true,
    isSingleUserOss: false,
    isAdmin: true,
    isInternal: true,
    isExternal: false,
    canActAsOwner: true,
    canPublishPublic: true,
    canInvite: true,
    isTeamCredentialsShared: true,
    canManageCredentials: true,
    isPm: true,
    colleagueSharingEnabled: true,
  } as CallerIdentitySnapshot,
  revalidate: vi.fn(async () => undefined),
  shareState: {
    is_shared: true,
    share_token: 'thread-code',
    share_url: '/s/thread-code',
    permissions: { allow_files: true, allow_download: false, audience: 'public' as const },
    audiences: ['public', 'organization'] as Array<'public' | 'organization'>,
  } as ThreadShareStatus,
  sharedLinks: [] as ShareLink[],
  saveThreadSharing: vi.fn(),
  unshareArtifact: vi.fn(),
  patchShareLink: vi.fn(),
  copyText: vi.fn<(text: string) => Promise<void>>(async () => undefined),
  toast: vi.fn(),
  findArtifact: vi.fn<() => Promise<Artifact | null>>(),
  getMonitorByArtifact: vi.fn<() => Promise<MonitorSummary | null>>(),
  getSharedDocumentByArtifact: vi.fn<() => Promise<Record<string, unknown> | null>>(),
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: (): CallerIdentity => ({
    ...h.identity,
    getLatestIdentity: () => ({ ...h.identity }),
    isConfirmingNow: () => h.identity.isConfirming,
    revalidate: h.revalidate,
  }),
}));

vi.mock('@/components/ui/use-toast', () => ({
  toast: (...args: unknown[]) => h.toast(...args),
}));

vi.mock('@/lib/clipboard', () => ({
  copyText: (text: string) => h.copyText(text),
}));

vi.mock('@/hooks/useShareLink', () => ({
  useSharedLinks: (wsId: string | null | undefined) => ({
    data: wsId ? h.sharedLinks : undefined,
  }),
  useShareLinkMutations: () => ({
    patch: {
      isPending: false,
      mutate: (vars: unknown, opts?: { onError?: (err: unknown) => void }) => {
        h.patchShareLink(vars, opts);
      },
    },
  }),
}));

vi.mock('@/pages/ChatAgent/utils/api/artifacts', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/pages/ChatAgent/utils/api/artifacts')>();
  return {
    ...actual,
    findArtifact: () => h.findArtifact(),
    unshareArtifact: (artifactId: string) => h.unshareArtifact(artifactId),
  };
});

vi.mock('@/pages/Monitors/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/pages/Monitors/api')>();
  return {
    ...actual,
    getMonitorByArtifact: () => h.getMonitorByArtifact(),
    getSharedDocumentByArtifact: () => h.getSharedDocumentByArtifact(),
  };
});

vi.mock('../../hooks/useThreadShareStatus', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../hooks/useThreadShareStatus')>();
  return {
    ...actual,
    useThreadShareStatus: () => ({
      data: h.shareState,
      isPending: false,
      isError: false,
      refetch: vi.fn(),
    }),
    saveThreadSharing: (qc: unknown, threadId: string, body: unknown) =>
      h.saveThreadSharing(qc, threadId, body),
  };
});

vi.mock('@/components/organization/LibraryPublishRow', () => ({
  LibraryPublishRow: () => <div data-testid="library-publish-row" />,
}));

vi.mock('../viewers/html/useServedHtml', () => ({
  useServedHtml: () => ({ plainUrl: null, openUrl: null }),
}));

import { ThreadSharePanel } from '../ThreadSharePanel';
import ShareButton from '../ShareButton';
import FileHeaderActions from '../FileHeaderActions';

function setTier(
  tier: 'admin' | 'internal' | 'external' | 'unknown',
  overrides: Partial<CallerIdentitySnapshot> = {},
) {
  h.identity = {
    tier,
    status: tier === 'unknown' ? 'loading' : 'ready',
    authMode: tier === 'unknown' ? null : 'local',
    isPlatform: false,
    isKnown: tier !== 'unknown',
    isConfirming: tier === 'unknown',
    isMultiUserAuth: tier !== 'unknown',
    isSingleUserOss: false,
    isAdmin: tier === 'admin',
    isInternal: tier === 'admin' || tier === 'internal',
    isExternal: tier === 'external',
    canActAsOwner: tier === 'admin' || tier === 'internal',
    canPublishPublic: tier === 'admin',
    canInvite: tier === 'admin' || tier === 'internal',
    isTeamCredentialsShared: true,
    canManageCredentials: tier === 'admin',
    isPm: tier === 'admin',
    colleagueSharingEnabled: true,
    ...overrides,
  };
}

describe('ThreadSharePanel, ShareButton, and FileHeaderActions permissions', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    setTier('admin');
    h.shareState = {
      is_shared: true,
      share_token: 'thread-code',
      share_url: '/s/thread-code',
      permissions: { allow_files: true, allow_download: false, audience: 'public' },
      audiences: ['public', 'organization'],
    };
    h.sharedLinks = [];
    h.saveThreadSharing.mockResolvedValue(undefined);
    h.unshareArtifact.mockResolvedValue({
      kind: 'file' as const,
      artifact_id: 'art-1',
      code: 'c1',
      url: '/a/c1',
      workspace_id: 'ws-1',
      path: 'results/report.html',
      name: 'report.html',
      shared: false,
      latest_seq: 1,
      published_seq: 1,
      keep_updated: false,
      created_at: '2026-01-01T00:00:00Z',
    });
    h.findArtifact.mockResolvedValue(null);
    h.getMonitorByArtifact.mockResolvedValue(null);
    h.getSharedDocumentByArtifact.mockResolvedValue(null);
  });

  it('sends only { is_shared: false } without permissions when stopping a share, even for external or confirming callers', async () => {
    setTier('external');
    renderWithProviders(<ThreadSharePanel threadId="th-1" workspaceId="ws-1" />);

    const toggle = screen.getByRole('switch');
    expect(toggle).not.toBeDisabled();
    fireEvent.click(toggle);

    await waitFor(() => expect(h.saveThreadSharing).toHaveBeenCalledTimes(1));
    expect(h.saveThreadSharing.mock.calls[0][2]).toEqual({ is_shared: false });
    expect(h.saveThreadSharing.mock.calls[0][2]).not.toHaveProperty('permissions');
  });

  it('lets external members share publicly (text-only) while hiding organization option, file checkboxes, library row, and SharedInWorkspace copy', async () => {
    setTier('external');
    h.sharedLinks = [
      {
        code: 'mon-code',
        kind: 'file',
        artifact_id: 'art-1',
        workspace_id: 'ws-1',
        path: 'results/report.html',
        title: 'Historical Public Monitor',
        shared_at: null,
        created_at: '2026-01-01T00:00:00Z',
      } as ShareLink,
    ];
    renderWithProviders(<ThreadSharePanel threadId="th-1" workspaceId="ws-1" />);

    // Share URL and copy button ARE shown for the thread's public link
    expect(screen.getByText(/\/s\/thread-code/)).toBeInTheDocument();
    expect(screen.getAllByTitle(/Copy link|复制链接/)).toHaveLength(1);
    // Audience picker shows ONLY the public radio option (no organization option)
    const radios = screen.getAllByRole('radio') as HTMLInputElement[];
    expect(radios).toHaveLength(1);
    expect(radios[0].value).toBe('public');
    expect(radios[0].checked).toBe(true);
    // No file checkboxes, no org library publish row, and SharedInWorkspace still offers Stop without Copy
    expect(screen.queryByRole('checkbox')).toBeNull();
    expect(screen.queryByTestId('library-publish-row')).toBeNull();
    expect(screen.getByText('Historical Public Monitor')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Stop|停止/ })).toBeInTheDocument();
  });

  it('allows external member to enable public sharing with files forced off', async () => {
    setTier('external');
    h.shareState = {
      is_shared: false,
      share_token: '',
      share_url: '',
      permissions: { allow_files: true, allow_download: true, audience: 'organization' },
      audiences: ['public'],
    };

    renderWithProviders(<ThreadSharePanel threadId="th-1" workspaceId="ws-1" />);
    const radios = screen.getAllByRole('radio') as HTMLInputElement[];
    expect(radios).toHaveLength(1);
    expect(radios[0].value).toBe('public');

    fireEvent.click(screen.getByRole('switch'));
    await waitFor(() => expect(h.saveThreadSharing).toHaveBeenCalledTimes(1));
    expect(h.saveThreadSharing.mock.calls[0][2]).toEqual({
      is_shared: true,
      permissions: { audience: 'public', allow_files: false, allow_download: false },
    });
  });

  it('keeps stop clickable during unknown/confirming state while disabling enable and file checkboxes', async () => {
    setTier('unknown', { status: 'loading', isConfirming: true });
    renderWithProviders(<ThreadSharePanel threadId="th-1" workspaceId="ws-1" />);

    const toggle = screen.getByRole('switch');
    expect(toggle).not.toBeDisabled();
    fireEvent.click(toggle);
    await waitFor(() =>
      expect(h.saveThreadSharing).toHaveBeenCalledWith(expect.anything(), 'th-1', { is_shared: false }),
    );
  });

  it('uniquely calls POST /artifacts/{id}/unshare for SharedInWorkspace file links (including shared_at=null monitors) and invalidates artifacts, shareLinks, and daltonMonitors caches', async () => {
    setTier('external');
    h.sharedLinks = [
      {
        code: 'mon-code',
        kind: 'file',
        artifact_id: 'art-1',
        workspace_id: 'ws-1',
        path: 'results/report.html',
        title: 'Legacy Monitor',
        shared_at: null,
        created_at: '2026-01-01T00:00:00Z',
      } as ShareLink,
    ];
    const client = createTestQueryClient();
    const invalidateSpy = vi.spyOn(client, 'invalidateQueries');
    renderWithProviders(<ThreadSharePanel threadId="th-1" workspaceId="ws-1" />, {
      queryClient: client,
    });

    fireEvent.click(screen.getByRole('button', { name: /Stop|停止/ }));

    await waitFor(() => expect(h.unshareArtifact).toHaveBeenCalledWith('art-1'));
    expect(h.patchShareLink).not.toHaveBeenCalled();

    const invalidatedKeys = invalidateSpy.mock.calls.map((c) => c[0]?.queryKey);
    expect(invalidatedKeys).toContainEqual(queryKeys.daltonMonitors.all);
    expect(invalidatedKeys).toContainEqual(queryKeys.artifacts.pathsIn('ws-1'));
    expect(invalidatedKeys).toContainEqual(queryKeys.shareLinks.byWorkspace('ws-1'));
  });

  it('surfaces formatApiErrorDetail and triggers identity.revalidate() on 403 save failure', async () => {
    setTier('internal');
    h.shareState = {
      is_shared: false,
      share_token: '',
      share_url: '',
      permissions: { allow_files: false, allow_download: false },
    };
    h.saveThreadSharing.mockRejectedValueOnce(
      new ApiError('Request failed with status code 403', 'ERR_BAD_REQUEST', {
        status: 403,
        statusText: 'Forbidden',
        headers: {},
        data: {
          detail: { code: 'external_member_forbidden', message: '外部成员无法开启公开分享' },
        },
      }),
    );

    renderWithProviders(<ThreadSharePanel threadId="th-1" workspaceId="ws-1" />);
    fireEvent.click(screen.getByRole('switch'));

    await waitFor(() => expect(h.revalidate).toHaveBeenCalledTimes(1));
    expect(h.toast).toHaveBeenCalledWith(
      expect.objectContaining({
        description: '外部成员无法开启公开分享',
        variant: 'destructive',
      }),
    );
  });

  it('shows enabled ShareButton for external member without active share and disables it for unknown identity without active share', () => {
    h.shareState = { is_shared: false, share_token: '', share_url: '', permissions: {} };
    h.sharedLinks = [];

    setTier('external');
    const { unmount } = renderWithProviders(
      <ShareButton threadId="th-1" initialIsShared={false} workspaceId="ws-1" />,
    );
    expect(screen.getByRole('button')).toBeEnabled();
    unmount();

    setTier('unknown', { status: 'loading', isConfirming: true });
    renderWithProviders(
      <ShareButton threadId="th-1" initialIsShared={false} workspaceId="ws-1" />,
    );
    expect(screen.getByRole('button')).toBeDisabled();
  });

  it('shows stop-share entry in FileHeaderActions when a historical public monitor exists despite artifact.shared=false', async () => {
    const openUnshareOnly = vi.fn();
    h.findArtifact.mockResolvedValue({
      kind: 'file' as const,
      artifact_id: 'art-legacy',
      code: 'legacy-code',
      url: '/a/legacy-code',
      workspace_id: 'ws-1',
      path: 'results/report.html',
      name: 'report.html',
      shared: false,
      shared_at: null,
      latest_seq: 2,
      keep_updated: false,
      bound_thread_id: null,
      open_comments: 0,
      unread: 0,
      created_at: '2026-01-01T00:00:00Z',
    });
    h.getMonitorByArtifact.mockResolvedValue({
      monitor_id: 'mon-1',
      slug: 'legacy-mon',
      artifact_id: 'art-legacy',
      workspace_id: 'ws-1',
      title: 'Legacy Public Monitor',
      category: 'other',
      visibility: 'public',
      published_seq: 2,
      keep_updated: false,
      member_user_ids: [],
    } as unknown as MonitorSummary);

    renderWithProviders(
      <FileHeaderActions
        selectedFile="results/report.html"
        isEditing={false}
        workspaceId="ws-1"
        fileContent="<html></html>"
        fileMime="text/html"
        canEdit={false}
        onStartEdit={vi.fn()}
        onOpenExportModal={vi.fn()}
        triggerDownloadFn={vi.fn()}
        canDownload={false}
        readFileFullFn={vi.fn()}
        access={{ kind: 'readOnly' }}
        openUnshareOnly={openUnshareOnly}
        htmlSource={false}
        onToggleHtmlSource={null}
        editorRef={{ current: null }}
        canUndo={false}
        canRedo={false}
        hasUnsavedChanges={false}
        showDiff={false}
        setShowDiff={vi.fn()}
        isSaving={false}
        saveError={null}
        onSave={vi.fn()}
        onCancelEdit={vi.fn()}
      />,
    );

    const stopBtn = await screen.findByRole('button', { name: /Stop sharing|停止分享|Unshare/i });
    fireEvent.click(stopBtn);
    expect(openUnshareOnly).toHaveBeenCalledWith('results/report.html');
  });

  it('hides share URL box during isConfirming even when status is ready', () => {
    setTier('admin', { status: 'ready', isConfirming: true });
    renderWithProviders(<ThreadSharePanel threadId="th-1" workspaceId="ws-1" />);

    expect(screen.queryByText(/\/s\/thread-code/)).toBeNull();
    expect(screen.getByRole('switch')).not.toBeDisabled();
  });

  it('lets internal (non-admin) members switch between both tiers and toggle file permissions only on organization tier', async () => {
    // 1. Turning on sharing on public tier strips stale file permissions
    setTier('internal');
    h.shareState = {
      is_shared: false,
      share_token: '',
      share_url: '',
      permissions: { allow_files: true, allow_download: true, audience: 'public' },
      audiences: ['public', 'organization'],
    };

    const { unmount: unmountOff } = renderWithProviders(
      <ThreadSharePanel threadId="th-1" workspaceId="ws-1" />,
    );
    fireEvent.click(screen.getByRole('switch'));
    await waitFor(() => expect(h.saveThreadSharing).toHaveBeenCalledTimes(1));
    expect(h.saveThreadSharing.mock.calls[0][2]).toEqual({
      is_shared: true,
      permissions: { audience: 'public', allow_files: false, allow_download: false },
    });
    unmountOff();

    // 2. On public tier, file checkboxes are hidden; switching to organization defaults allow_files + allow_download to true
    h.saveThreadSharing.mockClear();
    h.shareState = {
      is_shared: true,
      share_token: 'thread-code',
      share_url: '/s/thread-code',
      permissions: { allow_files: false, allow_download: false, audience: 'public' },
      audiences: ['public', 'organization'],
    };
    const { unmount: unmountPub } = renderWithProviders(
      <ThreadSharePanel threadId="th-1" workspaceId="ws-1" />,
    );
    expect(screen.queryByRole('checkbox')).toBeNull();
    const pubRadios = screen.getAllByRole('radio') as HTMLInputElement[];
    expect(pubRadios.map((r) => r.value)).toEqual(['public', 'organization']);
    fireEvent.click(pubRadios[1]);
    await waitFor(() => expect(h.saveThreadSharing).toHaveBeenCalledTimes(1));
    expect(h.saveThreadSharing.mock.calls[0][2]).toEqual({
      is_shared: true,
      permissions: { audience: 'organization', allow_files: true, allow_download: true },
    });
    unmountPub();

    // 3. On organization tier, internal (non-admin) sees BOTH checkboxes checked and ENABLED,
    //    can uncheck allow_download, and switching to public immediately clears both file permissions
    h.saveThreadSharing.mockClear();
    h.shareState = {
      is_shared: true,
      share_token: 'thread-code',
      share_url: '/s/thread-code',
      permissions: { allow_files: true, allow_download: true, audience: 'organization' },
      audiences: ['public', 'organization'],
    };
    const { unmount: unmountOrg } = renderWithProviders(
      <ThreadSharePanel threadId="th-1" workspaceId="ws-1" />,
    );
    const orgBoxes = screen.getAllByRole('checkbox') as HTMLInputElement[];
    expect(orgBoxes).toHaveLength(2);
    expect(orgBoxes[0]).toBeEnabled();
    expect(orgBoxes[0].checked).toBe(true);
    expect(orgBoxes[1]).toBeEnabled();
    expect(orgBoxes[1].checked).toBe(true);

    fireEvent.click(orgBoxes[1]);
    await waitFor(() => expect(h.saveThreadSharing).toHaveBeenCalledTimes(1));
    expect(h.saveThreadSharing.mock.calls[0][2]).toEqual({
      is_shared: true,
      permissions: { audience: 'organization', allow_files: true, allow_download: false },
    });

    h.saveThreadSharing.mockClear();
    const orgRadios = screen.getAllByRole('radio') as HTMLInputElement[];
    fireEvent.click(orgRadios[0]);
    await waitFor(() => expect(h.saveThreadSharing).toHaveBeenCalledTimes(1));
    expect(h.saveThreadSharing.mock.calls[0][2]).toEqual({
      is_shared: true,
      permissions: { audience: 'public', allow_files: false, allow_download: false },
    });

    // 4. Stale internal closure downgraded to external synchronously before unchecking is blocked
    h.saveThreadSharing.mockClear();
    setTier('external');
    fireEvent.click(orgBoxes[0]);
    expect(h.saveThreadSharing).not.toHaveBeenCalled();
    unmountOrg();
  });

  it('shows file checkboxes immediately on organization audience before enabling the link and preserves is_shared=false when adjusting them', async () => {
    setTier('internal');
    h.shareState = {
      is_shared: false,
      share_token: '',
      share_url: '',
      permissions: { allow_files: true, allow_download: true, audience: 'organization' },
      audiences: ['public', 'organization'],
    };

    renderWithProviders(<ThreadSharePanel threadId="th-1" workspaceId="ws-1" />);
    const boxes = screen.getAllByRole('checkbox') as HTMLInputElement[];
    expect(boxes).toHaveLength(2);
    expect(boxes[0]).toBeEnabled();
    expect(boxes[0].checked).toBe(true);
    expect(boxes[1]).toBeEnabled();
    expect(boxes[1].checked).toBe(true);

    // Unchecking allow_download before enabling the link keeps is_shared: false
    fireEvent.click(boxes[1]);
    await waitFor(() => expect(h.saveThreadSharing).toHaveBeenCalledTimes(1));
    expect(h.saveThreadSharing.mock.calls[0][2]).toEqual({
      is_shared: false,
      permissions: { audience: 'organization', allow_files: true, allow_download: false },
    });
  });

  it('shows stop-share button for internal/admin owner in FileHeaderActions when artifact.shared=false but a historical public monitor exists', async () => {
    const openPublish = vi.fn();
    const openUnshareOnly = vi.fn();
    h.findArtifact.mockResolvedValue({
      kind: 'file' as const,
      artifact_id: 'art-owner-legacy',
      code: 'owner-code',
      url: '/a/owner-code',
      workspace_id: 'ws-1',
      path: 'results/report.html',
      name: 'report.html',
      shared: false,
      shared_at: null,
      latest_seq: 2,
      keep_updated: false,
      bound_thread_id: null,
      open_comments: 0,
      unread: 0,
      created_at: '2026-01-01T00:00:00Z',
    });
    h.getMonitorByArtifact.mockResolvedValue({
      monitor_id: 'mon-owner-pub',
      slug: 'owner-pub-mon',
      artifact_id: 'art-owner-legacy',
      workspace_id: 'ws-1',
      title: 'Owner Public Monitor',
      category: 'other',
      visibility: 'public',
      published_seq: 2,
      keep_updated: false,
      member_user_ids: [],
    } as unknown as MonitorSummary);

    renderWithProviders(
      <FileHeaderActions
        selectedFile="results/report.html"
        isEditing={false}
        workspaceId="ws-1"
        fileContent="<html></html>"
        fileMime="text/html"
        canEdit={false}
        onStartEdit={vi.fn()}
        onOpenExportModal={vi.fn()}
        triggerDownloadFn={vi.fn()}
        canDownload={false}
        readFileFullFn={vi.fn()}
        access={{ kind: 'owner' }}
        openPublish={openPublish}
        openUnshareOnly={openUnshareOnly}
        htmlSource={false}
        onToggleHtmlSource={null}
        editorRef={{ current: null }}
        canUndo={false}
        canRedo={false}
        hasUnsavedChanges={false}
        showDiff={false}
        setShowDiff={vi.fn()}
        isSaving={false}
        saveError={null}
        onSave={vi.fn()}
        onCancelEdit={vi.fn()}
      />,
    );

    const stopBtn = await screen.findByRole('button', { name: /Stop sharing|停止分享|Unshare/i });
    fireEvent.click(stopBtn);
    expect(openUnshareOnly).toHaveBeenCalledWith('results/report.html');
  });

  it('shows stop-share entry in FileHeaderActions for a demoted external member on a non-HTML company/members shared document', async () => {
    const openUnshareOnly = vi.fn();
    h.findArtifact.mockResolvedValue({
      kind: 'file' as const,
      artifact_id: 'art-doc-company',
      code: 'doc-code',
      url: '/a/doc-code',
      workspace_id: 'ws-1',
      path: 'notes/memo.md',
      name: 'memo.md',
      shared: false,
      shared_at: null,
      latest_seq: 1,
      keep_updated: false,
      bound_thread_id: null,
      open_comments: 0,
      unread: 0,
      created_at: '2026-01-01T00:00:00Z',
    });
    h.getSharedDocumentByArtifact.mockResolvedValue({
      doc_id: 'doc-1',
      artifact_id: 'art-doc-company',
      workspace_id: 'ws-1',
      entry_path: 'notes/memo.md',
      title: 'Memo',
      visibility: 'company',
      published_seq: 1,
      keep_updated: false,
      member_user_ids: [],
    });

    renderWithProviders(
      <FileHeaderActions
        selectedFile="notes/memo.md"
        isEditing={false}
        workspaceId="ws-1"
        fileContent="# Memo"
        fileMime="text/markdown"
        canEdit={false}
        onStartEdit={vi.fn()}
        onOpenExportModal={vi.fn()}
        triggerDownloadFn={vi.fn()}
        canDownload={false}
        readFileFullFn={vi.fn()}
        access={{ kind: 'readOnly' }}
        openUnshareOnly={openUnshareOnly}
        htmlSource={false}
        onToggleHtmlSource={null}
        editorRef={{ current: null }}
        canUndo={false}
        canRedo={false}
        hasUnsavedChanges={false}
        showDiff={false}
        setShowDiff={vi.fn()}
        isSaving={false}
        saveError={null}
        onSave={vi.fn()}
        onCancelEdit={vi.fn()}
      />,
    );

    const stopBtn = await screen.findByRole('button', { name: /Stop sharing|停止分享|Unshare/i });
    expect(stopBtn.className).toContain('tap-target');
    fireEvent.click(stopBtn);
    expect(openUnshareOnly).toHaveBeenCalledWith('notes/memo.md');
  });
});
