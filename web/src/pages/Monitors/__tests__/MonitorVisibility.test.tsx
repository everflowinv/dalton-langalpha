import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Route, Routes, useLocation } from 'react-router';
import { createTestQueryClient, renderWithProviders } from '@/test/utils';
import { LOCAL_USER_ID } from '@/config/localUser';
import { queryKeys } from '@/lib/queryKeys';
import type { CallerIdentity, CallerIdentitySnapshot } from '@/hooks/useCallerIdentity';
import type { AccountPolicy, User } from '@/types/api';
import type { MonitorDetail, MonitorSummary } from '../api';

const identityState = vi.hoisted(() => ({
  callerTier: 'internal' as 'external' | 'internal' | 'admin' | 'unknown',
  status: 'ready' as 'loading' | 'ready' | 'error',
  isConfirming: false,
  revalidate: vi.fn(async () => undefined),
}));

function buildIdentitySnapshot(): CallerIdentitySnapshot {
  const ready = identityState.status === 'ready' && identityState.callerTier !== 'unknown';
  const tier = ready ? identityState.callerTier : 'unknown';
  return {
    tier,
    status: identityState.status,
    authMode: ready ? 'local' : null,
    isPlatform: false,
    isKnown: ready,
    isConfirming: identityState.isConfirming,
    isMultiUserAuth: ready,
    isSingleUserOss: false,
    isAdmin: ready && tier === 'admin',
    isInternal: ready && (tier === 'admin' || tier === 'internal'),
    isExternal: ready && tier === 'external',
    canActAsOwner: ready && (tier === 'admin' || tier === 'internal'),
    canPublishPublic: ready && tier === 'admin',
    canInvite: ready && (tier === 'admin' || tier === 'internal'),
    isTeamCredentialsShared: true,
    canManageCredentials: ready && tier === 'admin',
    isPm: ready && tier === 'admin',
    colleagueSharingEnabled: true,
  };
}

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: (): CallerIdentity => ({
    ...buildIdentitySnapshot(),
    getLatestIdentity: () => buildIdentitySnapshot(),
    isConfirmingNow: () => identityState.isConfirming,
    revalidate: identityState.revalidate,
  }),
}));

vi.mock('@/api/user', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/user')>();
  return {
    ...actual,
    getCurrentUser: vi.fn<typeof actual.getCurrentUser>(),
  };
});

vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ theme: 'light', setTheme: () => {} }),
}));

vi.mock('@/components/ui/use-toast', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/components/ui/use-toast')>();
  return { ...actual, toast: vi.fn<typeof actual.toast>() };
});

vi.mock('@/pages/ChatAgent/components/viewers/html/BridgedFrame', () => ({
  BridgedFrame: ({ title }: { title: string }) => (
    <div data-testid="bridged-frame" title={title} />
  ),
}));

vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  // Everflow's usual set: every capability except the opt-in ones.
  const everflowCapabilities = new Set<import('@/hooks/useCapabilities').CapabilityId>(actual.CAPABILITY_IDS.filter((id) => !['transcription', 'problem_reports', 'upstream_research_skills', 'mcp_gateway'].includes(id)));
  return {
    ...actual,
    useCapabilities: () => ({
      profile: 'everflow' as const,
      capabilities: everflowCapabilities,
      hasCapability: (req: Parameters<typeof actual.hasRequiredCapability>[1]) =>
        actual.hasRequiredCapability(everflowCapabilities, req),
      capabilityState: (id: import('@/hooks/useCapabilities').CapabilityId) =>
        (everflowCapabilities.has(id) ? 'on' as const : 'off' as const),
      status: 'ready' as const,
      retry: () => {},
      brandName: 'Everflow',
      fingerprint: null,
      artifactCommentsEnabled: true,
      tickerLogosEnabled: true,
      isLoading: false,
      isLoaded: true,
      isCoreBuild: false,
      isEverflowBuild: true,
    }),
  };
});

vi.mock('../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api')>();
  return {
    ...actual,
    listMonitors: vi.fn<typeof actual.listMonitors>(),
    listSharedDocuments: vi.fn<typeof actual.listSharedDocuments>(async () => []),
    getMonitorDetail: vi.fn<typeof actual.getMonitorDetail>(),
    getPublicMonitorDetail: vi.fn<typeof actual.getPublicMonitorDetail>(),
    listCompanyMembers: vi.fn<typeof actual.listCompanyMembers>(),
    updateMonitor: vi.fn<typeof actual.updateMonitor>(),
  };
});

import { getCurrentUser } from '@/api/user';
import {
  getMonitorDetail,
  getPublicMonitorDetail,
  listCompanyMembers,
  listMonitors,
  listSharedDocuments,
  updateMonitor,
} from '../api';
import Monitors from '../Monitors';
import PublicMonitorPage from '../PublicMonitorPage';

const mockGetCurrentUser = vi.mocked(getCurrentUser);
const mockListMonitors = vi.mocked(listMonitors);
const mockListSharedDocuments = vi.mocked(listSharedDocuments);
const mockGetMonitorDetail = vi.mocked(getMonitorDetail);
const mockGetPublicMonitorDetail = vi.mocked(getPublicMonitorDetail);
const mockListCompanyMembers = vi.mocked(listCompanyMembers);
const mockUpdateMonitor = vi.mocked(updateMonitor);

function makeUserWithPolicy(publicLinks: boolean): User {
  const policy: AccountPolicy = {
    models: { allowed: null },
    own_model_access: { api_keys: true, subscriptions: true },
    public_links: publicLinks,
    trading: true,
    own_machines: true,
    user_connectors: true,
    set_by: publicLinks ? {} : { public_links: 'organization' },
  };
  return {
    user_id: LOCAL_USER_ID,
    email: 'alice@company.com',
    name: 'Alice',
    policy,
  };
}

function makeSummary(overrides: Partial<MonitorSummary> = {}): MonitorSummary {
  return {
    monitor_id: '60000000-0000-4000-8000-000000000001',
    slug: 'portfolio-beta',
    artifact_id: '61000000-0000-4000-8000-000000000001',
    artifact_code: 'code12345678',
    workspace_id: 'ws-1',
    entry_path: 'report.html',
    owner_user_id: LOCAL_USER_ID,
    owner_name: 'Alice',
    owner_email: 'alice@company.com',
    title: 'Portfolio Beta Monitor',
    category: 'portfolio',
    sort_order: 0,
    visibility: 'company',
    member_user_ids: [],
    published_seq: 3,
    keep_updated: true,
    source_kind: 'workspace',
    source_ref: 'ws-1:report.html',
    acl_revision: 1,
    last_publish_error: null,
    last_publish_failed_at: null,
    data_as_of: null,
    created_at: '2026-11-16T10:00:00Z',
    updated_at: '2026-11-16T11:00:00Z',
    can_manage: true,
    ...overrides,
  };
}

function makeDetail(overrides: Partial<MonitorSummary> = {}): MonitorDetail {
  const monitor = makeSummary(overrides);
  return {
    monitor,
    versions: [
      {
        seq: 3,
        entry_path: 'report.html',
        origin: 'owner',
        title: monitor.title,
        label: 'Latest',
        byte_len: 1024,
        published_at: '2026-11-16T11:00:00Z',
      },
    ],
    monitor_grant: 'm1.secret-grant-token',
    frame_base: '/api/v1/dalton/monitors/g/m1.secret-grant-token/',
    data_base: '/api/v1/dalton/monitors/g/m1.secret-grant-token/data',
    expires_in: 43200,
  };
}

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="location-probe">{loc.pathname}</div>;
}

describe('Monitor visibility editing', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    identityState.callerTier = 'internal';
    identityState.status = 'ready';
    identityState.isConfirming = false;
    mockGetCurrentUser.mockResolvedValue({ user: makeUserWithPolicy(true) });
    mockListSharedDocuments.mockResolvedValue([]);
    mockListCompanyMembers.mockResolvedValue([
      { user_id: 'u-bob', email: 'bob@company.com', name: 'Bob', tier: 'internal' },
      { user_id: 'u-carol', email: 'carol@company.com', name: 'Carol', tier: 'admin' },
    ]);
  });

  it('allows an internal owner to change visibility to selected members on MonitorViewer and refreshes display', async () => {
    const user = userEvent.setup();
    const initial = makeDetail({ visibility: 'company', can_manage: true });
    const updated = makeDetail({
      visibility: 'members',
      member_user_ids: ['u-bob'],
      acl_revision: 2,
      can_manage: true,
    });
    mockGetMonitorDetail.mockResolvedValue(initial);
    mockUpdateMonitor.mockResolvedValue(updated);

    renderWithProviders(
      <Routes>
        <Route path="/monitors/:slug" element={<Monitors />} />
      </Routes>,
      { route: '/monitors/portfolio-beta' },
    );

    const trigger = await screen.findByTestId('monitor-visibility-trigger');
    expect(trigger).toHaveTextContent('Company');

    await user.click(trigger);
    const dialog = await screen.findByRole('dialog');

    // Non-admin internal owner sees own / members / company, NOT public
    expect(await within(dialog).findByRole('button', { name: 'Only me' })).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Selected colleagues' })).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: 'Company' })).toBeInTheDocument();
    expect(within(dialog).queryByRole('button', { name: /Anyone/i })).toBeNull();

    // Switch to Selected colleagues and pick Bob
    await user.click(within(dialog).getByRole('button', { name: 'Selected colleagues' }));
    const bobButton = await within(dialog).findByRole('button', { name: /Bob/i });
    const saveButton = within(dialog).getByRole('button', { name: 'Save' });
    expect(saveButton).toBeDisabled();

    await user.click(bobButton);
    expect(saveButton).toBeEnabled();

    mockGetMonitorDetail.mockResolvedValue(updated);
    await user.click(saveButton);

    await waitFor(() => {
      expect(mockUpdateMonitor).toHaveBeenCalledWith('portfolio-beta', {
        visibility: 'members',
        member_user_ids: ['u-bob'],
      });
    });

    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull();
    });
    expect(screen.getByTestId('monitor-visibility-trigger')).toHaveTextContent('Selected colleagues');
  });

  it('fetches monitor detail only once when opening dialog even when acl_revision advances on writeback', async () => {
    const user = userEvent.setup();
    const initial = makeDetail({ visibility: 'company', acl_revision: 1, can_manage: true });
    const newerFromServer = makeDetail({
      visibility: 'members',
      member_user_ids: ['u-bob'],
      acl_revision: 5,
      can_manage: true,
    });
    mockGetMonitorDetail.mockResolvedValueOnce(initial).mockResolvedValue(newerFromServer);

    renderWithProviders(
      <Routes>
        <Route path="/monitors/:slug" element={<Monitors />} />
      </Routes>,
      { route: '/monitors/portfolio-beta' },
    );

    const trigger = await screen.findByTestId('monitor-visibility-trigger');
    expect(trigger).toHaveTextContent('Company');
    mockGetMonitorDetail.mockClear();

    await user.click(trigger);
    const dialog = await screen.findByRole('dialog');
    const bobBtn = await within(dialog).findByRole('button', { name: /Bob/i });
    expect(bobBtn).toHaveAttribute('aria-pressed', 'true');

    // Even after MonitorViewer receives acl_revision=5 via cache writeback, dialog must not remount or refetch
    expect(screen.getByTestId('monitor-visibility-trigger')).toHaveTextContent('Selected colleagues');
    expect(mockGetMonitorDetail).toHaveBeenCalledTimes(1);
  });

  it('fetches latest monitor detail on open instead of using stale list snapshot, and invalidates artifact/share-link caches on save', async () => {
    const user = userEvent.setup();
    const qc = createTestQueryClient();
    const invalidateSpy = vi.spyOn(qc, 'invalidateQueries');

    // List snapshot is stale (says company, no members)
    const staleListItem = makeSummary({
      slug: 'portfolio-beta',
      visibility: 'company',
      member_user_ids: [],
      can_manage: true,
    });
    // Fresh detail from server actually has visibility=members with Bob selected
    const freshDetail = makeDetail({
      slug: 'portfolio-beta',
      visibility: 'members',
      member_user_ids: ['u-bob'],
      acl_revision: 3,
      can_manage: true,
    });
    const savedDetail = makeDetail({
      slug: 'portfolio-beta',
      visibility: 'members',
      member_user_ids: ['u-bob', 'u-carol'],
      acl_revision: 4,
      can_manage: true,
    });

    mockListMonitors.mockResolvedValue([staleListItem]);
    mockGetMonitorDetail.mockResolvedValue(freshDetail);
    mockUpdateMonitor.mockResolvedValue(savedDetail);

    renderWithProviders(
      <>
        <LocationProbe />
        <Routes>
          <Route path="/monitors" element={<Monitors />} />
          <Route path="/monitors/:slug" element={<Monitors />} />
        </Routes>
      </>,
      { route: '/monitors', queryClient: qc },
    );

    const cardTrigger = await screen.findByTestId('monitor-card-visibility-portfolio-beta');
    expect(cardTrigger).toHaveTextContent('Company');

    await user.click(cardTrigger);
    expect(screen.getByTestId('location-probe')).toHaveTextContent('/monitors');

    const dialog = await screen.findByRole('dialog');
    // Fresh detail loaded: Selected colleagues is active and Bob is already selected
    const bobBtn = await within(dialog).findByRole('button', { name: /Bob/i });
    expect(bobBtn).toHaveAttribute('aria-pressed', 'true');
    expect(mockGetMonitorDetail).toHaveBeenCalledTimes(1);
    expect(mockGetMonitorDetail).toHaveBeenCalledWith('portfolio-beta');

    // Add Carol and save
    const carolBtn = within(dialog).getByRole('button', { name: /Carol/i });
    await user.click(carolBtn);

    mockListMonitors.mockResolvedValue([savedDetail.monitor]);
    await user.click(within(dialog).getByRole('button', { name: 'Save' }));

    await waitFor(() => {
      expect(mockUpdateMonitor).toHaveBeenCalledWith('portfolio-beta', {
        visibility: 'members',
        member_user_ids: ['u-bob', 'u-carol'],
      });
    });

    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull();
    });
    expect(screen.getByTestId('monitor-card-visibility-portfolio-beta')).toHaveTextContent('Selected colleagues');

    const invalidatedKeys = invalidateSpy.mock.calls.map(([arg]) => arg?.queryKey);
    expect(invalidatedKeys).toContainEqual(queryKeys.daltonMonitors.all);
    expect(invalidatedKeys).toContainEqual(queryKeys.artifacts.detail(staleListItem.artifact_id!));
    expect(invalidatedKeys).toContainEqual(queryKeys.artifacts.pathsIn('ws-1'));
    expect(invalidatedKeys).toContainEqual(queryKeys.shareLinks.byWorkspace('ws-1'));
  });

  it('shows read-only visibility badge for non-owners and non-owner admins on viewer and list', async () => {
    identityState.callerTier = 'admin';
    const otherOwnersPublicMonitor = makeSummary({
      slug: 'other-public-dashboard',
      title: 'Other Public Dashboard',
      owner_user_id: 'u-other-owner',
      visibility: 'public',
      can_manage: true,
    });
    mockGetMonitorDetail.mockResolvedValue(makeDetail(otherOwnersPublicMonitor));
    mockListMonitors.mockResolvedValue([otherOwnersPublicMonitor]);

    const viewer = renderWithProviders(
      <Routes>
        <Route path="/monitors/:slug" element={<Monitors />} />
      </Routes>,
      { route: '/monitors/other-public-dashboard' },
    );

    await screen.findByTestId('bridged-frame');
    expect(screen.getByText(/Anyone/i)).toBeInTheDocument();
    expect(screen.queryByTestId('monitor-visibility-trigger')).toBeNull();
    viewer.unmount();

    renderWithProviders(
      <Routes>
        <Route path="/monitors" element={<Monitors />} />
      </Routes>,
      { route: '/monitors' },
    );

    expect(await screen.findByText('Other Public Dashboard')).toBeInTheDocument();
    expect(screen.getByText(/Anyone/i)).toBeInTheDocument();
    expect(screen.queryByTestId('monitor-card-visibility-other-public-dashboard')).toBeNull();
  });

  it('restricts external members to Only me and does not fetch company members', async () => {
    const user = userEvent.setup();
    identityState.callerTier = 'external';
    const initial = makeDetail({ visibility: 'company', can_manage: true });
    const downgraded = makeDetail({ visibility: 'own', acl_revision: 2, can_manage: true });
    mockGetMonitorDetail.mockResolvedValue(initial);
    mockUpdateMonitor.mockResolvedValue(downgraded);

    renderWithProviders(
      <Routes>
        <Route path="/monitors/:slug" element={<Monitors />} />
      </Routes>,
      { route: '/monitors/portfolio-beta' },
    );

    await user.click(await screen.findByTestId('monitor-visibility-trigger'));
    const dialog = await screen.findByRole('dialog');

    expect(await within(dialog).findByRole('button', { name: 'Only me' })).toBeInTheDocument();
    expect(within(dialog).queryByRole('button', { name: 'Selected colleagues' })).toBeNull();
    expect(within(dialog).queryByRole('button', { name: 'Company' })).toBeNull();
    expect(within(dialog).queryByRole('button', { name: /Anyone/i })).toBeNull();
    expect(mockListCompanyMembers).not.toHaveBeenCalled();

    // External owner with historical non-own monitor can save downgrade to own
    mockGetMonitorDetail.mockResolvedValue(downgraded);
    await user.click(within(dialog).getByRole('button', { name: 'Save' }));

    await waitFor(() => {
      expect(mockUpdateMonitor).toHaveBeenCalledWith('portfolio-beta', {
        visibility: 'own',
        member_user_ids: [],
      });
    });
  });

  it('hides public link option for admin when account request fails, omits policy, or org policy disables public links, and allows it with confirmation when enabled', async () => {
    const user = userEvent.setup();
    identityState.callerTier = 'admin';
    const initial = makeDetail({ visibility: 'company', can_manage: true });
    const published = makeDetail({ visibility: 'public', acl_revision: 2, can_manage: true });
    mockGetMonitorDetail.mockResolvedValue(initial);
    mockUpdateMonitor.mockResolvedValue(published);

    // 1. Account policy fetch fails -> wait for query to enter error state, public link option must stay hidden
    mockGetCurrentUser.mockRejectedValue(new Error('Account service unavailable'));
    const failedQc = createTestQueryClient();
    const failedAccountView = renderWithProviders(
      <Routes>
        <Route path="/monitors/:slug" element={<Monitors />} />
      </Routes>,
      { route: '/monitors/portfolio-beta', queryClient: failedQc },
    );

    await user.click(await screen.findByTestId('monitor-visibility-trigger'));
    const failedDialog = await screen.findByRole('dialog');
    expect(await within(failedDialog).findByRole('button', { name: 'Company' })).toBeInTheDocument();
    await waitFor(() => {
      expect(failedQc.getQueryState(queryKeys.user.me())?.status).toBe('error');
    });
    expect(within(failedDialog).queryByRole('button', { name: /Anyone/i })).toBeNull();
    failedAccountView.unmount();

    // 2. Account response succeeds without policy -> public link option must stay hidden
    mockGetCurrentUser.mockResolvedValue({
      user: {
        user_id: LOCAL_USER_ID,
        email: 'alice@company.com',
        name: 'Alice',
      },
    });
    const noPolicyQc = createTestQueryClient();
    const noPolicyView = renderWithProviders(
      <Routes>
        <Route path="/monitors/:slug" element={<Monitors />} />
      </Routes>,
      { route: '/monitors/portfolio-beta', queryClient: noPolicyQc },
    );

    await user.click(await screen.findByTestId('monitor-visibility-trigger'));
    const noPolicyDialog = await screen.findByRole('dialog');
    expect(await within(noPolicyDialog).findByRole('button', { name: 'Company' })).toBeInTheDocument();
    await waitFor(() => {
      expect(noPolicyQc.getQueryState(queryKeys.user.me())?.status).toBe('success');
    });
    expect(within(noPolicyDialog).queryByRole('button', { name: /Anyone/i })).toBeNull();
    noPolicyView.unmount();

    // 3. Org policy explicitly disables public_links -> public link option is hidden
    mockGetCurrentUser.mockResolvedValue({ user: makeUserWithPolicy(false) });
    const blockedQc = createTestQueryClient();
    const blockedView = renderWithProviders(
      <Routes>
        <Route path="/monitors/:slug" element={<Monitors />} />
      </Routes>,
      { route: '/monitors/portfolio-beta', queryClient: blockedQc },
    );

    await user.click(await screen.findByTestId('monitor-visibility-trigger'));
    const blockedDialog = await screen.findByRole('dialog');
    expect(await within(blockedDialog).findByRole('button', { name: 'Company' })).toBeInTheDocument();
    await waitFor(() => {
      expect(blockedQc.getQueryState(queryKeys.user.me())?.status).toBe('success');
    });
    expect(within(blockedDialog).queryByRole('button', { name: /Anyone/i })).toBeNull();
    blockedView.unmount();

    // 4. When org policy allows public links, admin sees public option and confirms before saving
    mockGetCurrentUser.mockResolvedValue({ user: makeUserWithPolicy(true) });
    renderWithProviders(
      <Routes>
        <Route path="/monitors/:slug" element={<Monitors />} />
      </Routes>,
      { route: '/monitors/portfolio-beta' },
    );

    await user.click(await screen.findByTestId('monitor-visibility-trigger'));
    const dialog = await screen.findByRole('dialog');

    const publicBtn = await within(dialog).findByRole('button', { name: /Anyone/i });
    await user.click(publicBtn);
    await user.click(within(dialog).getByRole('button', { name: 'Save' }));

    expect(mockUpdateMonitor).not.toHaveBeenCalled();
    const confirmBtn = await screen.findByRole('button', { name: 'Publish publicly' });
    mockGetMonitorDetail.mockResolvedValue(published);
    await user.click(confirmBtn);

    await waitFor(() => {
      expect(mockUpdateMonitor).toHaveBeenCalledWith('portfolio-beta', {
        visibility: 'public',
        member_user_ids: [],
      });
    });
    await waitFor(() => {
      expect(screen.getByTestId('monitor-visibility-trigger')).toHaveTextContent(/Anyone/i);
    });
  });

  it('always displays data_job monitors as read-only with a data-job note on viewer, list, and public viewer', async () => {
    identityState.callerTier = 'admin';
    const dataJobSummary = makeSummary({
      slug: 'us-market',
      title: 'US Market',
      source_kind: 'data_job',
      source_ref: 'sentiment-dashboard-refresh',
      owner_user_id: 'system:dalton-company',
      visibility: 'company',
      can_manage: true,
    });
    mockGetMonitorDetail.mockResolvedValue(makeDetail(dataJobSummary));
    mockListMonitors.mockResolvedValue([dataJobSummary]);

    const viewer = renderWithProviders(
      <Routes>
        <Route path="/monitors/:slug" element={<Monitors />} />
      </Routes>,
      { route: '/monitors/us-market' },
    );

    await screen.findByTestId('bridged-frame');
    expect(screen.getByText('Company')).toBeInTheDocument();
    expect(screen.queryByTestId('monitor-visibility-trigger')).toBeNull();
    expect(screen.getByTestId('monitor-data-job-visibility-note')).toHaveTextContent(
      'Visibility is set by the data job',
    );
    viewer.unmount();

    const listView = renderWithProviders(
      <Routes>
        <Route path="/monitors" element={<Monitors />} />
      </Routes>,
      { route: '/monitors' },
    );

    expect(await screen.findByText('US Market')).toBeInTheDocument();
    expect(screen.queryByTestId('monitor-card-visibility-us-market')).toBeNull();
    expect(screen.getByText('Visibility is set by the data job')).toBeInTheDocument();
    listView.unmount();

    // Public viewer (/m/:slug) also shows the data-job note beside the read-only badge
    const publicDataJob = makeSummary({
      slug: 'us-market',
      title: 'US Market',
      source_kind: 'data_job',
      visibility: 'public',
      can_manage: false,
    });
    delete publicDataJob.workspace_id;
    delete publicDataJob.artifact_id;
    delete publicDataJob.owner_user_id;
    delete publicDataJob.entry_path;
    mockGetPublicMonitorDetail.mockResolvedValue({
      monitor: publicDataJob,
      versions: [],
      monitor_grant: '',
      frame_base: '/api/v1/dalton/monitors/public/us-market/',
      data_base: '/api/v1/dalton/monitors/public/us-market/data',
      expires_in: 0,
    });

    renderWithProviders(
      <Routes>
        <Route path="/m/:slug" element={<PublicMonitorPage />} />
      </Routes>,
      { route: '/m/us-market' },
    );

    await screen.findByTestId('bridged-frame');
    expect(screen.getByText(/Anyone/i)).toBeInTheDocument();
    expect(screen.queryByTestId('monitor-visibility-trigger')).toBeNull();
    expect(screen.getByTestId('monitor-data-job-visibility-note')).toHaveTextContent(
      'Visibility is set by the data job',
    );
  });

  it('navigates when clicking publisher, updated time, or card padding and keeps focus ring on the stretched link', async () => {
    const user = userEvent.setup();
    const summary = makeSummary({
      slug: 'portfolio-beta',
      title: 'Portfolio Beta Monitor',
      owner_name: 'Alice',
      visibility: 'company',
      can_manage: true,
    });
    mockListMonitors.mockResolvedValue([summary]);
    mockGetMonitorDetail.mockResolvedValue(makeDetail(summary));

    const renderList = () =>
      renderWithProviders(
        <>
          <LocationProbe />
          <Routes>
            <Route path="/monitors" element={<Monitors />} />
            <Route path="/monitors/:slug" element={<Monitors />} />
          </Routes>
        </>,
        { route: '/monitors' },
      );

    // 1. Verify stretched link has no line-clamp clipping and has card focus ring classes; clicking publisher navigates
    const first = renderList();
    const link = await screen.findByRole('link', { name: 'Portfolio Beta Monitor' });
    expect(link.className).not.toContain('line-clamp');
    expect(link.className).not.toContain('overflow-hidden');
    expect(link.className).toContain('after:inset-0');
    expect(link.className).toContain('focus-visible:after:ring-2');

    await user.click(screen.getByText(/Published by Alice/i));
    await waitFor(() => {
      expect(screen.getByTestId('location-probe')).toHaveTextContent('/monitors/portfolio-beta');
    });
    first.unmount();

    // 2. Clicking updated time navigates
    const second = renderList();
    await user.click(await screen.findByText(/Page updated:/i));
    await waitFor(() => {
      expect(screen.getByTestId('location-probe')).toHaveTextContent('/monitors/portfolio-beta');
    });
    second.unmount();

    // 3. Clicking card outer padding navigates
    const third = renderList();
    await user.click(await screen.findByTestId('monitor-card-portfolio-beta'));
    await waitFor(() => {
      expect(screen.getByTestId('location-probe')).toHaveTextContent('/monitors/portfolio-beta');
    });
    third.unmount();
  });
});
