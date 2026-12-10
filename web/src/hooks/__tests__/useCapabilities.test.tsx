import React from 'react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, waitFor, cleanup } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { api } from '@/api/client';

vi.mock('@/api/client', () => ({
  api: {
    get: vi.fn(),
  },
}));

const mockApiGet = vi.mocked(api.get);

function createWrapper() {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
    },
  });
  return function Wrapper({ children }: { children: React.ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  };
}

afterEach(() => {
  cleanup();
  window.localStorage.clear();
  vi.unstubAllEnvs();
  vi.clearAllMocks();
  vi.resetModules();
});

describe('useCapabilities build-time initial state and server authority', () => {
  it('guesses nothing on first paint in an Everflow build: loading, all capabilities off, then the server answer', async () => {
    vi.stubEnv('VITE_DALTON_PROFILE', 'everflow');
    vi.stubEnv('VITE_BRAND_NAME', 'Everflow');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.resetModules();

    // Pending during first paint: there is no build default table to stand in.
    let resolveFetch!: (val: unknown) => void;
    mockApiGet.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveFetch = resolve as (val: unknown) => void;
        }) as ReturnType<typeof api.get>,
    );

    const { useCapabilities } = await import('../useCapabilities');

    function Probe() {
      const caps = useCapabilities();
      return (
        <div>
          <span data-testid="loading">{String(caps.isLoading)}</span>
          <span data-testid="profile">{caps.profile}</span>
          <span data-testid="brand">{caps.brandName}</span>
          <span data-testid="feishu">{String(caps.hasCapability('channel_feishu'))}</span>
          <span data-testid="data-jobs">{String(caps.hasCapability('data_jobs'))}</span>
          <span data-testid="transcription">{String(caps.hasCapability('transcription'))}</span>
        </div>
      );
    }

    render(<Probe />, { wrapper: createWrapper() });

    // Immediate first paint assertions (no waitFor):
    expect(screen.getByTestId('loading')).toHaveTextContent('true');
    expect(screen.getByTestId('profile')).toHaveTextContent('everflow');
    expect(screen.getByTestId('brand')).toHaveTextContent('Everflow');
    expect(screen.getByTestId('feishu')).toHaveTextContent('false');
    expect(screen.getByTestId('data-jobs')).toHaveTextContent('false');
    expect(screen.getByTestId('transcription')).toHaveTextContent('false');

    // Once backend responds, server payload becomes authoritative.
    resolveFetch({
      data: {
        profile: 'everflow',
        capabilities: ['channel_feishu', 'transcription'],
        brand_name: 'Everflow',
      },
    });

    await waitFor(() => {
      expect(screen.getByTestId('loading')).toHaveTextContent('false');
      expect(screen.getByTestId('feishu')).toHaveTextContent('true');
      expect(screen.getByTestId('data-jobs')).toHaveTextContent('false');
      expect(screen.getByTestId('transcription')).toHaveTextContent('true');
    });
  });

  it('starts with all capabilities disabled and loading placeholder in Core builds, then applies server payload', async () => {
    vi.stubEnv('VITE_DALTON_PROFILE', 'core');
    vi.stubEnv('VITE_BRAND_NAME', '');
    vi.stubEnv('VITE_BRAND_MARK', 'langalpha');
    vi.resetModules();

    let resolveFetch!: (val: unknown) => void;
    mockApiGet.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveFetch = resolve as (val: unknown) => void;
        }) as ReturnType<typeof api.get>,
    );

    const { useCapabilities } = await import('../useCapabilities');

    function Probe() {
      const caps = useCapabilities();
      return (
        <div>
          <span data-testid="loading">{String(caps.isLoading)}</span>
          <span data-testid="profile">{caps.profile}</span>
          <span data-testid="brand">{caps.brandName}</span>
          <span data-testid="feishu">{String(caps.hasCapability('channel_feishu'))}</span>
          <span data-testid="archive">{String(caps.hasCapability('conversation_archive'))}</span>
          <span data-testid="data-jobs">{String(caps.hasCapability('data_jobs'))}</span>
        </div>
      );
    }

    render(<Probe />, { wrapper: createWrapper() });

    // Core build starts closed with lightweight loading state.
    expect(screen.getByTestId('loading')).toHaveTextContent('true');
    expect(screen.getByTestId('profile')).toHaveTextContent('core');
    expect(screen.getByTestId('brand')).toHaveTextContent('Dalton');
    expect(screen.getByTestId('feishu')).toHaveTextContent('false');
    expect(screen.getByTestId('archive')).toHaveTextContent('false');
    expect(screen.getByTestId('data-jobs')).toHaveTextContent('false');

    // Server enables one capability explicitly -> UI follows server truth.
    resolveFetch({
      data: {
        profile: 'core',
        capabilities: ['channel_feishu'],
        brand_name: 'Acme Research',
      },
    });

    await waitFor(() => {
      expect(screen.getByTestId('loading')).toHaveTextContent('false');
      expect(screen.getByTestId('brand')).toHaveTextContent('Acme Research');
      expect(screen.getByTestId('feishu')).toHaveTextContent('true');
      expect(screen.getByTestId('archive')).toHaveTextContent('false');
    });
  });

  it('keeps tickerLogosEnabled off before load in every build and follows server ticker_logos after load', async () => {
    // 1. Core build: false before load, follows server true once loaded.
    vi.stubEnv('VITE_DALTON_PROFILE', 'core');
    vi.stubEnv('VITE_BRAND_NAME', '');
    vi.stubEnv('VITE_BRAND_MARK', 'langalpha');
    vi.resetModules();

    let resolveCore!: (val: unknown) => void;
    mockApiGet.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveCore = resolve as (val: unknown) => void;
        }) as ReturnType<typeof api.get>,
    );

    const coreMod = await import('../useCapabilities');

    function CoreProbe() {
      const caps = coreMod.useCapabilities();
      return <span data-testid="ticker-logos">{String(caps.tickerLogosEnabled)}</span>;
    }

    const coreView = render(<CoreProbe />, { wrapper: createWrapper() });
    expect(screen.getByTestId('ticker-logos')).toHaveTextContent('false');

    resolveCore({
      data: {
        profile: 'core',
        capabilities: [],
        ticker_logos: true,
      },
    });
    await waitFor(() => {
      expect(screen.getByTestId('ticker-logos')).toHaveTextContent('true');
    });
    coreView.unmount();

    // 2. Everflow build: off before load too (no guess from the build), then follows the server.
    vi.stubEnv('VITE_DALTON_PROFILE', 'everflow');
    vi.stubEnv('VITE_BRAND_NAME', 'Everflow');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.resetModules();

    let resolveEverflow!: (val: unknown) => void;
    mockApiGet.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveEverflow = resolve as (val: unknown) => void;
        }) as ReturnType<typeof api.get>,
    );

    const efMod = await import('../useCapabilities');

    function EfProbe() {
      const caps = efMod.useCapabilities();
      return <span data-testid="ticker-logos">{String(caps.tickerLogosEnabled)}</span>;
    }

    render(<EfProbe />, { wrapper: createWrapper() });
    expect(screen.getByTestId('ticker-logos')).toHaveTextContent('false');

    resolveEverflow({
      data: {
        profile: 'everflow',
        capabilities: [],
        ticker_logos: true,
      },
    });
    await waitFor(() => {
      expect(screen.getByTestId('ticker-logos')).toHaveTextContent('true');
    });
  });

  it('reports unknown capabilities without throwing or requesting when no QueryClientProvider is mounted', async () => {
    vi.stubEnv('VITE_DALTON_PROFILE', 'everflow');
    vi.stubEnv('VITE_DALTON_UI', 'true');
    vi.stubEnv('VITE_BRAND_NAME', 'Everflow');
    vi.resetModules();

    const { useCapabilities } = await import('../useCapabilities');

    function BareProbe() {
      const caps = useCapabilities();
      return (
        <div>
          <span data-testid="loading">{String(caps.isLoading)}</span>
          <span data-testid="oauth">{String(caps.hasCapability('native_oauth_sync'))}</span>
          <span data-testid="oauth-state">{caps.capabilityState('native_oauth_sync')}</span>
          <span data-testid="profile">{caps.profile}</span>
        </div>
      );
    }

    render(<BareProbe />);
    expect(screen.getByTestId('loading')).toHaveTextContent('false');
    expect(screen.getByTestId('oauth')).toHaveTextContent('false');
    expect(screen.getByTestId('oauth-state')).toHaveTextContent('unknown');
    expect(screen.getByTestId('profile')).toHaveTextContent('everflow');
    expect(mockApiGet).not.toHaveBeenCalled();
  });

  it('includes research connector capabilities in CAPABILITY_IDS and evaluates OR-list requirements', async () => {
    vi.stubEnv('VITE_DALTON_PROFILE', 'core');
    vi.resetModules();

    const mod = await import('../useCapabilities');
    for (const cap of [
      'company_wiki', 'sales_notes', 'tmtb', 'funda_ai', 'fund_automations',
      'estimates', 'cn_hk', 'community_sources', 'problem_reports', 'upstream_research_skills',
    ] as const) {
      expect(mod.CAPABILITY_IDS).toContain(cap);
    }
    // Nothing known counts as off; there is no build default table to fall back on.
    expect(mod.hasRequiredCapability(null, 'company_wiki')).toBe(false);
    expect(mod.hasRequiredCapability(undefined, null)).toBe(true);
    expect(
      mod.hasRequiredCapability(new Set(['company_wiki']), ['company_wiki', 'sales_notes']),
    ).toBe(true);
    expect(
      mod.hasRequiredCapability(new Set(['sales_notes']), ['company_wiki', 'sales_notes']),
    ).toBe(true);
    expect(
      mod.hasRequiredCapability(new Set(['researchdata_bridge']), ['company_wiki', 'sales_notes']),
    ).toBe(false);
  });

  it('configures 60s staleTime and refetchOnWindowFocus so capability updates sync on focus', async () => {
    vi.stubEnv('VITE_DALTON_PROFILE', 'core');
    vi.resetModules();

    mockApiGet
      .mockResolvedValueOnce({
        data: { profile: 'core', capabilities: ['company_wiki'], brand_name: 'Dalton' },
      } as Awaited<ReturnType<typeof api.get>>)
      .mockResolvedValueOnce({
        data: { profile: 'core', capabilities: ['company_wiki', 'channel_feishu'], brand_name: 'Dalton' },
      } as Awaited<ReturnType<typeof api.get>>);

    const { useCapabilities } = await import('../useCapabilities');
    const { queryKeys } = await import('@/lib/queryKeys');

    const client = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
      },
    });

    function FocusProbe() {
      const caps = useCapabilities();
      return <span data-testid="feishu-cap">{String(caps.hasCapability('channel_feishu'))}</span>;
    }

    render(
      <QueryClientProvider client={client}>
        <FocusProbe />
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(mockApiGet).toHaveBeenCalledTimes(1);
    });
    expect(screen.getByTestId('feishu-cap')).toHaveTextContent('false');

    const cachedQuery = client.getQueryCache().find({ queryKey: queryKeys.dalton.capabilities() });
    expect(cachedQuery).toBeDefined();
    const observerOpts = cachedQuery?.observers[0]?.options;
    expect(observerOpts?.staleTime).toBe(60_000);
    expect(observerOpts?.refetchOnWindowFocus).toBe(true);

    // Mark stale (simulating >60s elapsed) and notify React Query focusManager -> refetches updated capabilities.
    const { focusManager } = await import('@tanstack/react-query');
    await client.invalidateQueries({ queryKey: queryKeys.dalton.capabilities(), refetchType: 'none' });
    focusManager.setFocused(false);
    focusManager.setFocused(true);

    await waitFor(() => {
      expect(mockApiGet).toHaveBeenCalledTimes(2);
      expect(screen.getByTestId('feishu-cap')).toHaveTextContent('true');
    });
  });
});

describe('useCapabilities status, capabilityState and saved answer', () => {
  type Probe = {
    status: string;
    state: (id: string) => string;
    has: (id: string) => boolean;
    retry: () => void;
  };

  async function renderProbe(daltonUi: string): Promise<{ current: Probe }> {
    vi.stubEnv('VITE_DALTON_UI', daltonUi);
    vi.stubEnv('VITE_DALTON_PROFILE', 'everflow');
    vi.resetModules();
    const { useCapabilities } = await import('../useCapabilities');
    const ref = { current: null as unknown as Probe };
    function Probe() {
      const caps = useCapabilities();
      ref.current = {
        status: caps.status,
        state: (id) => caps.capabilityState(id as never),
        has: (id) => caps.hasCapability(id as never),
        retry: caps.retry,
      };
      return <span data-testid="status">{caps.status}</span>;
    }
    render(<Probe />, { wrapper: createWrapper() });
    return ref;
  }

  function saveEntry(fingerprint: string, capabilities: string[]) {
    window.localStorage.setItem('dalton.capabilities.last', fingerprint);
    window.localStorage.setItem(
      `dalton.capabilities.${fingerprint}`,
      JSON.stringify({ profile: 'everflow', capabilities, fingerprint }),
    );
  }

  it('reports loading with unknown capabilities while the first request is in flight', async () => {
    mockApiGet.mockImplementation(() => new Promise(() => {}) as ReturnType<typeof api.get>);
    const probe = await renderProbe('true');

    expect(screen.getByTestId('status')).toHaveTextContent('loading');
    expect(probe.current.state('data_jobs')).toBe('unknown');
    // No build default stands in: `hasCapability` answers off until the server does.
    expect(probe.current.has('data_jobs')).toBe(false);
    expect(mockApiGet).toHaveBeenCalledWith('/api/v1/dalton/capabilities');
  });

  it('reports ready from the server answer and saves it under its fingerprint', async () => {
    mockApiGet.mockResolvedValue({
      data: { profile: 'everflow', capabilities: ['transcription'], fingerprint: 'fpA' },
    } as Awaited<ReturnType<typeof api.get>>);
    const probe = await renderProbe('true');

    await waitFor(() => expect(screen.getByTestId('status')).toHaveTextContent('ready'));
    expect(probe.current.state('transcription')).toBe('on');
    expect(probe.current.state('data_jobs')).toBe('off');
    expect(probe.current.has('data_jobs')).toBe(false);
    expect(window.localStorage.getItem('dalton.capabilities.last')).toBe('fpA');
    expect(JSON.parse(window.localStorage.getItem('dalton.capabilities.fpA') ?? '{}')).toEqual({
      capabilities: ['transcription'],
      fingerprint: 'fpA',
      switches: {},
    });
  });

  it('uses the saved deployment switches before the server answers, and the absent-field values with nothing saved', async () => {
    vi.stubEnv('VITE_DALTON_UI', 'true');
    vi.stubEnv('VITE_DALTON_PROFILE', 'core');
    vi.resetModules();
    mockApiGet.mockImplementation(() => new Promise(() => {}) as ReturnType<typeof api.get>);
    const { useCapabilities } = await import('../useCapabilities');

    function SwitchProbe() {
      const caps = useCapabilities();
      return (
        <span data-testid="switches">
          {JSON.stringify([
            caps.tickerLogosEnabled,
            caps.marketEnabled,
            caps.artifactCommentsEnabled,
            caps.deliveryDismissSupported,
            caps.marketWatchSkill ?? 'unknown',
          ])}
        </span>
      );
    }

    const first = render(<SwitchProbe />, { wrapper: createWrapper() });
    expect(screen.getByTestId('switches')).toHaveTextContent('[false,true,true,false,"unknown"]');
    first.unmount();

    window.localStorage.setItem('dalton.capabilities.last', 'fpS');
    window.localStorage.setItem(
      'dalton.capabilities.fpS',
      JSON.stringify({
        capabilities: [],
        fingerprint: 'fpS',
        switches: {
          ticker_logos: true,
          market_enabled: false,
          artifact_comments: false,
          delivery_dismiss_supported: true,
          market_watch_skill: 'watch-skill',
        },
      }),
    );
    vi.resetModules();
    const fresh = await import('../useCapabilities');
    function SavedSwitchProbe() {
      const caps = fresh.useCapabilities();
      return (
        <span data-testid="switches">
          {JSON.stringify([
            caps.tickerLogosEnabled,
            caps.marketEnabled,
            caps.artifactCommentsEnabled,
            caps.deliveryDismissSupported,
            caps.marketWatchSkill,
          ])}
        </span>
      );
    }
    render(<SavedSwitchProbe />, { wrapper: createWrapper() });
    expect(screen.getByTestId('switches')).toHaveTextContent('[true,false,false,true,"watch-skill"]');
  });

  it('uses the saved answer at once and keeps it when the refresh fails', async () => {
    saveEntry('fpA', ['data_jobs']);
    mockApiGet.mockRejectedValue(new Error('503'));
    const probe = await renderProbe('true');

    expect(screen.getByTestId('status')).toHaveTextContent('cached');
    expect(probe.current.state('data_jobs')).toBe('on');
    expect(probe.current.state('channel_feishu')).toBe('off');

    await waitFor(() => expect(mockApiGet).toHaveBeenCalledTimes(2), { timeout: 4000 });
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.getByTestId('status')).toHaveTextContent('cached');
    expect(probe.current.state('data_jobs')).toBe('on');
  });

  it('reports failed with unknown capabilities when retries run out and nothing is saved, and retry asks again', async () => {
    mockApiGet.mockRejectedValue(new Error('503'));
    const probe = await renderProbe('true');

    await waitFor(() => expect(screen.getByTestId('status')).toHaveTextContent('failed'), {
      timeout: 4000,
    });
    expect(probe.current.state('data_jobs')).toBe('unknown');
    expect(probe.current.state('native_oauth_sync')).toBe('unknown');

    mockApiGet.mockResolvedValue({
      data: { profile: 'everflow', capabilities: ['native_oauth_sync'], fingerprint: 'fpB' },
    } as Awaited<ReturnType<typeof api.get>>);
    probe.current.retry();
    await waitFor(() => expect(screen.getByTestId('status')).toHaveTextContent('ready'));
    expect(probe.current.state('native_oauth_sync')).toBe('on');
  });

  it('sends no request in an upstream build: upstream features on, Dalton-only capabilities off', async () => {
    saveEntry('fpA', ['data_jobs']);
    const probe = await renderProbe('false');

    expect(screen.getByTestId('status')).toHaveTextContent('upstream');
    expect(probe.current.state('native_oauth_sync')).toBe('on');
    expect(probe.current.state('data_jobs')).toBe('off');
    expect(probe.current.has('native_oauth_sync')).toBe(true);
    expect(probe.current.has('data_jobs')).toBe(false);
    probe.current.retry();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(mockApiGet).not.toHaveBeenCalled();
  });

  it('keeps ticker logos on in an upstream build, which sends no request', async () => {
    vi.stubEnv('VITE_DALTON_UI', 'false');
    vi.resetModules();
    const { useCapabilities } = await import('../useCapabilities');
    function UpstreamProbe() {
      return <span data-testid="ticker">{String(useCapabilities().tickerLogosEnabled)}</span>;
    }
    render(<UpstreamProbe />, { wrapper: createWrapper() });
    expect(screen.getByTestId('ticker')).toHaveTextContent('true');
    expect(mockApiGet).not.toHaveBeenCalled();
  });

  it('takes only the capability set from a saved entry, never its profile or brand', async () => {
    vi.stubEnv('VITE_DALTON_UI', 'true');
    vi.stubEnv('VITE_DALTON_PROFILE', 'core');
    vi.stubEnv('VITE_BRAND_NAME', '');
    vi.resetModules();
    window.localStorage.setItem('dalton.capabilities.last', 'fpA');
    window.localStorage.setItem(
      'dalton.capabilities.fpA',
      JSON.stringify({
        profile: 'everflow',
        capabilities: ['data_jobs'],
        fingerprint: 'fpA',
        brand_name: 'Everflow',
        ticker_logos: true,
      }),
    );
    mockApiGet.mockImplementation(() => new Promise(() => {}) as ReturnType<typeof api.get>);
    const { useCapabilities } = await import('../useCapabilities');

    function SavedProbe() {
      const caps = useCapabilities();
      return (
        <div>
          <span data-testid="status">{caps.status}</span>
          <span data-testid="profile">{caps.profile}</span>
          <span data-testid="brand">{caps.brandName}</span>
          <span data-testid="ticker">{String(caps.tickerLogosEnabled)}</span>
          <span data-testid="loaded">{String(caps.isLoaded)}</span>
          <span data-testid="loading">{String(caps.isLoading)}</span>
          <span data-testid="jobs">{caps.capabilityState('data_jobs')}</span>
        </div>
      );
    }
    render(<SavedProbe />, { wrapper: createWrapper() });

    expect(screen.getByTestId('status')).toHaveTextContent('cached');
    expect(screen.getByTestId('jobs')).toHaveTextContent('on');
    expect(screen.getByTestId('profile')).toHaveTextContent('core');
    expect(screen.getByTestId('brand')).toHaveTextContent('Dalton');
    expect(screen.getByTestId('ticker')).toHaveTextContent('false');
    expect(screen.getByTestId('loaded')).toHaveTextContent('false');
    // A saved set stands in for the answer, so no loading placeholder is held.
    expect(screen.getByTestId('loading')).toHaveTextContent('false');
  });

  it('ignores a corrupt saved entry without throwing', async () => {
    window.localStorage.setItem('dalton.capabilities.last', 'fpA');
    window.localStorage.setItem(
      'dalton.capabilities.fpA',
      JSON.stringify({ capabilities: ['data_jobs', 42], fingerprint: 'fpA', brand_name: { bad: 1 } }),
    );
    mockApiGet.mockImplementation(() => new Promise(() => {}) as ReturnType<typeof api.get>);
    const probe = await renderProbe('true');

    expect(screen.getByTestId('status')).toHaveTextContent('loading');
    expect(probe.current.state('data_jobs')).toBe('unknown');
  });

  it('keeps a well-formed saved set even when its other fields are odd', async () => {
    window.localStorage.setItem('dalton.capabilities.last', 'fpA');
    window.localStorage.setItem(
      'dalton.capabilities.fpA',
      JSON.stringify({ capabilities: ['data_jobs'], fingerprint: 'fpA', brand_name: 7, profile: 3 }),
    );
    mockApiGet.mockImplementation(() => new Promise(() => {}) as ReturnType<typeof api.get>);
    const probe = await renderProbe('true');

    expect(screen.getByTestId('status')).toHaveTextContent('cached');
    expect(probe.current.state('data_jobs')).toBe('on');
  });

  it('only reads the entry that matches the saved fingerprint and drops the old entry on a new fingerprint', async () => {
    window.localStorage.setItem('dalton.capabilities.last', 'fpOld');
    window.localStorage.setItem(
      'dalton.capabilities.fpOld',
      JSON.stringify({ profile: 'everflow', capabilities: ['data_jobs'], fingerprint: 'fpOther' }),
    );
    let resolveFetch!: (val: unknown) => void;
    mockApiGet.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveFetch = resolve as (val: unknown) => void;
        }) as ReturnType<typeof api.get>,
    );
    const probe = await renderProbe('true');

    // The stored entry belongs to another fingerprint, so nothing is reused.
    expect(screen.getByTestId('status')).toHaveTextContent('loading');

    saveEntry('fpOld', ['data_jobs']);
    resolveFetch({ data: { profile: 'everflow', capabilities: ['bbg'], fingerprint: 'fpNew' } });
    await waitFor(() => expect(screen.getByTestId('status')).toHaveTextContent('ready'));
    expect(probe.current.state('bbg')).toBe('on');
    expect(window.localStorage.getItem('dalton.capabilities.last')).toBe('fpNew');
    expect(window.localStorage.getItem('dalton.capabilities.fpOld')).toBeNull();
    expect(window.localStorage.getItem('dalton.capabilities.fpNew')).not.toBeNull();
  });
});
