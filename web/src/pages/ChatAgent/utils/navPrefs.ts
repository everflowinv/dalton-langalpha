import { useSyncExternalStore } from 'react';

/**
 * Navigation panel display preferences, persisted to localStorage.
 * Module-level store (like the panel's pin state) so every panel instance —
 * one mounts per cached ChatView — sees the same values.
 */
/** Workspace ordering — mirrors the workspace gallery's sort modes. */
export type NavOrderBy = 'activity' | 'name' | 'custom';

/** Ordering for sidebar sections without a manual/custom sort source. */
export type SectionOrderBy = 'activity' | 'name';

/** Display count cap for a sidebar section; `'all'` disables truncation. */
export type DisplayLimit = number | 'all';

export interface NavDisplayPrefs {
  /** Workspaces visible before the "Load all" row; 'all' shows everything. */
  workspaceLimit: DisplayLimit;
  /** Threads fetched/shown per workspace page ("Show more" loads another page). */
  threadPageSize: number;
  /** Workspace order: recency ('activity'), alphabetical ('name'), or the
   *  manual/pinned arrangement ('custom', synced with the gallery). */
  orderBy: NavOrderBy;
  /** Top-level sectors visible in the coverage tree before "Show more"; 'all' shows everything. */
  coverageLimit: DisplayLimit;
  /** Ordering for the coverage tree (applied to siblings at each level). */
  coverageOrderBy: SectionOrderBy;
  /** Standalone companies visible before "Show more"; 'all' shows everything. */
  standaloneLimit: DisplayLimit;
  /** Ordering for the standalone companies list. */
  standaloneOrderBy: SectionOrderBy;
}

const STORAGE_KEY = 'nav.display';

export const NAV_PREFS_DEFAULTS: NavDisplayPrefs = {
  // 'all' by default so the nav reads as a browsable workspace tree. Only names
  // are paged (100 at a time beyond the first 20) and threads stay lazy per
  // expand, so the first-load cost is metadata-only — intentional, not a cap bug.
  workspaceLimit: 'all',
  threadPageSize: 10,
  orderBy: 'custom',
  coverageLimit: 'all',
  coverageOrderBy: 'name',
  standaloneLimit: 'all',
  standaloneOrderBy: 'name',
};

function isValidLimit(value: unknown): value is DisplayLimit {
  return value === 'all' || (typeof value === 'number' && Number.isInteger(value) && value > 0);
}

function isValidSectionOrder(value: unknown): value is SectionOrderBy {
  return value === 'activity' || value === 'name';
}

function sanitize(raw: unknown): NavDisplayPrefs {
  const prefs = { ...NAV_PREFS_DEFAULTS };
  if (raw && typeof raw === 'object') {
    const {
      workspaceLimit,
      threadPageSize,
      orderBy,
      coverageLimit,
      coverageOrderBy,
      standaloneLimit,
      standaloneOrderBy,
    } = raw as Record<string, unknown>;
    if (isValidLimit(workspaceLimit)) {
      prefs.workspaceLimit = workspaceLimit;
    }
    if (typeof threadPageSize === 'number' && Number.isInteger(threadPageSize) && threadPageSize > 0) {
      prefs.threadPageSize = threadPageSize;
    }
    if (orderBy === 'activity' || orderBy === 'name' || orderBy === 'custom') {
      prefs.orderBy = orderBy;
    }
    if (isValidLimit(coverageLimit)) {
      prefs.coverageLimit = coverageLimit;
    }
    if (isValidSectionOrder(coverageOrderBy)) {
      prefs.coverageOrderBy = coverageOrderBy;
    }
    if (isValidLimit(standaloneLimit)) {
      prefs.standaloneLimit = standaloneLimit;
    }
    if (isValidSectionOrder(standaloneOrderBy)) {
      prefs.standaloneOrderBy = standaloneOrderBy;
    }
  }
  return prefs;
}

function load(): NavDisplayPrefs {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    return raw ? sanitize(JSON.parse(raw)) : { ...NAV_PREFS_DEFAULTS };
  } catch {
    return { ...NAV_PREFS_DEFAULTS };
  }
}

let _prefs: NavDisplayPrefs = load();
const _listeners = new Set<() => void>();

export function getNavPrefs(): NavDisplayPrefs {
  return _prefs;
}

export function setNavPrefs(update: Partial<NavDisplayPrefs>): void {
  _prefs = sanitize({ ..._prefs, ...update });
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(_prefs));
  } catch {
    // Storage unavailable (private mode) — prefs still apply for the session.
  }
  _listeners.forEach((fn) => fn());
}

export function resetNavPrefs(): void {
  _prefs = { ...NAV_PREFS_DEFAULTS };
  try {
    localStorage.removeItem(STORAGE_KEY);
  } catch {
    // ignore
  }
  _listeners.forEach((fn) => fn());
}

/** Re-read preferences from localStorage (used by tests simulating a page reload). */
export function reloadNavPrefs(): NavDisplayPrefs {
  _prefs = load();
  _listeners.forEach((fn) => fn());
  return _prefs;
}

function subscribe(fn: () => void): () => void {
  _listeners.add(fn);
  return () => _listeners.delete(fn);
}

export function useNavPrefs(): NavDisplayPrefs {
  return useSyncExternalStore(subscribe, getNavPrefs);
}
