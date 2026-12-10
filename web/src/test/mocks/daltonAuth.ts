// DALTON-HOOK(test-isolation): complete `@/config/daltonAuth` and `@/config/brand` mocks for vi.mock factories.
import type * as BrandModule from '@/config/brand';
import type * as DaltonAuthModule from '@/config/daltonAuth';

type DaltonAuth = typeof DaltonAuthModule;

const DEFAULT_DOMAIN = 'team.dalton.local';

/**
 * Every export of `@/config/daltonAuth`, defaulting to OSS (no Dalton auth).
 *
 * Overrides keep their getters, so a test can flip a flag between cases. A test
 * that sets only the flags gets a matching `DALTON_AUTH_MODE` (`isDaltonLocalAuth`
 * or a bare `isDaltonAuth` gives `'local'`, `isDaltonSupabaseAuth` gives
 * `'supabase'`), a bare `isDaltonAuth` also sets `isDaltonLocalAuth`, and
 * `isDaltonAuth` follows the other two unless set.
 *
 *   vi.mock('@/config/daltonAuth', () => daltonAuthMock({ isDaltonAuth: true }));
 */
export function daltonAuthMock(overrides: Partial<DaltonAuth> = {}): DaltonAuth {
  const mod = {} as DaltonAuth;
  Object.defineProperties(mod, {
    isDaltonLocalAuth: {
      enumerable: true,
      configurable: true,
      // A bare `isDaltonAuth` override means local accounts, matching DALTON_AUTH_MODE.
      get: () => Boolean(overrides.isDaltonAuth) && !mod.isDaltonSupabaseAuth,
    },
    isDaltonSupabaseAuth: { enumerable: true, configurable: true, value: false },
    isDaltonAuth: {
      enumerable: true,
      configurable: true,
      get: () => mod.isDaltonLocalAuth || mod.isDaltonSupabaseAuth,
    },
    DALTON_AUTH_MODE: {
      enumerable: true,
      configurable: true,
      get: () =>
        mod.isDaltonSupabaseAuth
          ? 'supabase'
          : mod.isDaltonLocalAuth || mod.isDaltonAuth
            ? 'local'
            : 'oss',
    },
    DALTON_INVITE_EMAIL_DOMAIN: { enumerable: true, configurable: true, value: DEFAULT_DOMAIN },
    DEFAULT_DALTON_INVITE_EMAIL_DOMAIN: { enumerable: true, configurable: true, value: DEFAULT_DOMAIN },
  });
  Object.assign(mod, {
    getDaltonAuthMode: () => mod.DALTON_AUTH_MODE,
    getIsDaltonSupabaseAuth: () => mod.isDaltonSupabaseAuth,
    getIsDaltonLocalAuth: () => mod.isDaltonLocalAuth,
    getIsDaltonAuth: () => mod.isDaltonAuth,
    getDaltonInviteEmailDomain: (override?: string) =>
      (override ?? mod.DALTON_INVITE_EMAIL_DOMAIN).trim().toLowerCase().replace(/^@+/, '') ||
      DEFAULT_DOMAIN,
    resolveDaltonLoginEmail: (identifier: string, domainOverride?: string) => {
      const trimmed = identifier.trim();
      if (!trimmed || trimmed.includes('@')) return trimmed;
      return `${trimmed.toLowerCase()}@${mod.getDaltonInviteEmailDomain(domainOverride)}`;
    },
  });
  Object.defineProperties(mod, Object.getOwnPropertyDescriptors(overrides));
  return mod;
}

/**
 * The real `@/config/brand` with `isDaltonBuild` read from `isDaltonBuild()`, for a
 * test that runs the real caller-identity hook under Dalton auth: outside a Dalton
 * build the hook answers as the upstream platform.
 *
 *   vi.mock('@/config/brand', (importOriginal) => daltonBuildMock(importOriginal, () => flags.isDaltonAuth));
 */
export async function daltonBuildMock(
  importOriginal: <T = unknown>() => Promise<T>,
  isDaltonBuild: () => boolean = () => true,
): Promise<typeof BrandModule> {
  const actual = await importOriginal<typeof BrandModule>();
  return Object.defineProperty({ ...actual }, 'isDaltonBuild', {
    enumerable: true,
    get: isDaltonBuild,
  });
}
