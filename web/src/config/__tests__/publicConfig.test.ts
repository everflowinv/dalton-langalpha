import { afterEach, describe, expect, it, vi } from 'vitest';
import { resources as catalogs } from '@/test/catalogs';

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

afterEach(async () => {
  vi.useRealTimers();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  document.title = '';
  const { supabase } = await import('@/lib/supabase');
  if (supabase) {
    await supabase.auth.stopAutoRefresh();
  }
  const { resetDaltonPublicConfig } = await import('../publicConfig');
  resetDaltonPublicConfig();
  vi.resetModules();
  const { default: i18n, initI18n } = await import('@/i18n');
  await initI18n(catalogs);
  await i18n.changeLanguage('en-US');
});

describe('publicConfig runtime loading and fallback', () => {
  it('loads local auth + core profile config and updates brand, auth, and invite domain synchronously', async () => {
    vi.stubEnv('VITE_DALTON_AUTH', '');
    vi.stubEnv('VITE_DALTON_PROFILE', 'everflow');
    vi.stubEnv('VITE_BRAND_NAME', 'Everflow');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.stubEnv('VITE_DALTON_INVITE_EMAIL_DOMAIN', 'old.local');
    vi.stubEnv('VITE_SUPABASE_URL', '');
    vi.stubEnv('VITE_SUPABASE_PUBLISHABLE_KEY', '');
    vi.resetModules();

    const fetchMock = vi.fn().mockResolvedValue(
      jsonResponse({
        auth_mode: 'local',
        profile: 'core',
        brand_name: 'Acme Core',
        brand_mark: 'langalpha',
        invite_email_domain: 'acme.internal',
      }),
    );
    vi.stubGlobal('fetch', fetchMock);

    const publicConfig = await import('../publicConfig');
    const brand = await import('../brand');
    const auth = await import('../daltonAuth');
    const supa = await import('@/lib/supabase');

    await publicConfig.loadDaltonPublicConfig();

    expect(fetchMock).toHaveBeenCalledWith(
      '/api/v1/dalton/public-config',
      expect.objectContaining({ cache: 'no-store' }),
    );
    expect(brand.DALTON_PROFILE).toBe('core');
    expect(brand.isCoreProfileBuild).toBe(true);
    expect(brand.BRAND_NAME).toBe('Acme Core');
    expect(brand.BRAND_MARK).toBe('langalpha');
    expect(brand.faviconHref('light')).toBe('/logo-favicon.svg');
    expect(auth.DALTON_AUTH_MODE).toBe('local');
    expect(auth.isDaltonLocalAuth).toBe(true);
    expect(auth.isDaltonSupabaseAuth).toBe(false);
    expect(auth.isDaltonAuth).toBe(true);
    expect(auth.DALTON_INVITE_EMAIL_DOMAIN).toBe('acme.internal');
    expect(auth.resolveDaltonLoginEmail('alice')).toBe('alice@acme.internal');
    expect(supa.getSupabaseClient()).toBeNull();
    expect(supa.supabase).toBeNull();
  });

  it('loads supabase auth + everflow profile from public-config on an image without build-time Supabase env', async () => {
    vi.stubEnv('VITE_DALTON_AUTH', '');
    vi.stubEnv('VITE_DALTON_PROFILE', 'core');
    vi.stubEnv('VITE_BRAND_NAME', 'Dalton');
    vi.stubEnv('VITE_BRAND_MARK', 'langalpha');
    vi.stubEnv('VITE_SUPABASE_URL', '');
    vi.stubEnv('VITE_SUPABASE_PUBLISHABLE_KEY', '');
    vi.resetModules();

    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        jsonResponse({
          auth_mode: 'supabase',
          profile: 'everflow',
          brand_name: 'Everflow',
          brand_mark: 'everflow',
          invite_email_domain: 'team.dalton.local',
          supabase_url: 'https://everflow.supabase.co',
          supabase_publishable_key: 'sb_publishable_runtime_key',
        }),
      ),
    );

    const publicConfig = await import('../publicConfig');
    const brand = await import('../brand');
    const localUser = await import('../localUser');
    const auth = await import('../daltonAuth');
    const supa = await import('@/lib/supabase');

    expect(supa.getSupabaseClient()).toBeNull();
    expect(supa.supabase).toBeNull();
    expect(localUser.hasAuthEnv).toBe(false);

    await publicConfig.loadDaltonPublicConfig();

    expect(brand.DALTON_PROFILE).toBe('everflow');
    expect(brand.isCoreProfileBuild).toBe(false);
    expect(brand.BRAND_NAME).toBe('Everflow');
    expect(brand.BRAND_MARK).toBe('everflow');
    expect(brand.faviconHref('dark')).toBe('/everflow/favicon-dark.svg');
    expect(localUser.hasAuthEnv).toBe(true);
    expect(auth.DALTON_AUTH_MODE).toBe('supabase');
    expect(auth.isDaltonSupabaseAuth).toBe(true);
    expect(auth.isDaltonLocalAuth).toBe(false);
    expect(auth.isDaltonAuth).toBe(true);
    expect(supa.supabase).toBeNull();
    const client = supa.getSupabaseClient();
    expect(client).not.toBeNull();
    expect(supa.supabase).toBe(client);
    expect(supa.getSupabaseClient()).toBe(client);
  });

  it('defers Supabase client construction until first getSupabaseClient() and reuses the singleton', async () => {
    vi.stubEnv('VITE_DALTON_AUTH', 'supabase');
    vi.stubEnv('VITE_SUPABASE_URL', 'https://everflow.supabase.co/');
    vi.stubEnv('VITE_SUPABASE_PUBLISHABLE_KEY', 'sb_publishable_same');
    vi.resetModules();

    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        jsonResponse({
          auth_mode: 'supabase',
          profile: 'everflow',
          brand_name: 'Everflow',
          brand_mark: 'everflow',
          invite_email_domain: 'team.dalton.local',
          supabase_url: 'https://everflow.supabase.co',
          supabase_publishable_key: 'sb_publishable_same',
        }),
      ),
    );

    const publicConfig = await import('../publicConfig');
    const supa = await import('@/lib/supabase');
    expect(supa.supabase).toBeNull();

    await publicConfig.loadDaltonPublicConfig();
    expect(supa.supabase).toBeNull();

    const initialClient = supa.getSupabaseClient();
    expect(initialClient).not.toBeNull();
    expect(supa.getSupabaseClient()).toBe(initialClient);
    expect(supa.supabase).toBe(initialClient);
  });

  it('loads oss mode auth_user_id and exposes it via localUser', async () => {
    vi.stubEnv('VITE_DALTON_AUTH', 'local');
    vi.stubEnv('VITE_AUTH_USER_ID', 'build-user');
    vi.resetModules();

    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        jsonResponse({
          auth_mode: 'oss',
          profile: 'core',
          brand_name: 'Dalton',
          brand_mark: 'langalpha',
          invite_email_domain: 'team.dalton.local',
          auth_user_id: 'runtime-oss-user',
        }),
      ),
    );

    const publicConfig = await import('../publicConfig');
    const localUser = await import('../localUser');
    const auth = await import('../daltonAuth');

    await publicConfig.loadDaltonPublicConfig();

    expect(auth.DALTON_AUTH_MODE).toBe('oss');
    expect(auth.isDaltonAuth).toBe(false);
    expect(localUser.LOCAL_USER_ID).toBe('runtime-oss-user');
    expect(localUser.getLocalUserId()).toBe('runtime-oss-user');
  });

  it('aborts after 3s timeout and falls back to build-time VITE_* values', async () => {
    vi.useFakeTimers();
    vi.stubEnv('VITE_DALTON_AUTH', 'supabase');
    vi.stubEnv('VITE_DALTON_PROFILE', 'everflow');
    vi.stubEnv('VITE_BRAND_NAME', 'Everflow');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.stubEnv('VITE_DALTON_INVITE_EMAIL_DOMAIN', 'fallback.example.com');
    vi.stubEnv('VITE_SUPABASE_URL', 'https://fallback.supabase.co');
    vi.stubEnv('VITE_SUPABASE_PUBLISHABLE_KEY', 'sb_publishable_fallback');
    vi.resetModules();

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation(
        (_input: RequestInfo | URL, init?: RequestInit) =>
          new Promise<Response>((_resolve, reject) => {
            init?.signal?.addEventListener('abort', () => {
              reject(new DOMException('Aborted', 'AbortError'));
            });
          }),
      ),
    );

    const publicConfig = await import('../publicConfig');
    const brand = await import('../brand');
    const auth = await import('../daltonAuth');
    const localUser = await import('../localUser');

    const loadPromise = publicConfig.loadDaltonPublicConfig();
    await vi.advanceTimersByTimeAsync(publicConfig.PUBLIC_CONFIG_TIMEOUT_MS);
    const result = await loadPromise;

    expect(result).toEqual({});
    expect(brand.DALTON_PROFILE).toBe('everflow');
    expect(brand.BRAND_NAME).toBe('Everflow');
    expect(brand.BRAND_MARK).toBe('everflow');
    expect(auth.DALTON_AUTH_MODE).toBe('supabase');
    expect(auth.isDaltonSupabaseAuth).toBe(true);
    expect(auth.DALTON_INVITE_EMAIL_DOMAIN).toBe('fallback.example.com');
    expect(localUser.hasAuthEnv).toBe(true);
  });

  it('falls back to build-time VITE_* values on HTTP error or network rejection', async () => {
    vi.stubEnv('VITE_DALTON_AUTH', 'local');
    vi.stubEnv('VITE_DALTON_PROFILE', 'core');
    vi.stubEnv('VITE_BRAND_NAME', 'FallbackBrand');
    vi.stubEnv('VITE_BRAND_MARK', 'langalpha');
    vi.resetModules();

    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('Not found', { status: 404 })));

    const publicConfig = await import('../publicConfig');
    const brand = await import('../brand');
    const auth = await import('../daltonAuth');

    await publicConfig.loadDaltonPublicConfig();
    expect(brand.BRAND_NAME).toBe('FallbackBrand');
    expect(auth.DALTON_AUTH_MODE).toBe('local');

    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('offline')));
    await publicConfig.loadDaltonPublicConfig();
    expect(brand.BRAND_NAME).toBe('FallbackBrand');
    expect(auth.DALTON_AUTH_MODE).toBe('local');
  });

  it('falls back per-field to build-time VITE_* when server response omits or sends invalid fields', async () => {
    vi.stubEnv('VITE_DALTON_AUTH', 'supabase');
    vi.stubEnv('VITE_DALTON_PROFILE', 'everflow');
    vi.stubEnv('VITE_BRAND_NAME', 'BuildBrand');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.stubEnv('VITE_DALTON_INVITE_EMAIL_DOMAIN', 'build.local');
    vi.stubEnv('VITE_SUPABASE_URL', 'https://build.supabase.co');
    vi.stubEnv('VITE_SUPABASE_PUBLISHABLE_KEY', 'sb_publishable_build');
    vi.stubEnv('VITE_AUTH_USER_ID', 'build-user');
    vi.resetModules();

    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        jsonResponse({
          auth_mode: 'unknown-mode',
          profile: 'invalid-profile',
          brand_name: 'ServerBrand',
          brand_mark: 'unknown-mark',
          invite_email_domain: '   ',
        }),
      ),
    );

    const publicConfig = await import('../publicConfig');
    const brand = await import('../brand');
    const auth = await import('../daltonAuth');
    const localUser = await import('../localUser');

    await publicConfig.loadDaltonPublicConfig();

    // Valid field from server wins; missing/invalid fields fall back to build-time VITE_*.
    expect(brand.BRAND_NAME).toBe('ServerBrand');
    expect(brand.DALTON_PROFILE).toBe('everflow');
    expect(brand.BRAND_MARK).toBe('everflow');
    expect(auth.DALTON_AUTH_MODE).toBe('supabase');
    expect(auth.isDaltonSupabaseAuth).toBe(true);
    expect(auth.DALTON_INVITE_EMAIL_DOMAIN).toBe('build.local');
    expect(localUser.LOCAL_USER_ID).toBe('build-user');
  });

  it('syncs document.title and i18n {{brand}} interpolation on runtime brand updates without clobbering custom page titles', async () => {
    vi.stubEnv('VITE_BRAND_NAME', 'InitialBrand');
    vi.resetModules();

    const publicConfig = await import('../publicConfig');
    const brand = await import('../brand');
    const { default: i18n, initI18n } = await import('@/i18n');

    await initI18n(catalogs);
    await i18n.changeLanguage('en-US');
    publicConfig.syncDocumentTitle(brand.getBrandName(), true);
    expect(document.title).toBe('InitialBrand');
    expect(i18n.t('workspace.welcomeTitle')).toBe('Welcome to InitialBrand');

    // Runtime update (e.g. from useCapabilities().brandName) updates title and {{brand}} interpolation.
    publicConfig.setRuntimeBrandName('UpdatedBrand');
    publicConfig.syncDocumentTitle('UpdatedBrand');
    expect(brand.BRAND_NAME).toBe('UpdatedBrand');
    expect(document.title).toBe('UpdatedBrand');
    expect(i18n.t('workspace.welcomeTitle')).toBe('Welcome to UpdatedBrand');

    // Custom route title (e.g. SharePage) stays untouched on non-forced sync.
    document.title = 'Q3 report';
    publicConfig.setRuntimeBrandName('LaterBrand');
    publicConfig.syncDocumentTitle('LaterBrand');
    expect(document.title).toBe('Q3 report');
    expect(i18n.t('workspace.welcomeTitle')).toBe('Welcome to LaterBrand');
  });

  it('reads build-time VITE_* fallback on every call when public-config is not loaded', async () => {
    vi.stubEnv('VITE_DALTON_PROFILE', '');
    vi.stubEnv('VITE_BRAND_NAME', '');
    vi.stubEnv('VITE_BRAND_MARK', '');
    vi.stubEnv('VITE_DALTON_AUTH', '');
    vi.stubEnv('VITE_AUTH_USER_ID', '');
    vi.stubEnv('VITE_SUPABASE_URL', '');
    vi.stubEnv('VITE_SUPABASE_PUBLISHABLE_KEY', '');
    vi.resetModules();

    const publicConfig = await import('../publicConfig');
    const brand = await import('../brand');
    const auth = await import('../daltonAuth');
    const localUser = await import('../localUser');
    const setup = await import('../daltonSetup');
    const supa = await import('@/lib/supabase');

    expect(setup.resolveDaltonProfile()).toBe('everflow');
    expect(brand.getDaltonProfile()).toBe('everflow');
    expect(brand.getBrandName()).toBe('LangAlpha');
    expect(brand.getBrandMark()).toBe('langalpha');
    expect(auth.getDaltonAuthMode()).toBe('oss');
    expect(auth.getIsDaltonSupabaseAuth()).toBe(false);
    expect(localUser.getLocalUserId()).toBe('local-dev-user');
    expect(localUser.getHasAuthEnv()).toBe(false);
    expect(supa.getSupabaseClient()).toBeNull();

    // Update build-time env without resetting modules: getters must reflect the new values immediately.
    vi.stubEnv('VITE_DALTON_PROFILE', 'core');
    vi.stubEnv('VITE_BRAND_NAME', 'DynamicBrand');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.stubEnv('VITE_DALTON_AUTH', 'supabase');
    vi.stubEnv('VITE_AUTH_USER_ID', 'dynamic-user');
    vi.stubEnv('VITE_SUPABASE_URL', 'https://dynamic.supabase.co');
    vi.stubEnv('VITE_SUPABASE_PUBLISHABLE_KEY', 'sb_publishable_dynamic');

    expect(setup.resolveDaltonProfile()).toBe('core');
    expect(brand.getDaltonProfile()).toBe('core');
    expect(brand.getBrandName()).toBe('DynamicBrand');
    expect(brand.getBrandMark()).toBe('everflow');
    expect(auth.getDaltonAuthMode()).toBe('supabase');
    expect(auth.getIsDaltonSupabaseAuth()).toBe(true);
    expect(auth.getIsDaltonAuth()).toBe(true);
    expect(localUser.getLocalUserId()).toBe('dynamic-user');
    expect(localUser.getHasAuthEnv()).toBe(true);
    expect(supa.getSupabaseClient()).not.toBeNull();

    // Runtime public-config overrides build-time env; explicit dalton_profile overrides public-config.
    publicConfig.applyDaltonPublicConfig({ profile: 'everflow' });
    expect(setup.resolveDaltonProfile()).toBe('everflow');
    expect(setup.resolveDaltonProfile('core')).toBe('core');
  });

  it('blocks boot with a server-unreachable screen only when public-config fails and build-time VITE_DALTON_AUTH is empty', async () => {
    vi.stubEnv('VITE_DALTON_UI', 'true');
    vi.useFakeTimers();
    vi.stubEnv('VITE_DALTON_AUTH', '');
    vi.stubEnv('VITE_HOST_MODE', 'oss');
    vi.resetModules();

    vi.stubGlobal(
      'fetch',
      vi.fn().mockImplementation(
        (_input: RequestInfo | URL, init?: RequestInit) =>
          new Promise<Response>((_resolve, reject) => {
            init?.signal?.addEventListener('abort', () => {
              reject(new DOMException('Aborted', 'AbortError'));
            });
          }),
      ),
    );

    const publicConfig = await import('../publicConfig');
    const loadPromise = publicConfig.loadDaltonPublicConfig();
    await vi.advanceTimersByTimeAsync(publicConfig.PUBLIC_CONFIG_TIMEOUT_MS);
    await loadPromise;

    expect(publicConfig.getPublicConfigLoadStatus()).toBe('failed');
    expect(publicConfig.hasBuildTimeAuthMode()).toBe(false);
    expect(publicConfig.shouldBlockBootOnPublicConfigFailure()).toBe(true);

    // Rendering the boot error preserves URL query params (?code= / ?token_hash=) and wires Retry.
    window.history.replaceState(null, '', '/auth/confirm?code=pkce123&token_hash=tok456');
    const originalLang = navigator.language;
    Object.defineProperty(navigator, 'language', { configurable: true, value: 'zh-CN' });
    const root = document.createElement('div');
    document.body.appendChild(root);
    const onRetry = vi.fn();
    try {
      publicConfig.renderPublicConfigBootError(root, onRetry);
      expect(root.querySelector('[role="alert"]')?.textContent).toContain('无法连接服务器');
      const btn = root.querySelector('button');
      expect(btn?.textContent).toBe('重试');
      btn?.click();
      expect(onRetry).toHaveBeenCalledTimes(1);
      expect(window.location.search).toBe('?code=pkce123&token_hash=tok456');
    } finally {
      Object.defineProperty(navigator, 'language', { configurable: true, value: originalLang });
      root.remove();
      window.history.replaceState(null, '', '/');
    }

    // With build-time VITE_DALTON_AUTH set (e.g. Everflow prod image), failure falls back instead of blocking.
    vi.stubEnv('VITE_DALTON_AUTH', 'supabase');
    expect(publicConfig.hasBuildTimeAuthMode()).toBe(true);
    expect(publicConfig.shouldBlockBootOnPublicConfigFailure()).toBe(false);
  });

  it('keeps hasAuthEnv, isDaltonSupabaseAuth, and getSupabaseClient aligned on all-or-nothing pair selection', async () => {
    vi.stubEnv('VITE_DALTON_AUTH', 'supabase');
    vi.stubEnv('VITE_SUPABASE_URL', 'https://build.supabase.co');
    vi.stubEnv('VITE_SUPABASE_PUBLISHABLE_KEY', 'sb_publishable_build');
    vi.resetModules();

    const publicConfig = await import('../publicConfig');
    const auth = await import('../daltonAuth');
    const localUser = await import('../localUser');
    const supa = await import('@/lib/supabase');

    // Half runtime pair (URL only) must NOT mix with build-time publishable key.
    publicConfig.applyDaltonPublicConfig({
      auth_mode: 'supabase',
      supabase_url: 'https://runtime.supabase.co',
    });
    expect(publicConfig.readSupabaseCreds()).toEqual({
      url: 'https://runtime.supabase.co',
      key: '',
    });
    expect(localUser.hasAuthEnv).toBe(false);
    expect(localUser.getHasAuthEnv()).toBe(false);
    expect(auth.isDaltonSupabaseAuth).toBe(false);
    expect(auth.getIsDaltonSupabaseAuth()).toBe(false);
    expect(supa.getSupabaseClient()).toBeNull();

    // Half runtime pair (key only) must NOT mix with build-time URL either.
    publicConfig.applyDaltonPublicConfig({
      auth_mode: 'supabase',
      supabase_publishable_key: 'sb_publishable_runtime',
    });
    expect(publicConfig.readSupabaseCreds()).toEqual({
      url: '',
      key: 'sb_publishable_runtime',
    });
    expect(localUser.hasAuthEnv).toBe(false);
    expect(auth.isDaltonSupabaseAuth).toBe(false);
    expect(supa.getSupabaseClient()).toBeNull();
  });

  it('loads cookie_domain, contact_emails, and privacy_url from public-config and updates locale and supportLinks', async () => {
    vi.stubEnv('VITE_COOKIE_DOMAIN', '.build.example.com');
    vi.stubEnv('VITE_CONTACT_EMAILS', 'build@example.com');
    vi.stubEnv('VITE_PRIVACY_URL', 'https://build.example.com/privacy');
    vi.resetModules();

    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        jsonResponse({
          auth_mode: 'local',
          profile: 'core',
          brand_name: 'Acme',
          brand_mark: 'langalpha',
          invite_email_domain: 'acme.internal',
          cookie_domain: '.runtime.example.com',
          contact_emails: ['support@runtime.example.com', 'ops@runtime.example.com'],
          privacy_url: 'https://runtime.example.com/legal/privacy',
        }),
      ),
    );

    const cookieWrites: string[] = [];
    const cookieDescriptor = Object.getOwnPropertyDescriptor(Document.prototype, 'cookie')!;
    Object.defineProperty(document, 'cookie', {
      configurable: true,
      get: () => cookieDescriptor.get!.call(document),
      set: (value: string) => {
        cookieWrites.push(value);
        cookieDescriptor.set!.call(document, value);
      },
    });

    try {
      const publicConfig = await import('../publicConfig');
      const supportLinks = await import('../supportLinks');
      const locale = await import('@/lib/locale');

      // Before loading public-config, readers fall back to build-time VITE_* values.
      expect(publicConfig.readCookieDomain()).toBe('.build.example.com');
      expect(supportLinks.getContactEmails()).toEqual(['build@example.com']);
      expect(supportLinks.getSupportEmail()).toBe('build@example.com');
      expect(supportLinks.SUPPORT_EMAIL).toBe('build@example.com');
      expect(supportLinks.getPrivacyUrl()).toBe('https://build.example.com/privacy');
      expect(supportLinks.PRIVACY_URL).toBe('https://build.example.com/privacy');

      await publicConfig.loadDaltonPublicConfig();

      // After loading public-config, runtime values win over build-time VITE_*.
      expect(publicConfig.readCookieDomain()).toBe('.runtime.example.com');
      expect(supportLinks.getContactEmails()).toEqual([
        'support@runtime.example.com',
        'ops@runtime.example.com',
      ]);
      expect(supportLinks.getSupportEmail()).toBe('support@runtime.example.com');
      expect(supportLinks.SUPPORT_EMAIL).toBe('support@runtime.example.com');
      expect(supportLinks.getPrivacyUrl()).toBe('https://runtime.example.com/legal/privacy');
      expect(supportLinks.PRIVACY_URL).toBe('https://runtime.example.com/legal/privacy');

      cookieWrites.length = 0;
      locale.setLocaleCookie('zh-CN');
      expect(cookieWrites).toHaveLength(1);
      expect(cookieWrites[0]).toContain('domain=.runtime.example.com');
    } finally {
      delete (document as { cookie?: string }).cookie;
    }
  });

  it('reads build-time cookie_domain, contact_emails, and privacy_url on every call without module-load caching and ignores invalid runtime values', async () => {
    vi.stubEnv('VITE_COOKIE_DOMAIN', '');
    vi.stubEnv('VITE_CONTACT_EMAILS', '');
    vi.stubEnv('VITE_PRIVACY_URL', '');
    vi.resetModules();

    const cookieWrites: string[] = [];
    const cookieDescriptor = Object.getOwnPropertyDescriptor(Document.prototype, 'cookie')!;
    Object.defineProperty(document, 'cookie', {
      configurable: true,
      get: () => cookieDescriptor.get!.call(document),
      set: (value: string) => {
        cookieWrites.push(value);
        cookieDescriptor.set!.call(document, value);
      },
    });

    try {
      const publicConfig = await import('../publicConfig');
      const supportLinks = await import('../supportLinks');
      const locale = await import('@/lib/locale');

      expect(publicConfig.readCookieDomain()).toBe('');
      expect(supportLinks.getContactEmails()).toEqual([]);
      expect(supportLinks.getSupportEmail()).toBeNull();
      expect(supportLinks.getPrivacyUrl()).toBeNull();

      cookieWrites.length = 0;
      locale.setLocaleCookie('en-US');
      expect(cookieWrites[0]).not.toContain('domain=');

      // Update build-time env without resetting modules: every reader picks up the new values immediately.
      vi.stubEnv('VITE_COOKIE_DOMAIN', '.dynamic.example.com');
      vi.stubEnv('VITE_CONTACT_EMAILS', ' help@dynamic.example.com , ops@dynamic.example.com ');
      vi.stubEnv('VITE_PRIVACY_URL', '/help/everflow/privacy/');

      expect(publicConfig.readCookieDomain()).toBe('.dynamic.example.com');
      expect(supportLinks.getContactEmails()).toEqual([
        'help@dynamic.example.com',
        'ops@dynamic.example.com',
      ]);
      expect(supportLinks.getSupportEmail()).toBe('help@dynamic.example.com');
      expect(supportLinks.getPrivacyUrl()).toBe('/help/everflow/privacy/');

      cookieWrites.length = 0;
      locale.setLocaleCookie('zh-CN');
      expect(cookieWrites[0]).toContain('domain=.dynamic.example.com');

      // Empty or unsafe runtime values fall back per-field to build-time VITE_*.
      publicConfig.applyDaltonPublicConfig({
        cookie_domain: '.evil.com; secure',
        contact_emails: [],
        privacy_url: 'javascript:alert(1)',
      });
      expect(publicConfig.readCookieDomain()).toBe('.dynamic.example.com');
      expect(supportLinks.getSupportEmail()).toBe('help@dynamic.example.com');
      expect(supportLinks.SUPPORT_EMAIL).toBe('help@dynamic.example.com');
      expect(supportLinks.getPrivacyUrl()).toBe('/help/everflow/privacy/');
      expect(supportLinks.PRIVACY_URL).toBe('/help/everflow/privacy/');
    } finally {
      delete (document as { cookie?: string }).cookie;
    }
  });

  it('routes creditPauseCard to Dalton budget settings based on isDaltonBuild', async () => {
    vi.stubEnv('VITE_HOST_MODE', 'oss');
    vi.stubEnv('VITE_DALTON_UI', 'false');
    vi.resetModules();

    const publicConfig = await import('../publicConfig');
    const { buildCreditPauseState } = await import(
      '@/pages/ChatAgent/session/interrupts/creditPauseCard'
    );

    const nonDalton = buildCreditPauseState(
      { type: 'credit_pause', message: 'Quota reached' },
      'int-1',
    );
    expect(
      (nonDalton.links ?? []).some((l) => l.url === '/settings?tab=budget#dalton-budget'),
    ).toBe(false);

    vi.stubEnv('VITE_DALTON_UI', 'true');
    publicConfig.resetDaltonPublicConfig();

    const dalton = buildCreditPauseState(
      { type: 'credit_pause', message: 'Quota reached' },
      'int-2',
    );
    expect(dalton.links).toEqual([
      {
        label: '调整日预算',
        labelKey: 'dalton.budget.adjust',
        url: '/settings?tab=budget#dalton-budget',
      },
    ]);
  });
});

describe('publicConfig user-locale default and onboarding auto-start', () => {
  it('parses default_user_locale (keeping "") and onboarding_auto_start from the server', async () => {
    vi.stubEnv('VITE_DALTON_PROFILE', 'everflow');
    vi.resetModules();
    const publicConfig = await import('../publicConfig');

    publicConfig.applyDaltonPublicConfig({ default_user_locale: 'zh-CN', onboarding_auto_start: true });
    expect(publicConfig.getDaltonPublicConfig().default_user_locale).toBe('zh-CN');
    expect(publicConfig.resolveDefaultUserLocale()).toBe('zh-CN');
    expect(publicConfig.isOnboardingAutoStart()).toBe(true);

    publicConfig.applyDaltonPublicConfig({ default_user_locale: '', onboarding_auto_start: false });
    expect(publicConfig.getDaltonPublicConfig().default_user_locale).toBe('');
    expect(publicConfig.resolveDefaultUserLocale()).toBe('');
    expect(publicConfig.isOnboardingAutoStart()).toBe(false);

    publicConfig.applyDaltonPublicConfig({ default_user_locale: 42, onboarding_auto_start: 'yes' });
    expect(publicConfig.getDaltonPublicConfig().default_user_locale).toBeUndefined();
    expect(publicConfig.getDaltonPublicConfig().onboarding_auto_start).toBeUndefined();
  });

  it.each([
    ['core', ''],
    ['everflow', 'zh-CN'],
  ])(
    'on a failed load a %s build keeps its previous language default and waits for a click to start onboarding',
    async (profile, expectedLocale) => {
      vi.stubEnv('VITE_DALTON_AUTH', 'local');
      vi.stubEnv('VITE_DALTON_PROFILE', profile);
      vi.resetModules();
      vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('offline')));

      const publicConfig = await import('../publicConfig');
      await publicConfig.loadDaltonPublicConfig();

      expect(publicConfig.getPublicConfigLoadStatus()).toBe('failed');
      expect(publicConfig.resolveDefaultUserLocale()).toBe(expectedLocale);
      expect(publicConfig.isOnboardingAutoStart()).toBe(false);
      expect(publicConfig.curatedEmptyMeansNoModels()).toBe(profile === 'everflow');
    },
  );

  it('reads curated_empty_means_no_models from the server', async () => {
    vi.stubEnv('VITE_DALTON_PROFILE', 'everflow');
    vi.resetModules();
    const publicConfig = await import('../publicConfig');

    publicConfig.applyDaltonPublicConfig({ curated_empty_means_no_models: false });
    expect(publicConfig.curatedEmptyMeansNoModels()).toBe(false);
    publicConfig.applyDaltonPublicConfig({ curated_empty_means_no_models: true });
    expect(publicConfig.curatedEmptyMeansNoModels()).toBe(true);
  });

  it.each([
    ['everflow', 'Dalton'],
    ['core', 'Acme'],
  ])('a %s build without bot_name from the server names the bot %s', async (profile, expected) => {
    vi.stubEnv('VITE_DALTON_PROFILE', profile);
    vi.stubEnv('VITE_BRAND_NAME', 'Acme');
    vi.resetModules();
    const brand = await import('../brand');
    expect(brand.getBotName()).toBe(expected);
  });

  it('an empty server bot_name follows the brand, including a runtime rename in {{botName}}', async () => {
    vi.stubEnv('VITE_DALTON_PROFILE', 'core');
    vi.resetModules();
    const publicConfig = await import('../publicConfig');
    const brand = await import('../brand');
    const { default: i18n, initI18n } = await import('@/i18n');
    await initI18n(catalogs);
    await i18n.changeLanguage('en-US');

    publicConfig.applyDaltonPublicConfig({ brand_name: 'Acme', bot_name: '' });
    expect(brand.getBotName()).toBe('Acme');
    expect(i18n.t('dalton.feishuGroups.empty')).toContain('the Acme bot');

    publicConfig.setRuntimeBrandName('Renamed');
    expect(brand.getBotName()).toBe('Renamed');
    expect(i18n.t('dalton.feishuGroups.empty')).toContain('the Renamed bot');

    publicConfig.applyDaltonPublicConfig({ brand_name: 'Everflow', bot_name: 'Dalton' });
    expect(brand.getBotName()).toBe('Dalton');
  });
});
