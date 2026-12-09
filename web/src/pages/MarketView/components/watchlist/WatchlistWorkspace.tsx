import React, { useState, useMemo, useCallback, useEffect, useRef } from 'react';
import { useNavigate } from 'react-router';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Plus, Layers, Search, MessageSquare, AlertTriangle, RefreshCw, Sliders, Download, MoreHorizontal } from 'lucide-react';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { useSheetSwipeHold } from '@/lib/dalton/sheetSwipeHold';
import { SidebarReveal } from '@/components/Sidebar/SidebarReveal';
import type { ComposerScope } from '@/components/ui/chat-input.types';
import type { Workspace } from '@/types/api';
import { useToast } from '@/components/ui/use-toast';
import { useIsMobile } from '@/hooks/useIsMobile';
import { useWorkspace } from '@/hooks/useWorkspace';
import { portfolioHoldingsQuery } from '@/packs/finance/hooks/membershipQueries';
import { queryKeys } from '@/lib/queryKeys';
import { apiErrorDetailMessage, apiErrorObject, apiErrorStatus } from '@/api/errors';
import { useQuotes } from '@/lib/quotes';
import { useMarketStatus } from '@/lib/quotes/useMarketStatus';
import {
  BATCH1_WATCHLIST_COLUMNS,
  DEFAULT_WATCHLIST_COLUMNS,
  applyWatchlistTableStateDirective,
  buildPersonalWatchlistContextText,
  canonicalizeWatchlistColumnKey,
  createWatchlistView,
  customColumnKey,
  customColumnSlug,
  deleteWatchlistCustomColumn,
  deleteWatchlistView,
  exportWatchlistCsv,
  flattenWatchlistCompanies,
  isBuiltinWatchlistColumn,
  isCustomColumnKey,
  isSortableWatchlistColumn,
  mergeQuotesIntoWatchlistMetrics,
  mutateWatchlist,
  previewWatchlistMutation,
  reconcileWatchlist,
  updateWatchlistView,
  usePersonalWatchlist,
  usePersonalWatchlistMetrics,
  useWatchlistCustomColumns,
  useWatchlistViews,
  type PersonalWatchlistCompany,
  type WatchlistAnyColumnKey,
  type WatchlistChatToolEvent,
  type WatchlistColumnKey,
  type WatchlistCustomColumn,
  type WatchlistCustomColumnsResponse,
  type WatchlistPreviewResponse,
  type WatchlistTableStateDirective,
  type WatchlistTier,
  type WatchlistViewPreset,
  type WatchlistViewsResponse,
} from '@/lib/dalton/watchlist';
import { useTeamReadOnly } from '../../../ChatAgent/components/dalton/TeamSharing';
import { buildMarketViewUrl } from '../../utils/marketRoute';
import MarketChatPanel from '../MarketChatPanel';
import { WatchlistColumnPicker } from './WatchlistColumnPicker';
import { WatchlistViewPresetsMenu } from './WatchlistViewPresetsMenu';
import { WatchlistAddModal } from './WatchlistAddModal';
import { WatchlistFullTable, type WatchlistSortField } from './WatchlistFullTable';

// Chat and More sit side by side on phones: each touch box reaches half the
// gap (gap-2) past its button, so the two boxes meet without overlapping. The
// box is sized from the padding box, so the 1px border on each side is added back.
const MOBILE_ADJACENT_TAP_TARGET = { '--tap-target-w': 'calc(100% + 0.5rem + 2px)' } as React.CSSProperties;

// Presets and Columns open their own popover from inside More; working in that
// inner popover keeps More open. Clicks anywhere else still close it.
function keepMoreMenuOpenForNestedPopover(event: Event): void {
  const target = event.target;
  if (target instanceof Element && target.closest('[data-radix-popper-content-wrapper], [data-slot="popover"]')) {
    event.preventDefault();
  }
}

const STORAGE_COLS_KEY = 'dalton:watchlist:visibleColumns:v2';
const LEGACY_STORAGE_COLS_KEY = 'dalton:watchlist:visibleColumns:v1';
const SESSION_FILTER_KEY = 'dalton:watchlist:tierFilter:v1';
const SESSION_VIEW_STATE_KEY = 'dalton:watchlist:viewState:v1';

interface PersistedWatchlistViewState {
  tierFilter: WatchlistTier | 'all';
  searchQuery: string;
  groupedByTier: boolean;
  holdingsOnly: boolean;
  sortField: WatchlistSortField | null;
  sortDir: 'asc' | 'desc';
  scrollTop: number;
}

export interface WatchlistWorkspaceProps {
  scope: ComposerScope;
  onScopeChange: (scope: ComposerScope) => void;
  activeWorkspaceId: string | null;
  workspaces: Workspace[];
  selectedWorkspaceId: string | null;
  workspacePending?: boolean;
  onWorkspaceChange: (id: string) => void;
  chatPanelWidth: number;
  onDragStart: (e: React.MouseEvent) => void;
  onJumpToChart: (symbol: string, timeframe?: string | null) => void;
}

interface PendingConfirmAction {
  kind: 'set_tier' | 'remove';
  company: PersonalWatchlistCompany;
  nextTier?: WatchlistTier;
  preview: WatchlistPreviewResponse;
}

function loadSavedColumns(): WatchlistAnyColumnKey[] {
  try {
    const allowed = new Set<string>(BATCH1_WATCHLIST_COLUMNS);
    const parseColumns = (raw: string | null): WatchlistAnyColumnKey[] | null => {
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (!Array.isArray(parsed)) return null;
      const valid = parsed.filter(
        (k): k is WatchlistAnyColumnKey =>
          typeof k === 'string' && (allowed.has(k) || isCustomColumnKey(k)),
      );
      return valid.length > 0 ? valid : null;
    };

    const current = parseColumns(localStorage.getItem(STORAGE_COLS_KEY));
    if (current) return current;

    // Migrate Batch-1 users' saved column preferences from v1 to v2 without losing selections
    const legacy = parseColumns(localStorage.getItem(LEGACY_STORAGE_COLS_KEY));
    if (legacy) {
      try {
        localStorage.setItem(STORAGE_COLS_KEY, JSON.stringify(legacy));
      } catch {
        // ignore storage write errors
      }
      return legacy;
    }

    return [...DEFAULT_WATCHLIST_COLUMNS];
  } catch {
    return [...DEFAULT_WATCHLIST_COLUMNS];
  }
}

function loadSessionViewState(): PersistedWatchlistViewState {
  const defaults: PersistedWatchlistViewState = {
    tierFilter: 'all',
    searchQuery: '',
    groupedByTier: false,
    holdingsOnly: false,
    sortField: null,
    sortDir: 'desc',
    scrollTop: 0,
  };
  try {
    const rawState = sessionStorage.getItem(SESSION_VIEW_STATE_KEY);
    if (rawState) {
      const parsed = JSON.parse(rawState) as Partial<PersistedWatchlistViewState>;
      const tf = parsed.tierFilter;
      return {
        tierFilter: tf === 'core' || tf === 'watch' || tf === 'radar' || tf === 'all' ? tf : 'all',
        searchQuery: typeof parsed.searchQuery === 'string' ? parsed.searchQuery : '',
        groupedByTier: Boolean(parsed.groupedByTier),
        holdingsOnly: Boolean(parsed.holdingsOnly),
        sortField: typeof parsed.sortField === 'string' ? (parsed.sortField as WatchlistSortField) : null,
        sortDir: parsed.sortDir === 'asc' ? 'asc' : 'desc',
        scrollTop: typeof parsed.scrollTop === 'number' && parsed.scrollTop >= 0 ? parsed.scrollTop : 0,
      };
    }
    const legacy = sessionStorage.getItem(SESSION_FILTER_KEY);
    if (legacy === 'core' || legacy === 'watch' || legacy === 'radar' || legacy === 'all') {
      return { ...defaults, tierFilter: legacy };
    }
  } catch {
    // ignore storage errors
  }
  return defaults;
}

const TIER_LABEL_KEY: Record<WatchlistTier, string> = {
  core: 'marketView:watchlist.tiers.core',
  watch: 'marketView:watchlist.tiers.watch',
  radar: 'marketView:watchlist.tiers.radar',
};

const COLUMN_LABEL_KEY: Record<WatchlistColumnKey, string> = {
  tier: 'marketView:watchlist.columns.tier',
  price: 'marketView:watchlist.columns.price',
  chg_1d: 'marketView:watchlist.columns.chg_1d',
  chg_1w: 'marketView:watchlist.columns.chg_1w',
  chg_1m: 'marketView:watchlist.columns.chg_1m',
  chg_3m: 'marketView:watchlist.columns.chg_3m',
  chg_ytd: 'marketView:watchlist.columns.chg_ytd',
  chg_1y: 'marketView:watchlist.columns.chg_1y',
  pe_fy1: 'marketView:watchlist.columns.pe_fy1',
  pe_fy2: 'marketView:watchlist.columns.pe_fy2',
  eps_growth_fy2: 'marketView:watchlist.columns.eps_growth_fy2',
  range_52w: 'marketView:watchlist.columns.range_52w',
  rsi_14d: 'marketView:watchlist.columns.rsi_14d',
  rsi_30d: 'marketView:watchlist.columns.rsi_30d',
  vol_ratio_5_20: 'marketView:watchlist.columns.vol_ratio_5_20',
  market_cap: 'marketView:watchlist.columns.market_cap',
  next_earnings: 'marketView:watchlist.columns.next_earnings',
  peer_group: 'marketView:watchlist.columns.peer_group',
  tags: 'marketView:watchlist.columns.tags',
};

type TranslateFn = (key: string, opts?: Record<string, unknown>) => string;

function resolveColumnDisplayLabel(
  rawCol: string,
  customColumns: readonly WatchlistCustomColumn[],
  t: TranslateFn,
): string {
  const trimmed = rawCol.trim();
  if (trimmed === 'symbol_name' || trimmed === 'ticker') {
    return t('marketView:watchlist.columns.symbolName');
  }
  const canon = canonicalizeWatchlistColumnKey(trimmed);
  if (canon && isBuiltinWatchlistColumn(canon)) {
    return t(COLUMN_LABEL_KEY[canon]);
  }
  const slug = canon ? customColumnSlug(canon) : customColumnSlug(trimmed);
  if (slug) {
    const found = customColumns.find((c) => c.slug === slug);
    return found?.label || slug;
  }
  return trimmed;
}

function formatTableStateDirectiveToast(
  directive: WatchlistTableStateDirective,
  customColumns: readonly WatchlistCustomColumn[],
  t: TranslateFn,
): string {
  const parts: string[] = [];
  if (directive.reset) {
    parts.push(t('marketView:watchlist.tableState.reset'));
  }
  if (
    directive.tier_filter === 'all' ||
    directive.tier_filter === 'core' ||
    directive.tier_filter === 'watch' ||
    directive.tier_filter === 'radar'
  ) {
    const tierLabel =
      directive.tier_filter === 'all'
        ? t('marketView:watchlist.tiers.all')
        : t(TIER_LABEL_KEY[directive.tier_filter]);
    parts.push(t('marketView:watchlist.tableState.filterTier', { tier: tierLabel }));
  }
  if (Array.isArray(directive.show_columns) && directive.show_columns.length > 0) {
    const labels = directive.show_columns.map((c) => resolveColumnDisplayLabel(c, customColumns, t));
    parts.push(t('marketView:watchlist.tableState.showColumns', { columns: labels.join(', ') }));
  }
  if (Array.isArray(directive.hide_columns) && directive.hide_columns.length > 0) {
    const labels = directive.hide_columns.map((c) => resolveColumnDisplayLabel(c, customColumns, t));
    parts.push(t('marketView:watchlist.tableState.hideColumns', { columns: labels.join(', ') }));
  }
  if (directive.sort && typeof directive.sort.column === 'string' && directive.sort.column.trim()) {
    const colLabel = resolveColumnDisplayLabel(directive.sort.column, customColumns, t);
    const dirLabel =
      directive.sort.direction === 'asc'
        ? t('marketView:watchlist.tableState.sortAsc')
        : t('marketView:watchlist.tableState.sortDesc');
    parts.push(
      t('marketView:watchlist.tableState.sortBy', { column: colLabel, direction: dirLabel }),
    );
  }
  if (parts.length === 0) {
    return t('marketView:watchlist.tableState.updated');
  }
  return parts.join(t('marketView:watchlist.tableState.separator'));
}

function resolvePresetErrorMessage(err: unknown, t: TranslateFn): string {
  const code = apiErrorObject(err)?.code;
  const status = apiErrorStatus(err);
  if (code === 'duplicate_name' || status === 409) {
    return t('marketView:watchlist.presets.errors.duplicateName');
  }
  if (code === 'max_views_exceeded') {
    return t('marketView:watchlist.presets.errors.maxViewsExceeded');
  }
  if (code === 'invalid_name') {
    return t('marketView:watchlist.presets.errors.invalidName');
  }
  if (code === 'unknown_custom_column') {
    return t('marketView:watchlist.presets.errors.unknownCustomColumn');
  }
  if (code === 'invalid_columns' || code === 'invalid_view_state') {
    return t('marketView:watchlist.presets.errors.invalidConfig');
  }
  if (code === 'not_found' || status === 404) {
    return t('marketView:watchlist.presets.errors.notFound');
  }
  return t('marketView:watchlist.errors.mutateFailed');
}

function resolveCustomColumnDeleteErrorMessage(err: unknown, t: TranslateFn): string {
  const code = apiErrorObject(err)?.code;
  const status = apiErrorStatus(err);
  if (code === 'column_in_use') {
    return t('marketView:watchlist.customColumns.errors.inUse');
  }
  if (code === 'not_found' || status === 404) {
    return t('marketView:watchlist.customColumns.errors.notFound');
  }
  return t('marketView:watchlist.errors.mutateFailed');
}

export function WatchlistWorkspace({
  scope,
  onScopeChange,
  activeWorkspaceId,
  workspaces,
  selectedWorkspaceId,
  workspacePending,
  onWorkspaceChange,
  chatPanelWidth,
  onDragStart,
  onJumpToChart,
}: WatchlistWorkspaceProps): React.ReactElement {
  const { t, i18n } = useTranslation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const isMobile = useIsMobile();

  const [initialViewState] = useState<PersistedWatchlistViewState>(loadSessionViewState);
  const [tierFilter, setTierFilter] = useState<WatchlistTier | 'all'>(initialViewState.tierFilter);
  const [searchQuery, setSearchQuery] = useState(initialViewState.searchQuery);
  const [groupedByTier, setGroupedByTier] = useState(initialViewState.groupedByTier);
  const [holdingsOnly, setHoldingsOnly] = useState(initialViewState.holdingsOnly);
  const [sortField, setSortField] = useState<WatchlistSortField | null>(initialViewState.sortField);
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>(initialViewState.sortDir);
  const [scrollTop, setScrollTop] = useState<number>(initialViewState.scrollTop);
  const [visibleColumns, setVisibleColumns] = useState<WatchlistAnyColumnKey[]>(loadSavedColumns);
  const [activeViewId, setActiveViewId] = useState<string | null>(null);
  const [presetBusy, setPresetBusy] = useState(false);
  const [exportingCsv, setExportingCsv] = useState(false);
  const [addModalOpen, setAddModalOpen] = useState(false);
  const [chatOpen, setChatOpen] = useState(!isMobile);
  const [pendingConfirm, setPendingConfirm] = useState<PendingConfirmAction | null>(null);
  const [confirmSubmitting, setConfirmSubmitting] = useState(false);
  const swipeHold = useSheetSwipeHold(confirmSubmitting);
  const [confirmError, setConfirmError] = useState<string | null>(null);
  const [prefillMessage, setPrefillMessage] = useState('');

  const tableStateRef = useRef({
    visibleColumns,
    sortField,
    sortDir,
    tierFilter,
  });
  tableStateRef.current = { visibleColumns, sortField, sortDir, tierFilter };

  useEffect(() => {
    try {
      sessionStorage.setItem(SESSION_FILTER_KEY, tierFilter);
      const nextState: PersistedWatchlistViewState = {
        tierFilter,
        searchQuery,
        groupedByTier,
        holdingsOnly,
        sortField,
        sortDir,
        scrollTop,
      };
      sessionStorage.setItem(SESSION_VIEW_STATE_KEY, JSON.stringify(nextState));
    } catch {
      // ignore storage errors
    }
  }, [tierFilter, searchQuery, groupedByTier, holdingsOnly, sortField, sortDir, scrollTop]);

  const persistVisibleColumns = useCallback((next: WatchlistAnyColumnKey[]) => {
    setVisibleColumns(next);
    tableStateRef.current = { ...tableStateRef.current, visibleColumns: next };
    try {
      localStorage.setItem(STORAGE_COLS_KEY, JSON.stringify(next));
    } catch {
      // ignore storage errors
    }
  }, []);

  const handleColumnsChange = useCallback(
    (next: WatchlistAnyColumnKey[]) => {
      setActiveViewId(null);
      persistVisibleColumns(next);
    },
    [persistVisibleColumns],
  );

  const { data: watchlistData, isLoading, isError, refetch } = usePersonalWatchlist(true);
  const { data: customColumnsData } = useWatchlistCustomColumns(true);
  const { data: viewsData } = useWatchlistViews(true);
  const savedViews = useMemo(() => viewsData?.views ?? [], [viewsData]);
  const allCompanies = useMemo(() => flattenWatchlistCompanies(watchlistData), [watchlistData]);

  const { data: holdingsData } = useQuery({
    ...portfolioHoldingsQuery,
    retry: false,
  });
  const holdingSymbols = useMemo(() => {
    const out = new Set<string>();
    for (const h of holdingsData ?? []) {
      const sym = String((h as { symbol?: string }).symbol || '').trim().toUpperCase();
      if (sym) out.add(sym);
    }
    return out;
  }, [holdingsData]);

  const filteredCompanies = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return allCompanies.filter((c) => {
      if (tierFilter !== 'all' && c.tier !== tierFilter) return false;
      if (holdingsOnly && !holdingSymbols.has(c.ticker.toUpperCase())) return false;
      if (q) {
        const matchTicker = c.ticker.toLowerCase().includes(q);
        const matchName = (c.name || '').toLowerCase().includes(q);
        const matchTag = (c.tags || []).some((tag) => tag.toLowerCase().includes(q));
        if (!matchTicker && !matchName && !matchTag) return false;
      }
      return true;
    });
  }, [allCompanies, tierFilter, holdingsOnly, holdingSymbols, searchQuery]);

  // Prioritize visible/filtered rows first so the backend warms their bars & market cap first
  const listedSymbols = useMemo(() => {
    const seen = new Set<string>();
    const out: string[] = [];
    for (const c of filteredCompanies) {
      if (!c.is_private && !seen.has(c.ticker)) {
        seen.add(c.ticker);
        out.push(c.ticker);
      }
    }
    for (const c of allCompanies) {
      if (!c.is_private && !seen.has(c.ticker)) {
        seen.add(c.ticker);
        out.push(c.ticker);
      }
    }
    return out;
  }, [filteredCompanies, allCompanies]);

  const { quotes: liveQuotes, isLoading: quotesLoading } = useQuotes(listedSymbols, {
    staleTime: 1000 * 30,
    refetchInterval: 60_000,
    enabled: listedSymbols.length > 0,
  });
  const marketStatus = useMarketStatus(listedSymbols.length > 0);

  const { data: metricsData, isLoading: metricsLoading } = usePersonalWatchlistMetrics(
    listedSymbols,
    listedSymbols.length > 0,
  );
  const metricsMap = useMemo(
    () => mergeQuotesIntoWatchlistMetrics(allCompanies, metricsData?.items ?? {}, liveQuotes),
    [allCompanies, metricsData?.items, liveQuotes],
  );

  const customColumns = useMemo<WatchlistCustomColumn[]>(() => {
    const bySlug = new Map<string, WatchlistCustomColumn>();
    const sources = [
      watchlistData?.custom_columns,
      metricsData?.custom_columns,
      customColumnsData?.columns,
    ];
    for (const src of sources) {
      if (!Array.isArray(src)) continue;
      for (const col of src) {
        if (col && typeof col.slug === 'string' && col.slug) {
          bySlug.set(col.slug, col);
        }
      }
    }
    return Array.from(bySlug.values());
  }, [watchlistData?.custom_columns, metricsData?.custom_columns, customColumnsData?.columns]);

  const pendingCustomColumnSymbols = useMemo(() => {
    const out = new Set<string>();
    for (const sym of metricsData?.pending_custom_column_symbols ?? []) {
      const up = sym.trim().toUpperCase();
      if (up) out.add(up);
    }
    for (const sym of metricsData?.pending_symbols ?? []) {
      const up = sym.trim().toUpperCase();
      if (up) out.add(up);
    }
    if ((metricsData?.pending_benchmark_symbols?.length ?? 0) > 0) {
      for (const sym of listedSymbols) {
        out.add(sym.toUpperCase());
      }
    }
    return out;
  }, [
    metricsData?.pending_custom_column_symbols,
    metricsData?.pending_symbols,
    metricsData?.pending_benchmark_symbols,
    listedSymbols,
  ]);

  const validCustomColumnKeys = useMemo(
    () => new Set<string>(customColumns.map((col) => customColumnKey(col.slug))),
    [customColumns],
  );

  const handleWatchlistToolResult = useCallback(
    (evt: WatchlistChatToolEvent) => {
      if (evt.type === 'watchlist_table_state') {
        const next = applyWatchlistTableStateDirective(tableStateRef.current, evt.table_state);
        tableStateRef.current = next;
        setActiveViewId(null);
        persistVisibleColumns(next.visibleColumns);
        setSortField(next.sortField);
        setSortDir(next.sortDir);
        setTierFilter(next.tierFilter);
        toast({
          title: formatTableStateDirectiveToast(evt.table_state, customColumns, t),
        });
        return;
      }

      if (evt.type === 'watchlist_custom_column_created') {
        const created = evt.column;
        const colKey = evt.column_key;
        queryClient.setQueryData<WatchlistCustomColumnsResponse>(
          queryKeys.dalton.watchlistCustomColumns(),
          (prev) => {
            const existing = prev?.columns ?? [];
            const filtered = existing.filter((c) => c.slug !== created.slug);
            const nextCols = [...filtered, created];
            return {
              ok: true,
              user_id: prev?.user_id,
              columns: nextCols,
              count: nextCols.length,
            };
          },
        );
        const curCols = tableStateRef.current.visibleColumns;
        if (!curCols.includes(colKey)) {
          persistVisibleColumns([...curCols, colKey]);
        }
        void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlistCustomColumns() });
        void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlistMetricsAll() });
        void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlist() });
        toast({
          title: t('marketView:watchlist.customColumns.createdToast', { label: created.label }),
        });
      }
    },
    [customColumns, persistVisibleColumns, queryClient, toast, t],
  );

  const handleDeleteCustomColumn = useCallback(
    async (col: WatchlistCustomColumn) => {
      try {
        await deleteWatchlistCustomColumn(col.column_id);
        const colKey = customColumnKey(col.slug);
        const remaining = tableStateRef.current.visibleColumns.filter((c) => c !== colKey);
        persistVisibleColumns(remaining.length > 0 ? remaining : [...DEFAULT_WATCHLIST_COLUMNS]);
        if (tableStateRef.current.sortField === colKey) {
          setSortField(null);
        }
        queryClient.setQueryData<WatchlistViewsResponse>(
          queryKeys.dalton.watchlistViews(),
          (prev) => {
            if (!prev?.views) return prev;
            return {
              ...prev,
              views: prev.views.map((view) => {
                const cleanedCols = (view.columns ?? []).filter((c) => c !== colKey);
                const nextState = view.view_state ? { ...view.view_state } : {};
                if (nextState.sort_field === colKey || nextState.sort_field === col.slug) {
                  nextState.sort_field = null;
                }
                return {
                  ...view,
                  columns: cleanedCols.length > 0 ? cleanedCols : [...DEFAULT_WATCHLIST_COLUMNS],
                  view_state: nextState,
                };
              }),
            };
          },
        );
        await Promise.all([
          queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlistCustomColumns() }),
          queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlistViews() }),
          queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlistMetricsAll() }),
          queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlist() }),
        ]);
        toast({
          title: t('marketView:watchlist.customColumns.deletedToast', { label: col.label }),
        });
      } catch (err) {
        toast({
          variant: 'destructive',
          title: resolveCustomColumnDeleteErrorMessage(err, t),
        });
      }
    },
    [persistVisibleColumns, queryClient, toast, t],
  );

  const handleSelectViewPreset = useCallback(
    (view: WatchlistViewPreset) => {
      const nextCols = (view.columns ?? [])
        .map((c) => canonicalizeWatchlistColumnKey(c))
        .filter((c): c is WatchlistAnyColumnKey => {
          if (c === null) return false;
          if (isCustomColumnKey(c)) return validCustomColumnKeys.has(c);
          return isBuiltinWatchlistColumn(c);
        });
      persistVisibleColumns(nextCols.length > 0 ? nextCols : [...DEFAULT_WATCHLIST_COLUMNS]);
      const st = view.view_state ?? {};
      if (st.tier_filter === 'all' || st.tier_filter === 'core' || st.tier_filter === 'watch' || st.tier_filter === 'radar') {
        setTierFilter(st.tier_filter);
      }
      if (st.sort_field !== undefined) {
        if (!st.sort_field) {
          setSortField(null);
        } else if (st.sort_field === 'ticker' || st.sort_field === 'symbol_name') {
          setSortField('ticker');
        } else {
          const canonSort = canonicalizeWatchlistColumnKey(st.sort_field);
          const sortValid =
            canonSort !== null &&
            isSortableWatchlistColumn(canonSort) &&
            (!isCustomColumnKey(canonSort) || validCustomColumnKeys.has(canonSort));
          setSortField(sortValid ? canonSort : null);
        }
      }
      if (st.sort_dir === 'asc' || st.sort_dir === 'desc') {
        setSortDir(st.sort_dir);
      }
      if (typeof st.grouped_by_tier === 'boolean') {
        setGroupedByTier(st.grouped_by_tier);
      }
      if (typeof st.holdings_only === 'boolean') {
        setHoldingsOnly(st.holdings_only);
      }
      setActiveViewId(view.view_id);
      toast({ title: t('marketView:watchlist.presets.switchedToast', { name: view.name }) });
    },
    [persistVisibleColumns, validCustomColumnKeys, toast, t],
  );

  const handleCreateViewPreset = useCallback(
    async (name: string): Promise<boolean> => {
      setPresetBusy(true);
      try {
        const res = await createWatchlistView({
          name,
          columns: visibleColumns,
          view_state: {
            tier_filter: tierFilter,
            sort_field: sortField,
            sort_dir: sortDir,
            grouped_by_tier: groupedByTier,
            holdings_only: holdingsOnly,
          },
        });
        await queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlistViews() });
        setActiveViewId(res.view.view_id);
        toast({ title: t('marketView:watchlist.presets.savedToast', { name: res.view.name }) });
        return true;
      } catch (err) {
        toast({
          variant: 'destructive',
          title: resolvePresetErrorMessage(err, t),
        });
        return false;
      } finally {
        setPresetBusy(false);
      }
    },
    [visibleColumns, tierFilter, sortField, sortDir, groupedByTier, holdingsOnly, queryClient, toast, t],
  );

  const handleUpdateActiveViewPreset = useCallback(async () => {
    if (!activeViewId) return;
    setPresetBusy(true);
    try {
      const res = await updateWatchlistView(activeViewId, {
        columns: visibleColumns,
        view_state: {
          tier_filter: tierFilter,
          sort_field: sortField,
          sort_dir: sortDir,
          grouped_by_tier: groupedByTier,
          holdings_only: holdingsOnly,
        },
      });
      await queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlistViews() });
      toast({ title: t('marketView:watchlist.presets.updatedToast', { name: res.view.name }) });
    } catch (err) {
      toast({
        variant: 'destructive',
        title: resolvePresetErrorMessage(err, t),
      });
    } finally {
      setPresetBusy(false);
    }
  }, [activeViewId, visibleColumns, tierFilter, sortField, sortDir, groupedByTier, holdingsOnly, queryClient, toast, t]);

  const handleDeleteViewPreset = useCallback(
    async (view: WatchlistViewPreset) => {
      setPresetBusy(true);
      try {
        await deleteWatchlistView(view.view_id);
        if (activeViewId === view.view_id) {
          setActiveViewId(null);
        }
        await queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlistViews() });
        toast({ title: t('marketView:watchlist.presets.deletedToast', { name: view.name }) });
      } catch (err) {
        toast({
          variant: 'destructive',
          title: resolvePresetErrorMessage(err, t),
        });
      } finally {
        setPresetBusy(false);
      }
    },
    [activeViewId, queryClient, toast, t],
  );

  const handleExportCsv = useCallback(async () => {
    setExportingCsv(true);
    try {
      const { blob, filename, pendingCount = 0 } = await exportWatchlistCsv({
        tier: tierFilter,
        columns: visibleColumns,
        includeCustomColumns: true,
        locale: i18n?.language,
      });
      if (pendingCount > 0) {
        toast({
          title: t('marketView:watchlist.export.partialNotice', { count: pendingCount }),
        });
      }
      const url = URL.createObjectURL(blob);
      try {
        const a = document.createElement('a');
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
      } finally {
        URL.revokeObjectURL(url);
      }
    } catch {
      toast({
        variant: 'destructive',
        title: t('marketView:watchlist.export.failed'),
      });
    } finally {
      setExportingCsv(false);
    }
  }, [tierFilter, visibleColumns, i18n?.language, toast, t]);

  // Privacy boundary: ONLY inject personal watchlist context in private sessions
  // (Chief of Staff Home scope === 'all', or the user's own non-shared workspace).
  const { data: activeWorkspace } = useWorkspace(activeWorkspaceId);
  const teamReadOnly = useTeamReadOnly(activeWorkspaceId, activeWorkspace);
  const isPrivateChatSession =
    scope === 'all' ||
    (Boolean(activeWorkspace) &&
      !teamReadOnly.isColleague &&
      !(activeWorkspace as { is_shared?: boolean } | null)?.is_shared);

  const watchlistContextText = useMemo(() => {
    if (!isPrivateChatSession || !filteredCompanies.length) return null;
    return buildPersonalWatchlistContextText(
      filteredCompanies,
      metricsMap,
      tierFilter,
      metricsData?.summary ?? null,
    );
  }, [isPrivateChatSession, filteredCompanies, metricsMap, tierFilter, metricsData?.summary]);

  const handleSelectSymbol = useCallback(
    (symbol: string) => {
      navigate(
        buildMarketViewUrl({
          symbol,
          ...(scope === 'workspace' && selectedWorkspaceId ? { workspaceId: selectedWorkspaceId } : {}),
        }),
        { state: { fromWatchlist: true } },
      );
    },
    [navigate, scope, selectedWorkspaceId],
  );

  const handleRequestTierChange = useCallback(
    async (company: PersonalWatchlistCompany, nextTier: WatchlistTier) => {
      setConfirmError(null);
      try {
        const preview = await previewWatchlistMutation({
          action: 'set_tier',
          tickers: [company.ticker],
          tier: nextTier,
        });
        if (!preview.ok || preview.precheck_error) {
          toast({
            variant: 'destructive',
            title: preview.precheck_error || t('marketView:watchlist.errors.previewFailed'),
          });
          return;
        }
        setPendingConfirm({ kind: 'set_tier', company, nextTier, preview });
      } catch (err) {
        toast({
          variant: 'destructive',
          title: apiErrorDetailMessage(err) || t('marketView:watchlist.errors.previewFailed'),
        });
      }
    },
    [toast, t],
  );

  const handleRequestRemove = useCallback(
    async (company: PersonalWatchlistCompany) => {
      setConfirmError(null);
      try {
        const preview = await previewWatchlistMutation({
          action: 'remove',
          tickers: [company.ticker],
        });
        if (!preview.ok || preview.precheck_error) {
          toast({
            variant: 'destructive',
            title: preview.precheck_error || t('marketView:watchlist.errors.previewFailed'),
          });
          return;
        }
        setPendingConfirm({ kind: 'remove', company, preview });
      } catch (err) {
        toast({
          variant: 'destructive',
          title: apiErrorDetailMessage(err) || t('marketView:watchlist.errors.previewFailed'),
        });
      }
    },
    [toast, t],
  );

  const handleConfirmPendingAction = useCallback(async () => {
    if (!pendingConfirm) return;
    setConfirmSubmitting(true);
    setConfirmError(null);
    try {
      await mutateWatchlist({
        action: pendingConfirm.kind,
        snapshot_id: pendingConfirm.preview.snapshot_id ?? undefined,
      });
      await queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlist() });
      setPendingConfirm(null);
    } catch (err) {
      if (apiErrorStatus(err) === 409) {
        setConfirmError(t('marketView:watchlist.errors.scopeChanged'));
      } else {
        setConfirmError(apiErrorDetailMessage(err) || t('marketView:watchlist.errors.mutateFailed'));
      }
    } finally {
      setConfirmSubmitting(false);
    }
  }, [pendingConfirm, queryClient, t]);

  const handleReconcilePending = useCallback(async () => {
    try {
      await reconcileWatchlist();
      await queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlist() });
      toast({ title: t('marketView:watchlist.reconcileTriggered') });
    } catch (err) {
      toast({
        variant: 'destructive',
        title: apiErrorDetailMessage(err) || t('marketView:watchlist.errors.mutateFailed'),
      });
    }
  }, [queryClient, toast, t]);

  const counts = watchlistData?.counts ?? {
    core: 0,
    watch: 0,
    radar: 0,
    total: allCompanies.length,
    groups: 0,
  };

  const quickQueries = useMemo(
    () => [
      t('marketView:watchlist.quickQueries.lowestRsi'),
      t('marketView:watchlist.quickQueries.upcomingEarnings'),
    ],
    [t],
  );

  // Phones keep search, add, and chat in the toolbar; these open from the More menu there.
  const secondaryActions = (
    <>
      <button
        type="button"
        aria-pressed={groupedByTier}
        onClick={() => setGroupedByTier((v) => !v)}
        className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-md text-xs font-medium border"
        style={{
          backgroundColor: groupedByTier ? 'var(--color-bg-hover)' : 'var(--color-bg-card)',
          borderColor: 'var(--color-border-muted)',
          color: 'var(--color-text-secondary)',
        }}
      >
        <Layers className="h-3.5 w-3.5" />
        <span>{t('marketView:watchlist.groupByTier')}</span>
      </button>

      {holdingSymbols.size > 0 && (
        <button
          type="button"
          aria-pressed={holdingsOnly}
          onClick={() => setHoldingsOnly((v) => !v)}
          className="px-2.5 py-1.5 rounded-md text-xs font-medium border"
          style={{
            backgroundColor: holdingsOnly ? 'var(--color-bg-hover)' : 'var(--color-bg-card)',
            borderColor: 'var(--color-border-muted)',
            color: 'var(--color-text-secondary)',
          }}
        >
          {t('marketView:watchlist.holdingsOnly')}
        </button>
      )}

      <WatchlistViewPresetsMenu
        views={savedViews}
        activeViewId={activeViewId}
        busy={presetBusy}
        onSelectView={handleSelectViewPreset}
        onCreateView={handleCreateViewPreset}
        onUpdateActiveView={handleUpdateActiveViewPreset}
        onDeleteView={handleDeleteViewPreset}
      />

      <WatchlistColumnPicker
        visibleColumns={visibleColumns}
        onChange={handleColumnsChange}
        customColumns={customColumns}
        onDeleteCustomColumn={handleDeleteCustomColumn}
      />

      <button
        type="button"
        data-testid="watchlist-export-csv-btn"
        disabled={exportingCsv || filteredCompanies.length === 0}
        onClick={() => void handleExportCsv()}
        className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-md text-xs font-medium border hover:bg-(--color-bg-hover) disabled:opacity-50"
        style={{
          backgroundColor: 'var(--color-bg-card)',
          borderColor: 'var(--color-border-muted)',
          color: 'var(--color-text-secondary)',
        }}
      >
        <Download className="h-3.5 w-3.5" />
        <span>
          {exportingCsv
            ? t('marketView:watchlist.export.exporting')
            : t('marketView:watchlist.export.button')}
        </span>
      </button>

      <button
        type="button"
        data-testid="watchlist-tier-policies-link"
        onClick={() => navigate('/settings?tab=coverage#dalton-tier-policies')}
        className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-md text-xs font-medium border hover:bg-(--color-bg-hover)"
        style={{
          backgroundColor: 'var(--color-bg-card)',
          borderColor: 'var(--color-border-muted)',
          color: 'var(--color-text-secondary)',
        }}
      >
        <Sliders className="h-3.5 w-3.5" />
        <span>{t('marketView:watchlist.tierPoliciesAction')}</span>
      </button>
    </>
  );

  return (
    <div className="market-content-wrapper" data-testid="watchlist-workspace">
      <div className="market-left-panel flex flex-col min-w-0 flex-1" style={{ backgroundColor: 'var(--color-bg-card)' }}>
        {/* Toolbar */}
        <div
          className="flex flex-wrap items-center justify-between gap-2 px-4 py-2.5 border-b"
          style={{ borderColor: 'var(--color-border-muted)' }}
        >
          <div className="flex flex-wrap items-center gap-1.5">
            <SidebarReveal titlebar />
            <h2 className="text-sm font-semibold mr-2" style={{ color: 'var(--color-text-primary)' }}>
              {t('marketView:watchlist.title')}
            </h2>
            {(
              [
                ['all', t('marketView:watchlist.tiers.all'), counts.total],
                ['core', t('marketView:watchlist.tiers.core'), counts.core],
                ['watch', t('marketView:watchlist.tiers.watch'), counts.watch],
                ['radar', t('marketView:watchlist.tiers.radar'), counts.radar],
              ] as const
            ).map(([key, label, count]) => {
              const active = tierFilter === key;
              return (
                <button
                  key={key}
                  type="button"
                  aria-pressed={active}
                  onClick={() => setTierFilter(key)}
                  className="px-2.5 py-1 rounded-full text-xs font-medium transition-colors"
                  style={{
                    backgroundColor: active ? 'var(--color-btn-primary-bg)' : 'var(--color-bg-page)',
                    color: active ? 'var(--color-btn-primary-text)' : 'var(--color-text-secondary)',
                  }}
                >
                  {label} <span className="tabular-nums opacity-80">{count}</span>
                </button>
              );
            })}
          </div>

          <div className={isMobile ? 'flex w-full items-center gap-2' : 'flex flex-wrap items-center gap-2'}>
            <div className={isMobile ? 'relative min-w-0 flex-1' : 'relative'}>
              <Search
                className="h-3.5 w-3.5 absolute left-2.5 top-1/2 -translate-y-1/2"
                style={{ color: 'var(--color-text-tertiary)' }}
              />
              <input
                type="search"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder={t('marketView:watchlist.searchPlaceholder')}
                className={`pl-8 pr-2.5 py-1 text-xs placeholder:text-xs rounded-md border focus:outline-none ${isMobile ? 'w-full' : 'w-40 sm:w-48'}`}
                style={{
                  backgroundColor: 'var(--color-bg-input)',
                  borderColor: 'var(--color-border-muted)',
                  color: 'var(--color-text-primary)',
                }}
              />
            </div>

            {!isMobile && secondaryActions}

            <button
              type="button"
              onClick={() => setAddModalOpen(true)}
              className={`${isMobile ? 'tap-target shrink-0 ' : ''}inline-flex items-center gap-1 px-3 py-1.5 rounded-md text-xs font-medium`}
              style={{
                backgroundColor: 'var(--color-btn-primary-bg)',
                color: 'var(--color-btn-primary-text)',
              }}
            >
              <Plus className="h-3.5 w-3.5" />
              <span>{t('marketView:watchlist.addAction')}</span>
            </button>

            <button
              type="button"
              aria-pressed={chatOpen}
              onClick={() => setChatOpen((v) => !v)}
              aria-label={t('marketView:watchlist.toggleChat')}
              className={`${isMobile ? 'tap-target ' : ''}inline-flex items-center gap-1 px-2.5 py-1.5 rounded-md text-xs font-medium border`}
              style={{
                backgroundColor: chatOpen ? 'var(--color-bg-hover)' : 'var(--color-bg-card)',
                borderColor: 'var(--color-border-muted)',
                color: 'var(--color-text-secondary)',
                ...(isMobile ? MOBILE_ADJACENT_TAP_TARGET : null),
              }}
            >
              <MessageSquare className="h-3.5 w-3.5" />
            </button>

            {isMobile && (
              <Popover>
                <PopoverTrigger asChild>
                  <button
                    type="button"
                    data-testid="watchlist-more-button"
                    aria-label={t('marketView:watchlist.moreActions')}
                    className="tap-target inline-flex items-center px-2.5 py-1.5 rounded-md text-xs font-medium border"
                    style={{
                      backgroundColor: 'var(--color-bg-card)',
                      borderColor: 'var(--color-border-muted)',
                      color: 'var(--color-text-secondary)',
                      ...MOBILE_ADJACENT_TAP_TARGET,
                    }}
                  >
                    <MoreHorizontal className="h-3.5 w-3.5" />
                  </button>
                </PopoverTrigger>
                <PopoverContent
                  align="end"
                  sideOffset={6}
                  collisionPadding={8}
                  aria-label={t('marketView:watchlist.moreActions')}
                  data-testid="watchlist-more-menu"
                  onInteractOutside={keepMoreMenuOpenForNestedPopover}
                  className="w-56 max-w-[calc(100vw-16px)] rounded-lg p-2 shadow-lg flex flex-col items-stretch gap-1.5"
                  style={{
                    backgroundColor: 'var(--color-bg-elevated)',
                    borderColor: 'var(--color-border-muted)',
                  }}
                >
                  {secondaryActions}
                </PopoverContent>
              </Popover>
            )}
          </div>
        </div>

        {(watchlistData?.pending_reconcile_count ?? 0) > 0 && (
          <div
            className="flex items-center justify-between px-4 py-1.5 text-xs border-b"
            style={{
              backgroundColor: 'var(--color-bg-page)',
              borderColor: 'var(--color-border-muted)',
              color: 'var(--color-text-secondary)',
            }}
          >
            <span>
              {t('marketView:watchlist.pendingReconcileBanner', {
                count: watchlistData?.pending_reconcile_count ?? 0,
              })}
            </span>
            <button
              type="button"
              onClick={handleReconcilePending}
              className="inline-flex items-center gap-1 font-medium hover:underline"
              style={{ color: 'var(--color-accent-light)' }}
            >
              <RefreshCw className="h-3 w-3" />
              {t('marketView:watchlist.retryReconcile')}
            </button>
          </div>
        )}

        {/* Body states: loading / error / empty / table */}
        {isLoading ? (
          <div className="flex-1 flex items-center justify-center text-sm" style={{ color: 'var(--color-text-tertiary)' }}>
            {t('marketView:watchlist.loading')}
          </div>
        ) : isError ? (
          <div className="flex-1 flex flex-col items-center justify-center gap-2 text-sm" style={{ color: 'var(--color-text-tertiary)' }}>
            <span>{t('marketView:watchlist.loadError')}</span>
            <button
              type="button"
              onClick={() => void refetch()}
              className="px-3 py-1.5 rounded-md text-xs font-medium border"
              style={{ borderColor: 'var(--color-border-muted)', color: 'var(--color-text-primary)' }}
            >
              {t('common.retry')}
            </button>
          </div>
        ) : filteredCompanies.length === 0 ? (
          <div className="flex-1 flex flex-col items-center justify-center gap-3 p-6 text-center">
            <p className="text-sm" style={{ color: 'var(--color-text-tertiary)' }}>
              {allCompanies.length === 0
                ? t('marketView:watchlist.emptyState')
                : t('marketView:watchlist.emptyFilterState')}
            </p>
            {allCompanies.length === 0 && (
              <button
                type="button"
                onClick={() => setAddModalOpen(true)}
                className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-md text-xs font-medium"
                style={{
                  backgroundColor: 'var(--color-btn-primary-bg)',
                  color: 'var(--color-btn-primary-text)',
                }}
              >
                <Plus className="h-3.5 w-3.5" />
                {t('marketView:watchlist.addAction')}
              </button>
            )}
          </div>
        ) : (
          <WatchlistFullTable
            companies={filteredCompanies}
            metrics={metricsMap}
            quotes={liveQuotes}
            marketStatus={marketStatus}
            metricsLoading={metricsLoading || quotesLoading}
            visibleColumns={visibleColumns}
            customColumns={customColumns}
            pendingCustomColumnSymbols={pendingCustomColumnSymbols}
            customColumnsError={metricsData?.custom_columns_error ?? null}
            customColumnsErrorCode={metricsData?.custom_columns_error_code ?? null}
            groupedByTier={groupedByTier}
            holdingSymbols={holdingSymbols}
            sortField={sortField}
            sortDir={sortDir}
            onSortChange={(nextField, nextDir) => {
              setSortField(nextField);
              setSortDir(nextDir);
            }}
            initialScrollTop={initialViewState.scrollTop}
            onScrollTopChange={setScrollTop}
            onSelectSymbol={handleSelectSymbol}
            onRequestTierChange={handleRequestTierChange}
            onRequestRemove={handleRequestRemove}
            onOpenWorkspace={(wsId) => navigate(`/chat/${wsId}`)}
          />
        )}
      </div>

      {/* Right chat panel (reuses MarketChatPanel; injects personal watchlist context ONLY in private sessions) */}
      {chatOpen && (
        <>
          {!isMobile && <div className="market-resize-handle" onMouseDown={onDragStart} />}
          <div
            // Above the phone tab bar (z-1000) and below popovers and dialogs (z-1030),
            // the layer MobileBottomSheet uses; clear of the notch and home indicator.
            className={
              isMobile
                ? 'fixed inset-0 z-1010 flex flex-col pt-[env(safe-area-inset-top)] pb-[env(safe-area-inset-bottom)]'
                : 'market-right-panel'
            }
            style={
              isMobile
                ? { backgroundColor: 'var(--color-bg-card)' }
                : { width: chatPanelWidth }
            }
          >
            {isMobile && (
              <div className="flex items-center justify-between px-4 py-2 border-b" style={{ borderColor: 'var(--color-border-muted)' }}>
                <span className="text-xs font-medium" style={{ color: 'var(--color-text-primary)' }}>
                  {t('marketView:watchlist.chatDrawerTitle')}
                </span>
                <button
                  type="button"
                  onClick={() => setChatOpen(false)}
                  className="tap-target text-xs px-2 py-1 rounded"
                  style={{ color: 'var(--color-text-secondary)' }}
                >
                  {t('common.close')}
                </button>
              </div>
            )}
            <div className="market-right-panel-inner flex-1 min-h-0">
              <MarketChatPanel
                symbol=""
                interval="1day"
                scope={scope}
                onScopeChange={onScopeChange}
                activeWorkspaceId={activeWorkspaceId}
                workspaces={workspaces}
                selectedWorkspaceId={selectedWorkspaceId}
                workspacePending={workspacePending}
                onWorkspaceChange={onWorkspaceChange}
                chartImage={null}
                chartImageDesc={null}
                onCaptureChart={() => {}}
                onClearChartImage={() => {}}
                prefillMessage={prefillMessage}
                onClearPrefill={() => setPrefillMessage('')}
                quickQueries={quickQueries}
                onQuickQuery={(q) => setPrefillMessage(q)}
                onShuffleQueries={() => {}}
                onNavigateSubagent={(tid, taskId) => navigate(`/chat/t/${tid}/${taskId}`)}
                onJumpToChart={onJumpToChart}
                placeholder={t('marketView:watchlist.chatPlaceholder')}
                watchlistContext={watchlistContextText}
                onWatchlistToolResult={handleWatchlistToolResult}
              />
            </div>
          </div>
        </>
      )}

      <WatchlistAddModal
        open={addModalOpen}
        onClose={() => setAddModalOpen(false)}
        onSuccess={() => {
          void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlist() });
        }}
      />

      {/* Tier change / Remove preview confirmation modal */}
      {pendingConfirm && (
        <Dialog open onOpenChange={(next) => !next && !confirmSubmitting && setPendingConfirm(null)}>
          <DialogContent
            {...swipeHold}
            className="sm:max-w-md gap-3"
            style={{
              backgroundColor: 'var(--color-bg-card)',
              borderColor: 'var(--color-border-muted)',
            }}
          >
            <DialogHeader className="text-left">
              <DialogTitle className="text-sm" style={{ color: 'var(--color-text-primary)' }}>
                {pendingConfirm.preview.card_title || t('marketView:watchlist.confirmModal.title')}
              </DialogTitle>
            </DialogHeader>
            {pendingConfirm.preview.card_description && (
              <p className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
                {pendingConfirm.preview.card_description}
              </p>
            )}
            <div className="rounded-md border p-2.5 text-xs space-y-1.5" style={{ borderColor: 'var(--color-border-muted)' }}>
              <div className="flex items-center justify-between">
                <span className="font-mono font-medium" style={{ color: 'var(--color-text-primary)' }}>
                  {pendingConfirm.company.ticker}
                </span>
                <span style={{ color: 'var(--color-text-secondary)' }}>
                  {pendingConfirm.kind === 'set_tier' && pendingConfirm.nextTier
                    ? `${t(TIER_LABEL_KEY[pendingConfirm.company.tier])} → ${t(TIER_LABEL_KEY[pendingConfirm.nextTier])}`
                    : t('marketView:watchlist.confirmModal.removeAction')}
                </span>
              </div>
              {pendingConfirm.preview.affected_workspaces.length > 0 && (
                <div style={{ color: 'var(--color-text-tertiary)' }}>
                  {t('marketView:watchlist.confirmModal.affectedWorkspaces', {
                    count: pendingConfirm.preview.affected_workspaces.length,
                  })}
                </div>
              )}
              {pendingConfirm.preview.preserve_workspace_notice && (
                <div style={{ color: 'var(--color-text-tertiary)' }}>
                  {pendingConfirm.preview.preserve_workspace_notice}
                </div>
              )}
            </div>
            {confirmError && (
              <div className="flex items-start gap-2 text-xs" style={{ color: 'var(--color-warning)' }}>
                <AlertTriangle className="h-4 w-4 shrink-0" />
                <span>{confirmError}</span>
              </div>
            )}
            <div className="flex justify-end gap-2 pt-1">
              <button
                type="button"
                disabled={confirmSubmitting}
                onClick={() => setPendingConfirm(null)}
                className="px-3.5 py-2 rounded-md text-xs font-medium"
                style={{ backgroundColor: 'var(--color-bg-hover)', color: 'var(--color-text-secondary)' }}
              >
                {t('common.cancel')}
              </button>
              <button
                type="button"
                disabled={confirmSubmitting}
                onClick={handleConfirmPendingAction}
                className="px-4 py-2 rounded-md text-xs font-medium disabled:opacity-50"
                style={{ backgroundColor: 'var(--color-btn-primary-bg)', color: 'var(--color-btn-primary-text)' }}
              >
                {confirmSubmitting ? t('marketView:watchlist.submitting') : t('marketView:watchlist.confirmModal.confirm')}
              </button>
            </div>
          </DialogContent>
        </Dialog>
      )}
    </div>
  );
}
