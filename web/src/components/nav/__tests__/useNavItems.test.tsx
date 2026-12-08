import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook } from '@testing-library/react';
import { resetDaltonPublicConfig } from '@/config/publicConfig'; // DALTON-HOOK(dalton-nav)
import { queryKeys } from '@/lib/queryKeys';
import { httpCatalogServer } from '@/test/factories';
import type { CatalogServer } from '@/pages/ChatAgent/utils/api';
import type { Brokerage } from '@/pages/Plugins/brokerages';
import { NAV_ITEMS } from '../navItems';
import { useNavItems } from '../useNavItems';

/**
 * Which primary nav items get drawn, which is not the same question as which
 * routes exist: /orders is a page about brokers, and someone who has connected
 * none is offered an entry into a list that can only ever be empty for them.
 *
 * The gate runs for real here -- only the queries behind it are stubbed, by key --
 * because the interesting part is which catalog row counts as a connected
 * broker, not the filter that reads the boolean.
 */

const MOOMOO: Brokerage = {
  name: 'moomoo',
  label: 'moomoo',
  url: 'https://mcp.moomoo.com/mcp',
  site: 'moomoo.com',
  description: 'Balances, positions, and order placement.',
  native_callback_only: false,
  exclusive_connection: false,
  capabilities: [
    { key: 'market_data', tone: 'neutral' },
    { key: 'trading', tone: 'danger', rung: true },
  ],
};

let shipped: Brokerage[] | undefined;
let servers: CatalogServer[] | undefined;
/** How many ledger rows the one-row probe finds; `undefined` is still in flight. */
let ledgerRows: number | undefined;
/** The flags as `/users/me/features` lists them; `undefined` is still in flight. */
let features: { key: string; enabled: boolean }[] | undefined;
/** The deployment capabilities payload; `undefined` is still in flight. */
let capabilities: { market_enabled?: boolean } | undefined; // DALTON-HOOK(dalton-nav)

/** What the shared cache holds for each query the gate asks. */
function cached(queryKey: readonly unknown[]) {
  const key = JSON.stringify(queryKey);
  if (key === JSON.stringify(queryKeys.brokerages.list())) return shipped;
  if (key === JSON.stringify(queryKeys.mcp.catalog())) {
    return servers && { servers, max_servers: 50 };
  }
  if (key === JSON.stringify(queryKeys.orders.any())) {
    return ledgerRows === undefined ? undefined : { items: Array(ledgerRows).fill({}), next_cursor: null };
  }
  if (key === JSON.stringify(queryKeys.features.list())) return features;
  if (key === JSON.stringify(queryKeys.dalton.capabilities())) return capabilities; // DALTON-HOOK(dalton-nav)
  throw new Error(`the nav gate asked an unexpected query: ${key}`);
}

vi.mock('@tanstack/react-query', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@tanstack/react-query')>()),
  useQuery: ({ queryKey }: { queryKey: readonly unknown[] }) => ({ data: cached(queryKey) }),
}));

function keys() {
  return renderHook(() => useNavItems()).result.current.map((item) => item.key);
}

beforeEach(() => {
  shipped = [MOOMOO];
  servers = [];
  ledgerRows = 0;
  features = [];
  capabilities = undefined;
});

describe('the primary nav', () => {
<<<<<<< HEAD
  it('draws every non-orders item by default when isDaltonBuild is false', () => {
    const defaultItems = NAV_ITEMS.filter(
      (item) => item.requires !== 'orders' && item.requires !== 'org_library' && item.requires !== 'drive',
    ).map((item) => item.key);
    expect(keys()).toEqual(defaultItems);
=======
  it('draws every ungated item whatever the gate answers', () => {
    const ungated = NAV_ITEMS.filter((item) => !item.requires && !item.gate).map((item) => item.key);
    expect(keys()).toEqual(ungated);
>>>>>>> upstream/main
    servers = [httpCatalogServer({ url: MOOMOO.url, oauth_status: 'connected' })];
    expect(keys()).toEqual(expect.arrayContaining(defaultItems));
  });

  // DALTON-HOOK(dalton-nav): the Everflow build keeps 行情 and the dashboard; market follows the deployment capability
  it('keeps /market and /dashboard in a Dalton build', () => {
    vi.stubEnv('VITE_DALTON_UI', 'true');
    resetDaltonPublicConfig();
    try {
      expect(keys()).toContain('/market');
      expect(keys()).toContain('/dashboard');
      expect(keys()).toContain('/monitors');
    } finally {
      vi.unstubAllEnvs();
      resetDaltonPublicConfig();
    }
  });

  it('hides /market when the deployment turns the market capability off', () => {
    capabilities = { market_enabled: false };
    expect(keys()).not.toContain('/market');
    capabilities = { market_enabled: true };
    expect(keys()).toContain('/market');
  });

  // DALTON-HOOK(hide-trading): Orders nav item is unconditionally hidden and never queries brokerage/order state
  it('hides Orders even when a shipped brokerage is connected', () => {
    servers = [httpCatalogServer({ name: 'moomoo', url: MOOMOO.url, oauth_status: 'connected' })];
    features = [{ key: 'org_library', enabled: true }, { key: 'drive', enabled: true }];
    expect(keys()).not.toContain('/orders');
    expect(keys()).toEqual(NAV_ITEMS.filter((item) => item.requires !== 'orders').map((item) => item.key));
  });

  it('shows the Library only where the organization library is on for the account', () => {
    expect(keys()).not.toContain('/library');
    features = undefined;
    expect(keys()).not.toContain('/library');
    features = [{ key: 'org_library', enabled: false }];
    expect(keys()).not.toContain('/library');
    features = [{ key: 'org_library', enabled: true }];
    expect(keys()).toContain('/library');
  });

  it('shows the Drive only where its feature is on, apart from the library', () => {
    features = [{ key: 'org_library', enabled: true }];
    expect(keys()).not.toContain('/drive');
    features = [{ key: 'drive', enabled: true }];
    expect(keys()).toContain('/drive');
    expect(keys()).not.toContain('/library');
  });

  it('hides Orders while the answer is still in flight', () => {
    servers = undefined;
    expect(keys()).not.toContain('/orders');
    servers = [httpCatalogServer({ url: MOOMOO.url, oauth_status: 'connected' })];
    shipped = undefined;
    expect(keys()).not.toContain('/orders');
  });

  it('hides Orders when the user has connected nothing and placed nothing', () => {
    expect(keys()).not.toContain('/orders');
  });

  it('hides Orders even for a ledger with history and no broker left', () => {
    ledgerRows = 1;
    expect(keys()).not.toContain('/orders');
    servers = undefined;
    shipped = undefined;
    expect(keys()).not.toContain('/orders');
  });

  it('hides Orders for a connected broker before the ledger has answered', () => {
    ledgerRows = undefined;
    servers = [httpCatalogServer({ url: MOOMOO.url, oauth_status: 'connected' })];
    expect(keys()).not.toContain('/orders');
  });

  it('hides Orders while only the ledger is still in flight and no broker is connected', () => {
    ledgerRows = undefined;
    expect(keys()).not.toContain('/orders');
  });

  it('does not count a connection that is not live', () => {
    for (const status of ['needs_reauth', 'revoked', 'refresh_ambiguous'] as const) {
      servers = [httpCatalogServer({ url: MOOMOO.url, oauth_status: status })];
      expect(keys()).not.toContain('/orders');
    }
    // Nor an added-but-never-connected row, which carries no status at all.
    servers = [httpCatalogServer({ url: MOOMOO.url })];
    expect(keys()).not.toContain('/orders');
  });

  it('does not count an ordinary connected server', () => {
    servers = [httpCatalogServer({ name: 'notion', oauth_status: 'connected' })];
    expect(keys()).not.toContain('/orders');
  });

  it('does not count a row the user pointed at another address', () => {
    // Same name, somewhere else: the address is what makes it the broker, the
    // same join the Plugins page uses to decide whose terms a row is under.
    servers = [
      httpCatalogServer({
        name: 'moomoo',
        url: 'https://mcp.example.com/mcp',
        oauth_status: 'connected',
      }),
    ];
    expect(keys()).not.toContain('/orders');
  });

  // DALTON-HOOK(hide-trading): /orders is removed from NAV_ITEMS
  it('omits /orders from NAV_ITEMS altogether', () => {
    expect(NAV_ITEMS.map((item) => item.key)).not.toContain('/orders');
  });
});
