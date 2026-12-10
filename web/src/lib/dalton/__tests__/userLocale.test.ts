import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { DALTON_DEFAULT_USER_LOCALE, daltonUserLocale } from '../userLocale';
import { setLocaleCookie } from '../../locale';
import { applyDaltonPublicConfig, resetDaltonPublicConfig } from '../../../config/publicConfig';

function clearLocaleCookie() {
  document.cookie = 'locale=; path=/; expires=Thu, 01 Jan 1970 00:00:00 GMT';
}

function stubNavigatorLanguage(lang: string) {
  Object.defineProperty(navigator, 'language', {
    value: lang,
    configurable: true,
  });
}

describe('daltonUserLocale', () => {
  const originalLanguage = navigator.language;

  beforeEach(() => {
    clearLocaleCookie();
    stubNavigatorLanguage('en-US');
    vi.unstubAllEnvs();
  });

  afterEach(() => {
    resetDaltonPublicConfig();
    clearLocaleCookie();
    stubNavigatorLanguage(originalLanguage);
    vi.unstubAllEnvs();
  });

  it('uses zh-CN when public-config sends no default', () => {
    expect(DALTON_DEFAULT_USER_LOCALE).toBe('zh-CN');
    expect(daltonUserLocale(null)).toBe('zh-CN');
  });

  it('keeps a supported saved locale whatever the deployment default is', () => {
    expect(daltonUserLocale('en-US', 'zh-CN')).toBe('en-US');
    expect(daltonUserLocale('zh-CN', 'zh-CN')).toBe('zh-CN');
    expect(daltonUserLocale('en-US', '')).toBe('en-US');
    expect(daltonUserLocale('zh-CN', '')).toBe('zh-CN');
  });

  it('falls back to the deployment default zh-CN for no / unsupported value even with English browser or cookie', () => {
    applyDaltonPublicConfig({ default_user_locale: 'zh-CN' });
    setLocaleCookie('en-US');
    stubNavigatorLanguage('en-US');

    expect(daltonUserLocale(null)).toBe('zh-CN');
    expect(daltonUserLocale(undefined)).toBe('zh-CN');
    expect(daltonUserLocale('')).toBe('zh-CN');
    expect(daltonUserLocale('fr-FR')).toBe('zh-CN');
  });

  it('follows browser language when the deployment default is empty and no cookie or saved locale exists', () => {
    applyDaltonPublicConfig({ default_user_locale: '' });

    stubNavigatorLanguage('en-US');
    expect(daltonUserLocale(null)).toBe('en-US');
    expect(daltonUserLocale(undefined)).toBe('en-US');
    expect(daltonUserLocale('')).toBe('en-US');
    expect(daltonUserLocale('fr-FR')).toBe('en-US');

    stubNavigatorLanguage('zh-CN');
    expect(daltonUserLocale(null)).toBe('zh-CN');

    stubNavigatorLanguage('zh-TW');
    expect(daltonUserLocale(null)).toBe('zh-CN');
  });

  it('follows the locale cookie when the deployment default is empty and users.locale is unset', () => {
    applyDaltonPublicConfig({ default_user_locale: '' });
    stubNavigatorLanguage('en-US');
    setLocaleCookie('zh-CN');

    expect(daltonUserLocale(null)).toBe('zh-CN');

    stubNavigatorLanguage('zh-CN');
    setLocaleCookie('en-US');
    expect(daltonUserLocale(null)).toBe('en-US');
  });
});
