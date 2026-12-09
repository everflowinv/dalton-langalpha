import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { DALTON_DEFAULT_USER_LOCALE, daltonUserLocale } from '../userLocale';
import { setLocaleCookie } from '../../locale';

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
    clearLocaleCookie();
    stubNavigatorLanguage(originalLanguage);
    vi.unstubAllEnvs();
  });

  it('keeps the everflow default constant at zh-CN', () => {
    expect(DALTON_DEFAULT_USER_LOCALE).toBe('zh-CN');
  });

  it('keeps a supported saved locale in both everflow and core profiles', () => {
    expect(daltonUserLocale('en-US', 'everflow')).toBe('en-US');
    expect(daltonUserLocale('zh-CN', 'everflow')).toBe('zh-CN');
    expect(daltonUserLocale('en-US', 'core')).toBe('en-US');
    expect(daltonUserLocale('zh-CN', 'core')).toBe('zh-CN');
  });

  it('falls back to zh-CN in everflow profile for no / unsupported value even with English browser or cookie', () => {
    vi.stubEnv('VITE_DALTON_PROFILE', 'everflow');
    setLocaleCookie('en-US');
    stubNavigatorLanguage('en-US');

    expect(daltonUserLocale(null)).toBe('zh-CN');
    expect(daltonUserLocale(undefined)).toBe('zh-CN');
    expect(daltonUserLocale('')).toBe('zh-CN');
    expect(daltonUserLocale('fr-FR')).toBe('zh-CN');
  });

  it('follows browser language in core profile when no cookie or saved locale exists', () => {
    vi.stubEnv('VITE_DALTON_PROFILE', 'core');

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

  it('follows the locale cookie in core profile when users.locale is unset', () => {
    vi.stubEnv('VITE_DALTON_PROFILE', 'core');
    stubNavigatorLanguage('en-US');
    setLocaleCookie('zh-CN');

    expect(daltonUserLocale(null)).toBe('zh-CN');

    stubNavigatorLanguage('zh-CN');
    setLocaleCookie('en-US');
    expect(daltonUserLocale(null)).toBe('en-US');
  });
});
