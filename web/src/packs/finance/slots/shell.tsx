import { useMemo } from 'react';
import { ChartCandlestick, LayoutDashboard, Receipt } from 'lucide-react';
import { withCopy } from '@/i18n';
// DALTON-HOOK(hide-trading): omit useOrdersVisible/useSettledServerPacks since orders gate is disabled in Dalton
import { draftKeys } from '@/lib/composerDrafts';
import { SAVED_DASHBOARDS_KEY } from '@/lib/dashboards/saved';
import { clearAllMarketThreadsForWorkspace } from '@/pages/MarketView/utils/threadPersistence';
import type { PackGates, ShellPart } from '@/packs/slots/shell';
import { LOADING_WALL } from '../shell/loadingWall';

/**
 * Orders is offered when a broker is connected or the ledger holds an order
 * from before; someone with neither is spared an entry into an empty list.
 * Asked only once the server is known to run finance, since it has no such
 * routes otherwise.
 */
function useFinanceGates(): PackGates {
  // DALTON-HOOK(hide-trading): do not call useOrdersVisible() (never query brokerages/orders) and keep orders gate false in Dalton
  return useMemo(() => ({ orders: false }), []);
}

const shell: ShellPart = {
  routes: [
    {
      section: 'dashboard',
      paths: ['/dashboard'],
      // DALTON-HOOK(i18n): Dashboard reaches McpPrimitives ('mcp') in Dalton chunk graph
      load: withCopy(() => import('../../../pages/Dashboard/Dashboard'), [
        'automation', 'customDashboard', 'dashboard', 'filePanel', 'marketView', 'mcp', 'settings',
      ]),
      warm: 'start',
    },
    {
      section: 'market',
      paths: ['/market'],
      load: withCopy(() => import('../../../pages/MarketView/MarketView'), [
        'automation', 'customDashboard', 'dashboard', 'filePanel', 'marketView', 'mcp', 'orders', 'pageViewer', 'plugins', 'settings', 'toolArtifact',
      ]),
      warm: { after: 'chat' },
    },
    {
      section: 'orders',
      paths: ['/orders'],
      load: withCopy(() => import('../../../pages/Orders/Orders'), ['mcp', 'orders', 'plugins', 'toolArtifact']),
      warm: { after: 'settings' },
    },
    {
      section: 'news',
      paths: ['/news/:id'],
      load: () => import('../../../pages/Detail/NewsDetailPage'),
      // Animates nothing, so it skips the framer download (see lib/lazyWithMotion).
      motion: false,
      warm: { after: 'orders' },
    },
  ],
  nav: [
    {
      key: '/dashboard', icon: LayoutDashboard, labelKey: 'sidebar.dashboard', match: 'exact-or-sub',
      draftKey: draftKeys.dashboard, place: 'start',
    },
    {
      key: '/market', icon: ChartCandlestick, labelKey: 'sidebar.marketView', match: 'exact-or-sub',
      draftKey: draftKeys.market, place: { after: '/chat' },
    },
    {
      key: '/orders', icon: Receipt, labelKey: 'sidebar.orders', match: 'exact-or-sub',
      gate: 'orders', place: { after: '/automations' },
    },
  ],
  menuCommands: {
    'go-market': { route: '/market' },
    'go-orders': { route: '/orders', gate: 'orders' },
  },
  opening: '/dashboard',
  useGates: useFinanceGates,
  // Market View keeps the thread it last showed for each ticker of a workspace.
  forgetWorkspace: clearAllMarketThreadsForWorkspace,
  // The saved dashboards are the only record of which pages the server keeps
  // a copy of: cleared, each would go on being kept with no way to remove it.
  keptOnPreferenceReset: [SAVED_DASHBOARDS_KEY],
  loadingWall: LOADING_WALL,
};

export default shell;
