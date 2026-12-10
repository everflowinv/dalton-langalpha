// DALTON-HOOK(i18n): afterEach resets the profile env stubbed by the core-profile cases below
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import type { Mock } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';
import { useSyncUserLocale } from '../useSyncUserLocale';
import { getLocaleCookie, setLocaleCookie } from '../../lib/locale';
import { applyDaltonPublicConfig, resetDaltonPublicConfig } from '../../config/publicConfig';

vi.mock('../useUser', () => ({
  useUser: vi.fn(),
}));

vi.mock('react-i18next', () => ({
  useTranslation: vi.fn(),
}));

// DALTON-HOOK(i18n): stub account update endpoint for core-profile first-login locale persistence
vi.mock('@/api/user', () => ({
  updateCurrentUser: vi.fn(),
}));

import { useUser } from '../useUser';
import { useTranslation } from 'react-i18next';
import { updateCurrentUser } from '@/api/user';

const mockUseUser = useUser as Mock;
const mockUseTranslation = useTranslation as unknown as Mock;
const mockUpdateCurrentUser = updateCurrentUser as Mock;

type I18nStub = { language: string; changeLanguage: Mock; loadNamespaces: Mock; hasResourceBundle: Mock; options: { ns: string[]; preload?: readonly string[] } };

function makeI18n(language = 'en-US'): I18nStub {
  const stub: I18nStub = {
    language,
    changeLanguage: vi.fn((lang: string) => {
      // Mirror real i18next behavior so subsequent reads see the new language.
      stub.language = lang;
      return Promise.resolve();
    }),
    // switchLocale loads the catalogs before switching; every catalog is in.
    loadNamespaces: vi.fn(() => Promise.resolve()),
    hasResourceBundle: vi.fn(() => true),
    options: { ns: ['translation'] },
  };
  return stub;
}

function clearLocaleCookie() {
  document.cookie = 'locale=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT';
}

let mockI18n: I18nStub;

describe('useSyncUserLocale', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    // DALTON-HOOK(i18n): reset the stubbed deployment profile and browser language between cases
    vi.unstubAllEnvs();
    clearLocaleCookie();
    Object.defineProperty(navigator, 'language', { value: 'en-US', configurable: true });
    mockI18n = makeI18n('en-US');
    mockUseTranslation.mockReturnValue({ i18n: mockI18n });
    // DALTON-HOOK(i18n): default resolved account update mock for core-profile persistence tests
    mockUpdateCurrentUser.mockResolvedValue({});
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    resetDaltonPublicConfig();
  });

  it('seeds locale from the server on first render (no cookie yet)', async () => {
    mockUseUser.mockReturnValue({ user: { locale: 'zh-CN' } });

    renderHook(() => useSyncUserLocale());

    await waitFor(() => expect(mockI18n.changeLanguage).toHaveBeenCalledTimes(1));
    expect(mockI18n.changeLanguage).toHaveBeenCalledWith('zh-CN');
    expect(getLocaleCookie()).toBe('zh-CN');
  });

  it('does not re-apply when user.locale changes after the first sync (regression: locale race)', async () => {
    mockUseUser.mockReturnValue({ user: { locale: 'zh-CN' } });

    const { rerender } = renderHook(() => useSyncUserLocale());

    await waitFor(() => expect(mockI18n.changeLanguage).toHaveBeenCalledTimes(1));
    expect(getLocaleCookie()).toBe('zh-CN');

    // Stale /users/me refetch returns the prior server value after a local pick.
    mockUseUser.mockReturnValue({ user: { locale: 'en-US' } });
    rerender();

    // Latch holds: no second changeLanguage, cookie untouched.
    expect(mockI18n.changeLanguage).toHaveBeenCalledTimes(1);
    expect(getLocaleCookie()).toBe('zh-CN');
  });

  // DALTON-HOOK(i18n): Dalton inverts upstream's "cookie wins" — the account value follows the user across browsers
  it('the account value outranks an existing cookie', async () => {
    setLocaleCookie('en-US');
    mockUseUser.mockReturnValue({ user: { locale: 'zh-CN' } });

    renderHook(() => useSyncUserLocale());

    await waitFor(() => expect(mockI18n.changeLanguage).toHaveBeenCalledWith('zh-CN'));
    expect(getLocaleCookie()).toBe('zh-CN');
  });

  // DALTON-HOOK(i18n): no saved users.locale → zh-CN, even over an English cookie/browser; everflow never writes back
  it('a user with no saved locale gets zh-CN', async () => {
    setLocaleCookie('en-US');
    mockUseUser.mockReturnValue({ user: { user_id: 'u1', locale: null } });

    renderHook(() => useSyncUserLocale());

    await waitFor(() => expect(mockI18n.changeLanguage).toHaveBeenCalledWith('zh-CN'));
    expect(getLocaleCookie()).toBe('zh-CN');
    expect(mockUpdateCurrentUser).not.toHaveBeenCalled();
  });

  // DALTON-HOOK(i18n): unsupported stored values fall back to the Dalton default
  it('an unsupported saved locale falls back to zh-CN', async () => {
    mockUseUser.mockReturnValue({ user: { user_id: 'u1', locale: 'fr-FR' } });

    renderHook(() => useSyncUserLocale());

    await waitFor(() => expect(mockI18n.changeLanguage).toHaveBeenCalledWith('zh-CN'));
    expect(getLocaleCookie()).toBe('zh-CN');
  });

  // DALTON-HOOK(i18n): nothing happens until /users/me has answered
  it('waits for the user before syncing', () => {
    setLocaleCookie('en-US');
    mockUseUser.mockReturnValue({ user: null });

    renderHook(() => useSyncUserLocale());

    expect(mockI18n.changeLanguage).not.toHaveBeenCalled();
    expect(getLocaleCookie()).toBe('en-US');
  });

  // DALTON-HOOK(i18n): the latch is per user, so signing in as another account re-syncs
  it('re-syncs when a different user signs in', async () => {
    mockUseUser.mockReturnValue({ user: { user_id: 'a', locale: 'en-US' } });
    const { rerender } = renderHook(() => useSyncUserLocale());
    expect(getLocaleCookie()).toBe('en-US');

    mockUseUser.mockReturnValue({ user: { user_id: 'b', locale: 'zh-CN' } });
    rerender();

    await waitFor(() => expect(mockI18n.changeLanguage).toHaveBeenCalledWith('zh-CN'));
    expect(getLocaleCookie()).toBe('zh-CN');
  });

  it('seeds the cookie even when i18n already matches (no changeLanguage needed), and latches', () => {
    mockUseUser.mockReturnValue({ user: { locale: 'en-US' } });

    const { rerender } = renderHook(() => useSyncUserLocale());

    // i18n.language already 'en-US' → no changeLanguage, but the cookie is seeded.
    expect(mockI18n.changeLanguage).not.toHaveBeenCalled();
    expect(getLocaleCookie()).toBe('en-US');

    // Latch blocks a later differing refetch.
    mockUseUser.mockReturnValue({ user: { locale: 'zh-CN' } });
    rerender();

    expect(mockI18n.changeLanguage).not.toHaveBeenCalled();
    expect(getLocaleCookie()).toBe('en-US');
  });

  // DALTON-HOOK(i18n): in core profile, unset users.locale follows English browser and persists en-US once
  it('in core profile, a user with no saved locale follows English browser language and saves en-US once', async () => {
    applyDaltonPublicConfig({ default_user_locale: '' });
    Object.defineProperty(navigator, 'language', { value: 'en-US', configurable: true });
    mockUseUser.mockReturnValue({ user: { user_id: 'u-core-en', locale: null } });

    const { rerender } = renderHook(() => useSyncUserLocale());

    await waitFor(() => expect(mockUpdateCurrentUser).toHaveBeenCalledWith({ locale: 'en-US' }));
    expect(mockUpdateCurrentUser).toHaveBeenCalledTimes(1);
    expect(mockI18n.changeLanguage).not.toHaveBeenCalled();
    expect(getLocaleCookie()).toBeNull(); // DALTON-HOOK(i18n): the first-login save leaves the cookie to explicit picks

    // Latch per userId prevents duplicate writes on refetch.
    mockUseUser.mockReturnValue({ user: { user_id: 'u-core-en', locale: null } });
    rerender();
    expect(mockUpdateCurrentUser).toHaveBeenCalledTimes(1);
  });

  // DALTON-HOOK(i18n): in core profile, unset users.locale follows Chinese browser and persists zh-CN once
  it('in core profile, a user with no saved locale follows Chinese browser language and saves zh-CN once', async () => {
    applyDaltonPublicConfig({ default_user_locale: '' });
    Object.defineProperty(navigator, 'language', { value: 'zh-CN', configurable: true });
    mockUseUser.mockReturnValue({ user: { user_id: 'u-core-zh', locale: null } });

    renderHook(() => useSyncUserLocale());

    await waitFor(() => expect(mockI18n.changeLanguage).toHaveBeenCalledWith('zh-CN'));
    await waitFor(() => expect(mockUpdateCurrentUser).toHaveBeenCalledWith({ locale: 'zh-CN' }));
    expect(mockUpdateCurrentUser).toHaveBeenCalledTimes(1);
    expect(getLocaleCookie()).toBeNull(); // DALTON-HOOK(i18n): the first-login save leaves the cookie to explicit picks
  });

  // DALTON-HOOK(i18n): in core profile, unset users.locale respects an existing locale cookie and persists it
  it('in core profile, a user with no saved locale keeps an existing locale cookie and persists it', async () => {
    applyDaltonPublicConfig({ default_user_locale: '' });
    Object.defineProperty(navigator, 'language', { value: 'en-US', configurable: true });
    setLocaleCookie('zh-CN');
    mockUseUser.mockReturnValue({ user: { user_id: 'u-core-cookie', locale: null } });

    renderHook(() => useSyncUserLocale());

    await waitFor(() => expect(mockI18n.changeLanguage).toHaveBeenCalledWith('zh-CN'));
    await waitFor(() => expect(mockUpdateCurrentUser).toHaveBeenCalledWith({ locale: 'zh-CN' }));
    expect(getLocaleCookie()).toBe('zh-CN');
  });

  // DALTON-HOOK(i18n): in core profile, an explicit saved users.locale still outranks cookie and skips writing back
  it('in core profile, a saved locale outranks an existing cookie and does not write back', async () => {
    applyDaltonPublicConfig({ default_user_locale: '' });
    setLocaleCookie('en-US');
    mockUseUser.mockReturnValue({ user: { user_id: 'u-core-saved', locale: 'zh-CN' } });

    renderHook(() => useSyncUserLocale());

    await waitFor(() => expect(mockI18n.changeLanguage).toHaveBeenCalledWith('zh-CN'));
    expect(getLocaleCookie()).toBe('zh-CN');
    expect(mockUpdateCurrentUser).not.toHaveBeenCalled();
  });

  // DALTON-HOOK(i18n): in core profile, a failed initial locale save logs a warning without breaking the page
  it('in core profile, logs a warning and does not throw when saving initial locale fails', async () => {
    applyDaltonPublicConfig({ default_user_locale: '' });
    Object.defineProperty(navigator, 'language', { value: 'zh-CN', configurable: true });
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
    mockUpdateCurrentUser.mockRejectedValueOnce(new Error('network down'));
    mockUseUser.mockReturnValue({ user: { user_id: 'u-core-err', locale: null } });

    try {
      renderHook(() => useSyncUserLocale());

      await waitFor(() => expect(mockI18n.changeLanguage).toHaveBeenCalledWith('zh-CN'));
      await waitFor(() => expect(warnSpy).toHaveBeenCalledTimes(1));
      expect(mockUpdateCurrentUser).toHaveBeenCalledWith({ locale: 'zh-CN' });
    } finally {
      warnSpy.mockRestore();
    }
  });
});
