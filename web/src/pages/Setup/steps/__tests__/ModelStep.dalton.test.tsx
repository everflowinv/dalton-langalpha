// DALTON-HOOK(team-model-catalog): verify ModelStep holds non-admin members on contact-admin notice when Everflow curated setup is empty while preserving policy-permitted connections/subscriptions for admins
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { AccountPolicy } from '@/types/api';

const h = vi.hoisted(() => ({
  models: 'langalpha_models' as 'langalpha_models' | 'subscription_or_key',
  policy: null as AccountPolicy | null,
  planGroups: [] as Array<{
    group: string;
    display_name: string;
    variants: Array<{ provider: string; display_name: string }>;
  }>,
  team: {
    shared: true,
    available: false,
    empty: true,
    isLoading: false,
    unread: false,
    canManage: false,
    callerTierPending: false,
    rejectedProviders: new Set<string>(),
    daltonProfile: 'everflow' as 'everflow' | 'core',
    daltonSetupCandidates: [] as string[] | undefined,
    daltonCuratedProviders: [] as string[] | undefined,
    retry: vi.fn(),
  },
}));

// DALTON-HOOK(standalone-core): Everflow capability fallback; `capsRead` lets a case make the read fail
const capsRead = vi.hoisted(() => ({ status: 'ready' as 'ready' | 'failed', retry: vi.fn() }));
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
      capabilityState: (id) => (capsRead.status === 'failed' ? 'unknown' : capabilities.has(id) ? 'on' : 'off'),
      status: capsRead.status,
      retry: capsRead.retry,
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

vi.mock('@/config/brand', () => ({
  isDaltonBuild: true,
  isCoreProfileBuild: false,
  DALTON_PROFILE: 'everflow',
  BRAND_NAME: 'Everflow',
  BRAND_MARK: 'everflow',
  faviconHref: () => '/everflow/favicon.svg',
}));

vi.mock('../../answers/useTeamModels', () => ({
  useDaltonTeamModels: () => h.team,
}));

vi.mock('../../answers/flow', () => ({
  useAnswerFlow: () => ({
    isLoading: false,
    answers: { models: h.models, runsOn: 'cloud' },
    first: false,
    tokenTarget: null,
    facts: { providerConnected: false },
    finish: vi.fn(),
    finishing: false,
    finishFailed: false,
    back: null,
  }),
  useChangeAnswers: () => vi.fn(),
}));

vi.mock('../../answers/connectedDefault', () => ({
  useSaveConnectedDefault: () => ({
    modelFor: () => null,
    settled: () => true,
    save: vi.fn(async () => true),
    saving: false,
  }),
}));

vi.mock('@/hooks/useConfiguredProviders', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/hooks/useConfiguredProviders')>()),
  useConfiguredProviders: () => ({ providers: [], byokEnabled: true }),
  useOAuthStatus: () => ({
    data: { connected: false, state: 'disconnected', can_sign_in: true },
    isError: false,
  }),
}));

vi.mock('@/hooks/useProviderCatalog', () => ({
  useProviderCatalog: () => ({ planGroups: h.planGroups }),
}));

vi.mock('@/hooks/useAccount', async () => {
  const { allows } = await import('@/lib/accountRules');
  const who = { start: 'Your organization', mid: 'your organization' };
  return {
    useAccount: () => ({ policy: h.policy, setterName: () => who }),
    useRule: (rule: Parameters<typeof allows>[1]) => ({ allowed: allows(h.policy, rule), who }),
  };
});

vi.mock('@/hooks/useClaudeCode', () => ({
  useClaudeCodeSetup: () => ({ setup: null, isLoading: false, unread: false, retry: vi.fn() }),
}));

vi.mock('@/hooks/useClaudeCodeCustody', () => ({
  useClaudeCodeCustody: () => ({ custody: null, isLoading: false, unread: false, retry: vi.fn() }),
}));

vi.mock('@/hooks/useTurnOnClaudeCode', () => ({
  useTurnOnClaudeCode: () => ({ pending: false, failed: false, retry: vi.fn() }),
}));

import ModelStep from '../ModelStep';

function Where() {
  return <p data-testid="where">{useLocation().pathname}</p>;
}

function renderModelStep() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={['/setup/model']}>
        <Routes>
          <Route path="/setup/model" element={<ModelStep />} />
          <Route path="*" element={<Where />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  capsRead.status = 'ready';
  h.models = 'langalpha_models';
  h.policy = null;
  h.planGroups = [];
  h.team = {
    shared: true,
    available: false,
    empty: true,
    isLoading: false,
    unread: false,
    canManage: false,
    callerTierPending: false,
    rejectedProviders: new Set<string>(),
    daltonProfile: 'everflow',
    daltonSetupCandidates: [],
    daltonCuratedProviders: [],
    retry: vi.fn(),
  };
});

describe('ModelStep (Dalton curated setup alignment)', () => {
  it('holds non-admin member with saved langalpha_models on /setup/model with contact-admin notice when Everflow curated is empty', () => {
    renderModelStep();
    expect(screen.getByTestId('setup-model-team-models-empty')).toBeInTheDocument();
    expect(screen.queryByTestId('where')).toBeNull();
  });

  it('keeps admin (canManage: true) on SubscriptionStep with policy-permitted subscriptions and key connections when server returns empty curated candidates and providers', () => {
    h.team.canManage = true;
    // Exact server shape when Everflow curated setup is empty: both arrays are []
    h.team.daltonSetupCandidates = [];
    h.team.daltonCuratedProviders = [];
    renderModelStep();
    expect(screen.queryByTestId('setup-model-team-models-empty')).toBeNull();
    expect(screen.queryByTestId('where')).toBeNull();
    expect(screen.getByRole('button', { name: /Google Antigravity/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /ChatGPT/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Claude/i })).toBeInTheDocument();
    expect(screen.getByTestId('setup-sub-api-key')).toBeInTheDocument();
  });

  it('respects account policy restrictions for admin when Everflow curated setup is empty', () => {
    h.team.canManage = true;
    h.team.daltonSetupCandidates = [];
    h.team.daltonCuratedProviders = [];
    h.policy = {
      models: { allowed: null },
      own_model_access: {
        api_keys: false,
        subscriptions: true,
      },
      public_links: true,
      trading: true,
      own_machines: true,
      user_connectors: true,
    } as AccountPolicy;
    renderModelStep();
    expect(screen.queryByTestId('setup-model-team-models-empty')).toBeNull();
    expect(screen.getByRole('button', { name: /Google Antigravity/i })).toBeInTheDocument();
    expect(screen.queryByTestId('setup-sub-api-key')).toBeNull();
  });

  it('lets admin (canManage: true) reach SubscriptionStep when team credentials are empty but curated candidates exist', () => {
    h.models = 'subscription_or_key';
    h.team.canManage = true;
    h.team.daltonSetupCandidates = ['gemini-4-neon-high-oauth'];
    h.team.daltonCuratedProviders = ['antigravity-oauth', 'claude-oauth', 'codex-oauth'];
    renderModelStep();
    expect(screen.queryByTestId('setup-model-team-models-empty')).toBeNull();
    expect(screen.getByRole('button', { name: /Google Antigravity/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /ChatGPT/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Claude/i })).toBeInTheDocument();
  });

  // DALTON-HOOK(standalone-core): a failed capability read shows the unread prompt, whose retry re-reads capabilities
  it('shows the capabilities-unread prompt with a retry on SubscriptionStep when capabilities could not be read', () => {
    capsRead.status = 'failed';
    h.models = 'subscription_or_key';
    h.team.canManage = true;
    h.team.daltonSetupCandidates = ['gemini-4-neon-high-oauth'];
    h.team.daltonCuratedProviders = ['antigravity-oauth', 'claude-oauth', 'codex-oauth'];
    renderModelStep();
    expect(screen.getByTestId('capabilities-unread')).toHaveTextContent(/Couldn't read this deployment's settings|无法读取部署设置/);
    expect(screen.queryByRole('button', { name: /Google Antigravity/i })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /^(Retry|重试)$/ }));
    expect(capsRead.retry).toHaveBeenCalledTimes(1);
  });

  it('advances Core profile to /setup/default when confirmed tool-calling fallback models are available', () => {
    h.team.daltonProfile = 'core';
    h.team.daltonSetupCandidates = [];
    h.team.available = true;
    h.team.empty = false;
    renderModelStep();
    expect(screen.getByTestId('where')).toHaveTextContent('/setup/default');
  });
});
