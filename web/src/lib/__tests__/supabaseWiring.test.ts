import { describe, it, expect, vi, afterEach } from 'vitest';

/**
 * `fetch: authFetch` on the auth client is the whole activation.
 *
 * Both corrections for issue #379 that live below the app -- recomputing
 * `expires_at` on the local clock, and answering a rate limit with a status
 * auth-js will retry instead of one it signs the user out over -- only happen
 * because the client was built on our fetch. Delete that one line and the two
 * modules stay fully tested and completely inert, which no other test here
 * would notice: the storm suite builds its own client to drive auth-js
 * directly, so it proves the corrections work, not that they are installed.
 */
// Typed to the real call shape so the options are inspectable below; an untyped
// `vi.fn` infers no parameters and `calls[0][0]` comes out as `never`. A
// `function`, not an arrow, because the client is built with `new`.
// DALTON-HOOK(deployment-credentials): also capture url/headers to verify runtime public-config selection
const AuthClient = vi.fn(function AuthClient(
  _options?: { fetch?: typeof fetch; url?: string; headers?: Record<string, string> },
) {});
vi.mock('@supabase/supabase-js', () => ({ AuthClient }));

afterEach(() => {
  vi.unstubAllEnvs();
  vi.clearAllMocks();
});

describe('the Supabase client the app actually uses', () => {
  it('is built on authFetch', async () => {
    vi.stubEnv('VITE_SUPABASE_URL', 'https://project.supabase.co');
    vi.stubEnv('VITE_SUPABASE_PUBLISHABLE_KEY', 'anon-key');
    vi.resetModules();

    const { authFetch } = await import('../authFetch');
    // DALTON-HOOK(deployment-credentials): client is constructed lazily on first getSupabaseClient()
    const { getSupabaseClient } = await import('../supabase');
    expect(AuthClient).not.toHaveBeenCalled();

    const client = getSupabaseClient();
    expect(client).not.toBeNull();
    expect(AuthClient).toHaveBeenCalledTimes(1);
    // Identity, not shape: a wrapper around it would still be a different fetch.
    expect(AuthClient.mock.calls[0][0]?.fetch).toBe(authFetch);
  });

  it('is not built at all without the env vars, so OSS ships no client', async () => {
    vi.stubEnv('VITE_SUPABASE_URL', '');
    vi.stubEnv('VITE_SUPABASE_PUBLISHABLE_KEY', '');
    vi.resetModules();

    // DALTON-HOOK(deployment-credentials): lazy accessor returns null when unconfigured
    const { supabase, getSupabaseClient } = await import('../supabase');

    expect(getSupabaseClient()).toBeNull();
    expect(AuthClient).not.toHaveBeenCalled();
    expect(supabase).toBeNull();
  });

  // DALTON-HOOK(deployment-credentials): single client construction across entire page lifecycle
  it('constructs AuthClient only once when runtime public-config differs from build-time env', async () => {
    vi.stubEnv('VITE_SUPABASE_URL', 'https://build.supabase.co');
    vi.stubEnv('VITE_SUPABASE_PUBLISHABLE_KEY', 'sb_publishable_build');
    vi.resetModules();

    const publicConfig = await import('../../config/publicConfig');
    const supa = await import('../supabase');

    // Module import must not eagerly construct a client from build-time env.
    expect(AuthClient).toHaveBeenCalledTimes(0);
    expect(supa.supabase).toBeNull();

    // Runtime public-config loads before first getSupabaseClient() call with different credentials.
    publicConfig.applyDaltonPublicConfig({
      auth_mode: 'supabase',
      supabase_url: 'https://runtime.supabase.co',
      supabase_publishable_key: 'sb_publishable_runtime',
    });
    expect(AuthClient).toHaveBeenCalledTimes(0);

    const first = supa.getSupabaseClient();
    expect(first).not.toBeNull();
    expect(AuthClient).toHaveBeenCalledTimes(1);
    expect(AuthClient.mock.calls[0][0]?.url).toBe('https://runtime.supabase.co/auth/v1');
    expect(AuthClient.mock.calls[0][0]?.headers?.apikey).toBe('sb_publishable_runtime');

    // Subsequent calls and later public-config mutations reuse the exact same singleton instance.
    publicConfig.applyDaltonPublicConfig({
      auth_mode: 'supabase',
      supabase_url: 'https://other.supabase.co',
      supabase_publishable_key: 'sb_publishable_other',
    });
    expect(supa.getSupabaseClient()).toBe(first);
    publicConfig.resetDaltonPublicConfig();
    expect(supa.getSupabaseClient()).toBe(first);
    expect(AuthClient).toHaveBeenCalledTimes(1);
  });
});
