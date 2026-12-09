import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import type { CapabilityId } from '@/hooks/useCapabilities';
import {
  canShowDaltonOpsNotifyTargetsCard,
  searchableSettings,
  settingSearchText,
} from '@/pages/Settings/sections';
import {
  DaltonOpsNotifyTargetsCard,
  normalizeOpsNotifyTargetInput,
} from '../DaltonOpsNotifyTargetsCard';
import type {
  DaltonOpsNotifyTargetsResponse,
  DaltonOpsNotifyTargetsUpdatePayload,
  DaltonOpsNotifyTargetsUpdateResponse,
  DaltonOpsNotifyTargetTestResponse,
} from '@/pages/Settings/utils/daltonApi';

const h = vi.hoisted(() => ({
  fetchOpsTargets: vi.fn<() => Promise<DaltonOpsNotifyTargetsResponse>>(),
  updateOpsTargets: vi.fn<
    (payload: DaltonOpsNotifyTargetsUpdatePayload) => Promise<DaltonOpsNotifyTargetsUpdateResponse>
  >(),
  testOpsTarget: vi.fn<(target: string) => Promise<DaltonOpsNotifyTargetTestResponse>>(),
  isDaltonAuth: true,
  callerTier: 'admin' as 'admin' | 'internal' | 'external' | null,
  callerStatus: 'ready' as 'ready' | 'loading' | 'error',
  isSingleUserOss: false,
  capsLoading: false,
  capabilities: new Set<CapabilityId>([
    'channel_gateway',
    'channel_feishu',
    'channel_discord',
    'channel_weixin',
  ]) as ReadonlySet<CapabilityId>,
}));

vi.mock('@/pages/Settings/utils/daltonApi', () => ({
  fetchDaltonOpsNotifyTargets: () => h.fetchOpsTargets(),
  updateDaltonOpsNotifyTargets: (payload: DaltonOpsNotifyTargetsUpdatePayload) =>
    h.updateOpsTargets(payload),
  testDaltonOpsNotifyTarget: (target: string) => h.testOpsTarget(target),
}));

vi.mock('@/config/daltonAuth', () => ({
  get isDaltonAuth() {
    return h.isDaltonAuth;
  },
}));

vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  return {
    ...actual,
    useCapabilities: () => ({
      profile: 'everflow' as const,
      capabilities: h.capabilities,
      hasCapability: (req: Parameters<typeof actual.hasRequiredCapability>[1]) =>
        actual.hasRequiredCapability(h.capabilities, req),
      brandName: 'Dalton',
      fingerprint: 'test-fp',
      tickerLogosEnabled: true,
      artifactCommentsEnabled: true,
      isLoading: h.capsLoading,
      isLoaded: !h.capsLoading,
      isCoreBuild: false,
      isEverflowBuild: true,
    }),
  };
});

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => {
    const ready = h.callerStatus === 'ready' && h.callerTier !== null;
    const isAdmin = ready && h.callerTier === 'admin';
    const isInternal = ready && (h.callerTier === 'admin' || h.callerTier === 'internal');
    const snapshot = {
      tier: ready ? h.callerTier! : ('unknown' as const),
      status: h.callerStatus,
      authMode: h.isSingleUserOss ? ('oss' as const) : ('local' as const),
      isPlatform: false,
      isKnown: ready,
      isConfirming: false,
      isMultiUserAuth: h.isDaltonAuth && ready && !h.isSingleUserOss,
      isSingleUserOss: h.isSingleUserOss,
      isAdmin,
      isInternal,
      isExternal: ready && h.callerTier === 'external',
      canActAsOwner: isInternal,
      canPublishPublic: isAdmin,
      canInvite: isInternal,
      isTeamCredentialsShared: true,
      canManageCredentials: isAdmin,
      isPm: isAdmin,
      colleagueSharingEnabled: true,
    };
    return {
      ...snapshot,
      getLatestIdentity: () => snapshot,
      isConfirmingNow: () => false,
      revalidate: vi.fn(async () => undefined),
    };
  },
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => {
      if (!opts) return key;
      const parts = Object.entries(opts)
        .filter(([k]) => k !== 'defaultValue')
        .map(([k, v]) => `${k}=${String(v)}`);
      return parts.length > 0 ? `${key}(${parts.join(',')})` : key;
    },
  }),
}));

function makeSnapshot(
  overrides: Partial<DaltonOpsNotifyTargetsResponse> = {},
): DaltonOpsNotifyTargetsResponse {
  return {
    revision: 3,
    configured: true,
    targets: ['feishu:chat:oc_example_ops_group'],
    updated_at: '2026-12-04T09:00:00Z',
    encryption_configured: true,
    max_targets: 10,
    candidates: [
      {
        target: 'feishu:chat:oc_example_ops_group',
        platform: 'feishu',
        kind: 'group',
        label: '运维告警群',
      },
      {
        target: 'feishu:user:ou_admin_001',
        platform: 'feishu',
        kind: 'dm',
        label: '值班管理员',
      },
      {
        target: 'discord:channel:1481256083589697566',
        platform: 'discord',
        kind: 'group',
        label: '#ops-alerts',
      },
      {
        target: 'discord:user:987654321012345678',
        platform: 'discord',
        kind: 'dm',
        label: 'ops-dm',
      },
    ],
    ...overrides,
  };
}

function renderCard() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <DaltonOpsNotifyTargetsCard />
    </QueryClientProvider>,
  );
}

describe('DaltonOpsNotifyTargetsCard', () => {
  beforeEach(() => {
    h.fetchOpsTargets.mockReset();
    h.updateOpsTargets.mockReset();
    h.testOpsTarget.mockReset();
    h.isDaltonAuth = true;
    h.callerTier = 'admin';
    h.callerStatus = 'ready';
    h.isSingleUserOss = false;
    h.capsLoading = false;
    h.capabilities = new Set<CapabilityId>([
      'channel_gateway',
      'channel_feishu',
      'channel_discord',
      'channel_weixin',
    ]);
  });

  it('loads and renders current destinations and candidate labels', async () => {
    let resolveLoad!: (res: DaltonOpsNotifyTargetsResponse) => void;
    h.fetchOpsTargets.mockImplementationOnce(
      () =>
        new Promise<DaltonOpsNotifyTargetsResponse>((resolve) => {
          resolveLoad = resolve;
        }),
    );

    renderCard();
    expect(screen.getByText('settings:dalton.opsNotifyTargets.loading')).toBeInTheDocument();

    resolveLoad(makeSnapshot());

    expect(
      await screen.findByTestId('dalton-ops-notify-row-feishu:chat:oc_example_ops_group'),
    ).toBeInTheDocument();
    expect(screen.getByText('运维告警群')).toBeInTheDocument();
    expect(screen.getByText('feishu:chat:oc_example_ops_group')).toBeInTheDocument();
    expect(screen.queryByTestId('dalton-ops-notify-default-badge')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dalton-ops-notify-paused-badge')).not.toBeInTheDocument();
    expect(screen.getByTestId('dalton-ops-notify-save')).toBeDisabled();
    expect(screen.getByTestId('dalton-ops-notify-empty-policy')).toHaveTextContent(
      'settings:dalton.opsNotifyTargets.emptySavePolicyHint',
    );
  });

  it('distinguishes unconfigured default, configured empty (paused), and configured non-empty states', async () => {
    // 1. configured: false -> shows default badge, unconfigured empty copy, and allows direct empty save
    h.fetchOpsTargets.mockResolvedValueOnce(
      makeSnapshot({ revision: 2, configured: false, targets: [] }),
    );
    h.updateOpsTargets.mockResolvedValueOnce({
      revision: 3,
      changed: true,
      configured: true,
      targets: [],
    });

    const { unmount } = renderCard();
    expect(await screen.findByTestId('dalton-ops-notify-default-badge')).toHaveTextContent(
      'settings:dalton.opsNotifyTargets.defaultBadge',
    );
    expect(screen.queryByTestId('dalton-ops-notify-paused-badge')).not.toBeInTheDocument();
    expect(screen.getByTestId('dalton-ops-notify-empty-hint')).toHaveTextContent(
      'settings:dalton.opsNotifyTargets.emptyUnconfiguredState',
    );
    const saveBtn = screen.getByTestId('dalton-ops-notify-save');
    expect(saveBtn).not.toBeDisabled();

    // Direct save of empty list transitions to configured: true + paused
    fireEvent.click(saveBtn);
    await waitFor(() =>
      expect(h.updateOpsTargets).toHaveBeenCalledWith({
        expected_revision: 2,
        targets: [],
      }),
    );
    expect(await screen.findByTestId('dalton-ops-notify-saved-empty')).toHaveTextContent(
      'settings:dalton.opsNotifyTargets.savedEmptyNotice',
    );
    expect(screen.queryByTestId('dalton-ops-notify-default-badge')).not.toBeInTheDocument();
    expect(screen.getByTestId('dalton-ops-notify-paused-badge')).toHaveTextContent(
      'settings:dalton.opsNotifyTargets.pausedBadge',
    );
    expect(screen.getByTestId('dalton-ops-notify-empty-hint')).toHaveTextContent(
      'settings:dalton.opsNotifyTargets.emptyListState',
    );
    expect(screen.getByTestId('dalton-ops-notify-save')).toBeDisabled();
    unmount();

    // 2. configured: true with empty targets on initial load -> paused badge, save disabled
    h.fetchOpsTargets.mockResolvedValueOnce(
      makeSnapshot({ revision: 3, configured: true, targets: [] }),
    );
    renderCard();
    expect(await screen.findByTestId('dalton-ops-notify-paused-badge')).toBeInTheDocument();
    expect(screen.queryByTestId('dalton-ops-notify-default-badge')).not.toBeInTheDocument();
    expect(screen.getByTestId('dalton-ops-notify-save')).toBeDisabled();
  });

  it('adds from candidates, removes existing target, and saves with expected_revision including empty list', async () => {
    h.fetchOpsTargets.mockResolvedValueOnce(makeSnapshot({ revision: 5 }));
    h.updateOpsTargets.mockResolvedValueOnce({
      revision: 6,
      changed: true,
      configured: true,
      targets: [
        'feishu:chat:oc_example_ops_group',
        'discord:channel:1481256083589697566',
      ],
    });

    renderCard();
    await screen.findByTestId('dalton-ops-notify-row-feishu:chat:oc_example_ops_group');

    // Add Discord channel from candidate dropdown
    fireEvent.change(screen.getByTestId('dalton-ops-notify-candidate-select'), {
      target: { value: 'discord:channel:1481256083589697566' },
    });
    fireEvent.click(screen.getByTestId('dalton-ops-notify-candidate-add'));

    expect(
      screen.getByTestId('dalton-ops-notify-row-discord:channel:1481256083589697566'),
    ).toBeInTheDocument();
    expect(screen.getByTestId('dalton-ops-notify-unsaved-badge')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('dalton-ops-notify-save'));

    await waitFor(() =>
      expect(h.updateOpsTargets).toHaveBeenCalledWith({
        expected_revision: 5,
        targets: [
          'feishu:chat:oc_example_ops_group',
          'discord:channel:1481256083589697566',
        ],
      }),
    );
    expect(await screen.findByTestId('dalton-ops-notify-saved')).toBeInTheDocument();

    // Now remove both targets and save empty list (stops ops notifications)
    h.updateOpsTargets.mockResolvedValueOnce({
      revision: 7,
      changed: true,
      configured: true,
      targets: [],
    });

    fireEvent.click(
      screen.getByTestId('dalton-ops-notify-remove-feishu:chat:oc_example_ops_group'),
    );
    fireEvent.click(
      screen.getByTestId('dalton-ops-notify-remove-discord:channel:1481256083589697566'),
    );

    expect(screen.getByTestId('dalton-ops-notify-empty-hint')).toHaveTextContent(
      'settings:dalton.opsNotifyTargets.emptyListState',
    );

    fireEvent.click(screen.getByTestId('dalton-ops-notify-save'));

    await waitFor(() =>
      expect(h.updateOpsTargets).toHaveBeenCalledWith({
        expected_revision: 6,
        targets: [],
      }),
    );
    expect(await screen.findByTestId('dalton-ops-notify-saved-empty')).toBeInTheDocument();
    expect(screen.getByTestId('dalton-ops-notify-paused-badge')).toBeInTheDocument();
  });

  it('shows revision conflict prompt with refresh action on 409 and reloads latest targets', async () => {
    h.fetchOpsTargets.mockResolvedValueOnce(makeSnapshot({ revision: 4 }));
    h.updateOpsTargets.mockRejectedValueOnce(
      new ApiError('Request failed with status code 409', 'ERR_BAD_REQUEST', {
        status: 409,
        statusText: 'Conflict',
        headers: {},
        data: {
          code: 'revision_conflict',
          setting_name: 'DALTON_OPS_NOTIFY_TARGETS',
          current_revision: 7,
        },
      }),
    );

    renderCard();
    await screen.findByTestId('dalton-ops-notify-row-feishu:chat:oc_example_ops_group');

    fireEvent.change(screen.getByTestId('dalton-ops-notify-candidate-select'), {
      target: { value: 'feishu:user:ou_admin_001' },
    });
    fireEvent.click(screen.getByTestId('dalton-ops-notify-candidate-add'));
    fireEvent.click(screen.getByTestId('dalton-ops-notify-save'));

    const conflictNotice = await screen.findByTestId('dalton-ops-notify-conflict');
    expect(conflictNotice).toHaveTextContent(
      'settings:dalton.opsNotifyTargets.conflictNoticeWithRev(revision=7)',
    );
    expect(screen.getByTestId('dalton-ops-notify-conflict-refresh-hint')).toHaveTextContent(
      'settings:dalton.opsNotifyTargets.refreshDiscardsDraftHint',
    );
    // Draft stays visible until admin refreshes
    expect(screen.getByTestId('dalton-ops-notify-row-feishu:user:ou_admin_001')).toBeInTheDocument();

    // If refresh fails, the conflict notice and the draft stay, with a load error beside them
    h.fetchOpsTargets.mockRejectedValueOnce(new Error('Network down'));
    fireEvent.click(screen.getByTestId('dalton-ops-notify-conflict-refresh'));

    expect(await screen.findByTestId('dalton-ops-notify-refresh-error')).toHaveTextContent(
      'settings:dalton.opsNotifyTargets.loadFailed',
    );
    expect(screen.getByTestId('dalton-ops-notify-conflict')).toBeInTheDocument();
    expect(screen.getByTestId('dalton-ops-notify-row-feishu:user:ou_admin_001')).toBeInTheDocument();

    // Retrying from the header refresh keeps the draft and clears the load error
    h.fetchOpsTargets.mockResolvedValueOnce(
      makeSnapshot({
        revision: 7,
        targets: ['discord:channel:1481256083589697566'],
      }),
    );
    fireEvent.click(screen.getByTestId('dalton-ops-notify-refresh'));

    await waitFor(() => expect(h.fetchOpsTargets).toHaveBeenCalledTimes(3));
    await waitFor(() =>
      expect(screen.queryByTestId('dalton-ops-notify-refresh-error')).not.toBeInTheDocument(),
    );
    expect(screen.getByTestId('dalton-ops-notify-row-feishu:user:ou_admin_001')).toBeInTheDocument();
    expect(screen.getByTestId('dalton-ops-notify-conflict')).toBeInTheDocument();

    // The conflict notice's refresh replaces the draft with the latest server targets
    h.fetchOpsTargets.mockResolvedValueOnce(
      makeSnapshot({
        revision: 7,
        targets: ['discord:channel:1481256083589697566'],
      }),
    );
    fireEvent.click(screen.getByTestId('dalton-ops-notify-conflict-refresh'));

    await waitFor(() => expect(h.fetchOpsTargets).toHaveBeenCalledTimes(4));
    expect(
      await screen.findByTestId('dalton-ops-notify-row-discord:channel:1481256083589697566'),
    ).toBeInTheDocument();
    expect(screen.queryByTestId('dalton-ops-notify-row-feishu:user:ou_admin_001')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dalton-ops-notify-conflict')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dalton-ops-notify-refresh-error')).not.toBeInTheDocument();
  });

  it('sends test notification per target and renders both success and failure results', async () => {
    h.fetchOpsTargets.mockResolvedValueOnce(
      makeSnapshot({
        targets: [
          'feishu:chat:oc_example_ops_group',
          'discord:channel:1481256083589697566',
        ],
      }),
    );

    let resolveFirst!: (res: DaltonOpsNotifyTargetTestResponse) => void;
    h.testOpsTarget.mockImplementationOnce(
      () =>
        new Promise<DaltonOpsNotifyTargetTestResponse>((resolve) => {
          resolveFirst = resolve;
        }),
    );

    renderCard();
    const feishuTestBtn = await screen.findByTestId(
      'dalton-ops-notify-test-feishu:chat:oc_example_ops_group',
    );
    fireEvent.click(feishuTestBtn);

    expect(h.testOpsTarget).toHaveBeenCalledWith('feishu:chat:oc_example_ops_group');
    expect(feishuTestBtn).toBeDisabled();
    expect(feishuTestBtn).toHaveTextContent('settings:dalton.opsNotifyTargets.testingButton');

    resolveFirst({
      ok: true,
      target: 'feishu:chat:oc_example_ops_group',
      message_id: 'om_test_1',
      error_code: null,
      detail: null,
    });

    expect(
      await screen.findByTestId('dalton-ops-notify-test-ok-feishu:chat:oc_example_ops_group'),
    ).toHaveTextContent(
      'settings:dalton.opsNotifyTargets.testSuccess(target=feishu:chat:oc_example_ops_group)',
    );
    expect(feishuTestBtn).not.toBeDisabled();

    // Backend returns ok: false with detail -> localized explanation + raw detail
    h.testOpsTarget.mockResolvedValueOnce({
      ok: false,
      target: 'discord:channel:1481256083589697566',
      message_id: null,
      error_code: 'missing_access',
      detail: 'Bot lacks Send Messages permission',
    });
    fireEvent.click(
      screen.getByTestId('dalton-ops-notify-test-discord:channel:1481256083589697566'),
    );

    expect(
      await screen.findByTestId(
        'dalton-ops-notify-test-err-discord:channel:1481256083589697566',
      ),
    ).toHaveTextContent(
      'settings:dalton.opsNotifyTargets.testFailedWithDetail(detail=Bot lacks Send Messages permission)',
    );

    // Network/exception rejection also renders localized explanation + raw error
    h.testOpsTarget.mockRejectedValueOnce(new Error('Gateway timed out'));
    fireEvent.click(feishuTestBtn);
    expect(
      await screen.findByTestId('dalton-ops-notify-test-err-feishu:chat:oc_example_ops_group'),
    ).toHaveTextContent(
      'settings:dalton.opsNotifyTargets.testFailedWithDetail(detail=Gateway timed out)',
    );

    // A 422 shows the server's reason, not the generic HTTP text
    h.testOpsTarget.mockRejectedValueOnce(
      new ApiError('Request failed with status code 422', 'ERR_BAD_REQUEST', {
        status: 422,
        statusText: 'Unprocessable Entity',
        headers: {},
        data: {
          code: 'validation_error',
          errors: [{ setting_name: 'target', reason: 'channel_capability_disabled' }],
        },
      }),
    );
    fireEvent.click(feishuTestBtn);
    await waitFor(() =>
      expect(
        screen.getByTestId('dalton-ops-notify-test-err-feishu:chat:oc_example_ops_group'),
      ).toHaveTextContent(
        'settings:dalton.opsNotifyTargets.testFailedWithDetail(detail=settings:dalton.opsNotifyTargets.validationCapabilityDisabled)',
      ),
    );
  });

  it('offers a test send only for saved targets', async () => {
    h.fetchOpsTargets.mockResolvedValueOnce(makeSnapshot());

    renderCard();
    await screen.findByTestId('dalton-ops-notify-row-feishu:chat:oc_example_ops_group');

    fireEvent.change(screen.getByTestId('dalton-ops-notify-candidate-select'), {
      target: { value: 'feishu:user:ou_admin_001' },
    });
    fireEvent.click(screen.getByTestId('dalton-ops-notify-candidate-add'));

    const unsavedBtn = screen.getByTestId('dalton-ops-notify-test-feishu:user:ou_admin_001');
    expect(unsavedBtn).toBeDisabled();
    expect(unsavedBtn).toHaveAttribute('title', 'settings:dalton.opsNotifyTargets.testSaveFirst');
    expect(
      screen.getByTestId('dalton-ops-notify-test-feishu:chat:oc_example_ops_group'),
    ).not.toBeDisabled();
  });

  it('waits for capabilities to finish loading without fetching, hides when gateway is off, and guides login in OSS mode', () => {
    h.capsLoading = true;
    const { container: loadingContainer, unmount: unmountLoading } = renderCard();
    expect(loadingContainer.firstChild).toBeNull();
    expect(h.fetchOpsTargets).not.toHaveBeenCalled();
    unmountLoading();

    h.capsLoading = false;
    h.capabilities = new Set<CapabilityId>(['company_wiki']);
    const { container, unmount } = renderCard();
    expect(container.firstChild).toBeNull();
    expect(h.fetchOpsTargets).not.toHaveBeenCalled();
    unmount();

    h.capabilities = new Set<CapabilityId>(['channel_gateway', 'channel_feishu']);
    h.isSingleUserOss = true;
    h.isDaltonAuth = false;
    renderCard();
    expect(screen.getByTestId('dalton-ops-notify-login-required')).toBeInTheDocument();
    expect(h.fetchOpsTargets).not.toHaveBeenCalled();
  });

  it('normalizes manual inputs and enforces capability-aware section visibility', () => {
    expect(normalizeOpsNotifyTargetInput('oc_example_ops_group')).toEqual({
      target: 'feishu:chat:oc_example_ops_group',
      platform: 'feishu',
      kind: 'group',
    });
    expect(
      normalizeOpsNotifyTargetInput(
        'https://discord.com/channels/123456789012345678/1481256083589697566',
      ),
    ).toEqual({
      target: 'discord:channel:1481256083589697566',
      platform: 'discord',
      kind: 'group',
    });
    expect(normalizeOpsNotifyTargetInput('not-a-valid-target')).toBeNull();

    const coreCtx = {
      callerTier: 'admin' as const,
      capabilities: new Set<CapabilityId>(['company_wiki']),
    };
    const discordGatewayCtx = {
      callerTier: 'admin' as const,
      capabilities: new Set<CapabilityId>(['channel_gateway', 'channel_discord']),
    };
    const internalCtx = {
      callerTier: 'internal' as const,
      capabilities: new Set<CapabilityId>(['channel_gateway', 'channel_feishu']),
    };

    expect(canShowDaltonOpsNotifyTargetsCard(coreCtx)).toBe(false);
    expect(canShowDaltonOpsNotifyTargetsCard(internalCtx)).toBe(false);
    expect(
      canShowDaltonOpsNotifyTargetsCard({ ...discordGatewayCtx, capabilitiesLoading: true }),
    ).toBe(false);
    expect(canShowDaltonOpsNotifyTargetsCard(discordGatewayCtx)).toBe(true);

    const entry = searchableSettings(false, discordGatewayCtx).find(
      (item) => item.anchor === 'dalton-ops-notify-targets',
    );
    expect(entry).toBeDefined();
    const searchText = settingSearchText(entry!, (k) => k, discordGatewayCtx).toLowerCase();
    expect(searchText).toContain('discord');
    expect(searchText).not.toContain('飞书');
    expect(searchText).not.toContain('feishu');
  });
});
