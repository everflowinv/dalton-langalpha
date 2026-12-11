import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type React from 'react';
import { queryKeys } from '@/lib/queryKeys';
import {
  snapshotToStockPrice,
  type MarketStatusInput,
  type QuoteRow,
  type useQuotes as useQuotesFn,
} from '@/lib/quotes';
import { mergeRestQuoteRow } from '@/lib/dalton/quotes/quoteMerge';
import { WatchlistRowItem } from '@/pages/Dashboard/widgets/definitions/_holdingsPrimitives';
import type { WatchlistRow } from '@/pages/Dashboard/hooks/useWatchlistData';
import {
  BATCH1_WATCHLIST_COLUMNS,
  buildPersonalWatchlistContextText,
  flattenWatchlistCompanies,
  type WatchlistChatToolEvent,
  type WatchlistCustomColumn,
  type WatchlistMetricsResponse,
  type WatchlistViewPreset,
} from '@/lib/dalton/watchlist';
import { WatchlistAddModal } from '../components/watchlist/WatchlistAddModal';
import { WatchlistFullTable, type WatchlistFullTableProps } from '../components/watchlist/WatchlistFullTable';

const mocks = vi.hoisted(() => ({
  toast: vi.fn(),
  ws: {
    prices: new Map(),
    connectionStatus: 'connected',
    dataLevel: null,
    langalphaDataEnabled: false,
    subscribe: vi.fn(),
    unsubscribe: vi.fn(),
  },
  watchlistSummary: {
    ok: true,
    core: [
      {
        ticker: 'NVDA',
        name: 'NVIDIA Corp',
        tier: 'core' as const,
        workspace_id: 'ws-nvda',
        is_pinned: true,
        is_private: false,
      },
      {
        ticker: 'OPENAI',
        name: 'OpenAI',
        tier: 'core' as const,
        workspace_id: 'ws-oai',
        is_pinned: false,
        is_private: true,
      },
    ],
    watch: [
      {
        ticker: 'AVGO',
        name: 'Broadcom',
        tier: 'watch' as const,
        workspace_id: null,
        is_pinned: false,
        is_private: false,
      },
    ],
    radar: [
      {
        ticker: 'NET',
        name: 'Cloudflare',
        tier: 'radar' as const,
        workspace_id: null,
        is_pinned: false,
        is_private: false,
      },
    ],
    groups: [],
    stale_tickers: [],
    counts: { core: 2, watch: 1, radar: 1, total: 4, groups: 0 },
    pending_reconcile_count: 0,
  },
  watchlistMetrics: {
    ok: true,
    items: {
      NVDA: {
        ticker: 'NVDA',
        is_private: false,
        status: 'ok' as const,
        price: 138.4,
        price_source: 'snapshot' as const,
        price_ts: 1_764_151_200_000,
        currency: 'USD',
        chg_1d: 2.45,
        chg_1w: 6.1,
        chg_1m: 12.3,
        chg_3m: 25.0,
        chg_ytd: 40.5,
        chg_1y: 88.2,
        high_52w: 150,
        low_52w: 90,
        position_52w: 80.7,
        rsi_14d: 64.2,
        rsi_30d: 58.1,
        vol_ratio_5_20: 1.25,
        market_cap: 3_400_000_000_000,
        next_earnings: '2026-12-15',
      },
      OPENAI: {
        ticker: 'OPENAI',
        is_private: true,
        status: 'unlisted' as const,
        price: null,
        currency: null,
        chg_1d: null,
        chg_1w: null,
        chg_1m: null,
        chg_3m: null,
        chg_ytd: null,
        chg_1y: null,
        high_52w: null,
        low_52w: null,
        position_52w: null,
        rsi_14d: null,
        rsi_30d: null,
        vol_ratio_5_20: null,
        market_cap: null,
        next_earnings: null,
      },
    },
    pending_symbols: [],
    as_of: '2026-11-26T10:00:00Z',
  },
  capturedChatProps: [] as Array<{
    watchlistContext?: string | null;
    onWatchlistToolResult?: ((event: WatchlistChatToolEvent) => void) | null;
    scope: string;
    symbol: string;
    interval?: string;
    activeWorkspaceId?: string | null;
    selectedWorkspaceId?: string | null;
    workspaces?: Array<{ workspace_id: string; name: string }>;
    onReturnToChat?: () => void;
    onScopeChange?: (scope: 'all' | 'workspace') => void;
    onWorkspaceChange?: (id: string) => void;
    onJumpToChart?: (symbol: string, timeframe: string) => void;
  }>,
  chatPanelExtra: null as ((props: {
    scope: 'all' | 'workspace';
    symbol: string;
    interval?: string;
    activeWorkspaceId?: string | null;
    selectedWorkspaceId?: string | null;
    workspaces?: Array<{ workspace_id: string; name: string }>;
    onScopeChange?: (scope: 'all' | 'workspace') => void;
    onWorkspaceChange?: (id: string) => void;
    onJumpToChart?: (symbol: string, timeframe: string) => void;
    onWatchlistToolResult?: ((event: WatchlistChatToolEvent) => void) | null;
  }) => React.ReactNode) | null,
  activeWorkspaceObj: { workspace_id: 'home-ws', name: 'Home', is_home: true, is_shared: false } as Record<string, unknown>,
  isColleague: false,
  isMobile: false,
  previewMutateMock: vi.fn(),
  mutateWatchlistMock: vi.fn(),
  customColumnsList: [] as WatchlistCustomColumn[],
  savedViewsList: [] as WatchlistViewPreset[],
  createWatchlistViewMock: vi.fn(),
  updateWatchlistViewMock: vi.fn(),
  deleteWatchlistViewMock: vi.fn(),
  deleteCustomColumnMock: vi.fn(),
  exportWatchlistCsvMock: vi.fn(),
  metricsOverride: null as {
    data: WatchlistMetricsResponse | undefined;
    isLoading: boolean;
    isError: boolean;
    isSuccess: boolean;
  } | null,
  liveQuotes: {} as Record<string, QuoteRow | undefined>,
  liveQuotesLoading: false,
  useQuotesMock: vi.fn<typeof useQuotesFn>(),
}));

vi.mock('@/config/brand', () => ({
  DALTON_PROFILE: 'core',
  isCoreProfileBuild: true,
  BRAND_NAME: 'Dalton',
  BRAND_MARK: 'langalpha',
  isDaltonBuild: true,
  faviconHref: () => '/logo-favicon.svg',
}));

vi.mock('@/hooks/useIsMobile', () => ({
  useIsMobile: () => mocks.isMobile,
  getIsMobileSnapshot: () => mocks.isMobile,
}));

vi.mock('@/components/ui/use-toast', () => ({
  toast: mocks.toast,
  useToast: () => ({ toast: mocks.toast }),
}));

vi.mock('@/lib/framer', async (importActual) => ({
  ...(await importActual<Record<string, unknown>>()),
  AnimatePresence: ({ children }: { children?: React.ReactNode }) => <>{children}</>,
}));

vi.mock('@/lib/dalton/watchlist', async (importActual) => {
  const actual = await importActual<typeof import('@/lib/dalton/watchlist')>();
  return {
    ...actual,
    fetchPersonalWatchlist: vi.fn(async () => mocks.watchlistSummary),
    fetchPersonalWatchlistMetrics: vi.fn(async () => mocks.watchlistMetrics),
    previewWatchlistMutation: (...args: unknown[]) => mocks.previewMutateMock(...args),
    mutateWatchlist: (...args: unknown[]) => mocks.mutateWatchlistMock(...args),
    createWatchlistView: (...args: unknown[]) => mocks.createWatchlistViewMock(...args),
    updateWatchlistView: (...args: unknown[]) => mocks.updateWatchlistViewMock(...args),
    deleteWatchlistView: (...args: unknown[]) => mocks.deleteWatchlistViewMock(...args),
    deleteWatchlistCustomColumn: (...args: unknown[]) => mocks.deleteCustomColumnMock(...args),
    exportWatchlistCsv: (...args: unknown[]) => mocks.exportWatchlistCsvMock(...args),
    usePersonalWatchlist: () => ({
      data: mocks.watchlistSummary,
      isLoading: false,
      isError: false,
      isSuccess: true,
      refetch: vi.fn(),
    }),
    usePersonalWatchlistMetrics: () =>
      mocks.metricsOverride ?? {
        data: mocks.watchlistMetrics,
        isLoading: false,
        isError: false,
        isSuccess: true,
      },
    useWatchlistCustomColumns: () => ({
      data: {
        ok: true,
        columns: mocks.customColumnsList,
        count: mocks.customColumnsList.length,
      },
      isLoading: false,
      isError: false,
      isSuccess: true,
    }),
    useWatchlistViews: () => ({
      data: {
        ok: true,
        views: mocks.savedViewsList,
        count: mocks.savedViewsList.length,
      },
      isLoading: false,
      isError: false,
      isSuccess: true,
    }),
  };
});

vi.mock('@/lib/quotes', async (importActual) => {
  const actual = await importActual<typeof import('@/lib/quotes')>();
  return {
    ...actual,
    useQuotes: (...args: Parameters<typeof actual.useQuotes>) => {
      mocks.useQuotesMock(...args);
      return {
        quotes: mocks.liveQuotes,
        pending: {},
        isLoading: mocks.liveQuotesLoading,
        isFetching: mocks.liveQuotesLoading,
        refetch: vi.fn<() => void>(),
      };
    },
  };
});

vi.mock('@/hooks/useWorkspace', () => ({
  useWorkspace: () => ({ data: mocks.activeWorkspaceObj }),
}));

vi.mock('../../ChatAgent/components/dalton/TeamSharing', () => ({
  useTeamReadOnly: () => ({ isColleague: mocks.isColleague, isReadOnly: mocks.isColleague }),
}));

vi.mock('../components/StockHeader', () => ({ default: () => <div data-testid="stock-header" /> }));
vi.mock('../components/MarketChart', () => ({
  default: ({
    symbol,
    interval,
    onIntervalChange,
    toolbarLead,
  }: {
    symbol: string;
    interval: string;
    onIntervalChange?: (iv: string) => void;
    toolbarLead?: React.ReactNode;
  }) => (
    <div data-testid="market-chart" data-symbol={symbol} data-interval={interval}>
      {toolbarLead}
      <button type="button" data-testid="switch-tf-4h" onClick={() => onIntervalChange?.('4hour')}>
        4h
      </button>
    </div>
  ),
}));
vi.mock('../components/MarketChatPanel', () => ({
  default: (props: {
    watchlistContext?: string | null;
    onWatchlistToolResult?: ((event: WatchlistChatToolEvent) => void) | null;
    scope: 'all' | 'workspace';
    symbol: string;
    interval?: string;
    activeWorkspaceId?: string | null;
    selectedWorkspaceId?: string | null;
    workspaces?: Array<{ workspace_id: string; name: string }>;
    onReturnToChat?: () => void;
    onScopeChange?: (scope: 'all' | 'workspace') => void;
    onWorkspaceChange?: (id: string) => void;
    onJumpToChart?: (symbol: string, timeframe: string) => void;
  }) => {
    mocks.capturedChatProps.push({
      watchlistContext: props.watchlistContext,
      onWatchlistToolResult: props.onWatchlistToolResult,
      scope: props.scope,
      symbol: props.symbol,
      interval: props.interval,
      activeWorkspaceId: props.activeWorkspaceId,
      selectedWorkspaceId: props.selectedWorkspaceId,
      workspaces: props.workspaces,
      onReturnToChat: props.onReturnToChat,
      onScopeChange: props.onScopeChange,
      onWorkspaceChange: props.onWorkspaceChange,
      onJumpToChart: props.onJumpToChart,
    });
    return (
      <div
        data-testid="market-chat-panel"
        data-has-watchlist-ctx={String(Boolean(props.watchlistContext))}
        data-has-return={String(Boolean(props.onReturnToChat))}
      >
        {mocks.chatPanelExtra ? mocks.chatPanelExtra(props) : null}
      </div>
    );
  },
}));
vi.mock('../components/quoteList/QuoteList', () => ({ QuoteList: () => null }));
vi.mock('../components/quoteList/QuoteListDrawer', () => ({ QuoteListDrawer: () => null }));
vi.mock('../components/CompanyOverviewPanel', () => ({ default: () => null }));
vi.mock('../contexts/MarketDataWSContext', () => ({
  MarketDataWSProvider: ({ children }: { children?: React.ReactNode }) => <>{children}</>,
  useMarketDataWSContext: () => mocks.ws,
}));
vi.mock('../hooks/useStockData', () => ({
  useStockData: () => ({
    stockInfo: null,
    realTimePrice: null,
    snapshotData: null,
    overviewData: null,
    overviewLoading: false,
    overlayData: null,
    marketStatus: null,
  }),
}));
vi.mock('../hooks/useStockQuoteModel', () => ({ useStockQuoteModel: () => ({}) }));
vi.mock('../hooks/useChartLegendSlots', () => ({ useChartLegendSlots: () => ({ toolbarLead: null }) }));
vi.mock('../hooks/useRestoredWorkspace', async () => {
  const { useState } = await import('react');
  const defaultWorkspaces = [
    { workspace_id: 'ws-1', name: 'Workspace 1' },
    { workspace_id: 'ws-2', name: 'Workspace 2' },
  ];
  return {
    useRestoredWorkspace: ({ linkedId }: { linkedId?: string | null }) => {
      const [selectedWorkspaceId, setSelectedWorkspaceId] = useState<string | null>(linkedId || 'ws-1');
      return {
        selectedWorkspaceId,
        pending: false,
        select: setSelectedWorkspaceId,
        workspaces: defaultWorkspaces,
      };
    },
  };
});
vi.mock('@/hooks/useWorkspaces', () => ({
  useWorkspaces: () => ({
    data: {
      workspaces: [
        { workspace_id: 'ws-1', name: 'Workspace 1' },
        { workspace_id: 'ws-2', name: 'Workspace 2' },
      ],
      total: 2,
    },
    isFetchedAfterMount: true,
    isSuccess: true,
  }),
}));
vi.mock('@/pages/ChatAgent/utils/api', async (importActual) => ({
  ...(await importActual<Record<string, unknown>>()),
  getSkills: vi.fn().mockResolvedValue([]),
  getModelMetadata: vi.fn().mockResolvedValue({}),
  getHomeWorkspace: vi.fn().mockResolvedValue({ workspace_id: 'home-ws', status: 'running', is_home: true }),
}));

import { SidebarRevealContext } from '@/components/Sidebar/sidebarRevealContext';
import { useToolbarItems } from '@/components/ui/chat-input.toolbar';
import type { Workspace as ComposerWorkspace } from '@/components/ui/chat-input.types';
import { InlineChartLayerCard } from '@/packs/finance/chat/InlineChartLayerCard';
import { ChartSurfaceContext } from '@/packs/finance/chat/ChartSurfaceContext';
import MarketView from '../MarketView';
import { useMarketThreadRoute } from '../hooks/useMarketThreadRoute';
import { resetLayerViewForTesting } from '../stores/layerViewStore';
import { savePref } from '../utils/prefs';

function LocationProbe() {
  const loc = useLocation();
  const nav = useNavigate();
  return (
    <div>
      <span data-testid="loc-display">{loc.pathname + loc.search + loc.hash}</span>
      <button type="button" data-testid="history-back" onClick={() => nav(-1)}>back</button>
      <button type="button" data-testid="history-forward" onClick={() => nav(1)}>forward</button>
    </div>
  );
}

function renderAt(initialEntries: string[], marketStatus: MarketStatusInput = null) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  qc.setQueryData(queryKeys.workspaces.home(), { workspace_id: 'home-ws', is_home: true });
  qc.setQueryData(['portfolioHoldings'], [{ symbol: 'NVDA' }]);
  qc.setQueryData(queryKeys.marketStatus(), marketStatus);
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={initialEntries}>
        <LocationProbe />
        <Routes>
          <Route path="/market" element={<MarketView />} />
          <Route path="/settings" element={<div data-testid="settings-route" />} />
          <Route path="/chat/*" element={<div data-testid="chat-route" />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('MarketView personal watchlist route & deep-link navigation', () => {
  beforeEach(() => {
    mocks.capturedChatProps = [];
    mocks.chatPanelExtra = null;
    mocks.isColleague = false;
    mocks.isMobile = false;
    mocks.activeWorkspaceObj = { workspace_id: 'home-ws', name: 'Home', is_home: true, is_shared: false };
    mocks.metricsOverride = null;
    mocks.liveQuotes = {};
    mocks.liveQuotesLoading = false;
    mocks.customColumnsList = [];
    mocks.savedViewsList = [];
    mocks.createWatchlistViewMock.mockReset();
    mocks.updateWatchlistViewMock.mockReset();
    mocks.deleteWatchlistViewMock.mockReset();
    mocks.deleteCustomColumnMock.mockReset();
    mocks.exportWatchlistCsvMock.mockReset();
    mocks.previewMutateMock.mockReset();
    mocks.mutateWatchlistMock.mockReset();
    mocks.toast.mockReset();
    mocks.useQuotesMock.mockClear();
    resetLayerViewForTesting();
    localStorage.clear();
    sessionStorage.clear();
  });

  it('opens full WatchlistWorkspace at /market, navigates to /market?symbol=NVDA, and supports Back/Forward', async () => {
    renderAt(['/market']);

    // Full watchlist view renders without auto-jumping to a chart
    expect(await screen.findByTestId('watchlist-workspace')).toBeTruthy();
    expect(screen.queryByTestId('market-chart')).toBeNull();
    expect(await screen.findByTestId('watchlist-row-NVDA')).toBeTruthy();
    expect(screen.getByTestId('watchlist-row-OPENAI')).toBeTruthy();
    expect(screen.getByTestId('watchlist-row-NET')).toBeTruthy();

    // Private chat receives watchlist context automatically
    const chatPanel = screen.getByTestId('market-chat-panel');
    expect(chatPanel.getAttribute('data-has-watchlist-ctx')).toBe('true');

    // Column picker only exposes Batch-1 base columns (no FY1 P/E etc.)
    fireEvent.click(screen.getByRole('button', { name: /列配置|Columns/i }));
    const checkboxes = screen.getAllByRole('checkbox');
    expect(checkboxes.length).toBe(BATCH1_WATCHLIST_COLUMNS.length);

    // Clicking NVDA pushes `/market?symbol=NVDA` and opens K-line view with `?symbol=NVDA` preserved
    fireEvent.click(screen.getByTestId('watchlist-row-NVDA'));
    await waitFor(() => {
      expect(screen.getByTestId('market-chart')).toBeTruthy();
    });
    expect(screen.getByTestId('market-chart').getAttribute('data-symbol')).toBe('NVDA');
    expect(screen.getByTestId('loc-display').textContent).toBe('/market?symbol=NVDA');

    // Browser Back returns to `/market` full watchlist; Forward returns to `/market?symbol=NVDA`
    fireEvent.click(screen.getByTestId('history-back'));
    await waitFor(() => {
      expect(screen.getByTestId('watchlist-workspace')).toBeTruthy();
    });
    expect(screen.getByTestId('loc-display').textContent).toBe('/market');

    fireEvent.click(screen.getByTestId('history-forward'));
    await waitFor(() => {
      expect(screen.getByTestId('market-chart')).toBeTruthy();
    });
    expect(screen.getByTestId('loc-display').textContent).toBe('/market?symbol=NVDA');
  });

  it('preserves symbol, tf, ws, thread, and returnTo while consuming one-shot comment param on deep-link', async () => {
    renderAt(['/market?symbol=NVDA&tf=1hour&ws=ws-7&thread=th-9&returnTo=/chat/t/th-9&comment=c-1']);

    await waitFor(() => {
      expect(screen.getByTestId('market-chart')).toBeTruthy();
    });
    expect(screen.getByTestId('market-chart').getAttribute('data-symbol')).toBe('NVDA');
    expect(screen.getByTestId('market-chart').getAttribute('data-interval')).toBe('1hour');
    expect(screen.getByTestId('market-chat-panel').getAttribute('data-has-return')).toBe('true');

    await waitFor(() => {
      const locText = screen.getByTestId('loc-display').textContent || '';
      expect(locText).toContain('symbol=NVDA');
      expect(locText).toContain('tf=1hour');
      expect(locText).toContain('thread=th-9');
      expect(locText).toContain('ws=ws-7');
      expect(locText).toContain('returnTo=%2Fchat%2Ft%2Fth-9');
      expect(locText).not.toContain('comment=');
    });
  });

  it('withholds watchlistContext from MarketChatPanel in shared/colleague sessions', async () => {
    mocks.isColleague = true;
    mocks.activeWorkspaceObj = { workspace_id: 'ws-shared', name: 'Team WS', is_shared: true };

    renderAt(['/market?ws=ws-shared']);
    expect(await screen.findByTestId('watchlist-row-NVDA')).toBeTruthy();
    const chatPanel = screen.getByTestId('market-chat-panel');
    expect(chatPanel.getAttribute('data-has-watchlist-ctx')).toBe('false');
  });

  it('r4: normalizes nested workspace.workspace_id, persists search/sort/tf URL, and restores list via Back button', async () => {
    // 1. Nested workspace.workspace_id normalized into top-level workspace_id
    const flat = flattenWatchlistCompanies({
      ...mocks.watchlistSummary,
      watch: [
        {
          ticker: 'TSM',
          name: 'TSMC',
          tier: 'watch',
          workspace: { workspace_id: 'ws-nested-tsm', status: 'active' },
        },
      ],
    });
    expect(flat.find((c) => c.ticker === 'TSM')?.workspace_id).toBe('ws-nested-tsm');

    // 2. Full-roster summary included in watchlist context beyond 120 rows
    const ctxText = buildPersonalWatchlistContextText(
      flat,
      mocks.watchlistMetrics.items,
      'all',
      {
        total_count: 150,
        listed_count: 149,
        private_count: 1,
        tier_counts: { core: 50, watch: 50, radar: 50 },
        lowest_rsi_14d: [{ ticker: 'SNOW', rsi_14d: 21.3 }],
        highest_rsi_14d: [{ ticker: 'NVDA', rsi_14d: 78.1 }],
        top_gainers_1d: [],
        top_losers_1d: [],
        upcoming_earnings: [{ ticker: 'SNOW', date: '2026-12-03' }],
      },
    );
    expect(ctxText).toContain('SNOW(21.3)');
    expect(ctxText).toContain('SNOW(2026-12-03)');

    // 3. Search filter & tf URL persist across list <-> chart navigation
    renderAt(['/market']);
    const searchInput = await screen.findByRole('searchbox');
    fireEvent.change(searchInput, { target: { value: 'NVDA' } });
    expect(screen.getByTestId('watchlist-row-NVDA')).toBeTruthy();
    expect(screen.queryByTestId('watchlist-row-NET')).toBeNull();

    // Jump to chart, switch timeframe -> `?tf=4hour` written to URL
    fireEvent.click(screen.getByTestId('watchlist-row-NVDA'));
    await waitFor(() => expect(screen.getByTestId('market-chart')).toBeTruthy());
    fireEvent.click(screen.getByTestId('switch-tf-4h'));
    await waitFor(() => {
      expect(screen.getByTestId('loc-display').textContent).toContain('tf=4hour');
    });

    // Click BackToWatchlistButton -> returns to /market with search query restored!
    fireEvent.click(screen.getByTestId('back-to-watchlist-btn'));
    await waitFor(() => expect(screen.getByTestId('watchlist-workspace')).toBeTruthy());
    expect((screen.getByRole('searchbox') as HTMLInputElement).value).toBe('NVDA');
  });

  it('r4: WatchlistAddModal submits raw request without snapshot_id on exempt add, and snapshot_id on confirmable add', async () => {
    mocks.previewMutateMock.mockReset();
    mocks.mutateWatchlistMock.mockReset();

    // Exempt 1-ticker add: no snapshot_id sent!
    mocks.previewMutateMock.mockResolvedValueOnce({
      ok: true,
      action: null,
      raw_action: 'add',
      snapshot_id: null,
      requires_confirmation: false,
      target_tickers: ['PLTR'],
      target_tier: 'watch',
      affected_tickers: [{ ticker: 'PLTR', new_tier: 'watch' }],
      affected_workspaces: [],
      task_summary: {},
    });
    mocks.mutateWatchlistMock.mockResolvedValueOnce({ ok: true, added_tickers: ['PLTR'] });

    const onSuccess = vi.fn();
    const onClose = vi.fn();
    const { rerender } = render(<WatchlistAddModal open={true} onClose={onClose} onSuccess={onSuccess} />);
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'PLTR' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    await waitFor(() => expect(mocks.mutateWatchlistMock).toHaveBeenCalledTimes(1));
    expect(mocks.mutateWatchlistMock).toHaveBeenCalledWith({
      action: 'add',
      tickers: ['PLTR'],
      tier: 'watch',
    });

    // Confirmable add (>5 tickers): submits ONLY action + server snapshot_id
    mocks.previewMutateMock.mockResolvedValueOnce({
      ok: true,
      action: 'watchlist_batch_add',
      raw_action: 'add',
      snapshot_id: 'snap-uuid-123',
      requires_confirmation: true,
      target_tickers: ['A1', 'A2', 'A3', 'A4', 'A5', 'A6'],
      target_tier: 'watch',
      affected_tickers: [{ ticker: 'A1', new_tier: 'watch' }],
      affected_workspaces: [],
      task_summary: {},
    });
    mocks.mutateWatchlistMock.mockResolvedValueOnce({ ok: true, added_tickers: ['A1'] });
    rerender(<WatchlistAddModal open={true} onClose={onClose} onSuccess={onSuccess} />);
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'A1,A2,A3,A4,A5,A6' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    const confirmBtn = await screen.findByRole('button', { name: /确认执行|Confirm/i });
    fireEvent.click(confirmBtn);
    await waitFor(() => expect(mocks.mutateWatchlistMock).toHaveBeenCalledTimes(2));
    expect(mocks.mutateWatchlistMock).toHaveBeenLastCalledWith({
      action: 'add',
      snapshot_id: 'snap-uuid-123',
    });
  });

  it('WatchlistAddModal stays open while a request is in flight and still closes on success', async () => {
    mocks.previewMutateMock.mockReset();
    mocks.mutateWatchlistMock.mockReset();
    let resolvePreview: (value: unknown) => void = () => {};
    mocks.previewMutateMock.mockReturnValueOnce(new Promise((resolve) => { resolvePreview = resolve; }));
    mocks.mutateWatchlistMock.mockResolvedValueOnce({ ok: true, added_tickers: ['PLTR'] });

    const onSuccess = vi.fn();
    const onClose = vi.fn();
    render(<WatchlistAddModal open={true} onClose={onClose} onSuccess={onSuccess} />);
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'PLTR' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    await waitFor(() => expect(mocks.previewMutateMock).toHaveBeenCalledTimes(1));

    // Esc, X and Cancel all wait for the request
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
    fireEvent.click(screen.getByRole('button', { name: /^(关闭|Close)$/i }));
    const cancelBtn = screen.getByRole('button', { name: /取消|Cancel/i }) as HTMLButtonElement;
    expect(cancelBtn.disabled).toBe(true);
    fireEvent.click(cancelBtn);
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByRole('dialog')).toBeTruthy();

    await act(async () => {
      resolvePreview({
        ok: true,
        action: null,
        raw_action: 'add',
        snapshot_id: null,
        requires_confirmation: false,
        target_tickers: ['PLTR'],
        target_tier: 'watch',
        affected_tickers: [{ ticker: 'PLTR', new_tier: 'watch' }],
        affected_workspaces: [],
        task_summary: {},
      });
    });
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(onSuccess).toHaveBeenCalledTimes(1);
  });

  it('WatchlistAddModal drops the reply to a request made before the dialog was closed and reopened', async () => {
    mocks.previewMutateMock.mockReset();
    mocks.mutateWatchlistMock.mockReset();
    let resolvePreview: (value: unknown) => void = () => {};
    mocks.previewMutateMock.mockReturnValueOnce(new Promise((resolve) => { resolvePreview = resolve; }));

    const onSuccess = vi.fn();
    const onClose = vi.fn();
    const { rerender } = render(<WatchlistAddModal open={true} onClose={onClose} onSuccess={onSuccess} />);
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'PLTR' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    await waitFor(() => expect(mocks.previewMutateMock).toHaveBeenCalledTimes(1));

    rerender(<WatchlistAddModal open={false} onClose={onClose} onSuccess={onSuccess} />);
    rerender(<WatchlistAddModal open={true} onClose={onClose} onSuccess={onSuccess} />);
    await act(async () => {
      resolvePreview({
        ok: true,
        action: null,
        raw_action: 'add',
        snapshot_id: null,
        requires_confirmation: false,
        target_tickers: ['PLTR'],
        target_tier: 'watch',
        affected_tickers: [{ ticker: 'PLTR', new_tier: 'watch' }],
        affected_workspaces: [],
        task_summary: {},
      });
    });

    expect(mocks.mutateWatchlistMock).not.toHaveBeenCalled();
    expect(onSuccess).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe('');
    expect((screen.getByRole('button', { name: /取消|Cancel/i }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('WatchlistAddModal on phones keeps touches from reaching the sheet swipe only while a request is in flight', async () => {
    mocks.isMobile = true;
    mocks.previewMutateMock.mockReset();
    mocks.mutateWatchlistMock.mockReset();
    let rejectPreview: (reason: unknown) => void = () => {};
    mocks.previewMutateMock.mockReturnValueOnce(new Promise((_resolve, reject) => { rejectPreview = reject; }));

    render(<WatchlistAddModal open={true} onClose={vi.fn()} onSuccess={vi.fn()} />);
    const textarea = screen.getByRole('textbox');
    // The sheet's swipe listens on its scroll area, the textarea's ancestor inside the sheet
    const scrollArea = textarea.closest('[data-slot="dialog"] > div:nth-child(2)') as HTMLElement;
    expect(scrollArea).toBeTruthy();
    const seen = vi.fn();
    scrollArea.addEventListener('touchstart', seen);

    fireEvent.touchStart(textarea, { touches: [{ clientX: 0, clientY: 10 }], changedTouches: [{ clientX: 0, clientY: 10 }] });
    expect(seen).toHaveBeenCalledTimes(1);

    fireEvent.change(textarea, { target: { value: 'PLTR' } });
    fireEvent.submit(textarea.closest('form')!);
    await waitFor(() => expect(mocks.previewMutateMock).toHaveBeenCalledTimes(1));
    fireEvent.touchStart(textarea, { touches: [{ clientX: 0, clientY: 10 }], changedTouches: [{ clientX: 0, clientY: 10 }] });
    expect(seen).toHaveBeenCalledTimes(1);

    // A failed request gives the swipe back, and the form can be sent again
    await act(async () => {
      rejectPreview(new Error('boom'));
    });
    fireEvent.touchStart(textarea, { touches: [{ clientX: 0, clientY: 10 }], changedTouches: [{ clientX: 0, clientY: 10 }] });
    expect(seen).toHaveBeenCalledTimes(2);
    expect((screen.getByRole('button', { name: /取消|Cancel/i }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('WatchlistAddModal sends nothing after it unmounts with a preview still out', async () => {
    mocks.previewMutateMock.mockReset();
    mocks.mutateWatchlistMock.mockReset();
    let resolvePreview: (value: unknown) => void = () => {};
    mocks.previewMutateMock.mockReturnValueOnce(new Promise((resolve) => { resolvePreview = resolve; }));
    mocks.mutateWatchlistMock.mockResolvedValue({ ok: true, added_tickers: ['PLTR'] });

    const onSuccess = vi.fn();
    const onClose = vi.fn();
    const { unmount } = render(<WatchlistAddModal open={true} onClose={onClose} onSuccess={onSuccess} />);
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'PLTR' } });
    fireEvent.submit(screen.getByRole('textbox').closest('form')!);
    await waitFor(() => expect(mocks.previewMutateMock).toHaveBeenCalledTimes(1));

    unmount();
    await act(async () => {
      resolvePreview({
        ok: true,
        action: null,
        raw_action: 'add',
        snapshot_id: null,
        requires_confirmation: false,
        target_tickers: ['PLTR'],
        target_tier: 'watch',
        affected_tickers: [{ ticker: 'PLTR', new_tier: 'watch' }],
        affected_workspaces: [],
        task_summary: {},
      });
    });

    expect(mocks.mutateWatchlistMock).not.toHaveBeenCalled();
    expect(onSuccess).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it('WatchlistAddModal on phones keeps stopping a touch begun while busy until it ends, though the request ends first', async () => {
    mocks.isMobile = true;
    mocks.previewMutateMock.mockReset();
    mocks.mutateWatchlistMock.mockReset();
    let rejectPreview: (reason: unknown) => void = () => {};
    mocks.previewMutateMock.mockReturnValueOnce(new Promise((_resolve, reject) => { rejectPreview = reject; }));

    const onClose = vi.fn();
    render(<WatchlistAddModal open={true} onClose={onClose} onSuccess={vi.fn()} />);
    const textarea = screen.getByRole('textbox');
    const scrollArea = textarea.closest('[data-slot="dialog"] > div:nth-child(2)') as HTMLElement;
    expect(scrollArea).toBeTruthy();
    const seen = vi.fn();
    for (const type of ['touchstart', 'touchmove', 'touchend']) scrollArea.addEventListener(type, seen);

    fireEvent.change(textarea, { target: { value: 'PLTR' } });
    fireEvent.submit(textarea.closest('form')!);
    await waitFor(() => expect(mocks.previewMutateMock).toHaveBeenCalledTimes(1));

    // The finger goes down while busy, the request fails, then the same finger pulls down and lifts
    fireEvent.touchStart(textarea, { touches: [{ clientX: 0, clientY: 10 }], changedTouches: [{ clientX: 0, clientY: 10 }] });
    await act(async () => {
      rejectPreview(new Error('boom'));
    });
    expect((screen.getByRole('button', { name: /取消|Cancel/i }) as HTMLButtonElement).disabled).toBe(false);
    fireEvent.touchMove(textarea, { touches: [{ clientX: 0, clientY: 400 }], changedTouches: [{ clientX: 0, clientY: 400 }] });
    fireEvent.touchEnd(textarea, { touches: [] });
    expect(seen).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByRole('dialog')).toBeTruthy();

    // The next gesture reaches the swipe again
    fireEvent.touchStart(textarea, { touches: [{ clientX: 0, clientY: 10 }], changedTouches: [{ clientX: 0, clientY: 10 }] });
    expect(seen).toHaveBeenCalledTimes(1);
  });

  it('b2: toolbar Tier Policies button navigates to /settings?tab=coverage#dalton-tier-policies and renders all 7 valuation states', async () => {
    const prevSummary = mocks.watchlistSummary;
    const prevMetrics = mocks.watchlistMetrics;
    (mocks as unknown as Record<string, unknown>).watchlistSummary = {
      ok: true,
      core: [
        { ticker: 'NVDA', name: 'NVIDIA', tier: 'core', is_private: false },
        { ticker: 'LOSS', name: 'Loss Co', tier: 'core', is_private: false },
        { ticker: 'XYZADR', name: 'Unverified ADR', tier: 'core', is_private: false },
        { ticker: 'STALECO', name: 'Stale Co', tier: 'core', is_private: false },
        { ticker: 'LIMIT429', name: 'Rate Limited', tier: 'core', is_private: false },
        { ticker: 'NOCOV', name: 'No Coverage', tier: 'core', is_private: false },
        { ticker: 'SPCX', name: 'SpaceX', tier: 'core', is_private: true },
      ],
      watch: [],
      radar: [],
      groups: [],
      stale_tickers: [],
      counts: { core: 7, watch: 0, radar: 0, total: 7, groups: 0 },
      pending_reconcile_count: 0,
    };
    (mocks as unknown as Record<string, unknown>).watchlistMetrics = {
      ok: true,
      pending_symbols: [],
      as_of: '2026-11-26T12:00:00Z',
      items: {
        NVDA: {
          ticker: 'NVDA', is_private: false, status: 'ok', price: 135, currency: 'USD',
          chg_1d: 1, chg_1w: 2, chg_1m: 3, chg_3m: 4, chg_ytd: 5, chg_1y: 10,
          high_52w: 150, low_52w: 90, position_52w: 75, rsi_14d: 60, rsi_30d: 58,
          vol_ratio_5_20: 1.1, market_cap: 3e12, next_earnings: '2026-12-01',
          pe_fy1: 30.0, pe_fy2: 24.5, eps_growth_fy2: 22.4,
          valuation: {
            fy1_eps: 4.5, fy2_eps: 5.51, fy1_end: '2027-01-31', fy2_end: '2028-01-31',
            estimate_currency: 'USD', quote_currency: 'USD', shares_per_quote_unit: 1,
            unit_verified: true, analyst_count: 42, provider: 'yfinance', as_of: '2026-11-26T12:00:00Z',
            status: 'ok', pe_fy1: 30.0, pe_fy2: 24.5, eps_growth_fy2: 22.4,
            pe_fy1_status: 'ok', pe_fy2_status: 'ok', eps_growth_fy2_status: 'ok',
          },
        },
        LOSS: {
          ticker: 'LOSS', is_private: false, status: 'ok', price: 20, currency: 'USD',
          chg_1d: -1, chg_1w: 0, chg_1m: 0, chg_3m: 0, chg_ytd: 0, chg_1y: 0,
          high_52w: 30, low_52w: 10, position_52w: 50, rsi_14d: 45, rsi_30d: 45,
          vol_ratio_5_20: 1, market_cap: 1e9, next_earnings: null,
          pe_fy1: null, pe_fy2: null, eps_growth_fy2: null,
          valuation: {
            fy1_eps: -1.5, fy2_eps: -0.5, fy1_end: '2026-12-31', fy2_end: '2027-12-31',
            estimate_currency: 'USD', quote_currency: 'USD', shares_per_quote_unit: 1,
            unit_verified: true, analyst_count: 5, provider: 'yfinance', as_of: '2026-11-26T12:00:00Z',
            status: 'loss', pe_fy1: null, pe_fy2: null, eps_growth_fy2: null,
            pe_fy1_status: 'loss', pe_fy2_status: 'loss', eps_growth_fy2_status: 'loss',
          },
        },
        XYZADR: {
          ticker: 'XYZADR', is_private: false, status: 'ok', price: 25, currency: 'USD',
          chg_1d: 0, chg_1w: 0, chg_1m: 0, chg_3m: 0, chg_ytd: 0, chg_1y: 0,
          high_52w: 30, low_52w: 20, position_52w: 50, rsi_14d: 50, rsi_30d: 50,
          vol_ratio_5_20: 1, market_cap: 5e9, next_earnings: null,
          pe_fy1: null, pe_fy2: null, eps_growth_fy2: null,
          valuation: {
            fy1_eps: 10, fy2_eps: 12, fy1_end: '2026-12-31', fy2_end: '2027-12-31',
            estimate_currency: 'JPY', quote_currency: 'USD', shares_per_quote_unit: null,
            unit_verified: false, analyst_count: 3, provider: 'yfinance', as_of: '2026-11-26T12:00:00Z',
            status: 'unit_unverified', pe_fy1: null, pe_fy2: null, eps_growth_fy2: null,
            pe_fy1_status: 'unit_unverified', pe_fy2_status: 'unit_unverified', eps_growth_fy2_status: 'unit_unverified',
          },
        },
        STALECO: {
          ticker: 'STALECO', is_private: false, status: 'ok', price: 100, currency: 'USD',
          chg_1d: 0, chg_1w: 0, chg_1m: 0, chg_3m: 0, chg_ytd: 0, chg_1y: 0,
          high_52w: 110, low_52w: 90, position_52w: 50, rsi_14d: 50, rsi_30d: 50,
          vol_ratio_5_20: 1, market_cap: 5e9, next_earnings: null,
          pe_fy1: 18.2, pe_fy2: 15.6, eps_growth_fy2: 16.7,
          valuation: {
            fy1_eps: 5.5, fy2_eps: 6.4, fy1_end: '2026-12-31', fy2_end: '2027-12-31',
            estimate_currency: 'USD', quote_currency: 'USD', shares_per_quote_unit: 1,
            unit_verified: true, analyst_count: 10, provider: 'yfinance', as_of: '2026-11-20T00:00:00Z',
            status: 'stale', pe_fy1: 18.2, pe_fy2: 15.6, eps_growth_fy2: 16.7,
            pe_fy1_status: 'stale', pe_fy2_status: 'stale', eps_growth_fy2_status: 'stale',
          },
        },
        LIMIT429: {
          ticker: 'LIMIT429', is_private: false, status: 'ok', price: 50, currency: 'USD',
          chg_1d: 0, chg_1w: 0, chg_1m: 0, chg_3m: 0, chg_ytd: 0, chg_1y: 0,
          high_52w: 60, low_52w: 40, position_52w: 50, rsi_14d: 50, rsi_30d: 50,
          vol_ratio_5_20: 1, market_cap: 5e9, next_earnings: null,
          pe_fy1: null, pe_fy2: null, eps_growth_fy2: null,
          valuation: {
            fy1_eps: null, fy2_eps: null, fy1_end: null, fy2_end: null,
            estimate_currency: null, quote_currency: 'USD', shares_per_quote_unit: null,
            unit_verified: false, analyst_count: null, provider: null, as_of: null,
            status: 'rate_limited', pe_fy1: null, pe_fy2: null, eps_growth_fy2: null,
            pe_fy1_status: 'rate_limited', pe_fy2_status: 'rate_limited', eps_growth_fy2_status: 'rate_limited',
          },
        },
        NOCOV: {
          ticker: 'NOCOV', is_private: false, status: 'ok', price: 12, currency: 'HKD',
          chg_1d: 0, chg_1w: 0, chg_1m: 0, chg_3m: 0, chg_ytd: 0, chg_1y: 0,
          high_52w: 15, low_52w: 10, position_52w: 40, rsi_14d: 50, rsi_30d: 50,
          vol_ratio_5_20: 1, market_cap: 1e9, next_earnings: null,
          pe_fy1: null, pe_fy2: null, eps_growth_fy2: null,
          valuation: {
            fy1_eps: null, fy2_eps: null, fy1_end: null, fy2_end: null,
            estimate_currency: null, quote_currency: 'HKD', shares_per_quote_unit: null,
            unit_verified: false, analyst_count: null, provider: 'yfinance', as_of: null,
            status: 'no_coverage', pe_fy1: null, pe_fy2: null, eps_growth_fy2: null,
            pe_fy1_status: 'no_coverage', pe_fy2_status: 'no_coverage', eps_growth_fy2_status: 'no_coverage',
          },
        },
        SPCX: {
          ticker: 'SPCX', is_private: true, status: 'unlisted', price: null, currency: null,
          chg_1d: null, chg_1w: null, chg_1m: null, chg_3m: null, chg_ytd: null, chg_1y: null,
          high_52w: null, low_52w: null, position_52w: null, rsi_14d: null, rsi_30d: null,
          vol_ratio_5_20: null, market_cap: null, next_earnings: null,
          pe_fy1: null, pe_fy2: null, eps_growth_fy2: null,
          valuation: {
            fy1_eps: null, fy2_eps: null, fy1_end: null, fy2_end: null,
            estimate_currency: null, quote_currency: null, shares_per_quote_unit: null,
            unit_verified: false, analyst_count: null, provider: null, as_of: null,
            status: 'unlisted', pe_fy1: null, pe_fy2: null, eps_growth_fy2: null,
          },
        },
      },
    };

    try {
      renderAt(['/market']);
      await waitFor(() => expect(screen.getByTestId('watchlist-row-NVDA')).toBeTruthy());

      // Assert EVERY ONE of the 7 valuation states on its actual rendered table cell:
      // 1. ok
      const nvdaRow = screen.getByTestId('watchlist-row-NVDA');
      const okCells = nvdaRow.querySelectorAll('[data-valuation-status="ok"]');
      expect(okCells.length).toBeGreaterThanOrEqual(2);
      expect(okCells[0].textContent).toContain('30.0x');
      expect(okCells[1].textContent).toContain('24.5x');

      // 2. loss (NM)
      const lossCell = screen.getByTestId('watchlist-row-LOSS').querySelector('[data-valuation-status="loss"]');
      expect(lossCell).toBeTruthy();
      expect(lossCell?.textContent).toBe('NM');

      // 3. unit_unverified
      const unverifiedCell = screen
        .getByTestId('watchlist-row-XYZADR')
        .querySelector('[data-valuation-status="unit_unverified"]');
      expect(unverifiedCell).toBeTruthy();
      expect(unverifiedCell?.textContent).toBe('—');

      // 4. stale
      const staleCell = screen
        .getByTestId('watchlist-row-STALECO')
        .querySelector('[data-valuation-status="stale"]');
      expect(staleCell).toBeTruthy();
      expect(staleCell?.textContent).toContain('18.2x');

      // 5. rate_limited
      const rateLimitedCell = screen
        .getByTestId('watchlist-row-LIMIT429')
        .querySelector('[data-valuation-status="rate_limited"]');
      expect(rateLimitedCell).toBeTruthy();

      // 6. no_coverage
      const noCovCell = screen
        .getByTestId('watchlist-row-NOCOV')
        .querySelector('[data-valuation-status="no_coverage"]');
      expect(noCovCell).toBeTruthy();
      expect(noCovCell?.textContent).toBe('—');

      // 7. unlisted (real is_private row reaches valuation unlisted branch!)
      const unlistedCells = screen
        .getByTestId('watchlist-row-SPCX')
        .querySelectorAll('[data-valuation-status="unlisted"]');
      expect(unlistedCells.length).toBeGreaterThanOrEqual(2);
      expect(unlistedCells[0].textContent).toMatch(/未上市|Unlisted/);

      // Click Tier Policies shortcut -> navigates to /settings?tab=coverage#dalton-tier-policies
      fireEvent.click(screen.getByTestId('watchlist-tier-policies-link'));
      await waitFor(() => {
        expect(screen.getByTestId('loc-display').textContent).toBe(
          '/settings?tab=coverage#dalton-tier-policies',
        );
      });
    } finally {
      (mocks as unknown as Record<string, unknown>).watchlistSummary = prevSummary;
      (mocks as unknown as Record<string, unknown>).watchlistMetrics = prevMetrics;
    }
  });

  it('b2: migrates saved Batch-1 v1 column preferences into v2 without losing user selections', async () => {
    localStorage.removeItem('dalton:watchlist:visibleColumns:v2');
    localStorage.setItem(
      'dalton:watchlist:visibleColumns:v1',
      JSON.stringify(['tier', 'price', 'rsi_14d', 'market_cap']),
    );
    try {
      renderAt(['/market']);
      await waitFor(() => expect(screen.getByTestId('watchlist-row-NVDA')).toBeTruthy());
      const migrated = JSON.parse(
        localStorage.getItem('dalton:watchlist:visibleColumns:v2') || '[]',
      );
      expect(migrated).toEqual(['tier', 'price', 'rsi_14d', 'market_cap']);
      // Batch-1 selected columns stay rendered (e.g. market_cap header is present, while unselected chg_3m is omitted)
      const headerRow = screen.getByRole('table').querySelector('thead');
      expect(headerRow?.textContent).toMatch(/市值|Mkt Cap|Market Cap/);
      expect(headerRow?.textContent).not.toContain('3M');
    } finally {
      localStorage.removeItem('dalton:watchlist:visibleColumns:v1');
      localStorage.removeItem('dalton:watchlist:visibleColumns:v2');
    }
  });

  it('uses the same Tailwind font-size class as row text for the tier badge at mobile width (non-select)', () => {
    const prevInnerWidth = window.innerWidth;
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 375 });
    try {
      const companies = [
        { ticker: 'NVDA', name: 'NVIDIA Corp', tier: 'core' as const, is_private: false },
        { ticker: '0700.HK', name: 'Tencent', tier: 'watch' as const, is_private: false },
      ];
      render(
        <WatchlistFullTable
          companies={companies}
          metrics={{
            NVDA: {
              ...mocks.watchlistMetrics.items.NVDA,
              market_cap: 5_167_353_167_872,
              currency: 'USD',
              market_cap_currency: 'USD',
            },
            '0700.HK': {
              ...mocks.watchlistMetrics.items.NVDA,
              ticker: '0700.HK',
              price: 410,
              currency: 'HKD',
              market_cap: 3_111_992_426_496,
              market_cap_currency: 'HKD',
            },
          }}
          metricsLoading={false}
          visibleColumns={['tier', 'price', 'chg_1d', 'market_cap']}
          groupedByTier={false}
          holdingSymbols={new Set()}
          onSelectSymbol={vi.fn<WatchlistFullTableProps['onSelectSymbol']>()}
          onRequestTierChange={vi.fn<WatchlistFullTableProps['onRequestTierChange']>()}
          onRequestRemove={vi.fn<WatchlistFullTableProps['onRequestRemove']>()}
        />,
      );

      const nvdaRow = screen.getByTestId('watchlist-row-NVDA');
      const tierBadge = screen.getByTestId('watchlist-tier-badge-NVDA');
      // Must NOT be a native <select> so tokens.css mobile `select { font-size: max(16px, 1rem) !important }` cannot inflate it
      expect(tierBadge.tagName).toBe('BUTTON');
      expect(nvdaRow.querySelector('select')).toBeNull();

      // Shares the exact same Tailwind font-size class (`text-xs`) as sibling ticker and price text in the row
      const tickerSpan = nvdaRow.querySelector('span.font-mono');
      const priceCell = nvdaRow.querySelectorAll('td')[2];
      expect(tierBadge.className.split(/\s+/)).toContain('text-xs');
      expect(tickerSpan?.className.split(/\s+/)).toContain('text-xs');
      expect(priceCell?.className.split(/\s+/)).toContain('text-xs');
    } finally {
      Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: prevInnerWidth });
    }
  });

  it('formats market cap in quote currency and groups by currency (unknown last) when sorting', () => {
    const companies = [
      { ticker: 'MSFT', name: 'Microsoft', tier: 'core' as const, is_private: false },
      { ticker: '0700.HK', name: 'Tencent', tier: 'core' as const, is_private: false },
      { ticker: 'AAPL', name: 'Apple', tier: 'core' as const, is_private: false },
      { ticker: 'PETR4.SA', name: 'Petrobras', tier: 'watch' as const, is_private: false },
    ];
    const baseMetric = mocks.watchlistMetrics.items.NVDA;
    render(
      <WatchlistFullTable
        companies={companies}
        metrics={{
          MSFT: { ...baseMetric, ticker: 'MSFT', currency: 'USD', market_cap: 3_000_000_000_000, market_cap_currency: 'USD' },
          '0700.HK': { ...baseMetric, ticker: '0700.HK', currency: 'HKD', market_cap: 3_111_992_426_496, market_cap_currency: 'HKD' },
          AAPL: { ...baseMetric, ticker: 'AAPL', currency: 'USD', market_cap: 5_167_353_167_872, market_cap_currency: 'USD' },
          'PETR4.SA': { ...baseMetric, ticker: 'PETR4.SA', currency: null, market_cap: 500_000_000_000, market_cap_currency: null },
        }}
        metricsLoading={false}
        visibleColumns={['market_cap']}
        groupedByTier={false}
        holdingSymbols={new Set()}
        sortField="market_cap"
        sortDir="desc"
        onSelectSymbol={vi.fn<WatchlistFullTableProps['onSelectSymbol']>()}
        onRequestTierChange={vi.fn<WatchlistFullTableProps['onRequestTierChange']>()}
        onRequestRemove={vi.fn<WatchlistFullTableProps['onRequestRemove']>()}
      />,
    );

    // Order: USD desc (AAPL 5.17T, MSFT 3.00T) -> HKD desc (0700.HK HK$3.11T) -> unknown currency last (PETR4.SA)
    const rows = screen.getAllByTestId(/^watchlist-row-/);
    expect(rows.map((r) => r.getAttribute('data-testid'))).toEqual([
      'watchlist-row-AAPL',
      'watchlist-row-MSFT',
      'watchlist-row-0700.HK',
      'watchlist-row-PETR4.SA',
    ]);
    // HKD row displays HK$ currency symbol rather than bare number or USD
    expect(screen.getByTestId('watchlist-row-0700.HK').textContent).toContain('HK$');
  });

  it('keeps shared live quote price when /metrics subsequently returns daily_close fallback, and picks newer trade timestamp otherwise', async () => {
    const T1 = 1_764_151_200_000;
    const T2 = 1_764_151_260_000;

    // 1. /metrics has not returned yet, while shared useQuotes cache is already warm (e.g. from Dashboard)
    mocks.metricsOverride = {
      data: undefined,
      isLoading: true,
      isError: false,
      isSuccess: false,
    };
    mocks.liveQuotes = {
      NVDA: { symbol: 'NVDA', price: 142.5, change_percent: 3.15, currency: 'USD', as_of: T1 },
      AVGO: { symbol: 'AVGO', price: 185.2, change_percent: -0.85, currency: 'USD', as_of: T1 },
    };

    const view = renderAt(['/market']);
    const nvdaRow = await screen.findByTestId('watchlist-row-NVDA');
    const avgoRow = screen.getByTestId('watchlist-row-AVGO');
    const oaiRow = screen.getByTestId('watchlist-row-OPENAI');

    // useQuotes subscribes to the listed symbols with the same cache options as Dashboard
    expect(mocks.useQuotesMock).toHaveBeenCalledWith(['NVDA', 'AVGO', 'NET'], {
      staleTime: 30_000,
      refetchInterval: 60_000,
      enabled: true,
    });

    // Price and 1D% columns already render from useQuotes before /metrics resolves
    expect(nvdaRow.textContent).toContain('$142.50');
    expect(nvdaRow.textContent).toContain('+3.15%');
    expect(avgoRow.textContent).toContain('$185.20');
    expect(avgoRow.textContent).toContain('-0.85%');
    // Private company stays unlisted even if quotes exist
    expect(oaiRow.textContent).not.toContain('$142.50');

    // 2. /metrics arrives with daily_close fallback (e.g. snapshot timed out) -> UI MUST keep live quote ($142.50 / +3.15%) while adopting RSI (64.2)!
    mocks.metricsOverride = {
      data: {
        ...mocks.watchlistMetrics,
        items: {
          ...mocks.watchlistMetrics.items,
          NVDA: {
            ...mocks.watchlistMetrics.items.NVDA,
            price: 138.4,
            price_source: 'daily_close',
            price_ts: T2,
            chg_1d: 2.45,
          },
        },
      },
      isLoading: false,
      isError: false,
      isSuccess: true,
    };

    view.rerender(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={['/market']}>
          <LocationProbe />
          <Routes>
            <Route path="/market" element={<MarketView />} />
            <Route path="/chat/*" element={<div data-testid="chat-route" />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const nvdaAfterDaily = await screen.findByTestId('watchlist-row-NVDA');
    expect(nvdaAfterDaily.textContent).toContain('$142.50');
    expect(nvdaAfterDaily.textContent).toContain('+3.15%');
    expect(nvdaAfterDaily.textContent).toContain('64.2');
    expect(nvdaAfterDaily.textContent).not.toContain('$138.40');

    // 3. /metrics returns snapshot at equal timestamp T1 -> /metrics wins; later live WS tick at T2 -> newer live quote wins!
    mocks.metricsOverride = {
      data: mocks.watchlistMetrics,
      isLoading: false,
      isError: false,
      isSuccess: true,
    };
    mocks.liveQuotes = {
      NVDA: { symbol: 'NVDA', price: 149.99, change_percent: 6.5, currency: 'USD', live_tick_at: T2 },
      AVGO: { symbol: 'AVGO', price: 185.2, change_percent: -0.85, currency: 'USD', as_of: T1 },
    };

    view.rerender(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={['/market']}>
          <LocationProbe />
          <Routes>
            <Route path="/market" element={<MarketView />} />
            <Route path="/chat/*" element={<div data-testid="chat-route" />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    const nvdaAfterLiveTick = await screen.findByTestId('watchlist-row-NVDA');
    expect(nvdaAfterLiveTick.textContent).toContain('$149.99');
    expect(nvdaAfterLiveTick.textContent).toContain('+6.50%');
    expect(nvdaAfterLiveTick.textContent).toContain('64.2');
    // AVGO has no /metrics row yet -> continues displaying useQuotes price
    expect(screen.getByTestId('watchlist-row-AVGO').textContent).toContain('$185.20');
  });

  it('renders pre-market, after-hours, overnight (last AH print), and regular-hours identically to Dashboard WatchlistRowItem', () => {
    const preStatus: MarketStatusInput = { market: 'extended-hours', earlyHours: true, afterHours: false };
    const postStatus: MarketStatusInput = { market: 'extended-hours', earlyHours: false, afterHours: true };
    const overnightStatus: MarketStatusInput = { market: 'closed', earlyHours: false, afterHours: false };
    const regularStatus: MarketStatusInput = { market: 'open', earlyHours: false, afterHours: false };

    const preQuote: QuoteRow = {
      symbol: 'GOOG',
      price: 320.76,
      previous_close: 320.76,
      regular_close: 320.76,
      change: 1.5,
      change_percent: 0.4676,
      regular_trading_change: -3.46,
      regular_trading_change_percent: -1.0672,
      early_trading_change: 1.5,
      early_trading_change_percent: 0.4676,
      market_status: 'early_trading',
      currency: 'USD',
    };

    const postQuote: QuoteRow = {
      symbol: 'GOOG',
      price: 317.28,
      regular_close: 317.28,
      previous_close: 320.76,
      change: -2.66,
      change_percent: -0.83,
      regular_trading_change: -3.48,
      regular_trading_change_percent: -1.0849,
      late_trading_change_percent: 0.2584,
      market_status: 'late_trading',
      currency: 'USD',
    };

    const buildDashboardRow = (quote: QuoteRow): WatchlistRow => {
      const sp = snapshotToStockPrice(quote.symbol, quote);
      return {
        watchlist_item_id: `w-${quote.symbol}`,
        ...sp,
        previousClose: sp.previousClose ?? null,
        earlyTradingChangePercent: sp.earlyTradingChangePercent ?? null,
        lateTradingChangePercent: sp.lateTradingChangePercent ?? null,
        currency: sp.currency ?? 'USD',
        assetClass: 'equity',
      };
    };

    const company = { ticker: 'GOOG', name: 'Alphabet Inc.', tier: 'core' as const, is_private: false };
    const cases: Array<{
      name: string;
      status: MarketStatusInput;
      quote: QuoteRow;
      expectedMainPrice: string;
      expectedChg1d: string;
      expectedExtText: string | null;
    }> = [
      {
        name: 'pre-market',
        status: preStatus,
        quote: preQuote,
        expectedMainPrice: '$320.76',
        expectedChg1d: '-1.07%',
        expectedExtText: 'PM$322.26+0.47%',
      },
      {
        name: 'after-hours',
        status: postStatus,
        quote: postQuote,
        expectedMainPrice: '$317.28',
        expectedChg1d: '-1.08%',
        expectedExtText: 'AH$318.10+0.26%',
      },
      {
        name: 'overnight',
        status: overnightStatus,
        quote: postQuote,
        expectedMainPrice: '$317.28',
        expectedChg1d: '-1.08%',
        expectedExtText: 'AH$318.10+0.26%',
      },
      {
        name: 'regular',
        status: regularStatus,
        quote: postQuote,
        expectedMainPrice: '$317.28',
        expectedChg1d: '-0.83%',
        expectedExtText: null,
      },
    ];

    for (const c of cases) {
      const dashRow = buildDashboardRow(c.quote);
      const { container: dashContainer, unmount: unmountDash } = render(
        <MemoryRouter>
          <table>
            <tbody>
              <WatchlistRowItem item={dashRow} marketStatus={c.status} />
            </tbody>
          </table>
        </MemoryRouter>,
      );

      const { container: mvContainer, unmount: unmountMv } = render(
        <WatchlistFullTable
          companies={[company]}
          metrics={{
            GOOG: {
              ...mocks.watchlistMetrics.items.NVDA,
              ticker: 'GOOG',
              price: c.quote.price ?? null,
              chg_1d: c.quote.change_percent ?? null,
              currency: 'USD',
            },
          }}
          quotes={{ GOOG: c.quote }}
          marketStatus={c.status}
          metricsLoading={false}
          visibleColumns={['price', 'chg_1d']}
          groupedByTier={false}
          holdingSymbols={new Set()}
          onSelectSymbol={vi.fn<WatchlistFullTableProps['onSelectSymbol']>()}
          onRequestTierChange={vi.fn<WatchlistFullTableProps['onRequestTierChange']>()}
          onRequestRemove={vi.fn<WatchlistFullTableProps['onRequestRemove']>()}
        />,
      );

      const dashPriceCell = dashContainer.querySelectorAll('td')[1];
      const dashExt = dashContainer.querySelector('.dash-ext');
      const mvRow = mvContainer.querySelector('[data-testid="watchlist-row-GOOG"]')!;
      const mvPriceCell = mvRow.querySelectorAll('td')[1];
      const mvChgCell = mvRow.querySelectorAll('td')[2];
      const mvExt = mvPriceCell.querySelector('.dash-ext');

      // Main price matches Dashboard WatchlistRowItem identically
      expect(dashPriceCell.textContent, `${c.name} dashboard main price`).toBe(c.expectedMainPrice);
      expect(mvPriceCell.firstElementChild?.textContent, `${c.name} marketView main price`).toBe(c.expectedMainPrice);
      expect(mvChgCell.textContent, `${c.name} marketView 1D%`).toBe(c.expectedChg1d);

      // Extended-hours badge matches Dashboard WatchlistRowItem identically
      if (c.expectedExtText === null) {
        expect(dashExt, `${c.name} dashboard ext`).toBeNull();
        expect(mvExt, `${c.name} marketView ext`).toBeNull();
      } else {
        expect(dashExt?.textContent, `${c.name} dashboard ext`).toBe(c.expectedExtText);
        expect(mvExt?.textContent, `${c.name} marketView ext`).toBe(c.expectedExtText);
      }

      unmountDash();
      unmountMv();
    }
  });

  it('omits extended-hours display for HK stocks across pre-market, after-hours, and overnight sessions, matching Dashboard', () => {
    const statuses: MarketStatusInput[] = [
      { market: 'extended-hours', earlyHours: true, afterHours: false },
      { market: 'extended-hours', earlyHours: false, afterHours: true },
      { market: 'closed', earlyHours: false, afterHours: false },
    ];
    // Include both clean HK snapshot and defensive snapshot with stray extended fields
    const hkQuotes: QuoteRow[] = [
      {
        symbol: '0700.HK',
        price: 410.2,
        previous_close: 400,
        change: 10.2,
        change_percent: 2.55,
        currency: 'HKD',
      },
      {
        symbol: '0700.HK',
        price: 410.2,
        regular_close: 410.2,
        previous_close: 400,
        change: 10.2,
        change_percent: 2.55,
        early_trading_change_percent: 0.8,
        late_trading_change_percent: 0.9,
        currency: 'HKD',
      },
    ];
    const company = { ticker: '0700.HK', name: 'Tencent Holdings', tier: 'watch' as const, is_private: false };

    for (const status of statuses) {
      for (const hkQuote of hkQuotes) {
        const sp = snapshotToStockPrice('0700.HK', hkQuote);
        const dashRow: WatchlistRow = {
          watchlist_item_id: 'w-hk',
          ...sp,
          previousClose: sp.previousClose ?? null,
          earlyTradingChangePercent: sp.earlyTradingChangePercent ?? null,
          lateTradingChangePercent: sp.lateTradingChangePercent ?? null,
          currency: sp.currency ?? 'HKD',
          assetClass: 'equity',
        };

        const { container: dashContainer, unmount: unmountDash } = render(
          <MemoryRouter>
            <table>
              <tbody>
                <WatchlistRowItem item={dashRow} marketStatus={status} />
              </tbody>
            </table>
          </MemoryRouter>,
        );

        const { container: mvContainer, unmount: unmountMv } = render(
          <WatchlistFullTable
            companies={[company]}
            metrics={{
              '0700.HK': {
                ...mocks.watchlistMetrics.items.NVDA,
                ticker: '0700.HK',
                price: 410.2,
                chg_1d: 2.55,
                currency: 'HKD',
              },
            }}
            quotes={{ '0700.HK': hkQuote }}
            marketStatus={status}
            metricsLoading={false}
            visibleColumns={['price', 'chg_1d']}
            groupedByTier={false}
            holdingSymbols={new Set()}
            onSelectSymbol={vi.fn<WatchlistFullTableProps['onSelectSymbol']>()}
            onRequestTierChange={vi.fn<WatchlistFullTableProps['onRequestTierChange']>()}
            onRequestRemove={vi.fn<WatchlistFullTableProps['onRequestRemove']>()}
          />,
        );

        const mvRow = mvContainer.querySelector('[data-testid="watchlist-row-0700.HK"]')!;
        expect(dashContainer.querySelector('.dash-ext')).toBeNull();
        expect(mvRow.querySelector('.dash-ext')).toBeNull();
        expect(mvRow.querySelectorAll('td')[1].textContent).toBe('HK$410.20');
        expect(dashContainer.querySelectorAll('td')[1].textContent).toBe('HK$410.20');

        unmountDash();
        unmountMv();
      }
    }
  });

  it('wires useQuotes + marketStatus into WatchlistWorkspace price cell and keeps compact non-wrapping layout at mobile width', async () => {
    const prevInnerWidth = window.innerWidth;
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 375 });
    try {
      mocks.liveQuotes = {
        NVDA: {
          symbol: 'NVDA',
          price: 138.4,
          regular_close: 138.4,
          previous_close: 135.0,
          change: 3.4,
          change_percent: 2.52,
          regular_trading_change: 3.4,
          regular_trading_change_percent: 2.5185,
          late_trading_change: 1.1,
          late_trading_change_percent: 0.7948,
          last_minute_close: 139.5,
          currency: 'USD',
        },
      };

      renderAt(['/market'], { market: 'extended-hours', afterHours: true, earlyHours: false });

      const nvdaRow = await screen.findByTestId('watchlist-row-NVDA');
      const priceCell = nvdaRow.querySelectorAll('td')[2];
      const extEl = priceCell.querySelector('.dash-ext');

      expect(priceCell.firstElementChild?.textContent).toBe('$138.40');
      expect(extEl?.textContent).toBe('AH$139.50+0.79%');

      // Mobile layout guard: compact vertical padding + nowrap + tight leading prevent row height blow-up
      const priceClasses = priceCell.className.split(/\s+/);
      expect(priceClasses).toContain('text-xs');
      expect(priceClasses).toContain('whitespace-nowrap');
      expect(priceClasses).toContain('leading-tight');
      expect(priceClasses).toContain('py-1.5');
      const extClasses = extEl?.className.split(/\s+/) ?? [];
      expect(extClasses).toContain('whitespace-nowrap');
      expect(extClasses).toContain('leading-tight');
      expect(extClasses).toContain('text-[11px]');
    } finally {
      Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: prevInnerWidth });
    }
  });

  it('r5: keeps missing 1D regular change as dash in pre-market and hides stale prior-session AH when entering pre-market, matching Dashboard', () => {
    const preStatus: MarketStatusInput = { market: 'extended-hours', earlyHours: true, afterHours: false };
    const company = { ticker: 'GOOG', name: 'Alphabet Inc.', tier: 'core' as const, is_private: false };

    const buildDashboardRow = (quote: QuoteRow): WatchlistRow => {
      const sp = snapshotToStockPrice(quote.symbol, quote);
      return {
        watchlist_item_id: `w-${quote.symbol}`,
        ...sp,
        previousClose: sp.previousClose ?? null,
        earlyTradingChangePercent: sp.earlyTradingChangePercent ?? null,
        lateTradingChangePercent: sp.lateTradingChangePercent ?? null,
        currency: sp.currency ?? 'USD',
        assetClass: 'equity',
      };
    };

    // Case 1: Pre-market snapshot has PM price (`early_trading_change_percent`) but lacks regular_trading_change(_percent).
    // Even if `/metrics` or unprinted quote carries chg_1d = 0 or 0.47, WatchlistFullTable MUST keep `—` just like Dashboard!
    const preMissingRegularQuote: QuoteRow = {
      symbol: 'GOOG',
      price: null,
      previous_close: 320.76,
      change: 1.5,
      change_percent: 0.4676,
      regular_trading_change: null,
      regular_trading_change_percent: null,
      early_trading_change: 1.5,
      early_trading_change_percent: 0.4676,
      market_status: 'early_trading',
      currency: 'USD',
    };

    const { container: dash1, unmount: unmountDash1 } = render(
      <MemoryRouter>
        <table>
          <tbody>
            <WatchlistRowItem item={buildDashboardRow(preMissingRegularQuote)} marketStatus={preStatus} />
          </tbody>
        </table>
      </MemoryRouter>,
    );
    const { container: mv1, unmount: unmountMv1 } = render(
      <WatchlistFullTable
        companies={[company]}
        metrics={{
          GOOG: {
            ...mocks.watchlistMetrics.items.NVDA,
            ticker: 'GOOG',
            price: 320.76,
            chg_1d: 0,
            currency: 'USD',
          },
        }}
        quotes={{ GOOG: preMissingRegularQuote }}
        marketStatus={preStatus}
        metricsLoading={false}
        visibleColumns={['price', 'chg_1d']}
        groupedByTier={false}
        holdingSymbols={new Set()}
        onSelectSymbol={vi.fn<WatchlistFullTableProps['onSelectSymbol']>()}
        onRequestTierChange={vi.fn<WatchlistFullTableProps['onRequestTierChange']>()}
        onRequestRemove={vi.fn<WatchlistFullTableProps['onRequestRemove']>()}
      />,
    );

    const dash1Cells = dash1.querySelectorAll('td');
    const mv1Row = mv1.querySelector('[data-testid="watchlist-row-GOOG"]')!;
    const mv1PriceCell = mv1Row.querySelectorAll('td')[1];
    const mv1ChgCell = mv1Row.querySelectorAll('td')[2];

    expect(dash1Cells[1].textContent).toBe('$320.76');
    expect(mv1PriceCell.firstElementChild?.textContent).toBe('$320.76');
    expect(dash1Cells[2].firstElementChild?.textContent).toBe('—');
    expect(mv1ChgCell.textContent).toBe('—');
    expect(mv1ChgCell.textContent).not.toContain('0.00%');
    expect(dash1.querySelector('.dash-ext')?.textContent).toBe('PM$322.26+0.47%');
    expect(mv1PriceCell.querySelector('.dash-ext')?.textContent).toBe('PM$322.26+0.47%');
    unmountDash1();
    unmountMv1();

    // Case 2: Market has entered pre-market (`earlyHours: true`), cached quote only has stale prior-session AH.
    // Neither Dashboard nor MarketView may show `AH`!
    const staleAhInPreQuote: QuoteRow = {
      symbol: 'GOOG',
      price: 317.28,
      regular_close: 317.28,
      previous_close: 320.76,
      change: -3.48,
      change_percent: -1.0849,
      regular_trading_change: -3.48,
      regular_trading_change_percent: -1.0849,
      early_trading_change: null,
      early_trading_change_percent: null,
      late_trading_change: 0.82,
      late_trading_change_percent: 0.2584,
      currency: 'USD',
    };

    const { container: dash2, unmount: unmountDash2 } = render(
      <MemoryRouter>
        <table>
          <tbody>
            <WatchlistRowItem item={buildDashboardRow(staleAhInPreQuote)} marketStatus={preStatus} />
          </tbody>
        </table>
      </MemoryRouter>,
    );
    const { container: mv2, unmount: unmountMv2 } = render(
      <WatchlistFullTable
        companies={[company]}
        metrics={{
          GOOG: {
            ...mocks.watchlistMetrics.items.NVDA,
            ticker: 'GOOG',
            price: 317.28,
            chg_1d: -1.08,
            currency: 'USD',
          },
        }}
        quotes={{ GOOG: staleAhInPreQuote }}
        marketStatus={preStatus}
        metricsLoading={false}
        visibleColumns={['price', 'chg_1d']}
        groupedByTier={false}
        holdingSymbols={new Set()}
        onSelectSymbol={vi.fn<WatchlistFullTableProps['onSelectSymbol']>()}
        onRequestTierChange={vi.fn<WatchlistFullTableProps['onRequestTierChange']>()}
        onRequestRemove={vi.fn<WatchlistFullTableProps['onRequestRemove']>()}
      />,
    );

    expect(dash2.querySelector('.dash-ext')).toBeNull();
    expect(mv2.querySelector('.dash-ext')).toBeNull();
    unmountDash2();
    unmountMv2();
  });

  it('r6: Dashboard WatchlistRowItem and MarketView WatchlistFullTable agree on pre-market after stale AH WS (with and without PM prints)', () => {
    const T_reg = 1_764_104_400_000;
    const T_ah = 1_764_115_200_000;
    const T_pm = 1_764_162_000_000;
    const preStatus: MarketStatusInput = { market: 'extended-hours', earlyHours: true, afterHours: false };
    const company = { ticker: 'GOOG', name: 'Alphabet Inc.', tier: 'core' as const, is_private: false };

    const buildDashboardRow = (quote: QuoteRow): WatchlistRow => {
      const sp = snapshotToStockPrice(quote.symbol, quote);
      return {
        watchlist_item_id: `w-${quote.symbol}`,
        ...sp,
        previousClose: sp.previousClose ?? null,
        earlyTradingChangePercent: sp.earlyTradingChangePercent ?? null,
        lateTradingChangePercent: sp.lateTradingChangePercent ?? null,
        currency: sp.currency ?? 'USD',
        assetClass: 'equity',
      };
    };

    // Cached last-night AH WS row: AH WS = 105, regular close = 100
    const staleAhWs: QuoteRow = {
      symbol: 'GOOG',
      source: 'ginlix-data',
      price: 105,
      regular_close: 100,
      previous_close: 100,
      change: 5,
      change_percent: 5.0,
      regular_trading_change: 2,
      regular_trading_change_percent: 2.04,
      early_trading_change: null,
      early_trading_change_percent: null,
      late_trading_change: 5,
      late_trading_change_percent: 5.0,
      last_minute_close: 105,
      live_tick_at: T_ah,
      currency: 'USD',
    };

    // Case 1: Morning PM REST prints 102 -> merged row displays main $100.00, 1D +2.04%, and PM $102.00 +2.00% on BOTH Dashboard and MarketView
    const morningPmRest: QuoteRow = {
      symbol: 'GOOG',
      source: 'yfinance',
      price: 100,
      regular_close: 100,
      previous_close: 100,
      regular_as_of: T_reg,
      regular_only: false,
      regular_trading_change: 2,
      regular_trading_change_percent: 2.04,
      early_trading_change: 2,
      early_trading_change_percent: 2.0,
      last_minute_close: 102,
      last_trade_at: T_pm,
      as_of: T_pm,
      currency: 'USD',
    };
    const mergedPmQuote = mergeRestQuoteRow(staleAhWs, morningPmRest);

    const { container: dashPm, unmount: unmountDashPm } = render(
      <MemoryRouter>
        <table>
          <tbody>
            <WatchlistRowItem item={buildDashboardRow(mergedPmQuote)} marketStatus={preStatus} />
          </tbody>
        </table>
      </MemoryRouter>,
    );
    const { container: mvPm, unmount: unmountMvPm } = render(
      <WatchlistFullTable
        companies={[company]}
        metrics={{
          GOOG: {
            ...mocks.watchlistMetrics.items.NVDA,
            ticker: 'GOOG',
            price: 105,
            chg_1d: 5.0,
            currency: 'USD',
          },
        }}
        quotes={{ GOOG: mergedPmQuote }}
        marketStatus={preStatus}
        metricsLoading={false}
        visibleColumns={['price', 'chg_1d']}
        groupedByTier={false}
        holdingSymbols={new Set()}
        onSelectSymbol={vi.fn<WatchlistFullTableProps['onSelectSymbol']>()}
        onRequestTierChange={vi.fn<WatchlistFullTableProps['onRequestTierChange']>()}
        onRequestRemove={vi.fn<WatchlistFullTableProps['onRequestRemove']>()}
      />,
    );

    const dashPmCells = dashPm.querySelectorAll('td');
    const mvPmRow = mvPm.querySelector('[data-testid="watchlist-row-GOOG"]')!;
    const mvPmPriceCell = mvPmRow.querySelectorAll('td')[1];
    const mvPmChgCell = mvPmRow.querySelectorAll('td')[2];

    expect(dashPmCells[1].textContent).toBe('$100.00');
    expect(mvPmPriceCell.firstElementChild?.textContent).toBe('$100.00');
    expect(dashPmCells[2].firstElementChild?.textContent).toContain('2.04%');
    expect(mvPmChgCell.textContent).toBe('+2.04%');
    expect(dashPm.querySelector('.dash-ext')?.textContent).toBe('PM$102.00+2.00%');
    expect(mvPmPriceCell.querySelector('.dash-ext')?.textContent).toBe('PM$102.00+2.00%');
    unmountDashPm();
    unmountMvPm();

    // Case 2: Entering pre-market with NO PM trade yet (cached row still carries last-night AH WS 105):
    //         BOTH Dashboard and MarketView show main $100.00, 1D +2.04%, and NO sub-row!
    const { container: dashUnprinted, unmount: unmountDashUnprinted } = render(
      <MemoryRouter>
        <table>
          <tbody>
            <WatchlistRowItem item={buildDashboardRow(staleAhWs)} marketStatus={preStatus} />
          </tbody>
        </table>
      </MemoryRouter>,
    );
    const { container: mvUnprinted, unmount: unmountMvUnprinted } = render(
      <WatchlistFullTable
        companies={[company]}
        metrics={{
          GOOG: {
            ...mocks.watchlistMetrics.items.NVDA,
            ticker: 'GOOG',
            price: 105,
            chg_1d: 5.0,
            currency: 'USD',
          },
        }}
        quotes={{ GOOG: staleAhWs }}
        marketStatus={preStatus}
        metricsLoading={false}
        visibleColumns={['price', 'chg_1d']}
        groupedByTier={false}
        holdingSymbols={new Set()}
        onSelectSymbol={vi.fn<WatchlistFullTableProps['onSelectSymbol']>()}
        onRequestTierChange={vi.fn<WatchlistFullTableProps['onRequestTierChange']>()}
        onRequestRemove={vi.fn<WatchlistFullTableProps['onRequestRemove']>()}
      />,
    );

    const dashUnprintedCells = dashUnprinted.querySelectorAll('td');
    const mvUnprintedRow = mvUnprinted.querySelector('[data-testid="watchlist-row-GOOG"]')!;
    const mvUnprintedPriceCell = mvUnprintedRow.querySelectorAll('td')[1];
    const mvUnprintedChgCell = mvUnprintedRow.querySelectorAll('td')[2];

    expect(dashUnprintedCells[1].textContent).toBe('$100.00');
    expect(mvUnprintedPriceCell.firstElementChild?.textContent).toBe('$100.00');
    expect(dashUnprintedCells[2].firstElementChild?.textContent).toContain('2.04%');
    expect(mvUnprintedChgCell.textContent).toBe('+2.04%');
    expect(dashUnprinted.querySelector('.dash-ext')).toBeNull();
    expect(mvUnprintedPriceCell.querySelector('.dash-ext')).toBeNull();
    unmountDashUnprinted();
    unmountMvUnprinted();
  });

  it('r7: Dashboard WatchlistRowItem and MarketView WatchlistFullTable agree on real Yahoo unprinted pre-market fallback ($100.00, +2.04%)', () => {
    const T_reg = 1_792_612_800_000;
    const preStatus: MarketStatusInput = { market: 'extended-hours', earlyHours: true, afterHours: false };
    const company = { ticker: 'GOOG', name: 'Alphabet Inc.', tier: 'core' as const, is_private: false };

    // Real core-install Yahoo pre-market fallback shape from extended_hours.py (`base_snap`):
    // price = yesterday's close (100), regular_close = 100, previous_close = day-before-yesterday close (98).
    const yahooPreFallback: QuoteRow = {
      symbol: 'GOOG',
      source: 'yfinance',
      price: 100,
      regular_close: 100,
      previous_close: 98,
      change: 2,
      change_percent: 2.0408,
      regular_trading_change: 2,
      regular_trading_change_percent: 2.0408,
      early_trading_change: null,
      early_trading_change_percent: null,
      late_trading_change: null,
      late_trading_change_percent: null,
      last_trade_price: null,
      last_minute_close: null,
      last_trade_at: null,
      market_status: null,
      as_of: T_reg,
      regular_as_of: T_reg,
      regular_only: true,
      currency: 'USD',
    };

    const sp = snapshotToStockPrice('GOOG', yahooPreFallback);
    const dashRow: WatchlistRow = {
      watchlist_item_id: 'w-goog-yf-fb',
      ...sp,
      previousClose: sp.previousClose ?? null,
      earlyTradingChangePercent: sp.earlyTradingChangePercent ?? null,
      lateTradingChangePercent: sp.lateTradingChangePercent ?? null,
      currency: sp.currency ?? 'USD',
      assetClass: 'equity',
    };

    const { container: dashEl, unmount: unmountDash } = render(
      <MemoryRouter>
        <table>
          <tbody>
            <WatchlistRowItem item={dashRow} marketStatus={preStatus} />
          </tbody>
        </table>
      </MemoryRouter>,
    );
    const { container: mvEl, unmount: unmountMv } = render(
      <WatchlistFullTable
        companies={[company]}
        metrics={{
          GOOG: {
            ...mocks.watchlistMetrics.items.NVDA,
            ticker: 'GOOG',
            price: 100,
            chg_1d: 2.04,
            currency: 'USD',
          },
        }}
        quotes={{ GOOG: yahooPreFallback }}
        marketStatus={preStatus}
        metricsLoading={false}
        visibleColumns={['price', 'chg_1d']}
        groupedByTier={false}
        holdingSymbols={new Set()}
        onSelectSymbol={vi.fn<WatchlistFullTableProps['onSelectSymbol']>()}
        onRequestTierChange={vi.fn<WatchlistFullTableProps['onRequestTierChange']>()}
        onRequestRemove={vi.fn<WatchlistFullTableProps['onRequestRemove']>()}
      />,
    );

    const dashCells = dashEl.querySelectorAll('td');
    const mvRow = mvEl.querySelector('[data-testid="watchlist-row-GOOG"]')!;
    const mvPriceCell = mvRow.querySelectorAll('td')[1];
    const mvChgCell = mvRow.querySelectorAll('td')[2];

    expect(dashCells[1].textContent).toBe('$100.00');
    expect(dashCells[1].textContent).not.toBe('$98.00');
    expect(mvPriceCell.firstElementChild?.textContent).toBe('$100.00');
    expect(dashCells[2].getAttribute('title')).toBe('+$2.00');
    expect(dashCells[2].firstElementChild?.textContent).toContain('2.04%');
    expect(mvChgCell.textContent).toBe('+2.04%');
    expect(dashEl.querySelector('.dash-ext')).toBeNull();
    expect(mvPriceCell.querySelector('.dash-ext')).toBeNull();
    unmountDash();
    unmountMv();
  });

  it('renders per-year loading valuation status with loading indicator instead of no-coverage fallback', () => {
    const companies = [
      { ticker: 'NIO', name: 'NIO Inc.', tier: 'watch' as const, is_private: false },
      { ticker: 'XPEV', name: 'XPeng Inc.', tier: 'watch' as const, is_private: false },
    ];
    render(
      <WatchlistFullTable
        companies={companies}
        metrics={{
          NIO: {
            ...mocks.watchlistMetrics.items.NVDA,
            ticker: 'NIO',
            price: 4.5,
            currency: 'USD',
            pe_fy1: null,
            pe_fy2: null,
            eps_growth_fy2: null,
            valuation: {
              fy1_eps: -5.2,
              fy2_eps: 1.8,
              fy1_end: '2026-12-31',
              fy2_end: '2027-12-31',
              estimate_currency: 'CNY',
              quote_currency: 'USD',
              shares_per_quote_unit: null,
              unit_verified: false,
              analyst_count: 20,
              provider: 'yfinance',
              as_of: '2026-11-27T08:00:00Z',
              status: 'loading',
              pe_fy1: null,
              pe_fy2: null,
              eps_growth_fy2: null,
              pe_fy1_status: 'loss',
              pe_fy2_status: 'loading',
              eps_growth_fy2_status: 'loss',
            },
          },
          XPEV: {
            ...mocks.watchlistMetrics.items.NVDA,
            ticker: 'XPEV',
            price: 12.0,
            currency: 'USD',
            pe_fy1: null,
            pe_fy2: null,
            eps_growth_fy2: null,
            valuation: {
              fy1_eps: null,
              fy2_eps: null,
              fy1_end: null,
              fy2_end: null,
              estimate_currency: null,
              quote_currency: 'USD',
              shares_per_quote_unit: null,
              unit_verified: false,
              analyst_count: null,
              provider: null,
              as_of: null,
              status: 'loading',
              pe_fy1: null,
              pe_fy2: null,
              eps_growth_fy2: null,
            },
          },
        }}
        metricsLoading={false}
        visibleColumns={['pe_fy1', 'pe_fy2', 'eps_growth_fy2']}
        groupedByTier={false}
        holdingSymbols={new Set()}
        onSelectSymbol={vi.fn<WatchlistFullTableProps['onSelectSymbol']>()}
        onRequestTierChange={vi.fn<WatchlistFullTableProps['onRequestTierChange']>()}
        onRequestRemove={vi.fn<WatchlistFullTableProps['onRequestRemove']>()}
      />,
    );

    const nioRow = screen.getByTestId('watchlist-row-NIO');
    const nioCells = nioRow.querySelectorAll('td');
    // td[0] is ticker/company, td[1] is pe_fy1, td[2] is pe_fy2, td[3] is eps_growth_fy2
    expect(nioCells[1].getAttribute('data-valuation-status')).toBe('loss');
    expect(nioCells[1].textContent).toBe('NM');

    expect(nioCells[2].getAttribute('data-valuation-status')).toBe('loading');
    expect(nioCells[2].textContent).toBe('…');
    expect(nioCells[2].getAttribute('title')).toMatch(/加载|Loading/i);
    expect(nioCells[2].getAttribute('title')).not.toMatch(/暂无一致预期覆盖|No analyst consensus coverage/i);

    expect(nioCells[3].getAttribute('data-valuation-status')).toBe('loss');
    expect(nioCells[3].textContent).toBe('NM');

    // Row-level `status: 'loading'` without per-year overrides also renders loading cells
    const xpevRow = screen.getByTestId('watchlist-row-XPEV');
    const xpevLoadingCells = xpevRow.querySelectorAll('[data-valuation-status="loading"]');
    expect(xpevLoadingCells.length).toBe(3);
    for (const cell of xpevLoadingCells) {
      expect(cell.textContent).toBe('…');
      expect(cell.getAttribute('title')).toMatch(/加载|Loading/i);
    }
  });

  it('renders SidebarReveal in the watchlist toolbar when the sidebar is hidden', async () => {
    const onToggle = vi.fn();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(queryKeys.workspaces.home(), { workspace_id: 'home-ws', is_home: true });
    qc.setQueryData(['portfolioHoldings'], [{ symbol: 'NVDA' }]);
    render(
      <QueryClientProvider client={qc}>
        <SidebarRevealContext.Provider value={{ onToggle, hover: undefined }}>
          <MemoryRouter initialEntries={['/market']}>
            <Routes>
              <Route path="/market" element={<MarketView />} />
            </Routes>
          </MemoryRouter>
        </SidebarRevealContext.Provider>
      </QueryClientProvider>,
    );

    const workspace = await screen.findByTestId('watchlist-workspace');
    const toggleBtn = workspace.querySelector('.sidebar-reveal button') as HTMLButtonElement | null;
    expect(toggleBtn).not.toBeNull();
    fireEvent.click(toggleBtn!);
    expect(onToggle).toHaveBeenCalledTimes(1);
  });

  it('on phones keeps search, add, chat, and More in the toolbar and moves the other controls into More', async () => {
    mocks.isMobile = true;
    renderAt(['/market']);
    const workspace = await screen.findByTestId('watchlist-workspace');

    expect(within(workspace).getByRole('searchbox')).toBeTruthy();
    expect(within(workspace).getByRole('button', { name: /添加关注|Add Ticker/i })).toBeTruthy();
    expect(within(workspace).getByRole('button', { name: /切换右侧对话助手|Toggle assistant panel/i })).toBeTruthy();
    const moreBtn = within(workspace).getByTestId('watchlist-more-button');
    expect(screen.queryByTestId('watchlist-export-csv-btn')).toBeNull();
    expect(screen.queryByTestId('watchlist-tier-policies-link')).toBeNull();
    expect(screen.queryByTestId('watchlist-presets-button')).toBeNull();
    expect(screen.queryByRole('button', { name: /按档分组|Group by tier/i })).toBeNull();

    fireEvent.click(moreBtn);
    const menu = await screen.findByTestId('watchlist-more-menu');
    expect(within(menu).getByRole('button', { name: /按档分组|Group by tier/i })).toBeTruthy();
    expect(within(menu).getByTestId('watchlist-presets-button')).toBeTruthy();
    expect(within(menu).getByRole('button', { name: /列配置|Columns/i })).toBeTruthy();
    expect(within(menu).getByTestId('watchlist-export-csv-btn')).toBeTruthy();

    const groupBtn = within(menu).getByRole('button', { name: /按档分组|Group by tier/i });
    fireEvent.click(groupBtn);
    expect(groupBtn.getAttribute('aria-pressed')).toBe('true');

    fireEvent.click(within(menu).getByTestId('watchlist-tier-policies-link'));
    await waitFor(() => {
      expect(screen.getByTestId('loc-display').textContent).toBe('/settings?tab=coverage#dalton-tier-policies');
    });
  });

  it('on phones keeps More open while working in the nested Presets and Columns popovers', async () => {
    mocks.isMobile = true;
    const newView: WatchlistViewPreset = {
      view_id: 'view-new',
      name: 'Phone view',
      is_default: false,
      columns: ['tier', 'price'],
      view_state: { tier_filter: 'all', sort_field: null, sort_dir: 'desc' },
    };
    mocks.savedViewsList = [{ ...newView, view_id: 'view-a', name: 'Saved A' }];
    mocks.createWatchlistViewMock.mockResolvedValue({ ok: true, view: newView });
    const user = userEvent.setup();
    renderAt(['/market']);
    await screen.findByTestId('watchlist-workspace');

    await user.click(screen.getByTestId('watchlist-more-button'));
    const menu = await screen.findByTestId('watchlist-more-menu');

    // Presets: type a name and save; More stays open
    await user.click(within(menu).getByTestId('watchlist-presets-button'));
    const nameInput = await screen.findByTestId('watchlist-preset-name-input');
    await user.type(nameInput, 'Phone view');
    expect((nameInput as HTMLInputElement).value).toBe('Phone view');
    await user.click(screen.getByTestId('watchlist-preset-save-btn'));
    await waitFor(() => {
      expect(mocks.createWatchlistViewMock).toHaveBeenCalledWith(expect.objectContaining({ name: 'Phone view' }));
    });
    expect(screen.getByTestId('watchlist-more-menu')).toBeTruthy();

    // Picking a preset closes Presets, keeps More, and returns focus to the Presets button
    await user.click(screen.getByTestId('watchlist-preset-item-view-a'));
    await waitFor(() => {
      expect(screen.queryByTestId('watchlist-preset-name-input')).toBeNull();
    });
    expect(screen.getByTestId('watchlist-more-menu')).toBeTruthy();
    expect(document.activeElement).toBe(screen.getByTestId('watchlist-presets-button'));

    // Columns: check two columns in a row; both popovers stay open
    await user.click(within(screen.getByTestId('watchlist-more-menu')).getByRole('button', { name: /列配置|Columns/i }));
    const columnsPanel = await screen.findByRole('dialog', { name: /显示列|Visible columns/i });
    const unchecked = within(columnsPanel)
      .getAllByRole('checkbox')
      .filter((box) => !(box as HTMLInputElement).checked);
    expect(unchecked.length).toBeGreaterThanOrEqual(2);
    await user.click(unchecked[0]);
    await user.click(unchecked[1]);
    expect((unchecked[0] as HTMLInputElement).checked).toBe(true);
    expect((unchecked[1] as HTMLInputElement).checked).toBe(true);
    expect(screen.getByRole('dialog', { name: /显示列|Visible columns/i })).toBeTruthy();
    expect(screen.getByTestId('watchlist-more-menu')).toBeTruthy();

    // Clicks on the page outside close the popovers, More included
    await user.click(screen.getByTestId('loc-display'));
    await user.click(screen.getByTestId('loc-display'));
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: /显示列|Visible columns/i })).toBeNull();
      expect(screen.queryByTestId('watchlist-more-menu')).toBeNull();
    });
  });

  it('on phones leaves focus with the Columns control when it takes focus before the picked preset menu finishes closing', async () => {
    mocks.isMobile = true;
    mocks.savedViewsList = [{
      view_id: 'view-a',
      name: 'Saved A',
      is_default: false,
      columns: ['tier', 'price'],
      view_state: { tier_filter: 'all', sort_field: null, sort_dir: 'desc' },
    }];
    const user = userEvent.setup();
    renderAt(['/market']);
    await screen.findByTestId('watchlist-workspace');

    await user.click(screen.getByTestId('watchlist-more-button'));
    const menu = await screen.findByTestId('watchlist-more-menu');
    await user.click(within(menu).getByTestId('watchlist-presets-button'));
    const item = await screen.findByTestId('watchlist-preset-item-view-a');

    // Radix hands focus back a tick after the menu unmounts; Columns takes it first
    fireEvent.click(item);
    const columnsBtn = within(screen.getByTestId('watchlist-more-menu')).getByRole('button', { name: /列配置|Columns/i });
    columnsBtn.focus();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(screen.queryByTestId('watchlist-preset-name-input')).toBeNull();
    expect(document.activeElement).toBe(columnsBtn);
  });

  it('on phones keeps More open for a tap inside popover content outside its React tree, and closes it for a tap elsewhere', async () => {
    mocks.isMobile = true;
    const user = userEvent.setup();
    renderAt(['/market']);
    await screen.findByTestId('watchlist-workspace');

    await user.click(screen.getByTestId('watchlist-more-button'));
    await screen.findByTestId('watchlist-more-menu');

    // A popover rendered outside More's React tree, so only More's onInteractOutside keeps it open.
    const foreignPopover = document.createElement('div');
    foreignPopover.setAttribute('data-slot', 'popover');
    const foreignButton = document.createElement('button');
    foreignButton.textContent = 'inside another popover';
    foreignPopover.appendChild(foreignButton);
    document.body.appendChild(foreignPopover);
    try {
      await user.click(foreignButton);
      expect(screen.getByTestId('watchlist-more-menu')).toBeTruthy();

      await user.click(screen.getByTestId('loc-display'));
      await waitFor(() => {
        expect(screen.queryByTestId('watchlist-more-menu')).toBeNull();
      });
    } finally {
      foreignPopover.remove();
    }
  });

  it('on desktop shows every toolbar control inline with no More button', async () => {
    renderAt(['/market']);
    const workspace = await screen.findByTestId('watchlist-workspace');
    expect(within(workspace).queryByTestId('watchlist-more-button')).toBeNull();
    expect(within(workspace).getByTestId('watchlist-export-csv-btn')).toBeTruthy();
    expect(within(workspace).getByTestId('watchlist-tier-policies-link')).toBeTruthy();
    expect(within(workspace).getByTestId('watchlist-presets-button')).toBeTruthy();
    expect(within(workspace).getByRole('button', { name: /按档分组|Group by tier/i })).toBeTruthy();
  });

  it('keeps ws and returnTo in tab URLs and restores each tab workspace and return path when switching tabs', async () => {
    const tab1 = '/market?symbol=AAPL&ws=ws-alpha&returnTo=%2Fchat%2Ft%2Fthread-alpha';
    const tab2 = '/market?symbol=NVDA&ws=ws-beta&returnTo=%2Fchat%2Ft%2Fthread-beta';

    function TabSwitcher() {
      const nav = useNavigate();
      return (
        <div>
          <button type="button" data-testid="switch-tab-1" onClick={() => nav(tab1)}>tab1</button>
          <button type="button" data-testid="switch-tab-2" onClick={() => nav(tab2)}>tab2</button>
        </div>
      );
    }

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(queryKeys.workspaces.home(), { workspace_id: 'home-ws', is_home: true });
    qc.setQueryData(['portfolioHoldings'], [{ symbol: 'NVDA' }]);
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={[tab1]}>
          <LocationProbe />
          <TabSwitcher />
          <Routes>
            <Route path="/market" element={<MarketView />} />
            <Route path="/chat/*" element={<div data-testid="chat-route" />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    // Tab 1 keeps ws and returnTo in the URL (never strips them).
    await waitFor(() => {
      const loc = screen.getByTestId('loc-display').textContent ?? '';
      expect(loc).toContain('ws=ws-alpha');
      expect(loc).toContain('returnTo=%2Fchat%2Ft%2Fthread-alpha');
    });
    expect(mocks.capturedChatProps.at(-1)?.activeWorkspaceId).toBe('ws-alpha');

    // Switch to Tab 2: URL and chat panel move to ws-beta + thread-beta.
    fireEvent.click(screen.getByTestId('switch-tab-2'));
    await waitFor(() => {
      expect(mocks.capturedChatProps.at(-1)?.activeWorkspaceId).toBe('ws-beta');
    });
    expect(screen.getByTestId('loc-display').textContent).toContain('ws=ws-beta');

    // Switch back to Tab 1: restores ws-alpha and /chat/t/thread-alpha (not stuck on Tab 2!).
    fireEvent.click(screen.getByTestId('switch-tab-1'));
    await waitFor(() => {
      expect(mocks.capturedChatProps.at(-1)?.activeWorkspaceId).toBe('ws-alpha');
    });
    const onReturn = mocks.capturedChatProps.at(-1)?.onReturnToChat as (() => void) | undefined;
    expect(typeof onReturn).toBe('function');
    act(() => { onReturn!(); });
    await waitFor(() => {
      expect(screen.getByTestId('loc-display').textContent).toBe('/chat/t/thread-alpha');
    });
  });

  it('restores Home scope when switching back to a tab without ws, and syncs ws URL when picking workspace in Watchlist', async () => {
    const homeChartTab = '/market?symbol=AAPL';
    const wsChartTab = '/market?symbol=NVDA&ws=ws-beta';
    const watchlistHomeTab = '/market';

    function TabSwitcher() {
      const nav = useNavigate();
      return (
        <div>
          <button type="button" data-testid="go-home-chart" onClick={() => nav(homeChartTab)}>home-chart</button>
          <button type="button" data-testid="go-ws-chart" onClick={() => nav(wsChartTab)}>ws-chart</button>
          <button type="button" data-testid="go-watchlist-home" onClick={() => nav(watchlistHomeTab)}>watchlist-home</button>
        </div>
      );
    }

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(queryKeys.workspaces.home(), { workspace_id: 'home-ws', is_home: true });
    qc.setQueryData(['portfolioHoldings'], [{ symbol: 'NVDA' }]);
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={[homeChartTab]}>
          <LocationProbe />
          <TabSwitcher />
          <Routes>
            <Route path="/market" element={<MarketView />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    // Starts on Home chart tab (no ws in URL).
    await waitFor(() => {
      expect(mocks.capturedChatProps.at(-1)?.scope).toBe('all');
      expect(mocks.capturedChatProps.at(-1)?.activeWorkspaceId).toBe('home-ws');
    });

    // Switch to workspace chart tab -> moves to ws-beta.
    fireEvent.click(screen.getByTestId('go-ws-chart'));
    await waitFor(() => {
      expect(mocks.capturedChatProps.at(-1)?.scope).toBe('workspace');
      expect(mocks.capturedChatProps.at(-1)?.activeWorkspaceId).toBe('ws-beta');
    });

    // Switch back to Home chart tab (no ws) -> must restore Home, not stay on ws-beta.
    fireEvent.click(screen.getByTestId('go-home-chart'));
    await waitFor(() => {
      expect(mocks.capturedChatProps.at(-1)?.scope).toBe('all');
      expect(mocks.capturedChatProps.at(-1)?.activeWorkspaceId).toBe('home-ws');
    });
    expect(screen.getByTestId('loc-display').textContent).toBe('/market?symbol=AAPL');

    // Switch to workspace chart tab again, then to Home watchlist (/market) -> must restore Home.
    fireEvent.click(screen.getByTestId('go-ws-chart'));
    await waitFor(() => {
      expect(mocks.capturedChatProps.at(-1)?.activeWorkspaceId).toBe('ws-beta');
    });
    fireEvent.click(screen.getByTestId('go-watchlist-home'));
    await waitFor(() => {
      expect(screen.getByTestId('watchlist-workspace')).toBeTruthy();
      expect(mocks.capturedChatProps.at(-1)?.scope).toBe('all');
      expect(mocks.capturedChatProps.at(-1)?.activeWorkspaceId).toBe('home-ws');
    });

    // Switching workspace inside Watchlist updates the URL `?ws=` via pickWorkspace/pickScope.
    act(() => { mocks.capturedChatProps.at(-1)?.onWorkspaceChange?.('ws-1'); });
    await waitFor(() => {
      expect(screen.getByTestId('loc-display').textContent).toBe('/market?ws=ws-1');
      expect(mocks.capturedChatProps.at(-1)?.scope).toBe('workspace');
      expect(mocks.capturedChatProps.at(-1)?.activeWorkspaceId).toBe('ws-1');
    });

    // Switching back to Home inside Watchlist removes `?ws=` from the URL.
    act(() => { mocks.capturedChatProps.at(-1)?.onScopeChange?.('all'); });
    await waitFor(() => {
      expect(screen.getByTestId('loc-display').textContent).toBe('/market');
      expect(mocks.capturedChatProps.at(-1)?.scope).toBe('all');
      expect(mocks.capturedChatProps.at(-1)?.activeWorkspaceId).toBe('home-ws');
    });
  });

  it('stays in Home without writing ?ws= after unmounting when global preference is workspace', async () => {
    function RouteNav() {
      const nav = useNavigate();
      return (
        <div>
          <button type="button" data-testid="go-chat" onClick={() => nav('/chat/t/other')}>chat</button>
          <button type="button" data-testid="go-home-chart" onClick={() => nav('/market?symbol=AAPL')}>home-chart</button>
          <button type="button" data-testid="go-home-watchlist" onClick={() => nav('/market')}>home-watchlist</button>
        </div>
      );
    }

    savePref('mode', 'ptc');
    savePref('selectedWorkspaceId', 'ws-1');
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(queryKeys.workspaces.home(), { workspace_id: 'home-ws', is_home: true });
    qc.setQueryData(['portfolioHoldings'], [{ symbol: 'NVDA' }]);

    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter initialEntries={['/market?symbol=NVDA&ws=ws-1']}>
          <LocationProbe />
          <RouteNav />
          <Routes>
            <Route path="/market" element={<MarketView />} />
            <Route path="/chat/*" element={<div data-testid="chat-route" />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    // First mounted on a workspace chart tab -> workspace scope (and pref saved as 'ptc').
    await waitFor(() => {
      expect(mocks.capturedChatProps.at(-1)?.scope).toBe('workspace');
      expect(mocks.capturedChatProps.at(-1)?.activeWorkspaceId).toBe('ws-1');
    });

    // Navigate away so MarketView unmounts while global preference remains workspace ('ptc').
    fireEvent.click(screen.getByTestId('go-chat'));
    expect(await screen.findByTestId('chat-route')).toBeTruthy();

    // Re-open a Home chart URL (no ?ws=) -> must stay in Home and never write ?ws= into the URL.
    mocks.capturedChatProps = [];
    fireEvent.click(screen.getByTestId('go-home-chart'));
    await waitFor(() => {
      expect(screen.getByTestId('market-chart')).toBeTruthy();
      expect(mocks.capturedChatProps.at(-1)?.scope).toBe('all');
      expect(mocks.capturedChatProps.at(-1)?.activeWorkspaceId).toBe('home-ws');
    });
    expect(screen.getByTestId('loc-display').textContent).toBe('/market?symbol=AAPL');
    expect(screen.getByTestId('loc-display').textContent).not.toContain('ws=');

    // Unmount again and open Home watchlist (/market, no ?ws=) with pref set to workspace -> stays Home, no ?ws=.
    savePref('mode', 'ptc');
    fireEvent.click(screen.getByTestId('go-chat'));
    expect(await screen.findByTestId('chat-route')).toBeTruthy();
    mocks.capturedChatProps = [];
    fireEvent.click(screen.getByTestId('go-home-watchlist'));
    await waitFor(() => {
      expect(screen.getByTestId('watchlist-workspace')).toBeTruthy();
      expect(mocks.capturedChatProps.at(-1)?.scope).toBe('all');
      expect(mocks.capturedChatProps.at(-1)?.activeWorkspaceId).toBe('home-ws');
    });
    expect(screen.getByTestId('loc-display').textContent).toBe('/market');
    expect(screen.getByTestId('loc-display').textContent).not.toContain('ws=');
  });

  it('r6: picking ws-2 from Home via the real toolbar updates both page and URL to ws-2 when ws-1 was last selected', async () => {
    function RealScopeToolbar(props: {
      scope: 'all' | 'workspace';
      workspaces?: Array<{ workspace_id: string; name: string }>;
      selectedWorkspaceId?: string | null;
      onScopeChange?: (scope: 'all' | 'workspace') => void;
      onWorkspaceChange?: (id: string) => void;
    }) {
      const items = useToolbarItems({
        subagentsAllowed: null,
        onToggleSubagents: () => {},
        watchMode: false,
        setWatchMode: () => {},
        marketWatchEnabled: false,
        workspaces: (props.workspaces ?? []) as ComposerWorkspace[],
        selectedWorkspaceId: props.selectedWorkspaceId,
        onWorkspaceChange: props.onWorkspaceChange,
        scope: props.scope,
        onScopeChange: props.onScopeChange,
      });
      const scopeItem = items.find((i) => i.id === 'scope');
      return <div data-testid="real-scope-toolbar">{scopeItem?.inline({ measureOnly: false })}</div>;
    }

    mocks.chatPanelExtra = (props) => <RealScopeToolbar {...props} />;

    renderAt(['/market?symbol=AAPL']);

    // Starts in Home (no ?ws=), while previously selected workspace is ws-1.
    await waitFor(() => {
      expect(screen.getByTestId('market-chart')).toBeTruthy();
      expect(mocks.capturedChatProps.at(-1)?.scope).toBe('all');
      expect(mocks.capturedChatProps.at(-1)?.selectedWorkspaceId).toBe('ws-1');
      expect(mocks.capturedChatProps.at(-1)?.activeWorkspaceId).toBe('home-ws');
    });
    expect(screen.getByTestId('loc-display').textContent).toBe('/market?symbol=AAPL');

    // Open the real composer scope picker and select ws-2 (triggers onWorkspaceChange('ws-2') then onScopeChange('workspace')).
    const toolbar = screen.getByTestId('real-scope-toolbar');
    fireEvent.click(within(toolbar).getByRole('button'));
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('menuitemradio', { name: 'Workspace 2' }));

    // Both page state and tab URL must land on ws-2 (never overwritten back to ws-1).
    await waitFor(() => {
      expect(mocks.capturedChatProps.at(-1)?.scope).toBe('workspace');
      expect(mocks.capturedChatProps.at(-1)?.selectedWorkspaceId).toBe('ws-2');
      expect(mocks.capturedChatProps.at(-1)?.activeWorkspaceId).toBe('ws-2');
      expect(screen.getByTestId('loc-display').textContent).toBe('/market?symbol=AAPL&ws=ws-2');
    });

    // Switch back to Home, then re-pick the now-selected ws-2 (only onScopeChange('workspace') fires).
    fireEvent.click(within(screen.getByTestId('real-scope-toolbar')).getByRole('button'));
    const dialogHome = await screen.findByRole('dialog');
    const homeRadio = within(dialogHome).getAllByRole('menuitemradio')[0];
    fireEvent.click(homeRadio);
    await waitFor(() => {
      expect(mocks.capturedChatProps.at(-1)?.scope).toBe('all');
      expect(screen.getByTestId('loc-display').textContent).toBe('/market?symbol=AAPL');
    });

    fireEvent.click(within(screen.getByTestId('real-scope-toolbar')).getByRole('button'));
    const dialogAgain = await screen.findByRole('dialog');
    fireEvent.click(within(dialogAgain).getByRole('menuitemradio', { name: 'Workspace 2' }));
    await waitFor(() => {
      expect(mocks.capturedChatProps.at(-1)?.scope).toBe('workspace');
      expect(mocks.capturedChatProps.at(-1)?.activeWorkspaceId).toBe('ws-2');
      expect(screen.getByTestId('loc-display').textContent).toBe('/market?symbol=AAPL&ws=ws-2');
    });
  });

  it('r6: clicking a same-symbol different-timeframe layer card keeps ?thread= and restores the thread after refresh (remount)', async () => {
    function RealLayerCardAndThreadProbe(props: {
      symbol: string;
      interval?: string;
      activeWorkspaceId?: string | null;
      onJumpToChart?: (symbol: string, timeframe: string) => void;
    }) {
      const threadRoute = useMarketThreadRoute(props.activeWorkspaceId ?? null, props.symbol);
      const surface = {
        chartPresent: true,
        activeSymbol: props.symbol,
        activeTimeframe: props.interval,
        onJumpToChart: props.onJumpToChart,
      };
      const sameSymbolCard = {
        symbol: 'NVDA',
        timeframe: '4hour',
        workspaceId: props.activeWorkspaceId ?? undefined,
        layers: [{ layer_id: 'l-4h', title: '4H Support', summary: 'Key support' }],
      };
      const crossSymbolCard = {
        symbol: 'AAPL',
        timeframe: '1hour',
        workspaceId: props.activeWorkspaceId ?? undefined,
        layers: [{ layer_id: 'l-aapl', title: 'AAPL Breakout', summary: 'Breakout' }],
      };
      return (
        <ChartSurfaceContext.Provider value={surface}>
          <span data-testid="active-thread-id">{threadRoute.threadId}</span>
          <div data-testid="same-symbol-layer-card">
            <InlineChartLayerCard card={sameSymbolCard as never} />
          </div>
          <div data-testid="cross-symbol-layer-card">
            <InlineChartLayerCard card={crossSymbolCard as never} />
          </div>
        </ChartSurfaceContext.Provider>
      );
    }

    mocks.chatPanelExtra = (props) => <RealLayerCardAndThreadProbe {...props} />;

    const firstRender = renderAt(['/market?symbol=NVDA&tf=1day&ws=ws-1&thread=th-existing']);

    await waitFor(() => {
      expect(screen.getByTestId('market-chart').getAttribute('data-symbol')).toBe('NVDA');
      expect(screen.getByTestId('market-chart').getAttribute('data-interval')).toBe('1day');
      expect(screen.getByTestId('active-thread-id').textContent).toBe('th-existing');
    });

    // Click the same-symbol, different-timeframe layer card (NVDA · 4h).
    fireEvent.click(within(screen.getByTestId('same-symbol-layer-card')).getByRole('button'));

    await waitFor(() => {
      expect(screen.getByTestId('market-chart').getAttribute('data-symbol')).toBe('NVDA');
      expect(screen.getByTestId('market-chart').getAttribute('data-interval')).toBe('4hour');
      expect(screen.getByTestId('active-thread-id').textContent).toBe('th-existing');
      const loc = screen.getByTestId('loc-display').textContent ?? '';
      const params = new URLSearchParams(loc.split('?')[1]);
      expect(params.get('symbol')).toBe('NVDA');
      expect(params.get('tf')).toBe('4hour');
      expect(params.get('ws')).toBe('ws-1');
      expect(params.get('thread')).toBe('th-existing');
    });

    const urlAfterSwitch = screen.getByTestId('loc-display').textContent!;

    // Simulate a full refresh: unmount, clear localStorage so only the URL can restore the thread, and remount.
    firstRender.unmount();
    localStorage.clear();
    resetLayerViewForTesting();

    renderAt([urlAfterSwitch]);

    await waitFor(() => {
      expect(screen.getByTestId('market-chart').getAttribute('data-symbol')).toBe('NVDA');
      expect(screen.getByTestId('market-chart').getAttribute('data-interval')).toBe('4hour');
      expect(screen.getByTestId('active-thread-id').textContent).toBe('th-existing');
    });
    expect(new URLSearchParams((screen.getByTestId('loc-display').textContent ?? '').split('?')[1]).get('thread')).toBe('th-existing');

    // Cross-symbol layer card jump keeps current behavior (drops ?thread= from URL).
    fireEvent.click(within(screen.getByTestId('cross-symbol-layer-card')).getByRole('button'));
    await waitFor(() => {
      expect(screen.getByTestId('market-chart').getAttribute('data-symbol')).toBe('AAPL');
      expect(screen.getByTestId('market-chart').getAttribute('data-interval')).toBe('1hour');
      const params = new URLSearchParams((screen.getByTestId('loc-display').textContent ?? '').split('?')[1]);
      expect(params.get('symbol')).toBe('AAPL');
      expect(params.get('tf')).toBe('1hour');
      expect(params.get('ws')).toBe('ws-1');
      expect(params.get('thread')).toBeNull();
    });
  });

  it('r8 item 1: wires live watchlist_manage_columns(create_column) and watchlist_apply_table_state results into table state, custom cells (including pending recheck), and column picker', async () => {
    const corrCol: WatchlistCustomColumn = {
      column_id: 'col-corr-252',
      slug: 'corr_tlt_252d',
      label: 'TLT 252日相关性',
      description: '与 TLT 过去 252 个交易日的相关系数',
      format_type: 'number',
      decimals: 2,
    };
    mocks.customColumnsList = [corrCol];
    mocks.metricsOverride = {
      data: {
        ...mocks.watchlistMetrics,
        custom_columns: [corrCol],
        pending_symbols: ['AVGO'],
        pending_custom_column_symbols: ['AVGO'],
        items: {
          ...mocks.watchlistMetrics.items,
          NVDA: {
            ...mocks.watchlistMetrics.items.NVDA,
            custom_columns: { corr_tlt_252d: 0.37 },
          },
          AVGO: {
            ...mocks.watchlistMetrics.items.NVDA,
            ticker: 'AVGO',
            price: 179.2,
            rsi_14d: 45.0,
            custom_columns: { corr_tlt_252d: null },
          },
          NET: {
            ...mocks.watchlistMetrics.items.NVDA,
            ticker: 'NET',
            price: 112.5,
            rsi_14d: 39.1,
            custom_columns: { corr_tlt_252d: -0.22 },
          },
        },
      },
      isLoading: false,
      isError: false,
      isSuccess: true,
    };

    renderAt(['/market']);
    expect(await screen.findByTestId('watchlist-workspace')).toBeTruthy();

    // Column picker lists the custom column alongside built-in columns
    fireEvent.click(screen.getByRole('button', { name: /列配置|Columns/i }));
    const pickerDialog = await screen.findByRole('dialog');
    expect(within(pickerDialog).getByText('TLT 252日相关性')).toBeTruthy();

    // Trigger live `watchlist_manage_columns` (`create_column`) event from right-side chat panel
    const onToolResult = mocks.capturedChatProps.at(-1)?.onWatchlistToolResult;
    expect(typeof onToolResult).toBe('function');
    act(() => {
      onToolResult?.({
        type: 'watchlist_custom_column_created',
        column: corrCol,
        column_key: 'custom:corr_tlt_252d',
        message: '已创建个人自定义指标列',
      });
    });

    // Header and cells for custom:corr_tlt_252d appear immediately (NVDA=0.37, AVGO=pending recheck)
    await waitFor(() => {
      const th = document.querySelector('th[data-column-key="custom:corr_tlt_252d"]');
      expect(th?.textContent).toContain('TLT 252日相关性');
    });
    const nvdaRow = screen.getByTestId('watchlist-row-NVDA');
    const nvdaCustomCell = nvdaRow.querySelector('td[data-column-key="custom:corr_tlt_252d"]');
    expect(nvdaCustomCell?.textContent).toBe('0.37');
    expect(nvdaCustomCell?.getAttribute('data-custom-column-status')).toBe('ok');

    const avgoRow = screen.getByTestId('watchlist-row-AVGO');
    const avgoCustomCell = avgoRow.querySelector('td[data-column-key="custom:corr_tlt_252d"]');
    expect(avgoCustomCell?.getAttribute('data-custom-column-status')).toBe('pending');
    expect(avgoCustomCell?.textContent).toMatch(/待重查|Rechecking/);

    // Trigger live `watchlist_apply_table_state` event: filter to watch tier, hide chg_3m, sort by custom col asc
    act(() => {
      onToolResult?.({
        type: 'watchlist_table_state',
        version: 1,
        table_state: {
          tier_filter: 'watch',
          hide_columns: ['chg_3m'],
          show_columns: ['vol_ratio_5_20'],
          sort: { column: 'custom:corr_tlt_252d', direction: 'asc' },
          reset: false,
        },
        summary: '已应用表格调整',
      });
    });

    await waitFor(() => {
      expect(screen.queryByTestId('watchlist-row-NVDA')).toBeNull();
      expect(screen.getByTestId('watchlist-row-AVGO')).toBeTruthy();
      expect(document.querySelector('th[data-column-key="chg_3m"]')).toBeNull();
      expect(document.querySelector('th[data-column-key="vol_ratio_5_20"]')).toBeTruthy();
    });
  });

  it('r8 item 2: supports saving, switching, deleting multi-view presets and exporting CSV from toolbar', async () => {
    const presetA: WatchlistViewPreset = {
      view_id: 'view-a',
      name: '估值视角',
      is_default: false,
      columns: ['tier', 'price', 'pe_fy1', 'pe_fy2'],
      view_state: { tier_filter: 'core', sort_field: 'pe_fy1', sort_dir: 'asc' },
    };
    const presetB: WatchlistViewPreset = {
      view_id: 'view-b',
      name: '动量追踪',
      is_default: false,
      columns: ['tier', 'price', 'rsi_14d'],
      view_state: { tier_filter: 'radar', sort_field: 'rsi_14d', sort_dir: 'desc' },
    };
    mocks.savedViewsList = [presetA];
    mocks.createWatchlistViewMock.mockResolvedValue({ ok: true, view: presetB });
    mocks.deleteWatchlistViewMock.mockResolvedValue({ ok: true, deleted: true, view_id: 'view-a' });
    mocks.exportWatchlistCsvMock.mockResolvedValue({
      blob: new Blob(['Ticker,Name\nNVDA,NVIDIA Corp\n'], { type: 'text/csv;charset=utf-8' }),
      filename: 'watchlist.csv',
    });

    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    const createUrlSpy = vi.fn(() => 'blob:watchlist-csv');
    const revokeUrlSpy = vi.fn();
    URL.createObjectURL = createUrlSpy;
    URL.revokeObjectURL = revokeUrlSpy;

    try {
      renderAt(['/market']);
      expect(await screen.findByTestId('watchlist-workspace')).toBeTruthy();

      // Open presets menu and switch to presetA
      fireEvent.click(screen.getByTestId('watchlist-presets-button'));
      fireEvent.click(await screen.findByTestId('watchlist-preset-item-view-a'));

      await waitFor(() => {
        expect(screen.getByTestId('watchlist-row-NVDA')).toBeTruthy();
        expect(screen.queryByTestId('watchlist-row-AVGO')).toBeNull();
        expect(document.querySelector('th[data-column-key="pe_fy1"]')).toBeTruthy();
        expect(document.querySelector('th[data-column-key="rsi_14d"]')).toBeNull();
      });

      // Open presets menu, save a new preset, and delete presetA
      fireEvent.click(screen.getByTestId('watchlist-presets-button'));
      const nameInput = await screen.findByTestId('watchlist-preset-name-input');
      fireEvent.change(nameInput, { target: { value: '动量追踪' } });
      fireEvent.click(screen.getByTestId('watchlist-preset-save-btn'));

      await waitFor(() => {
        expect(mocks.createWatchlistViewMock).toHaveBeenCalledWith(
          expect.objectContaining({
            name: '动量追踪',
            columns: ['tier', 'price', 'pe_fy1', 'pe_fy2'],
          }),
        );
      });

      fireEvent.click(screen.getByRole('button', { name: /删除预设 估值视角|Delete preset 估值视角/i }));
      await waitFor(() => {
        expect(mocks.deleteWatchlistViewMock).toHaveBeenCalledWith('view-a');
      });

      // Export CSV via toolbar button
      fireEvent.click(screen.getByTestId('watchlist-export-csv-btn'));
      await waitFor(() => {
        expect(mocks.exportWatchlistCsvMock).toHaveBeenCalledWith(
          expect.objectContaining({
            tier: 'core',
            columns: ['tier', 'price', 'pe_fy1', 'pe_fy2'],
            includeCustomColumns: true,
          }),
        );
        expect(createUrlSpy).toHaveBeenCalledTimes(1);
        expect(revokeUrlSpy).toHaveBeenCalledWith('blob:watchlist-csv');
      });
    } finally {
      URL.createObjectURL = origCreateObjectURL;
      URL.revokeObjectURL = origRevokeObjectURL;
    }
  });

  it('r8 item 3: WatchlistAddModal preserves newlines on multiline paste, splits tickers, and supports Radar tier preview & confirm', async () => {
    mocks.previewMutateMock.mockResolvedValue({
      ok: true,
      action: 'watchlist_batch_add',
      raw_action: 'add',
      snapshot_id: 'snap-radar-6',
      requires_confirmation: true,
      target_tickers: ['NVDA', 'TSM', '0700.HK', 'NET', 'AVGO', 'META'],
      target_tier: 'radar',
      affected_tickers: [
        { ticker: 'NVDA', new_tier: 'radar' },
        { ticker: 'TSM', new_tier: 'radar' },
        { ticker: '0700.HK', new_tier: 'radar' },
        { ticker: 'NET', new_tier: 'radar' },
        { ticker: 'AVGO', new_tier: 'radar' },
        { ticker: 'META', new_tier: 'radar' },
      ],
      affected_workspaces: [],
      task_summary: {},
    });
    mocks.mutateWatchlistMock.mockResolvedValue({ ok: true });

    const onClose = vi.fn();
    const onSuccess = vi.fn();
    render(<WatchlistAddModal open={true} onClose={onClose} onSuccess={onSuccess} />);

    const textarea = screen.getByTestId('watchlist-add-tickers-textarea') as HTMLTextAreaElement;
    expect(textarea.tagName).toBe('TEXTAREA');

    // Paste a column of 6 tickers with newlines and a duplicate
    fireEvent.change(textarea, {
      target: { value: 'nvda\ntsm\n0700.hk\r\nnet\navgo\nmeta\nNVDA' },
    });
    expect(screen.getByTestId('watchlist-add-parsed-count').textContent).toContain('6');

    // Select Radar tier
    fireEvent.click(screen.getByRole('button', { name: /雷达|Radar/i }));

    // Submit -> previews with all 6 split tickers and tier='radar'
    fireEvent.click(screen.getByRole('button', { name: /^添加$|^Add$/i }));
    await waitFor(() => {
      expect(mocks.previewMutateMock).toHaveBeenCalledWith({
        action: 'add',
        tickers: ['NVDA', 'TSM', '0700.HK', 'NET', 'AVGO', 'META'],
        tier: 'radar',
      });
    });

    // Confirm preview modal -> mutates with snapshot_id
    fireEvent.click(await screen.findByRole('button', { name: /确认执行|Confirm/i }));
    await waitFor(() => {
      expect(mocks.mutateWatchlistMock).toHaveBeenCalledWith({
        action: 'add',
        snapshot_id: 'snap-radar-6',
      });
      expect(onSuccess).toHaveBeenCalledTimes(1);
    });
  });

  it('r9 items 1, 2, 3, 4, 8: opens matched workspace from table, filters deleted preset columns, saves tags sort, localizes notices, and warns before CSV download when values are pending', async () => {
    const keepCol: WatchlistCustomColumn = {
      column_id: 'col-keep',
      slug: 'keep_metric',
      label: 'Keep Metric',
      format_type: 'number',
      decimals: 2,
    };
    mocks.customColumnsList = [keepCol];
    mocks.metricsOverride = {
      data: {
        ...mocks.watchlistMetrics,
        custom_columns: [keepCol],
        custom_columns_error: '服务端中文超时原文不应该直接展示',
        custom_columns_error_code: 'eval_timeout',
        pending_symbols: ['NVDA'],
        pending_custom_column_symbols: ['NVDA'],
        items: {
          ...mocks.watchlistMetrics.items,
          NVDA: {
            ...mocks.watchlistMetrics.items.NVDA,
            custom_columns: { keep_metric: null },
          },
        },
      },
      isLoading: false,
      isError: false,
      isSuccess: true,
    };

    const stalePreset: WatchlistViewPreset = {
      view_id: 'view-stale',
      name: '含已删列预设',
      is_default: false,
      columns: ['tier', 'price', 'tags', 'custom:removed_col', 'custom:keep_metric'],
      view_state: {
        tier_filter: 'all',
        sort_field: 'custom:removed_col',
        sort_dir: 'desc',
      },
    };
    mocks.savedViewsList = [stalePreset];
    mocks.createWatchlistViewMock.mockRejectedValueOnce({
      response: {
        status: 409,
        data: { detail: { code: 'duplicate_name', message: '服务端中文重名原文' } },
      },
    });
    mocks.createWatchlistViewMock.mockResolvedValueOnce({
      ok: true,
      view: {
        view_id: 'view-tags',
        name: '标签排序',
        is_default: false,
        columns: ['tier', 'price', 'tags', 'custom:keep_metric'],
        view_state: { tier_filter: 'all', sort_field: 'tags', sort_dir: 'desc' },
      },
    });
    const callOrder: string[] = [];
    mocks.toast.mockImplementation((arg: { title?: string }) => {
      if (arg?.title) callOrder.push(`toast:${arg.title}`);
    });
    mocks.exportWatchlistCsvMock.mockResolvedValue({
      blob: new Blob(['Ticker,Name,Price\nNVDA,NVIDIA Corp,pending\n'], { type: 'text/csv;charset=utf-8' }),
      filename: 'watchlist.csv',
      pendingCount: 2,
    });

    const origCreateObjectURL = URL.createObjectURL;
    const origRevokeObjectURL = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn(() => {
      callOrder.push('download:createObjectURL');
      return 'blob:watchlist-r9';
    });
    URL.revokeObjectURL = vi.fn();

    try {
      renderAt(['/market']);
      expect(await screen.findByTestId('watchlist-workspace')).toBeTruthy();

      // Item 2: Selecting a preset containing a deleted custom column filters it out and clears stale sort
      fireEvent.click(screen.getByTestId('watchlist-presets-button'));
      fireEvent.click(await screen.findByTestId('watchlist-preset-item-view-stale'));
      await waitFor(() => {
        expect(document.querySelector('th[data-column-key="custom:removed_col"]')).toBeNull();
        expect(document.querySelector('th[data-column-key="custom:keep_metric"]')).toBeTruthy();
        expect(document.querySelector('th[data-column-key="tags"]')).toBeTruthy();
      });

      // Item 4: Timeout cell tooltip uses localized marketView text, NEVER raw server string
      const nvdaRow = screen.getByTestId('watchlist-row-NVDA');
      const keepCell = nvdaRow.querySelector('td[data-column-key="custom:keep_metric"]');
      expect(keepCell?.getAttribute('data-custom-column-status')).toBe('pending');
      expect(keepCell?.getAttribute('title')).not.toContain('服务端中文超时原文');

      // Item 4: Table-state directive toast is generated from directive fields, NEVER raw server summary
      const onToolResult = mocks.capturedChatProps.at(-1)?.onWatchlistToolResult;
      act(() => {
        onToolResult?.({
          type: 'watchlist_table_state',
          version: 1,
          table_state: { sort: { column: 'tags', direction: 'asc' }, reset: false },
          summary: '服务端中文调表原文不应该出现',
        });
      });
      await waitFor(() => {
        const lastToast = mocks.toast.mock.calls.at(-1)?.[0] as { title?: string } | undefined;
        expect(lastToast?.title).toBeTruthy();
        expect(lastToast?.title).not.toContain('服务端中文调表原文');
      });

      // Item 3 & 4: Sort by tags and save preset -> first attempt gets duplicate_name 409 localized without server text
      fireEvent.click(document.querySelector('th[data-column-key="tags"]')!);
      fireEvent.click(screen.getByTestId('watchlist-presets-button'));
      const presetInput = await screen.findByTestId('watchlist-preset-name-input');
      fireEvent.change(presetInput, { target: { value: '含已删列预设' } });
      fireEvent.click(screen.getByTestId('watchlist-preset-save-btn'));
      await waitFor(() => {
        const errToast = mocks.toast.mock.calls.at(-1)?.[0] as { title?: string; variant?: string } | undefined;
        expect(errToast?.variant).toBe('destructive');
        expect(errToast?.title).not.toContain('服务端中文重名原文');
      });

      // Second save succeeds with sort_field: 'tags'
      fireEvent.change(presetInput, { target: { value: '标签排序' } });
      fireEvent.click(screen.getByTestId('watchlist-preset-save-btn'));
      await waitFor(() => {
        expect(mocks.createWatchlistViewMock).toHaveBeenLastCalledWith(
          expect.objectContaining({
            name: '标签排序',
            view_state: expect.objectContaining({ sort_field: 'tags' }),
          }),
        );
      });

      // Item 8: Export CSV with pendingCount=2 shows partial notice toast BEFORE download starts
      callOrder.length = 0;
      fireEvent.click(screen.getByTestId('watchlist-export-csv-btn'));
      await waitFor(() => {
        expect(callOrder.some((e) => e.startsWith('toast:'))).toBe(true);
        expect(callOrder.includes('download:createObjectURL')).toBe(true);
      });
      const toastIdx = callOrder.findIndex((e) => e.startsWith('toast:'));
      const downloadIdx = callOrder.indexOf('download:createObjectURL');
      expect(toastIdx).toBeGreaterThanOrEqual(0);
      expect(toastIdx).toBeLessThan(downloadIdx);

      // Item 1: Clicking matched workspace icon on NVDA navigates to /chat/ws-nvda
      fireEvent.click(screen.getByTestId('watchlist-open-workspace-NVDA'));
      await waitFor(() => {
        expect(screen.getByTestId('loc-display').textContent).toBe('/chat/ws-nvda');
      });
    } finally {
      URL.createObjectURL = origCreateObjectURL;
      URL.revokeObjectURL = origRevokeObjectURL;
    }
  });

  it('r9 item 7: WatchlistAddModal always shows preview and waits for confirmation on small 2-5 multiline batch and submits raw params when exempt', async () => {
    mocks.previewMutateMock.mockReset();
    mocks.mutateWatchlistMock.mockReset();

    mocks.previewMutateMock.mockResolvedValueOnce({
      ok: true,
      action: null,
      raw_action: 'add',
      snapshot_id: null,
      requires_confirmation: false,
      target_tickers: ['NVDA', 'TSM', '0700.HK'],
      target_tier: 'radar',
      affected_tickers: [
        { ticker: 'NVDA', new_tier: 'radar' },
        { ticker: 'TSM', new_tier: 'radar' },
        { ticker: '0700.HK', new_tier: 'radar' },
      ],
      affected_workspaces: [],
      task_summary: {},
      card_title: '',
      card_description: '',
    });
    mocks.mutateWatchlistMock.mockResolvedValueOnce({ ok: true, added_tickers: ['NVDA', 'TSM', '0700.HK'] });

    const onClose = vi.fn();
    const onSuccess = vi.fn();
    render(<WatchlistAddModal open={true} onClose={onClose} onSuccess={onSuccess} />);

    const textarea = screen.getByTestId('watchlist-add-tickers-textarea') as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: 'NVDA\nTSM\n0700.HK' } });
    fireEvent.click(screen.getByRole('button', { name: /雷达|Radar/i }));
    fireEvent.click(screen.getByRole('button', { name: /^添加$|^Add$/i }));

    // Must NOT auto-write; must display preview and wait for user click on confirm
    const confirmBtn = await screen.findByRole('button', { name: /确认执行|Confirm/i });
    expect(mocks.mutateWatchlistMock).not.toHaveBeenCalled();

    fireEvent.click(confirmBtn);
    await waitFor(() => {
      expect(mocks.mutateWatchlistMock).toHaveBeenCalledWith({
        action: 'add',
        tickers: ['NVDA', 'TSM', '0700.HK'],
        tier: 'radar',
      });
      expect(onSuccess).toHaveBeenCalledTimes(1);
    });
  });
});
