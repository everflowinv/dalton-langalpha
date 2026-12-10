/**
 * A key stored for a provider the catalog no longer has is listed so the user
 * can remove it, and is never a connection: no model, default or "connected"
 * count may read it as one. A subscription waiting to be signed in again is
 * listed for its reconnect, and does not count as access to models. A status
 * paused offline is pending: not loading, and not read either. Subscriptions
 * wait on `native_oauth_sync`: pending while capabilities load, unread when
 * they could not be read.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { waitFor } from '@testing-library/react';
import { onlineManager } from '@tanstack/react-query';
import { renderHookWithProviders } from '@/test/utils';

const KEYS = [
  { provider: 'openai', display_name: 'OpenAI', has_key: true, masked_key: 'sk-...7e48', base_url: null },
  { provider: 'volcengine', display_name: 'volcengine', has_key: true, masked_key: 'ark...91c2', base_url: null, withdrawn: true },
];

const h = vi.hoisted(() => ({
  keys: [] as unknown[],
  status: (_provider: string): Record<string, unknown> => ({ connected: false }),
  // DALTON-HOOK(standalone-core): capability read state the subscriptions wait on
  capabilities: 'ready' as 'ready' | 'loading' | 'failed',
}));

// DALTON-HOOK(standalone-core): subscriptions follow native_oauth_sync from useCapabilities
vi.mock('@/hooks/useCapabilities', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/hooks/useCapabilities')>()),
  useCapabilities: () => ({
    status: h.capabilities,
    capabilityState: () => (h.capabilities === 'ready' ? 'on' : 'unknown'),
  }),
}));

vi.mock('@/hooks/useApiKeys', () => ({
  useApiKeys: () => ({ isLoading: false, apiKeys: { byok_enabled: true, providers: h.keys } }),
}));
vi.mock('@/api/oauth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/oauth')>()),
  getOAuthStatus: vi.fn(async (provider: string) => h.status(provider)),
}));

import { useConfiguredProviders } from '../useConfiguredProviders';

describe('useConfiguredProviders', () => {
  afterEach(() => {
    h.capabilities = 'ready';
  });

  // DALTON-HOOK(standalone-core): pending while capabilities load, unread when the read failed
  it('reports subscriptions as still loading, and queries none, while capabilities load', () => {
    h.keys = [];
    h.capabilities = 'loading';
    const { result } = renderHookWithProviders(() => useConfiguredProviders());

    expect(result.current.isLoading).toBe(true);
    expect(result.current.statusLoading).toBe(true);
    expect(result.current.statusPending).toBe(true);
    expect(result.current.unread).toBe(false);
    expect(result.current.providers).toEqual([]);
  });

  it('reports subscriptions as unread when capabilities could not be read', () => {
    h.keys = [];
    h.capabilities = 'failed';
    const { result } = renderHookWithProviders(() => useConfiguredProviders());

    expect(result.current.isLoading).toBe(false);
    expect(result.current.statusPending).toBe(false);
    expect(result.current.statusError).toBe(true);
    expect(result.current.unread).toBe(true);
  });

  it('lists a withdrawn key apart from the connections', () => {
    h.keys = KEYS;
    const { result } = renderHookWithProviders(() => useConfiguredProviders());

    expect(result.current.providers.map((p) => p.provider)).toEqual(['openai']);
    expect(result.current.configuredSet.has('volcengine')).toBe(false);
    expect(result.current.withdrawn.map((p) => [p.provider, p.masked_key])).toEqual([['volcengine', 'ark...91c2']]);
  });

  it('does not count a subscription waiting to be signed in again as access', async () => {
    h.keys = [];
    h.status = (provider) => (provider.startsWith('codex') ? { connected: true, state: 'needs_reauth' } : { connected: false });
    const { result } = renderHookWithProviders(() => useConfiguredProviders());

    await waitFor(() => expect(result.current.providers.map((p) => p.provider)).toEqual(['codex-oauth']));
    expect(result.current.hasAny).toBe(false);
  });

  describe('offline', () => {
    afterEach(() => onlineManager.setOnline(true));

    it('holds a status paused offline as pending, though it is not loading', async () => {
      onlineManager.setOnline(false);
      h.keys = [];
      h.status = () => ({ connected: true, state: 'connected' });
      const { result } = renderHookWithProviders(() => useConfiguredProviders());

      expect(result.current.statusLoading).toBe(false);
      expect(result.current.statusPending).toBe(true);
      expect(result.current.providers).toEqual([]);

      onlineManager.setOnline(true);
      await waitFor(() => expect(result.current.statusPending).toBe(false));
    });
  });
});
