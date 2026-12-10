import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { daltonAuthMock } from '@/test/mocks/daltonAuth';
import { render, screen } from '@testing-library/react';
import { __resetStaleBuildForTests } from '@/lib/staleBuild';

vi.mock('@/lib/supabase', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/supabase')>()),
  supabase: null,
  getSupabaseClient: () => null,
}));

vi.mock('@/config/daltonAuth', () => daltonAuthMock({
  isDaltonAuth: true,
  isDaltonLocalAuth: true,
  isDaltonSupabaseAuth: false,
}));

afterEach(() => {
  vi.restoreAllMocks();
  vi.doUnmock('@/lib/dalton/LocalAuthProvider');
  __resetStaleBuildForTests();
  vi.resetModules();
});

describe('AuthProvider local-mode Suspense + StaleBuildBoundary', () => {
  it('renders PageLoading fallback while LocalAuthProvider chunk is loading', async () => {
    vi.doMock('@/lib/dalton/LocalAuthProvider', () => new Promise(() => {}));
    vi.resetModules();

    const { AuthProvider } = await import('@/contexts/AuthContext');
    render(
      <AuthProvider>
        <div>app</div>
      </AuthProvider>,
    );

    const status = screen.getByRole('status');
    expect(status).toBeInTheDocument();
    expect(status).toHaveClass('page-loading');
  });

  it('shows the StaleBuildBoundary prompt when the LocalAuthProvider chunk fails to load', async () => {
    const consoleErrorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const staleError = new TypeError(
      `Failed to fetch dynamically imported module: ${window.location.origin}/assets/LocalAuthProvider-deadbeef.js`,
    );
    vi.doMock('@/lib/dalton/LocalAuthProvider', () => ({
      get LocalAuthProvider() {
        throw staleError;
      },
    }));
    vi.resetModules();

    const { AuthProvider } = await import('@/contexts/AuthContext');
    render(
      <AuthProvider>
        <div>app</div>
      </AuthProvider>,
    );

    const alert = await screen.findByRole('alert');
    expect(alert).toBeInTheDocument();
    expect(screen.getByRole('button')).toBeInTheDocument();
    expect(consoleErrorSpy).toHaveBeenCalled();
  });
});
