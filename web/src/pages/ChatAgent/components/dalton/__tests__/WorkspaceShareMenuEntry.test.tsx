import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import '@testing-library/jest-dom';
import { QueryClient } from '@tanstack/react-query';
import { renderWithProviders } from '@/test/utils';
import { queryKeys } from '@/lib/queryKeys';
import type { CallerIdentity, CallerIdentitySnapshot } from '@/hooks/useCallerIdentity';
import type {
  WorkspaceSettingsResponse,
  WorkspaceSharingResponse,
} from '../../../utils/api/workspaces';

const WS_OWN = '11111111-1111-4111-8111-111111111111';
const WS_HOME = '99999999-9999-4999-8999-999999999999';
const WS_COLLEAGUE = '22222222-2222-4222-8222-222222222222';

const h = vi.hoisted(() => ({
  isMobile: false,
  identity: {
    tier: 'internal',
    status: 'ready',
    authMode: 'local',
    isPlatform: false,
    isKnown: true,
    isConfirming: false,
    isMultiUserAuth: true,
    isSingleUserOss: false,
    isAdmin: false,
    isInternal: true,
    isExternal: false,
    canActAsOwner: true,
    canPublishPublic: false,
    canInvite: false,
    isTeamCredentialsShared: true,
    canManageCredentials: false,
    isPm: false,
    colleagueSharingEnabled: true,
  } as CallerIdentitySnapshot,
  revalidate: vi.fn(async () => undefined),
  fetchWorkspaceSharing: vi.fn<(wsId: string) => Promise<WorkspaceSharingResponse>>(),
  updateWorkspaceSharing: vi.fn<
    (
      wsId: string,
      payload: { cos_access?: 'rw' | 'ro' | 'hidden'; web_access: 'rw' | 'ro' | 'hidden' },
    ) => Promise<WorkspaceSharingResponse>
  >(),
  fetchWorkspaceSettings: vi.fn<(wsId: string) => Promise<WorkspaceSettingsResponse>>(),
  updateWorkspaceSettings: vi.fn<
    (
      wsId: string,
      payload: { team_memory_enabled: boolean },
    ) => Promise<WorkspaceSettingsResponse>
  >(),
}));

vi.mock('@/hooks/useIsMobile', () => ({
  useIsMobile: () => h.isMobile,
}));

vi.mock('@/hooks/useUser', () => ({
  useUser: () => ({ user: { user_id: 'u-own' } }),
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: (): CallerIdentity => ({
    ...h.identity,
    getLatestIdentity: () => ({ ...h.identity }),
    isConfirmingNow: () => h.identity.isConfirming,
    revalidate: h.revalidate,
  }),
}));

vi.mock('../../../utils/api/workspaces', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../utils/api/workspaces')>();
  return {
    ...actual,
    fetchWorkspaceSharing: (wsId: string) => h.fetchWorkspaceSharing(wsId),
    updateWorkspaceSharing: (
      wsId: string,
      payload: { cos_access?: 'rw' | 'ro' | 'hidden'; web_access: 'rw' | 'ro' | 'hidden' },
    ) => h.updateWorkspaceSharing(wsId, payload),
    fetchWorkspaceSettings: (wsId: string) => h.fetchWorkspaceSettings(wsId),
    updateWorkspaceSettings: (
      wsId: string,
      payload: { team_memory_enabled: boolean },
    ) => h.updateWorkspaceSettings(wsId, payload),
  };
});

vi.mock('../../../hooks/useNavTreeProps', () => ({
  useNavTreeProps: () => ({
    workspaces: [{ workspace_id: WS_OWN, name: 'NVDA Research', is_home: false, user_id: 'u-own' }],
    workspaceThreads: {},
    currentWorkspaceId: WS_OWN,
    currentThreadId: 'th-1',
    expandWorkspace: vi.fn(),
    onSelectAgent: vi.fn(),
    onNavigateThread: vi.fn(),
    onNewThread: vi.fn(),
  }),
}));

vi.mock('../CoverageTreeSection', () => ({
  CoverageTreeSection: () => null,
}));

vi.mock('../TeamSharing', () => ({
  TeamWorkspacesSection: () => null,
}));

import NavigationPanel from '../../NavigationPanel';
import { MobileNavDrawer } from '../../chatView/MobileNavDrawer';
import { loadNavTreeKit } from '../../navTreeKit';
import { WorkspaceCard } from '../../workspaceGallery/WorkspaceCard';

const OWN_SHARING: WorkspaceSharingResponse = {
  workspace_id: WS_OWN,
  cos_access: 'ro',
  web_access: 'hidden',
  is_home: false,
  can_edit: true,
  owner_external: false,
  colleague_dispatch_enabled: false,
  updated_by: 'u-own',
  updated_at: '2026-12-03T00:00:00Z',
};

const OWN_SETTINGS: WorkspaceSettingsResponse = {
  workspace_id: WS_OWN,
  team_memory_enabled: false,
  is_home: false,
  can_edit: true,
  owner_external: false,
  updated_by: null,
  updated_at: null,
};

function setInternalIdentity() {
  h.identity = {
    ...h.identity,
    tier: 'internal',
    status: 'ready',
    isConfirming: false,
    isAdmin: false,
    isInternal: true,
    isExternal: false,
    canActAsOwner: true,
  };
}

function setExternalIdentity() {
  h.identity = {
    ...h.identity,
    tier: 'external',
    status: 'ready',
    isConfirming: false,
    isAdmin: false,
    isInternal: false,
    isExternal: true,
    canActAsOwner: false,
  };
}

function renderSidebarPanel(
  capabilities: string[],
  workspaces = [{ workspace_id: WS_OWN, name: 'NVDA Research', is_home: false, user_id: 'u-own' }],
) {
  // Keep seeded capabilities in cache until the dropdown menu mounts useCapabilities() on click.
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: Infinity },
      mutations: { retry: false },
    },
  });
  queryClient.setQueryData(queryKeys.dalton.capabilities(), {
    profile: capabilities.length > 0 ? 'everflow' : 'core',
    capabilities,
    ticker_logos: false,
  });
  return renderWithProviders(
    <NavigationPanel
      workspaces={workspaces}
      workspaceThreads={{}}
      currentWorkspaceId={WS_OWN}
      currentThreadId={null}
      expandWorkspace={vi.fn()}
      onSelectAgent={vi.fn()}
      onNavigateThread={vi.fn()}
    />,
    { queryClient },
  );
}

beforeAll(() => loadNavTreeKit());

beforeEach(() => {
  vi.clearAllMocks();
  h.isMobile = false;
  setInternalIdentity();
  h.fetchWorkspaceSharing.mockResolvedValue(OWN_SHARING);
  h.fetchWorkspaceSettings.mockResolvedValue(OWN_SETTINGS);
  h.updateWorkspaceSharing.mockResolvedValue({ ...OWN_SHARING, web_access: 'ro' });
  h.updateWorkspaceSettings.mockResolvedValue({ ...OWN_SETTINGS, team_memory_enabled: true });
});

describe('Sidebar workspace options menu — workspace sharing entry', () => {
  it('shows workspace sharing item in the three-dot menu and opens WorkspaceSharingModal when clicked', async () => {
    const user = userEvent.setup();
    renderSidebarPanel(['colleague_sharing', 'conversation_archive']);

    const optionsBtn = screen.getByRole('button', { name: /options|选项/i });
    await user.click(optionsBtn);

    const shareItem = await screen.findByTestId('workspace-menu-sharing');
    expect(shareItem).toBeInTheDocument();
    expect(shareItem).toHaveTextContent(/workspace sharing|工作区分享/i);
    await user.click(shareItem);

    const modal = await screen.findByTestId('workspace-sharing-modal');
    expect(modal).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: /sharing settings|共享设置/i })).toBeInTheDocument();
    expect(screen.queryByTestId('workspace-sharing-button')).toBeNull();
    expect(await screen.findByTestId('sharing-web-fieldset')).toBeInTheDocument();

    await user.click(screen.getByTestId('sharing-cancel-btn'));
    await waitFor(() => {
      expect(screen.queryByTestId('workspace-sharing-modal')).toBeNull();
    });
  });

  it('works in mobile sidebar layout (MobileNavDrawer uses NavigationPanel)', async () => {
    h.isMobile = true;
    const user = userEvent.setup();
    renderSidebarPanel(['colleague_sharing']);

    const optionsBtn = screen.getByRole('button', { name: /options|选项/i });
    await user.click(optionsBtn);

    const shareItem = await screen.findByTestId('workspace-menu-sharing');
    await user.click(shareItem);

    expect(await screen.findByTestId('workspace-sharing-modal')).toBeInTheDocument();
    expect(await screen.findByTestId('sharing-web-fieldset')).toBeInTheDocument();
  });

  it('hides workspace sharing item when both colleague_sharing and conversation_archive capabilities are off', async () => {
    const user = userEvent.setup();
    renderSidebarPanel([]);

    const optionsBtn = screen.getByRole('button', { name: /options|选项/i });
    await user.click(optionsBtn);

    expect(await screen.findByText(/duplicate|复制/i)).toBeInTheDocument();
    expect(screen.queryByTestId('workspace-menu-sharing')).toBeNull();
    expect(h.fetchWorkspaceSharing).not.toHaveBeenCalled();
    expect(h.fetchWorkspaceSettings).not.toHaveBeenCalled();
  });

  it('shows item for internal user when only conversation_archive is on, and hides it for external user', async () => {
    const user = userEvent.setup();
    const internalView = renderSidebarPanel(['conversation_archive']);

    await user.click(screen.getByRole('button', { name: /options|选项/i }));
    const shareItem = await screen.findByTestId('workspace-menu-sharing');
    await user.click(shareItem);

    expect(await screen.findByTestId('workspace-team-memory-section')).toBeInTheDocument();
    expect(h.fetchWorkspaceSharing).not.toHaveBeenCalled();
    internalView.unmount();

    setExternalIdentity();
    renderSidebarPanel(['conversation_archive']);
    await user.click(screen.getByRole('button', { name: /options|选项/i }));
    expect(await screen.findByText(/duplicate|复制/i)).toBeInTheDocument();
    expect(screen.queryByTestId('workspace-menu-sharing')).toBeNull();
  });

  it('allows external member to open workspace sharing on own workspace when colleague_sharing is on (web_access only)', async () => {
    setExternalIdentity();
    h.fetchWorkspaceSharing.mockResolvedValue({
      ...OWN_SHARING,
      owner_external: true,
      can_edit_cos_access: false,
      can_edit_web_access: true,
    });
    const user = userEvent.setup();
    renderSidebarPanel(['colleague_sharing', 'conversation_archive']);

    await user.click(screen.getByRole('button', { name: /options|选项/i }));
    const shareItem = await screen.findByTestId('workspace-menu-sharing');
    await user.click(shareItem);

    expect(await screen.findByTestId('sharing-web-fieldset')).toBeInTheDocument();
    expect(screen.queryByTestId('sharing-cos-fieldset')).toBeNull();
    expect(screen.queryByTestId('workspace-team-memory-section')).toBeNull();
  });

  it('does not render options menu on Home or colleague workspaces', () => {
    renderSidebarPanel(['colleague_sharing'], [
      { workspace_id: WS_HOME, name: 'Home', is_home: true, user_id: 'u-own' },
      { workspace_id: WS_COLLEAGUE, name: 'Colleague WS', is_home: false, user_id: 'u-other' },
    ]);

    expect(screen.queryByRole('button', { name: /options|选项/i })).toBeNull();
  });

  it('closes MobileNavDrawer and unmounts an open WorkspaceSharingModal when the chat view loses active state', async () => {
    h.isMobile = true;
    const user = userEvent.setup();
    const onMinimize = vi.fn();
    const agents = { agents: [], activeAgentId: null, onSelectAgent: vi.fn() };
    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false, gcTime: Infinity },
        mutations: { retry: false },
      },
    });
    queryClient.setQueryData(queryKeys.dalton.capabilities(), {
      profile: 'everflow',
      capabilities: ['colleague_sharing', 'conversation_archive'],
      ticker_logos: false,
    });

    const view = renderWithProviders(
      <MobileNavDrawer
        visible
        onMinimize={onMinimize}
        isActive
        workspaceId={WS_OWN}
        threadId="th-1"
        agents={agents}
        workspaceName="NVDA Research"
      />,
      { queryClient },
    );

    const optionsBtn = view.container.querySelector<HTMLButtonElement>(
      `[data-ws-id="${WS_OWN}"] button[data-nav-key="options"]`,
    );
    expect(optionsBtn).not.toBeNull();
    await user.click(optionsBtn!);
    const shareItem = await screen.findByTestId('workspace-menu-sharing');
    await user.click(shareItem);

    expect(await screen.findByTestId('workspace-sharing-modal')).toBeInTheDocument();
    expect(onMinimize).not.toHaveBeenCalled();

    // Simulate leaving the thread (e.g. browser Back) while cached ChatView stays mounted with isActive=false
    view.rerender(
      <MobileNavDrawer
        visible
        onMinimize={onMinimize}
        isActive={false}
        workspaceId={WS_OWN}
        threadId="th-1"
        agents={agents}
        workspaceName="NVDA Research"
      />,
    );

    expect(onMinimize).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId('workspace-sharing-modal')).toBeNull();
    expect(
      view.container.querySelector(`[data-ws-id="${WS_OWN}"] button[data-nav-key="options"]`),
    ).toBeNull();
  });
});

describe('Gallery workspace card menu — workspace sharing entry', () => {
  function renderCard(
    capabilities: string[],
    workspace = { workspace_id: WS_OWN, name: 'NVDA Research', is_home: false, user_id: 'u-own' },
  ) {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: Infinity }, mutations: { retry: false } },
    });
    queryClient.setQueryData(queryKeys.dalton.capabilities(), {
      profile: capabilities.length > 0 ? 'everflow' : 'core',
      capabilities,
      ticker_logos: false,
    });
    const onShare = vi.fn();
    renderWithProviders(
      <WorkspaceCard
        workspace={workspace}
        now={Date.now()}
        onSelect={vi.fn()}
        onTogglePin={vi.fn()}
        onRenameStart={vi.fn()}
        onDuplicate={vi.fn()}
        onShare={onShare}
        onDelete={vi.fn()}
      />,
      { queryClient },
    );
    return onShare;
  }

  it('offers sharing settings from the card menu and hands the workspace to onShare', async () => {
    const user = userEvent.setup();
    const onShare = renderCard(['colleague_sharing']);

    await user.click(screen.getByTestId('workspace-card-menu'));
    await user.click(await screen.findByTestId('workspace-menu-sharing'));

    expect(onShare).toHaveBeenCalledWith(expect.objectContaining({ workspace_id: WS_OWN }));
  });

  it('hides the entry when the sharing capabilities are off', async () => {
    const user = userEvent.setup();
    renderCard([]);

    await user.click(screen.getByTestId('workspace-card-menu'));
    expect(await screen.findByText(/duplicate|复制/i)).toBeInTheDocument();
    expect(screen.queryByTestId('workspace-menu-sharing')).toBeNull();
  });

  it('hides the entry for an external member when only conversation_archive is on', async () => {
    setExternalIdentity();
    const user = userEvent.setup();
    renderCard(['conversation_archive']);

    await user.click(screen.getByTestId('workspace-card-menu'));
    expect(await screen.findByText(/duplicate|复制/i)).toBeInTheDocument();
    expect(screen.queryByTestId('workspace-menu-sharing')).toBeNull();
  });

  it('hides the entry on a Home card', async () => {
    const user = userEvent.setup();
    renderCard(['colleague_sharing', 'conversation_archive'], {
      workspace_id: WS_HOME,
      name: 'Home',
      is_home: true,
      user_id: 'u-own',
    });

    await user.click(screen.getByTestId('workspace-card-menu'));
    expect(await screen.findByText(/duplicate|复制/i)).toBeInTheDocument();
    expect(screen.queryByTestId('workspace-menu-sharing')).toBeNull();
  });
});
