import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useQuery } from '@tanstack/react-query';
import { fireEvent, screen, waitFor } from '@testing-library/react';
import { queryKeys } from '@/lib/queryKeys';
import { renderWithProviders } from '@/test/utils';
import type { CapabilityId } from '@/hooks/useCapabilities';

let mockCapabilities: ReadonlySet<CapabilityId> = new Set<CapabilityId>();
let mockIsInternal = true;
let mockUser: { timezone?: string | null } | null = { timezone: 'Asia/Shanghai' };
let mockUserError = false;

vi.mock('@/hooks/useUser', () => ({
  useUser: () => ({
    user: mockUserError ? null : mockUser,
    isLoading: false,
    isError: mockUserError,
    refetch: vi.fn(),
  }),
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => ({ isInternal: mockIsInternal }),
}));

vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  return {
    ...actual,
    useCapabilities: () => ({
      profile: mockCapabilities.has('colleague_sharing') ? ('everflow' as const) : ('core' as const),
      capabilities: mockCapabilities,
      hasCapability: (req: Parameters<typeof actual.hasRequiredCapability>[1]) =>
        actual.hasRequiredCapability(mockCapabilities, req),
      brandName: 'Dalton',
      fingerprint: 'fp',
      tickerLogosEnabled: false,
      isLoading: false,
      isLoaded: true,
      isCoreBuild: !mockCapabilities.has('colleague_sharing'),
      isEverflowBuild: mockCapabilities.has('colleague_sharing'),
    }),
  };
});

vi.mock('../DaltonCoverageCard', () => ({
  DaltonCoverageCard: () => <div data-testid="mock-team-coverage-units-card">Team Coverage Units</div>,
}));

import type {
  WatchlistTierPoliciesResponse,
  fetchWatchlistTierPolicies,
  previewWatchlistTierPolicy,
  reconcileWatchlist,
  resetWatchlistTierPolicy,
  updateWatchlistTierPolicy,
} from '@/lib/dalton/watchlist';

const mockFetchPolicies = vi.fn<typeof fetchWatchlistTierPolicies>();
const mockPreviewPolicy = vi.fn<typeof previewWatchlistTierPolicy>();
const mockUpdatePolicy = vi.fn<typeof updateWatchlistTierPolicy>();
const mockResetPolicy = vi.fn<typeof resetWatchlistTierPolicy>();
const mockReconcile = vi.fn<typeof reconcileWatchlist>();

vi.mock('@/lib/dalton/watchlist', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/dalton/watchlist')>();
  return {
    ...actual,
    fetchWatchlistTierPolicies: (...args: Parameters<typeof fetchWatchlistTierPolicies>) =>
      mockFetchPolicies(...args),
    useWatchlistTierPolicies: (enabled = true) =>
      useQuery({
        queryKey: queryKeys.dalton.watchlistTierPolicies(),
        queryFn: () => mockFetchPolicies(),
        enabled,
        retry: false,
      }),
    previewWatchlistTierPolicy: (...args: Parameters<typeof previewWatchlistTierPolicy>) =>
      mockPreviewPolicy(...args),
    updateWatchlistTierPolicy: (...args: Parameters<typeof updateWatchlistTierPolicy>) =>
      mockUpdatePolicy(...args),
    resetWatchlistTierPolicy: (...args: Parameters<typeof resetWatchlistTierPolicy>) =>
      mockResetPolicy(...args),
    reconcileWatchlist: (...args: Parameters<typeof reconcileWatchlist>) =>
      mockReconcile(...args),
  };
});

import { DaltonCoveragePanel } from '../DaltonCoveragePanel';
import { DaltonTierPolicyCard } from '../DaltonTierPolicyCard';

const DEFAULT_API_POLICIES: WatchlistTierPoliciesResponse = {
  ok: true,
  user_id: 'u-1',
  policies: {
    core: {
      tier: 'core',
      policy_version: 1,
      watch_enabled: true,
      watch_cron: '*/30 6-20 * * 1-5',
      delta_enabled: true,
      delta_cron: '0 11 * * 2-6',
      delta_timezone: 'Asia/Shanghai',
      move_enabled: true,
      move_threshold_pct: 4,
      earnings_calendar: true,
      earnings_stages: ['tm3', 't0', 'tp1'],
    },
    watch: {
      tier: 'watch',
      policy_version: 1,
      watch_enabled: true,
      watch_cron: '30 7 * * 1-5',
      delta_enabled: true,
      delta_cron: '0 11 * * 6',
      delta_timezone: 'Asia/Shanghai',
      move_enabled: true,
      move_threshold_pct: 4,
      earnings_calendar: true,
      earnings_stages: ['t0'],
    },
    radar: {
      tier: 'radar',
      policy_version: 1,
      watch_enabled: false,
      watch_cron: '30 7 * * 1-5',
      delta_enabled: false,
      delta_cron: '0 11 * * 6',
      delta_timezone: 'Asia/Shanghai',
      move_enabled: false,
      move_threshold_pct: 6,
      earnings_calendar: false,
      earnings_stages: [],
    },
  },
};

beforeEach(() => {
  mockCapabilities = new Set<CapabilityId>();
  mockIsInternal = true;
  mockUser = { timezone: 'Asia/Shanghai' };
  mockUserError = false;
  mockFetchPolicies.mockReset().mockResolvedValue(DEFAULT_API_POLICIES);
  mockPreviewPolicy.mockReset();
  mockUpdatePolicy.mockReset();
  mockResetPolicy.mockReset();
  mockReconcile.mockReset();
});

afterEach(() => {
  vi.clearAllMocks();
});

describe('DaltonCoveragePanel & DaltonTierPolicyCard', () => {
  it('shows DaltonTierPolicyCard (#dalton-tier-policies) and hides team coverage units in Core mode', async () => {
    mockCapabilities = new Set<CapabilityId>(); // no colleague_sharing

    renderWithProviders(<DaltonCoveragePanel />);
    const card = await screen.findByTestId('dalton-tier-policy-card');
    expect(card).toBeInTheDocument();
    expect(card.id).toBe('dalton-tier-policies');
    expect(screen.queryByTestId('mock-team-coverage-units-card')).toBeNull();
  });

  it('shows both DaltonTierPolicyCard and DaltonCoverageCard when colleague_sharing capability is enabled', async () => {
    mockCapabilities = new Set<CapabilityId>(['colleague_sharing']);

    renderWithProviders(<DaltonCoveragePanel />);
    expect(await screen.findByTestId('dalton-tier-policy-card')).toBeInTheDocument();
    expect(screen.getByTestId('mock-team-coverage-units-card')).toBeInTheDocument();
  });

  it('hides DaltonCoverageCard for external members even when colleague_sharing capability is enabled', async () => {
    mockCapabilities = new Set<CapabilityId>(['colleague_sharing']);
    mockIsInternal = false;

    renderWithProviders(<DaltonCoveragePanel />);
    expect(await screen.findByTestId('dalton-tier-policy-card')).toBeInTheDocument();
    expect(screen.queryByTestId('mock-team-coverage-units-card')).toBeNull();
  });

  it('previews, confirms, and commits a tier policy change with server snapshot', async () => {
    mockPreviewPolicy.mockResolvedValueOnce({
      ok: true,
      action: 'watchlist_tier_policy',
      raw_action: 'set_tier_policy',
      snapshot_id: 'snap-123',
      requires_confirmation: true,
      expected_policy_version: 1,
      expected_roster_hash: 'hash-1',
      target_tickers: ['NVDA'],
      affected_tickers: [{ ticker: 'NVDA' }],
      affected_workspaces: [{ ticker: 'NVDA', workspace_id: 'ws-1', task_changes: [] }],
      task_summary: { create_count: 0, update_count: 1, resume_count: 0, pause_count: 0 },
      card_title: 'Confirm Core Policy',
    });
    mockUpdatePolicy.mockResolvedValueOnce({
      ok: true,
      action: 'set_tier_policy',
      tier: 'core',
      policy: { ...DEFAULT_API_POLICIES.policies.core, policy_version: 2, watch_cron: '0 6-20 * * 1-5' },
      reconcile_status: 'completed',
    });

    renderWithProviders(<DaltonTierPolicyCard />);
    const presetSelect = await screen.findByTestId('tier-policy-watch-preset');
    fireEvent.change(presetSelect, { target: { value: '0 6-20 * * 1-5' } });

    const saveBtn = screen.getByTestId('tier-policy-save-btn');
    expect(saveBtn).not.toBeDisabled();
    fireEvent.click(saveBtn);

    expect(await screen.findByTestId('tier-policy-confirm-modal')).toBeInTheDocument();
    expect(mockPreviewPolicy).toHaveBeenCalledWith(
      expect.objectContaining({
        tier: 'core',
        action: 'set_tier_policy',
        watch_cron: '0 6-20 * * 1-5',
      }),
    );

    fireEvent.click(screen.getByTestId('tier-policy-confirm-btn'));
    await waitFor(() => {
      expect(mockUpdatePolicy).toHaveBeenCalledWith('core', {
        snapshot_id: 'snap-123',
        expected_policy_version: 1,
        expected_roster_hash: 'hash-1',
        override_user_pause: false,
      });
    });
  });

  it('validates 5-field advanced cron client-side and supports reset to default flow', async () => {
    renderWithProviders(<DaltonTierPolicyCard />);
    await screen.findByTestId('tier-policy-watch-preset');

    // Open advanced cron and type an invalid 4-field expression
    fireEvent.click(screen.getByTestId('tier-policy-watch-advanced-toggle'));
    const cronInput = screen.getByTestId('tier-policy-watch-cron-input');
    fireEvent.change(cronInput, { target: { value: '*/15 6-20 * *' } });
    fireEvent.click(screen.getByTestId('tier-policy-save-btn'));

    expect(await screen.findByTestId('dalton-tier-policy-notice')).toBeInTheDocument();
    expect(mockPreviewPolicy).not.toHaveBeenCalled();

    // Reset flow
    mockPreviewPolicy.mockResolvedValueOnce({
      ok: true,
      action: 'watchlist_tier_policy',
      raw_action: 'reset_tier_policy',
      snapshot_id: 'snap-reset-1',
      requires_confirmation: true,
      expected_policy_version: 1,
      expected_roster_hash: 'hash-r',
      target_tickers: [],
      affected_tickers: [],
      affected_workspaces: [],
      task_summary: {},
    });
    mockResetPolicy.mockResolvedValueOnce({
      ok: true,
      action: 'reset_tier_policy',
      tier: 'core',
      policy: { ...DEFAULT_API_POLICIES.policies.core, policy_version: 2 },
      reconcile_status: 'completed',
    });

    fireEvent.click(screen.getByTestId('tier-policy-reset-btn'));
    expect(await screen.findByTestId('tier-policy-confirm-modal')).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('tier-policy-confirm-btn'));
    await waitFor(() => {
      expect(mockResetPolicy).toHaveBeenCalledWith('core', {
        snapshot_id: 'snap-reset-1',
        expected_policy_version: 1,
        expected_roster_hash: 'hash-r',
        override_user_pause: false,
      });
    });
  });

  it('displays per-tier earnings_calendar default states and submits toggle changes', async () => {
    mockPreviewPolicy.mockResolvedValueOnce({
      ok: true,
      action: 'watchlist_tier_policy',
      raw_action: 'set_tier_policy',
      snapshot_id: 'snap-radar-ec',
      requires_confirmation: true,
      expected_policy_version: 1,
      expected_roster_hash: 'hash-radar',
      target_tickers: ['NET'],
      affected_tickers: [{ ticker: 'NET' }],
      affected_workspaces: [],
      task_summary: {},
      card_title: 'Confirm Radar Policy',
    });
    mockUpdatePolicy.mockResolvedValueOnce({
      ok: true,
      action: 'set_tier_policy',
      tier: 'radar',
      policy: { ...DEFAULT_API_POLICIES.policies.radar, policy_version: 2, earnings_calendar: true },
      reconcile_status: 'completed',
    });

    renderWithProviders(<DaltonTierPolicyCard />);
    const coreToggle = await screen.findByTestId('tier-policy-earnings-calendar-toggle');
    expect(coreToggle).toHaveAttribute('aria-checked', 'true');

    // Switch to Watch -> default ON
    fireEvent.click(screen.getByTestId('tier-policy-tab-watch'));
    expect(screen.getByTestId('tier-policy-earnings-calendar-toggle')).toHaveAttribute('aria-checked', 'true');

    // Switch to Radar -> default OFF
    fireEvent.click(screen.getByTestId('tier-policy-tab-radar'));
    const radarToggle = screen.getByTestId('tier-policy-earnings-calendar-toggle');
    expect(radarToggle).toHaveAttribute('aria-checked', 'false');

    // Toggle Radar earnings_calendar ON -> marks dirty and sends earnings_calendar: true
    fireEvent.click(radarToggle);
    expect(radarToggle).toHaveAttribute('aria-checked', 'true');
    const saveBtn = screen.getByTestId('tier-policy-save-btn');
    expect(saveBtn).not.toBeDisabled();
    fireEvent.click(saveBtn);

    expect(await screen.findByTestId('tier-policy-confirm-modal')).toBeInTheDocument();
    expect(mockPreviewPolicy).toHaveBeenCalledWith(
      expect.objectContaining({
        tier: 'radar',
        action: 'set_tier_policy',
        earnings_calendar: true,
      }),
    );

    fireEvent.click(screen.getByTestId('tier-policy-confirm-btn'));
    await waitFor(() => {
      expect(mockUpdatePolicy).toHaveBeenCalledWith('radar', {
        snapshot_id: 'snap-radar-ec',
        expected_policy_version: 1,
        expected_roster_hash: 'hash-radar',
        override_user_pause: false,
      });
    });
  });

  it('keeps server-saved Asia/Shanghai when personal timezone is unset or user profile load fails (never overwrites with device timezone)', async () => {
    for (const scenario of ['unset', 'error'] as const) {
      mockUser = scenario === 'unset' ? { timezone: null } : { timezone: 'America/New_York' };
      mockUserError = scenario === 'error';
      mockPreviewPolicy.mockReset().mockResolvedValueOnce({
        ok: true,
        action: 'watchlist_tier_policy',
        raw_action: 'set_tier_policy',
        snapshot_id: `snap-${scenario}`,
        requires_confirmation: true,
        expected_policy_version: 1,
        expected_roster_hash: `hash-${scenario}`,
        target_tickers: ['NVDA'],
        affected_tickers: [{ ticker: 'NVDA' }],
        affected_workspaces: [],
        task_summary: {},
      });

      const { unmount } = renderWithProviders(<DaltonTierPolicyCard />);
      await screen.findByTestId('tier-policy-delta-preset');

      // Displays server-saved Shanghai timezone and keeps Save disabled initially
      expect(screen.getByTestId('tier-policy-delta-timezone-info')).toHaveTextContent('China Standard Time');
      expect(screen.getByTestId('tier-policy-save-btn')).toBeDisabled();

      // Changing an unrelated setting submits server-saved Asia/Shanghai, never a device fallback
      fireEvent.click(screen.getByTestId('tier-policy-move-preset-6'));
      fireEvent.click(screen.getByTestId('tier-policy-save-btn'));

      await screen.findByTestId('tier-policy-confirm-modal');
      expect(mockPreviewPolicy).toHaveBeenCalledWith(
        expect.objectContaining({
          tier: 'core',
          action: 'set_tier_policy',
          move_threshold_pct: 6,
          delta_timezone: 'Asia/Shanghai',
        }),
      );
      unmount();
    }
  });

  it('enables Save when explicit personal timezone differs from saved delta_timezone and submits it without a separate timezone picker', async () => {
    mockUser = { timezone: 'America/New_York' };
    mockPreviewPolicy.mockResolvedValueOnce({
      ok: true,
      action: 'watchlist_tier_policy',
      raw_action: 'set_tier_policy',
      snapshot_id: 'snap-tz-1',
      requires_confirmation: true,
      expected_policy_version: 1,
      expected_roster_hash: 'hash-tz',
      target_tickers: ['NVDA'],
      affected_tickers: [{ ticker: 'NVDA' }],
      affected_workspaces: [],
      task_summary: {},
    });

    renderWithProviders(<DaltonTierPolicyCard />);
    const deltaSelect = await screen.findByTestId('tier-policy-delta-preset');
    expect(deltaSelect).toHaveAttribute('data-slot', 'input');
    expect(screen.getByTestId('tier-policy-watch-preset')).toHaveAttribute('data-slot', 'input');
    expect(screen.getByTestId('tier-policy-delta-timezone-info')).toHaveTextContent('Eastern Time');

    // Save button is immediately enabled solely due to personal vs saved timezone difference
    const saveBtn = screen.getByTestId('tier-policy-save-btn');
    expect(saveBtn).not.toBeDisabled();

    // Open Thesis Delta advanced cron: no separate timezone <select>, input uses h-9 mobile height
    const deltaAdvBtn = screen.getByTestId('tier-policy-delta-advanced-toggle');
    expect(deltaAdvBtn).toHaveClass('tap-target');
    fireEvent.click(deltaAdvBtn);
    expect(screen.queryByTestId('tier-policy-delta-timezone')).not.toBeInTheDocument();
    expect(screen.getByTestId('tier-policy-delta-cron-input')).toHaveClass('h-9');

    // Clicking Save without editing any other field submits the personal timezone
    fireEvent.click(saveBtn);
    const dialog = await screen.findByTestId('tier-policy-confirm-modal');
    expect(dialog).toHaveAttribute('data-slot', 'dialog');
    expect(mockPreviewPolicy).toHaveBeenCalledWith(
      expect.objectContaining({
        tier: 'core',
        action: 'set_tier_policy',
        delta_timezone: 'America/New_York',
      }),
    );
  });

  it('applies the same timezone rule on Reset to default so display and submitted timezone stay consistent', async () => {
    mockUser = { timezone: 'America/New_York' };
    const resetPolicies: WatchlistTierPoliciesResponse = {
      ...DEFAULT_API_POLICIES,
      policies: {
        ...DEFAULT_API_POLICIES.policies,
        core: {
          ...DEFAULT_API_POLICIES.policies.core,
          policy_version: 2,
          delta_timezone: 'America/New_York',
        },
      },
    };
    mockPreviewPolicy.mockResolvedValueOnce({
      ok: true,
      action: 'watchlist_tier_policy',
      raw_action: 'reset_tier_policy',
      snapshot_id: 'snap-reset-tz',
      requires_confirmation: true,
      expected_policy_version: 1,
      expected_roster_hash: 'hash-reset-tz',
      target_tickers: ['NVDA'],
      affected_tickers: [{ ticker: 'NVDA' }],
      affected_workspaces: [],
      task_summary: {},
    });
    mockResetPolicy.mockResolvedValueOnce({
      ok: true,
      action: 'reset_tier_policy',
      tier: 'core',
      policy: resetPolicies.policies.core,
      reconcile_status: 'completed',
    });

    renderWithProviders(<DaltonTierPolicyCard />);
    await screen.findByTestId('tier-policy-reset-btn');
    expect(screen.getByTestId('tier-policy-delta-timezone-info')).toHaveTextContent('Eastern Time');

    // Subsequent fetches after reset return the reset policy synced to America/New_York
    mockFetchPolicies.mockResolvedValue(resetPolicies);

    fireEvent.click(screen.getByTestId('tier-policy-reset-btn'));
    await screen.findByTestId('tier-policy-confirm-modal');
    expect(mockPreviewPolicy).toHaveBeenCalledWith({
      tier: 'core',
      action: 'reset_tier_policy',
      delta_timezone: 'America/New_York',
      override_user_pause: false,
    });

    fireEvent.click(screen.getByTestId('tier-policy-confirm-btn'));
    await waitFor(() => {
      expect(mockResetPolicy).toHaveBeenCalledWith('core', {
        snapshot_id: 'snap-reset-tz',
        expected_policy_version: 1,
        expected_roster_hash: 'hash-reset-tz',
        override_user_pause: false,
      });
    });

    // After refetch, display matches committed timezone and Save returns to disabled
    await waitFor(() => {
      expect(screen.getByTestId('tier-policy-save-btn')).toBeDisabled();
    });
    expect(screen.getByTestId('tier-policy-delta-timezone-info')).toHaveTextContent('Eastern Time');
  });

  it('renders localized English confirmation modal without leaking server Chinese card_title or card_description', async () => {
    mockUser = { timezone: 'America/New_York' };
    mockPreviewPolicy
      .mockResolvedValueOnce({
        ok: true,
        action: 'watchlist_tier_policy',
        raw_action: 'set_tier_policy',
        snapshot_id: 'snap-en-save',
        requires_confirmation: true,
        expected_policy_version: 1,
        expected_roster_hash: 'hash-en-1',
        target_tickers: ['NVDA', 'AAPL'],
        affected_tickers: [{ ticker: 'NVDA' }, { ticker: 'AAPL' }],
        affected_workspaces: [{ ticker: 'NVDA', workspace_id: 'ws-1', task_changes: [] }],
        task_summary: { create_count: 1, update_count: 1, resume_count: 0, pause_count: 0 },
        policy_diff: {
          tier: 'core',
          before: DEFAULT_API_POLICIES.policies.core,
          after: { ...DEFAULT_API_POLICIES.policies.core, delta_timezone: 'America/New_York' },
          changed_fields: ['delta_timezone'],
        },
        card_title: '确认修改 核心 (Core) 监控策略',
        card_description: '更新 核心 监控策略（变更 1 项配置），覆盖 2 家公司、影响 1 个已有研究工作区的受管任务。',
      })
      .mockResolvedValueOnce({
        ok: true,
        action: 'watchlist_tier_policy',
        raw_action: 'reset_tier_policy',
        snapshot_id: 'snap-en-reset',
        requires_confirmation: true,
        expected_policy_version: 1,
        expected_roster_hash: 'hash-en-2',
        target_tickers: ['NVDA'],
        affected_tickers: [{ ticker: 'NVDA' }],
        affected_workspaces: [],
        task_summary: {},
        card_title: '确认恢复 核心 (Core) 默认监控策略',
        card_description: '将 核心 监控策略恢复为默认值，覆盖 1 家公司、影响 0 个已有研究工作区的受管任务。',
      });

    renderWithProviders(<DaltonTierPolicyCard />);
    await screen.findByTestId('tier-policy-save-btn');

    // Save confirmation dialog in English locale
    fireEvent.click(screen.getByTestId('tier-policy-save-btn'));
    const saveDialog = await screen.findByTestId('tier-policy-confirm-modal');
    expect(saveDialog).toHaveTextContent('Confirm Core policy changes');
    expect(saveDialog).toHaveTextContent('Updates 1 setting(s) in the Core monitoring policy across 2 company(ies) and 1 research workspace(s).');
    expect(saveDialog.textContent ?? '').not.toMatch(/[\u4e00-\u9fff]/);
    expect(document.body.textContent ?? '').not.toMatch(/[\u4e00-\u9fff]/);

    // Close and open Reset confirmation dialog
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    await waitFor(() => {
      expect(screen.queryByTestId('tier-policy-confirm-modal')).not.toBeInTheDocument();
    });

    fireEvent.click(screen.getByTestId('tier-policy-reset-btn'));
    const resetDialog = await screen.findByTestId('tier-policy-confirm-modal');
    expect(resetDialog).toHaveTextContent('Reset Core policy to default');
    expect(resetDialog.textContent ?? '').not.toMatch(/[\u4e00-\u9fff]/);
    expect(document.body.textContent ?? '').not.toMatch(/[\u4e00-\u9fff]/);
  });

  it('uses SegmentedControl with mobile h-9 sizing for tier tabs and move threshold presets, and dims presets when move alert is disabled', async () => {
    renderWithProviders(<DaltonTierPolicyCard />);
    const coreTab = await screen.findByTestId('tier-policy-tab-core');
    expect(coreTab).toHaveAttribute('aria-pressed', 'true');
    expect(coreTab).toHaveClass('h-9', 'md:h-auto');
    expect(coreTab.closest('[data-slot="segmented"]')).toBeInTheDocument();

    const preset4 = screen.getByTestId('tier-policy-move-preset-4');
    const preset6 = screen.getByTestId('tier-policy-move-preset-6');
    expect(preset4).toHaveAttribute('aria-pressed', 'true');
    expect(preset4).toHaveClass('h-9', 'md:h-auto');
    expect(preset6).toHaveAttribute('aria-pressed', 'false');
    expect(preset6).toHaveClass('h-9', 'md:h-auto');
    expect(preset4.closest('[data-slot="segmented"]')).toBeInTheDocument();

    const presetsWrap = screen.getByTestId('tier-policy-move-presets-wrap');
    expect(presetsWrap).not.toHaveClass('opacity-50');

    const thresholdInput = screen.getByTestId('tier-policy-move-threshold');
    expect(thresholdInput).toHaveClass('h-9');

    // Picking a preset selects it and marks dirty
    fireEvent.click(preset6);
    expect(preset6).toHaveAttribute('aria-pressed', 'true');
    expect(preset4).toHaveAttribute('aria-pressed', 'false');
    expect(thresholdInput).toHaveValue(6);
    expect(screen.getByTestId('tier-policy-save-btn')).not.toBeDisabled();

    // Typing a custom non-preset threshold unpresses all preset segments
    fireEvent.change(thresholdInput, { target: { value: '5.5' } });
    expect(preset4).toHaveAttribute('aria-pressed', 'false');
    expect(preset6).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByTestId('tier-policy-move-preset-8')).toHaveAttribute('aria-pressed', 'false');

    // Switching to Radar (move_enabled: false) dims threshold presets wrapper with opacity-50
    fireEvent.click(screen.getByTestId('tier-policy-tab-radar'));
    expect(screen.getByTestId('tier-policy-move-presets-wrap')).toHaveClass('opacity-50');
    expect(screen.getByTestId('tier-policy-move-preset-6')).toBeDisabled();
  });
});
