import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { MemoryRouter, Routes, Route, useLocation } from 'react-router';
import { resetDaltonPublicConfig } from '@/config/publicConfig'; // DALTON-HOOK(dalton-nav)
import { renderWithProviders } from '@/test/utils';
import Main, { LegacyConnectorsRedirect } from '../Main';

// DALTON-HOOK(hide-trading): mock Main dependencies to test /orders route redirect
vi.mock('@/hooks/useIsMobile', () => ({ useIsMobile: () => false }));
vi.mock('@/hooks/useSyncUserLocale', () => ({ useSyncUserLocale: () => {} }));
vi.mock('@/lib/preferencesChannel', () => ({ usePreferencesSync: () => {} }));
vi.mock('@/components/NetworkBanner/NetworkBanner', () => ({ default: () => null }));
vi.mock('@/components/ui/ContextOverflowPill', () => ({ ContextOverflowPill: () => null }));
vi.mock('@/pages/Dashboard/DashboardRouter', () => ({
  default: () => <div data-testid="dashboard-page">Dashboard</div>,
}));
vi.mock('@/pages/ChatAgent/ChatAgent', () => ({
  default: () => <div data-testid="chat-page">Chat</div>,
}));
vi.mock('@/pages/Orders/Orders', () => ({
  default: () => <div data-testid="orders-page">Orders</div>,
}));

/**
 * The /connectors alias is a compat contract, not cosmetics: OAuth
 * `return_to` values parked in Redis before the Plugins rename still point at
 * /connectors with the ?mcp_connected / ?mcp_error params the landing toast
 * reads — so the redirect must carry search and hash intact.
 */

function LocationProbe() {
  const { pathname, search, hash } = useLocation();
  return <div data-testid="probe">{pathname + search + hash}</div>;
}

function renderAt(entry: string) {
  render(
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route path="/connectors" element={<LegacyConnectorsRedirect />} />
        <Route path="/plugins" element={<LocationProbe />} />
      </Routes>
    </MemoryRouter>,
  );
  return screen.getByTestId('probe').textContent;
}

describe('LegacyConnectorsRedirect', () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    resetDaltonPublicConfig(); // DALTON-HOOK(dalton-nav)
  });

  it('redirects /connectors to /plugins preserving search and hash', () => {
    expect(renderAt('/connectors?mcp_connected=srv&tab=servers#frag')).toBe(
      '/plugins?mcp_connected=srv&tab=servers#frag',
    );
  });

  it('redirects a bare /connectors to a bare /plugins', () => {
    expect(renderAt('/connectors')).toBe('/plugins');
  });

  // DALTON-HOOK(hide-trading): /orders route redirects and never mounts Orders page
  it('redirects /orders away from /orders and does not mount Orders page', async () => {
    renderWithProviders(
      <>
        <Main />
        <LocationProbe />
      </>,
      { route: '/orders' },
    );
    await waitFor(() => {
      expect(screen.getByTestId('probe').textContent).not.toBe('/orders');
    });
    expect(screen.queryByTestId('orders-page')).not.toBeInTheDocument();
  });

  // DALTON-HOOK(dalton-nav): Dalton builds redirect /orders to /chat via isDaltonBuild
  it('redirects /orders to /chat when isDaltonBuild is enabled', async () => {
    vi.stubEnv('VITE_DALTON_UI', 'true');
    resetDaltonPublicConfig();
    renderWithProviders(
      <>
        <Main />
        <LocationProbe />
      </>,
      { route: '/orders' },
    );
    expect(await screen.findByTestId('chat-page')).toBeInTheDocument();
    expect(screen.queryByTestId('orders-page')).not.toBeInTheDocument();
    expect(screen.getByTestId('probe').textContent).toBe('/chat');
  });
});
