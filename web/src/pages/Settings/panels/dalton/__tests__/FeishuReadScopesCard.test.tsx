import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { FeishuReadScopesCard } from '../FeishuReadScopesCard';
import type {
  DaltonFeishuReadScopesResponse,
  DaltonFeishuSpace,
} from '@/pages/Settings/utils/daltonApi';

const h = vi.hoisted(() => ({
  callerTier: 'admin' as string | null,
  fetchScopes: vi.fn<() => Promise<DaltonFeishuReadScopesResponse>>(),
  fetchSpaces: vi.fn<() => Promise<{ spaces: DaltonFeishuSpace[] }>>(),
  updateScopes: vi.fn<
    (scopes: Array<{ space_id: string; name: string }>) => Promise<DaltonFeishuReadScopesResponse>
  >(),
}));

// DALTON-HOOK(standalone-core): Everflow capability fallback
// Capabilities as an Everflow deployment reports them (every capability except
// the opt-in ones): the test build is an upstream one, which turns Dalton-only
// capabilities off.
vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  const capabilities = new Set<import('@/hooks/useCapabilities').CapabilityId>(
    actual.CAPABILITY_IDS.filter(
      (id) => !['transcription', 'problem_reports', 'upstream_research_skills', 'mcp_gateway'].includes(id),
    ),
  );
  return {
    ...actual,
    useCapabilities: (): import('@/hooks/useCapabilities').UseCapabilitiesResult => ({
      profile: 'everflow',
      capabilities,
      hasCapability: (req) => actual.hasRequiredCapability(capabilities, req),
      capabilityState: (id) => (capabilities.has(id) ? 'on' : 'off'),
      status: 'ready',
      retry: () => {},
      brandName: 'Everflow',
      fingerprint: null,
      tickerLogosEnabled: true,
      marketEnabled: true,
      artifactCommentsEnabled: true,
      deliveryDismissSupported: true,
      isLoading: false,
      isLoaded: true,
      isCoreBuild: false,
      isEverflowBuild: true,
    }),
  };
});

vi.mock('@/config/daltonAuth', () => ({
  isDaltonAuth: true,
}));

vi.mock('@/hooks/useTeamCredentials', () => ({
  fetchTeamCredentialsStatus: vi.fn(async () => ({
    sharing: 'team',
    enabled: true,
    holder_user_id: null,
    credential_user_id: 'u-1',
    is_pm: h.callerTier === 'admin',
    can_disconnect: h.callerTier === 'admin',
    can_invite: h.callerTier === 'admin' || h.callerTier === 'internal',
    caller_tier: h.callerTier,
    colleague_sharing_enabled: true,
    auth_mode: 'local',
  })),
  useTeamCredentials: () => ({
    callerTier: h.callerTier,
    callerTierPending: false,
    callerTierError: false,
  }),
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => {
    const tier = h.callerTier ?? 'unknown';
    const ready = tier === 'admin' || tier === 'internal' || tier === 'external';
    const snapshot = {
      tier: ready ? tier : 'unknown',
      status: ready ? 'ready' : 'error',
      authMode: ready ? 'local' : null,
      isPlatform: false,
      isKnown: ready,
      isConfirming: false,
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
      colleagueSharingEnabled: false,
    };
    return {
      ...snapshot,
      getLatestIdentity: () => snapshot,
      isConfirmingNow: () => false,
      revalidate: vi.fn(async () => undefined),
    };
  },
}));

vi.mock('@/pages/Settings/utils/daltonApi', () => ({
  fetchDaltonFeishuReadScopes: () => h.fetchScopes(),
  fetchDaltonFeishuSpaces: () => h.fetchSpaces(),
  updateDaltonFeishuReadScopes: (scopes: Array<{ space_id: string; name: string }>) =>
    h.updateScopes(scopes),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

function renderCard() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <FeishuReadScopesCard />
    </QueryClientProvider>,
  );
}

describe('FeishuReadScopesCard', () => {
  beforeEach(() => {
    h.callerTier = 'admin';
    h.fetchScopes.mockReset();
    h.fetchSpaces.mockReset();
    h.updateScopes.mockReset();
  });

  it('does not render when user is not admin', () => {
    h.callerTier = 'internal';
    renderCard();
    expect(screen.queryByTestId('dalton-feishu-scopes-card')).not.toBeInTheDocument();
  });

  it('preserves persisted scope names, toggles via Switch, and saves updated selection', async () => {
    h.fetchScopes.mockResolvedValueOnce({
      scopes: [
        { space_id: 'sp_saved', name: 'Saved Space Only', added_by: 'u1', added_at: null },
      ],
    });
    h.fetchSpaces.mockResolvedValueOnce({
      spaces: [{ space_id: 'sp_new', name: 'New Wiki Space' }],
    });
    h.updateScopes.mockResolvedValueOnce({ scopes: [] });

    renderCard();

    const savedSwitch = await screen.findByRole('switch', { name: 'Saved Space Only' });
    const newSwitch = screen.getByRole('switch', { name: 'New Wiki Space' });
    expect(savedSwitch).toHaveAttribute('aria-checked', 'true');
    expect(newSwitch).toHaveAttribute('aria-checked', 'false');

    fireEvent.click(newSwitch);
    fireEvent.click(savedSwitch);

    fireEvent.click(screen.getByTestId('dalton-feishu-scopes-save'));
    await waitFor(() => {
      expect(h.updateScopes).toHaveBeenCalledWith([
        { space_id: 'sp_new', name: 'New Wiki Space' },
      ]);
    });
  });

  it('shows empty state when spaces list is empty and refetches on Refresh click', async () => {
    h.fetchScopes.mockResolvedValue({ scopes: [] });
    h.fetchSpaces.mockResolvedValue({ spaces: [] });

    renderCard();

    expect(await screen.findByText('auth.feishuScopes.empty')).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('dalton-feishu-scopes-refresh'));
    await waitFor(() => expect(h.fetchSpaces).toHaveBeenCalledTimes(2));
  });

  it('shows API error when spaces request fails', async () => {
    h.fetchScopes.mockResolvedValueOnce({ scopes: [] });
    h.fetchSpaces.mockRejectedValueOnce(new Error('桥接层不可达'));

    renderCard();

    expect(await screen.findByRole('alert')).toHaveTextContent('桥接层不可达');
  });
});
