<<<<<<< HEAD
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, cleanup } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { resources as catalogs } from '@/test/catalogs';

// DALTON-HOOK(brand-name): AppSidebar now mounts upstream's Getting Started gate, which needs
// the onboarding provider these brand/search harnesses do not mount.
vi.mock('@/pages/Onboarding/GettingStartedGate', () => ({ default: () => null, GettingStartedGate: () => null }));

vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ theme: 'dark', preference: 'dark', setTheme: vi.fn(), toggleTheme: vi.fn() }),
}));
vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({
    isLoggedIn: false,
    isInitialized: true,
    loginWithEmail: vi.fn(),
    signupWithEmail: vi.fn(),
    loginWithProvider: vi.fn(),
    sendMagicLink: vi.fn(),
    sendPasswordReset: vi.fn(),
    resendConfirmation: vi.fn(),
  }),
}));
vi.mock('@/hooks/useConfiguredProviders', () => ({
  useConfiguredProviders: () => ({ hasAny: false }),
}));
vi.mock('@/hooks/useUser', () => ({
  useUser: () => ({ user: null }),
}));
vi.mock('@/hooks/useSetupGate', () => ({
  skipSetup: vi.fn(),
}));
vi.mock('@/pages/Login/MarketScanlines', () => ({ default: () => null }));
vi.mock('@/pages/Login/EdgeGrain', () => ({ default: () => null }));
vi.mock('@/components/nav/useNavActive', () => ({
  useNavActive: () => () => false,
}));
vi.mock('@/components/nav/useNavItems', () => ({
  useNavItems: () => [],
}));
vi.mock('@/pages/ChatAgent/components/NavigationPanel', () => ({
  default: () => <div data-testid="nav-panel" />,
}));
vi.mock('@/pages/ChatAgent/components/NavDisplayOptions', () => ({
  default: () => <div data-testid="nav-display-options" />,
}));
vi.mock('@/pages/ChatAgent/hooks/useCreateWorkspace', () => ({
  useCreateWorkspace: () => vi.fn(),
}));
vi.mock('@/pages/ChatAgent/hooks/useNavTreeProps', () => ({
  useNavTreeProps: () => ({}),
}));
vi.mock('@/components/Sidebar/AccountMenu', () => ({
  default: () => <div data-testid="account-menu" />,
}));
vi.mock('@/components/Sidebar/useChatRoute', () => ({
  useChatRoute: () => ({ currentWorkspaceId: null, currentThreadId: null }),
}));
vi.mock('@/pages/ChatAgent/components/sidebarAgentsBridge', () => ({
  useSidebarAgents: () => null,
}));
vi.mock('@/hooks/useWorkspaceLabel', () => ({
  useWorkspaceLabel: () => () => 'Workspace',
}));

afterEach(async () => {
  cleanup();
  vi.unstubAllEnvs();
  vi.resetModules();
  const { default: i18n, initI18n } = await import('@/i18n');
  await initI18n(catalogs);
  await i18n.changeLanguage('en-US');
});

describe('brand configuration (VITE_BRAND_NAME & VITE_BRAND_MARK)', () => {
  it('defaults BRAND_NAME to LangAlpha, BRAND_MARK to langalpha, and isDaltonBuild to false when env vars are unset', async () => {
    vi.stubEnv('VITE_DALTON_PROFILE', '');
    vi.stubEnv('VITE_BRAND_NAME', '');
    vi.stubEnv('VITE_BRAND_MARK', '');
    vi.stubEnv('VITE_DALTON_UI', '');
    vi.resetModules();

    const { BRAND_NAME, BRAND_MARK, isDaltonBuild, isCoreProfileBuild, faviconHref } =
      await import('@/config/brand');
    expect(BRAND_NAME).toBe('LangAlpha');
    expect(BRAND_MARK).toBe('langalpha');
    expect(isDaltonBuild).toBe(false);
    expect(isCoreProfileBuild).toBe(false);
    expect(faviconHref('light')).toBe('/logo-favicon.svg');
    expect(faviconHref('dark')).toBe('/logo-favicon-dark.svg');
  });

  it('resolves BRAND_NAME to Everflow and BRAND_MARK to everflow when configured', async () => {
    vi.stubEnv('VITE_DALTON_PROFILE', 'everflow');
    vi.stubEnv('VITE_BRAND_NAME', 'Everflow');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.resetModules();

    const { DALTON_PROFILE, isCoreProfileBuild, BRAND_NAME, BRAND_MARK, isDaltonBuild, faviconHref } =
      await import('@/config/brand');
    expect(DALTON_PROFILE).toBe('everflow');
    expect(isCoreProfileBuild).toBe(false);
    expect(BRAND_NAME).toBe('Everflow');
    expect(BRAND_MARK).toBe('everflow');
    expect(isDaltonBuild).toBe(true);
    expect(faviconHref('light')).toBe('/everflow/favicon.svg');
    expect(faviconHref('dark')).toBe('/everflow/favicon-dark.svg');
  });

  it('renders original images, alt text, and 60x60 LogoIcon when both env vars are unset', async () => {
    vi.stubEnv('VITE_DALTON_PROFILE', '');
    vi.stubEnv('VITE_BRAND_NAME', '');
    vi.stubEnv('VITE_BRAND_MARK', '');
    vi.resetModules();

    const { SidebarCorner } = await import('@/components/Sidebar/SidebarCorner');
    const { ShareTopBar } = await import('@/pages/SharedChat/ShareTopBar');
    // The setup flow's wordmark now lives in the shared WizardTopBar (SetupWizard
    // itself needs routes and a query client, which these brand checks don't).
    const { WizardTopBar } = await import('@/components/ui/wizard');
    const { default: ShareUnavailable } = await import('@/pages/SharedChat/ShareUnavailable');
    const { default: LoginPage } = await import('@/pages/Login/LoginPage');

    const { container } = render(
      <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <SidebarCorner
          hidden={false}
          onToggleHidden={() => {}}
          peek={{ open: false }}
          cornerRef={null}
        />
        <ShareTopBar name="report.html" />
        <WizardTopBar />
        <ShareUnavailable />
        <LoginPage />
      </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(container.querySelector('.sidebar-wordmark')?.textContent).toBe('LangAlpha');
    expect(container.querySelector('.share-topbar-brand')?.textContent).toBe('LangAlpha');

    const sidebarImg = container.querySelector('.sidebar-brand img') as HTMLImageElement | null;
    expect(sidebarImg).toBeTruthy();
    expect(sidebarImg?.getAttribute('alt')).toBe('');

    // ShareUnavailable keeps its alt-text logo; the wizard top bar shows the
    // wordmark as text beside a decorative (alt="") logo.
    const langAlphaImgs = screen.getAllByAltText('LangAlpha') as HTMLImageElement[];
    expect(langAlphaImgs).toHaveLength(1);
    expect(langAlphaImgs[0].classList.contains('h-8')).toBe(true);
    expect(container.querySelector('.wizard-topbar')?.textContent).toContain('LangAlpha');

    const loginSvg = container.querySelector('svg.login-page__logo-icon');
    expect(loginSvg?.getAttribute('viewBox')).toBe('0 0 60 60');
    expect(container.querySelector('.login-page__title')?.textContent).toBe('LangAlpha');
  });

  it('renders Everflow in AppSidebar, ShareTopBar, SetupWizard, and ShareUnavailable when configured', async () => {
    vi.stubEnv('VITE_BRAND_NAME', 'Everflow');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.resetModules();

    const { SidebarCorner } = await import('@/components/Sidebar/SidebarCorner');
    const { ShareTopBar } = await import('@/pages/SharedChat/ShareTopBar');
    // The setup flow's wordmark now lives in the shared WizardTopBar (SetupWizard
    // itself needs routes and a query client, which these brand checks don't).
    const { WizardTopBar } = await import('@/components/ui/wizard');
    const { default: ShareUnavailable } = await import('@/pages/SharedChat/ShareUnavailable');

    const { container } = render(
      <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <SidebarCorner
          hidden={false}
          onToggleHidden={() => {}}
          peek={{ open: false }}
          cornerRef={null}
        />
        <ShareTopBar name="report.html" />
        <WizardTopBar />
        <ShareUnavailable />
      </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(container.querySelector('.sidebar-wordmark')?.textContent).toBe('Everflow');
    expect(container.querySelector('.share-topbar-brand')?.textContent).toBe('Everflow');
    // ShareUnavailable, and the wizard top bar's wordmark beside the sidebar/top-bar brands.
    expect(screen.getAllByText('Everflow')).toHaveLength(3);
    expect(container.querySelector('.wizard-topbar')?.textContent).toContain('Everflow');
    expect(container.querySelector('.sidebar-brand svg')?.getAttribute('viewBox')).toBe('0 0 56 56');
    expect(screen.queryByAltText('LangAlpha')).toBeNull();
  });

  it('switches the Legal home navigation link while keeping legal body text unchanged', async () => {
    // The in-app PrivacyPolicy page is gone (upstream moved the policy to an
    // external VITE_PRIVACY_URL link rendered inside Legal), so only Legal's
    // own back link is branded here.
    vi.stubEnv('VITE_BRAND_NAME', '');
    vi.resetModules();

    const { default: LegalDefault } = await import('@/pages/Legal/Legal');

    const { unmount } = render(
      <MemoryRouter>
        <LegalDefault />
      </MemoryRouter>,
    );
    expect(screen.getAllByText('← Back to LangAlpha')).toHaveLength(1);
    unmount();

    vi.stubEnv('VITE_BRAND_NAME', 'Everflow');
    vi.resetModules();

    const { default: LegalEverflow } = await import('@/pages/Legal/Legal');

    const { container } = render(
      <MemoryRouter>
        <LegalEverflow />
      </MemoryRouter>,
    );
    expect(screen.getAllByText('← Back to Everflow')).toHaveLength(1);
    expect(container.textContent).toContain('hosted LangAlpha service');
    expect(container.textContent).toContain('langalpha repository');
    expect(container.innerHTML).toContain('github.com/ginlix/langalpha');
  });

  it('interpolates {{brand}} in en-US and zh-CN locale strings when unset and when VITE_BRAND_NAME=Everflow', async () => {
    vi.stubEnv('VITE_BRAND_NAME', '');
    vi.resetModules();

    const { default: i18nDefault, initI18n: initDefault } = await import('@/i18n');
    await initDefault(catalogs);
    await i18nDefault.changeLanguage('en-US');
    expect(i18nDefault.t('workspace.welcomeTitle')).toBe('Welcome to LangAlpha');
    expect(i18nDefault.t('shareLink.goToLangAlpha')).toBe('Go to LangAlpha');

    await i18nDefault.changeLanguage('zh-CN');
    expect(i18nDefault.t('workspace.welcomeTitle')).toBe('欢迎使用 LangAlpha');
    expect(i18nDefault.t('shareLink.goToLangAlpha')).toBe('前往 LangAlpha');

    vi.stubEnv('VITE_BRAND_NAME', 'Everflow');
    vi.resetModules();

    const { default: i18n, initI18n } = await import('@/i18n');
    await initI18n(catalogs);
    await i18n.changeLanguage('en-US');
    expect(i18n.t('workspace.welcomeTitle')).toBe('Welcome to Everflow');
    expect(i18n.t('shareLink.goToLangAlpha')).toBe('Go to Everflow');

    await i18n.changeLanguage('zh-CN');
    expect(i18n.t('workspace.welcomeTitle')).toBe('欢迎使用 Everflow');
    expect(i18n.t('shareLink.goToLangAlpha')).toBe('前往 Everflow');
  });

  // DALTON-HOOK(standalone-core): decouple Dalton UI flag (VITE_DALTON_UI) from BRAND_MARK
  it('enables isDaltonBuild via VITE_DALTON_UI=true even under neutral brand mark, and disables via VITE_DALTON_UI=false', async () => {
    vi.stubEnv('VITE_BRAND_NAME', '');
    vi.stubEnv('VITE_BRAND_MARK', '');
    vi.stubEnv('VITE_DALTON_UI', 'true');
    vi.resetModules();

    const neutralCore = await import('@/config/brand');
    expect(neutralCore.BRAND_NAME).toBe('LangAlpha');
    expect(neutralCore.BRAND_MARK).toBe('langalpha');
    expect(neutralCore.isDaltonBuild).toBe(true);

    vi.stubEnv('VITE_BRAND_NAME', 'Everflow');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.stubEnv('VITE_DALTON_UI', 'false');
    vi.resetModules();

    const forcedOff = await import('@/config/brand');
    expect(forcedOff.BRAND_MARK).toBe('everflow');
    expect(forcedOff.isDaltonBuild).toBe(false);

    vi.stubEnv('VITE_BRAND_NAME', 'Everflow');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.stubEnv('VITE_DALTON_UI', '');
    vi.resetModules();

    const legacyEverflow = await import('@/config/brand');
    expect(legacyEverflow.BRAND_MARK).toBe('everflow');
    expect(legacyEverflow.isDaltonBuild).toBe(true);
  });

  it('decouples isDaltonBuild via VITE_DALTON_UI with backward-compatible fallback and supports core profile defaults', async () => {
    // Explicit VITE_DALTON_UI=true enables Dalton UI without Everflow brand mark.
    vi.stubEnv('VITE_DALTON_UI', 'true');
    vi.stubEnv('VITE_BRAND_MARK', 'langalpha');
    vi.stubEnv('VITE_BRAND_NAME', 'Dalton');
    vi.stubEnv('VITE_DALTON_PROFILE', 'core');
    vi.resetModules();

    const coreBrand = await import('@/config/brand');
    expect(coreBrand.isDaltonBuild).toBe(true);
    expect(coreBrand.BRAND_MARK).toBe('langalpha');
    expect(coreBrand.BRAND_NAME).toBe('Dalton');
    expect(coreBrand.DALTON_PROFILE).toBe('core');
    expect(coreBrand.isCoreProfileBuild).toBe(true);

    // Core profile defaults BRAND_NAME to Dalton and enables isDaltonBuild when VITE_DALTON_UI is unset.
    vi.stubEnv('VITE_DALTON_UI', '');
    vi.stubEnv('VITE_BRAND_NAME', '');
    vi.stubEnv('VITE_BRAND_MARK', '');
    vi.stubEnv('VITE_DALTON_PROFILE', 'core');
    vi.resetModules();

    const coreDefault = await import('@/config/brand');
    expect(coreDefault.BRAND_NAME).toBe('Dalton');
    expect(coreDefault.BRAND_MARK).toBe('langalpha');
    expect(coreDefault.isDaltonBuild).toBe(true);
    expect(coreDefault.isCoreProfileBuild).toBe(true);

    // Explicit VITE_DALTON_UI=false overrides BRAND_MARK=everflow fallback.
    vi.stubEnv('VITE_DALTON_UI', 'false');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.stubEnv('VITE_DALTON_PROFILE', 'everflow');
    vi.resetModules();

    const disabledDalton = await import('@/config/brand');
    expect(disabledDalton.BRAND_MARK).toBe('everflow');
    expect(disabledDalton.isDaltonBuild).toBe(false);
    expect(disabledDalton.isCoreProfileBuild).toBe(false);
=======
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createElement } from 'react';
import { render } from '@testing-library/react';
import { Trans } from 'react-i18next';
import i18n from '@/i18n';
import { BRAND_NAME } from '@/config/brand';
import { kitStrings } from '@/lib/appBridge/hostContext';
import { rewordCatalog } from '../../../scripts/vite-plugins/packLocales';

const LOCALES = ['en-US', 'zh-CN'] as const;
const filled = () => i18n.options.interpolation!.defaultVariables as Record<string, unknown>;

describe('the brand module', () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.resetModules();
  });

  it('reads the build variable, and is LangAlpha without one', async () => {
    vi.stubEnv('VITE_BRAND_NAME', 'Acme');
    vi.resetModules();
    expect((await import('@/config/brand')).BRAND_NAME).toBe('Acme');
    vi.stubEnv('VITE_BRAND_NAME', '');
    vi.resetModules();
    expect((await import('@/config/brand')).BRAND_NAME).toBe('LangAlpha');
  });

  it('is what the app instance fills {{brand}} with', () => {
    expect(filled()).toEqual({ brand: BRAND_NAME });
  });
});

describe('copy under another name', () => {
  // The instance reads its default variables at every call, so setting the
  // name here is what a build with VITE_BRAND_NAME=Acme gives every string.
  beforeEach(() => {
    filled().brand = 'Acme';
    for (const lng of LOCALES) {
      const reworded = rewordCatalog(
        { source: 'base', catalog: { greeting: 'Welcome' } },
        [{ source: 'pack', catalog: { greeting: lng === 'en-US' ? 'Welcome to {{brand}}' : '欢迎使用 {{brand}}' } }],
      );
      i18n.addResourceBundle(lng, 'brandTest', {
        ...reworded,
        trans: lng === 'en-US' ? 'Open <b>{{brand}}</b> as {{name}}' : '以 {{name}} 身份打开 <b>{{brand}}</b>',
        transBare: lng === 'en-US' ? 'Back to <b>{{brand}}</b>' : '返回 <b>{{brand}}</b>',
      });
    }
  });
  afterEach(() => {
    filled().brand = BRAND_NAME;
    for (const lng of LOCALES) i18n.removeResourceBundle(lng, 'brandTest');
  });

  it.each([
    ['a base string', 'menubar.open', 'Open Acme', '打开 Acme'],
    ['a base namespace string', 'settings:localeDesc', 'The language Acme is shown in.', 'Acme 界面显示的语言。'],
    ['a pack fragment string', 'menubar.portfolio.add', 'Add holdings in Acme', '在 Acme 中添加持仓'],
    ["a pack's own namespace", 'dashboard:title', 'Acme', 'Acme'],
    ['a reworded string', 'brandTest:greeting', 'Welcome to Acme', '欢迎使用 Acme'],
  ])('%s shows the other name', (_, key, en, zh) => {
    expect(i18n.getFixedT('en-US')(key)).toBe(en);
    expect(i18n.getFixedT('zh-CN')(key)).toBe(zh);
  });

  it('keeps the variables a call passes', () => {
    expect(i18n.getFixedT('en-US')('kit.noAnswer', { method: 'quote' })).toBe('Acme did not answer quote');
    expect(i18n.getFixedT('zh-CN')('kit.noAnswer', { method: 'quote' })).toBe('Acme 未响应 quote');
    expect(i18n.getFixedT('en-US')('computer.reconnect.onThatMac', { name: 'Studio' })).toBe(
      'Studio is connected by the Acme app on its Mac. Open Acme on that Mac and choose Reconnect there.',
    );
  });

  it('lets a t() call name it otherwise', () => {
    expect(i18n.getFixedT('en-US')('menubar.open', { brand: 'Other' })).toBe('Open Other');
  });

  it.each(LOCALES)('fills a <Trans> string in %s, with and without its own values', async (lng) => {
    await i18n.changeLanguage(lng);
    try {
      const withValues = render(
        createElement(Trans, { i18nKey: 'brandTest:trans', values: { name: 'Ada' }, components: { b: createElement('b') } }),
      );
      expect(withValues.container.innerHTML).toBe(
        lng === 'en-US' ? 'Open <b>Acme</b> as Ada' : '以 Ada 身份打开 <b>Acme</b>',
      );
      const bare = render(createElement(Trans, { i18nKey: 'brandTest:transBare', components: { b: createElement('b') } }));
      expect(bare.container.innerHTML).toBe(lng === 'en-US' ? 'Back to <b>Acme</b>' : '返回 <b>Acme</b>');
    } finally {
      await i18n.changeLanguage('en-US');
    }
  });

  it.each(LOCALES)('sends the app kit its words with the name filled in, in %s', (lng) => {
    const strings = kitStrings(i18n, lng);
    expect(strings.notConnected).toBe(lng === 'en-US' ? 'Not connected to Acme' : i18n.getFixedT(lng)('kit.notConnected'));
    expect(Object.values(strings).filter((text) => text.includes('{{brand}}'))).toEqual([]);
    expect(strings.noAnswer).toContain('{{method}}');
    expect(strings.noAnswer).toContain('Acme');
>>>>>>> upstream/main
  });
});
