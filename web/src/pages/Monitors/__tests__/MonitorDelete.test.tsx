import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Route, Routes, useLocation } from 'react-router';
import { ApiError } from '@/api/client';
import { createTestQueryClient, renderWithProviders } from '@/test/utils';
import { LOCAL_USER_ID } from '@/config/localUser';
import { queryKeys } from '@/lib/queryKeys';
import monitorsEn from '@/locales/monitors/en-US.json';
import monitorsZh from '@/locales/monitors/zh-CN.json';
import type { MonitorDetail, MonitorSummary } from '../api';
import { canDeleteMonitor } from '../monitorVisibility';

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
    deleteMonitor: vi.fn<typeof actual.deleteMonitor>(),
  };
});

import { toast } from '@/components/ui/use-toast';
import {
  deleteMonitor,
  getMonitorDetail,
  getPublicMonitorDetail,
  listMonitors,
  listSharedDocuments,
} from '../api';
import Monitors from '../Monitors';
import PublicMonitorPage from '../PublicMonitorPage';

const mockToast = vi.mocked(toast);
const mockListMonitors = vi.mocked(listMonitors);
const mockListSharedDocuments = vi.mocked(listSharedDocuments);
const mockGetMonitorDetail = vi.mocked(getMonitorDetail);
const mockGetPublicMonitorDetail = vi.mocked(getPublicMonitorDetail);
const mockDeleteMonitor = vi.mocked(deleteMonitor);

function makeSummary(overrides: Partial<MonitorSummary> = {}): MonitorSummary {
  return {
    monitor_id: '70000000-0000-4000-8000-000000000001',
    slug: 'portfolio-beta',
    artifact_id: '71000000-0000-4000-8000-000000000001',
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

describe('canDeleteMonitor', () => {
  it('allows workspace monitors when can_manage is true and not in public mode', () => {
    expect(canDeleteMonitor({ source_kind: 'workspace', can_manage: true }, false)).toBe(true);
    expect(canDeleteMonitor({ source_kind: 'workspace', can_manage: true })).toBe(true);
  });

  it('rejects public mode, data_job monitors, and non-manageable monitors', () => {
    expect(canDeleteMonitor({ source_kind: 'workspace', can_manage: true }, true)).toBe(false);
    expect(canDeleteMonitor({ source_kind: 'data_job', can_manage: true }, false)).toBe(false);
    expect(canDeleteMonitor({ source_kind: 'workspace', can_manage: false }, false)).toBe(false);
  });
});

describe('Monitor deletion UI', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockListSharedDocuments.mockResolvedValue([]);
    mockDeleteMonitor.mockResolvedValue(undefined);
  });

  it('shows delete button only for manageable workspace cards on list page', async () => {
    const manageable = makeSummary({
      monitor_id: 'm-1',
      slug: 'manageable-board',
      title: 'Manageable Board',
      source_kind: 'workspace',
      can_manage: true,
    });
    const readOnly = makeSummary({
      monitor_id: 'm-2',
      slug: 'readonly-board',
      title: 'Readonly Board',
      source_kind: 'workspace',
      can_manage: false,
    });
    const dataJob = makeSummary({
      monitor_id: 'm-3',
      slug: 'data-job-board',
      title: 'Data Job Board',
      source_kind: 'data_job',
      can_manage: true,
    });
    mockListMonitors.mockResolvedValue([manageable, readOnly, dataJob]);

    renderWithProviders(
      <Routes>
        <Route path="/monitors" element={<Monitors />} />
      </Routes>,
      { route: '/monitors' },
    );

    const deleteTrigger = await screen.findByRole('button', {
      name: 'Delete monitor “Manageable Board”',
    });
    expect(deleteTrigger).toHaveAttribute('data-testid', 'monitor-card-delete-manageable-board');
    expect(deleteTrigger).toHaveAttribute('title', 'Delete monitor “Manageable Board”');
    expect(deleteTrigger).toHaveClass('monitor-card-remove');
    expect(deleteTrigger.textContent).toBe('');
    expect(screen.queryByTestId('monitor-card-delete-readonly-board')).toBeNull();
    expect(screen.queryByTestId('monitor-card-delete-data-job-board')).toBeNull();
  });

  it('confirms deletion on list page without navigating, disables confirm while pending, calls deleteMonitor, and refreshes list', async () => {
    const user = userEvent.setup();
    const target = makeSummary({
      monitor_id: 'm-1',
      slug: 'portfolio-beta',
      title: 'Portfolio Beta Monitor',
      can_manage: true,
    });
    const remaining = makeSummary({
      monitor_id: 'm-2',
      slug: 'macro-overview',
      title: 'Macro Overview',
      category: 'overview',
      can_manage: false,
    });

    mockListMonitors
      .mockResolvedValueOnce([target, remaining])
      .mockResolvedValue([remaining]);

    let resolveDelete!: () => void;
    mockDeleteMonitor.mockImplementation(
      () => new Promise<void>((resolve) => {
        resolveDelete = resolve;
      }),
    );

    const qc = createTestQueryClient();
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

    const deleteTrigger = await screen.findByTestId('monitor-card-delete-portfolio-beta');
    await user.click(deleteTrigger);

    // Clicking the card delete button must not navigate to the detail route.
    expect(screen.getByTestId('location-probe')).toHaveTextContent('/monitors');

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('Delete monitor')).toBeInTheDocument();
    expect(within(dialog).getByText(/Portfolio Beta Monitor/)).toBeInTheDocument();

    const confirmBtn = within(dialog).getByRole('button', { name: 'Delete' });

    await user.click(confirmBtn);
    await waitFor(() => {
      expect(confirmBtn).toBeDisabled();
      expect(confirmBtn).toHaveTextContent('Deleting…');
    });
    expect(mockDeleteMonitor).toHaveBeenCalledWith('portfolio-beta');

    resolveDelete();

    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull();
    });
    await waitFor(() => {
      expect(screen.queryByTestId('monitor-card-portfolio-beta')).toBeNull();
    });
    expect(screen.getByTestId('monitor-card-macro-overview')).toBeInTheDocument();
    await waitFor(() => {
      expect(mockListMonitors).toHaveBeenCalledTimes(2);
    });
    expect(mockToast).toHaveBeenCalledWith({ description: 'Deleted' });
  });

  it('surfaces backend 403 detail on list delete failure and falls back to generic copy when detail is absent', async () => {
    const user = userEvent.setup();
    const target = makeSummary({
      monitor_id: 'm-1',
      slug: 'portfolio-beta',
      title: 'Portfolio Beta Monitor',
      can_manage: true,
    });
    mockListMonitors.mockResolvedValue([target]);

    const forbiddenErr = new ApiError('Request failed with status code 403', 'ERR_BAD_REQUEST', {
      status: 403,
      statusText: 'Forbidden',
      data: { detail: '无权删除此监控面板' },
      headers: {},
    });
    mockDeleteMonitor.mockRejectedValueOnce(forbiddenErr);

    renderWithProviders(
      <Routes>
        <Route path="/monitors" element={<Monitors />} />
      </Routes>,
      { route: '/monitors' },
    );

    await user.click(await screen.findByTestId('monitor-card-delete-portfolio-beta'));
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: 'Delete' }));

    await waitFor(() => {
      expect(mockToast).toHaveBeenCalledWith({
        description: '无权删除此监控面板',
        variant: 'destructive',
      });
    });

    // Structured detail: { message } on a real ApiError (which copies detail.message onto err.message)
    const structuredErr = new ApiError('Request failed with status code 403', 'ERR_BAD_REQUEST', {
      status: 403,
      statusText: 'Forbidden',
      data: { detail: { code: 'MONITOR_LOCKED', message: '该监控面板当前无法删除' } },
      headers: {},
    });
    mockDeleteMonitor.mockRejectedValueOnce(structuredErr);
    await user.click(screen.getByTestId('monitor-card-delete-portfolio-beta'));
    const dialogStructured = await screen.findByRole('dialog');
    await user.click(within(dialogStructured).getByRole('button', { name: 'Delete' }));

    await waitFor(() => {
      expect(mockToast).toHaveBeenCalledWith({
        description: '该监控面板当前无法删除',
        variant: 'destructive',
      });
    });

    // Third attempt fails without backend detail -> uses generic failure message
    mockDeleteMonitor.mockRejectedValueOnce(new Error('Network Error'));
    await user.click(screen.getByTestId('monitor-card-delete-portfolio-beta'));
    const dialog2 = await screen.findByRole('dialog');
    await user.click(within(dialog2).getByRole('button', { name: 'Delete' }));

    await waitFor(() => {
      expect(mockToast).toHaveBeenCalledWith({
        description: 'Failed to delete monitor. Please try again.',
        variant: 'destructive',
      });
    });
  });

  it('deletes from MonitorViewer topbar and navigates back to /monitors', async () => {
    const user = userEvent.setup();
    const detail = makeDetail({
      slug: 'portfolio-beta',
      title: 'Portfolio Beta Monitor',
      can_manage: true,
    });
    mockGetMonitorDetail.mockResolvedValue(detail);
    mockListMonitors.mockResolvedValue([]);

    const qc = createTestQueryClient();
    const cancelSpy = vi.spyOn(qc, 'cancelQueries');
    const setDataSpy = vi.spyOn(qc, 'setQueryData');

    renderWithProviders(
      <>
        <LocationProbe />
        <Routes>
          <Route path="/monitors" element={<Monitors />} />
          <Route path="/monitors/:slug" element={<Monitors />} />
        </Routes>
      </>,
      { route: '/monitors/portfolio-beta', queryClient: qc },
    );

    const deleteTrigger = await screen.findByRole('button', {
      name: 'Delete monitor “Portfolio Beta Monitor”',
    });
    expect(deleteTrigger).toHaveAttribute('data-testid', 'monitor-delete-trigger');
    expect(deleteTrigger).toHaveAttribute('title', 'Delete monitor “Portfolio Beta Monitor”');
    expect(deleteTrigger).toHaveAttribute('data-variant', 'ghost');
    expect(deleteTrigger.textContent).toBe('');
    await user.click(deleteTrigger);

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('Delete monitor')).toBeInTheDocument();
    const confirmBtn = within(dialog).getByRole('button', { name: 'Delete' });

    await user.click(confirmBtn);

    await waitFor(() => {
      expect(mockDeleteMonitor).toHaveBeenCalledWith('portfolio-beta');
    });
    await waitFor(() => {
      expect(screen.getByTestId('location-probe')).toHaveTextContent('/monitors');
    });
    expect(cancelSpy).toHaveBeenCalledWith({ queryKey: queryKeys.daltonMonitors.list() });
    const cancelOrder = cancelSpy.mock.invocationCallOrder[0];
    const listSetIndex = setDataSpy.mock.calls.findIndex(
      ([key]) => JSON.stringify(key) === JSON.stringify(queryKeys.daltonMonitors.list()),
    );
    expect(listSetIndex).toBeGreaterThanOrEqual(0);
    expect(cancelOrder).toBeLessThan(setDataSpy.mock.invocationCallOrder[listSetIndex]);
    expect(mockToast).toHaveBeenCalledWith({ description: 'Deleted' });
  });

  it('hides delete button on MonitorViewer for data_job, non-manageable, and public mode', async () => {
    // 1. data_job
    mockGetMonitorDetail.mockResolvedValueOnce(
      makeDetail({ slug: 'dj-board', source_kind: 'data_job', can_manage: true }),
    );
    const dataJobView = renderWithProviders(
      <Routes>
        <Route path="/monitors/:slug" element={<Monitors />} />
      </Routes>,
      { route: '/monitors/dj-board' },
    );
    await screen.findByTestId('bridged-frame');
    expect(screen.queryByTestId('monitor-delete-trigger')).toBeNull();
    dataJobView.unmount();

    // 2. can_manage = false
    mockGetMonitorDetail.mockResolvedValueOnce(
      makeDetail({ slug: 'ro-board', source_kind: 'workspace', can_manage: false }),
    );
    const readOnlyView = renderWithProviders(
      <Routes>
        <Route path="/monitors/:slug" element={<Monitors />} />
      </Routes>,
      { route: '/monitors/ro-board' },
    );
    await screen.findByTestId('bridged-frame');
    expect(screen.queryByTestId('monitor-delete-trigger')).toBeNull();
    readOnlyView.unmount();

    // 3. public mode (/m/:slug)
    mockGetPublicMonitorDetail.mockResolvedValueOnce({
      ...makeDetail({ slug: 'pub-board', source_kind: 'workspace', visibility: 'public', can_manage: true }),
      versions: [],
    });
    renderWithProviders(
      <Routes>
        <Route path="/m/:slug" element={<PublicMonitorPage />} />
      </Routes>,
      { route: '/m/pub-board' },
    );
    await screen.findByTestId('bridged-frame');
    expect(screen.queryByTestId('monitor-delete-trigger')).toBeNull();
  });

  it('stays on MonitorViewer and shows backend 403 detail when delete fails', async () => {
    const user = userEvent.setup();
    mockGetMonitorDetail.mockResolvedValue(
      makeDetail({ slug: 'portfolio-beta', title: 'Portfolio Beta Monitor', can_manage: true }),
    );
    mockDeleteMonitor.mockRejectedValueOnce(
      Object.assign(new Error('Forbidden'), {
        response: {
          status: 403,
          data: { detail: '该文档已由分享文档接管，旧监控入口仅保留历史只读记录' },
        },
      }),
    );

    renderWithProviders(
      <>
        <LocationProbe />
        <Routes>
          <Route path="/monitors" element={<Monitors />} />
          <Route path="/monitors/:slug" element={<Monitors />} />
        </Routes>
      </>,
      { route: '/monitors/portfolio-beta' },
    );

    await user.click(await screen.findByTestId('monitor-delete-trigger'));
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: 'Delete' }));

    await waitFor(() => {
      expect(mockToast).toHaveBeenCalledWith({
        description: '该文档已由分享文档接管，旧监控入口仅保留历史只读记录',
        variant: 'destructive',
      });
    });
    expect(screen.getByTestId('location-probe')).toHaveTextContent('/monitors/portfolio-beta');
  });

  it('ships matching zh-CN and en-US delete copy', () => {
    expect(monitorsZh.deleteDialog.deleteAria).toBe('删除监控面板《{{title}}》');
    expect(monitorsZh.deleteDialog.title).toBe('删除监控面板');
    expect(monitorsZh.deleteDialog.message).toBe(
      '删除后列表不再显示《{{title}}》，已有分享链接将失效，工作区里的原文件保留',
    );
    expect(monitorsZh.deleteDialog.confirm).toBe('删除');
    expect(monitorsZh.deleteDialog.confirming).toBe('删除中…');
    expect(monitorsZh.deleteDialog.deletedToast).toBe('已删除');
    expect(Object.keys(monitorsEn.deleteDialog).sort()).toEqual(
      Object.keys(monitorsZh.deleteDialog).sort(),
    );
  });
});
