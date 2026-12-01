import { beforeEach, describe, expect, it } from 'vitest';
import {
  NAV_PREFS_DEFAULTS,
  getNavPrefs,
  reloadNavPrefs,
  resetNavPrefs,
  setNavPrefs,
} from '../navPrefs';

describe('navPrefs', () => {
  beforeEach(() => {
    localStorage.clear();
    resetNavPrefs();
  });

  it('returns defaults including coverage and standalone prefs when storage is empty', () => {
    expect(reloadNavPrefs()).toEqual(NAV_PREFS_DEFAULTS);
    expect(getNavPrefs()).toEqual({
      workspaceLimit: 'all',
      threadPageSize: 10,
      orderBy: 'custom',
      coverageLimit: 'all',
      coverageOrderBy: 'custom',
      standaloneLimit: 'all',
      standaloneOrderBy: 'custom',
    });
  });

  it('persists coverage and standalone display prefs to localStorage and reloads them', () => {
    setNavPrefs({
      coverageLimit: 5,
      coverageOrderBy: 'activity',
      standaloneLimit: 10,
      standaloneOrderBy: 'name',
    });

    const stored = JSON.parse(localStorage.getItem('nav.display') ?? '{}');
    expect(stored).toMatchObject({
      coverageLimit: 5,
      coverageOrderBy: 'activity',
      standaloneLimit: 10,
      standaloneOrderBy: 'name',
    });

    // Mutate in-memory state via reset-then-restore-storage to simulate a fresh page load.
    const savedRaw = localStorage.getItem('nav.display') as string;
    resetNavPrefs();
    localStorage.setItem('nav.display', savedRaw);

    expect(reloadNavPrefs()).toMatchObject({
      coverageLimit: 5,
      coverageOrderBy: 'activity',
      standaloneLimit: 10,
      standaloneOrderBy: 'name',
    });
  });

  it('fills defaults (custom order) when loading legacy nav.display missing coverage and standalone fields', () => {
    localStorage.setItem(
      'nav.display',
      JSON.stringify({
        workspaceLimit: 5,
        threadPageSize: 20,
        orderBy: 'activity',
      }),
    );

    expect(reloadNavPrefs()).toEqual({
      workspaceLimit: 5,
      threadPageSize: 20,
      orderBy: 'activity',
      coverageLimit: 'all',
      coverageOrderBy: 'custom',
      standaloneLimit: 'all',
      standaloneOrderBy: 'custom',
    });
  });

  it('falls back to defaults for invalid field values or malformed JSON', () => {
    localStorage.setItem(
      'nav.display',
      JSON.stringify({
        workspaceLimit: 10,
        coverageLimit: -3,
        coverageOrderBy: 'unknown',
        standaloneLimit: 'invalid',
        standaloneOrderBy: 123,
      }),
    );

    expect(reloadNavPrefs()).toEqual({
      ...NAV_PREFS_DEFAULTS,
      workspaceLimit: 10,
    });

    localStorage.setItem('nav.display', '{not-valid-json');
    expect(reloadNavPrefs()).toEqual(NAV_PREFS_DEFAULTS);
  });
});
