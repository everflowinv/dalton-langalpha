<<<<<<< HEAD
import {
  getDaltonPublicConfig,
  getRuntimeBrandName,
  subscribePublicConfig,
} from './publicConfig';

export type BrandMarkKind = 'langalpha' | 'everflow';
export type DaltonProfile = 'core' | 'everflow';

export function getDaltonProfile(): DaltonProfile {
  const runtime = getDaltonPublicConfig().profile;
  if (runtime) return runtime;
  return (import.meta.env.VITE_DALTON_PROFILE as string | undefined)?.trim().toLowerCase() === 'core'
    ? 'core'
    : 'everflow';
}

export function getIsCoreProfileBuild(): boolean {
  return getDaltonProfile() === 'core';
}

export function getBrandName(): string {
  return (
    getRuntimeBrandName() ||
    getDaltonPublicConfig().brand_name ||
    (import.meta.env.VITE_BRAND_NAME as string | undefined)?.trim() ||
    (getIsCoreProfileBuild() ? 'Dalton' : 'LangAlpha')
  );
}

export function getBrandMark(): BrandMarkKind {
  const runtime = getDaltonPublicConfig().brand_mark;
  if (runtime) return runtime;
  return (import.meta.env.VITE_BRAND_MARK as string | undefined)?.trim() === 'everflow'
    ? 'everflow'
    : 'langalpha';
}

function resolveIsDaltonBuild(): boolean {
  const raw = (import.meta.env.VITE_DALTON_UI as string | undefined)?.trim().toLowerCase();
  if (raw === 'true' || raw === '1' || raw === 'yes' || raw === 'on') return true;
  if (raw === 'false' || raw === '0' || raw === 'no' || raw === 'off') return false;
  return getBrandMark() === 'everflow' || getIsCoreProfileBuild();
}

/**
 * Resolved from runtime public-config with `VITE_DALTON_PROFILE` build-time fallback
 * (defaults to `'everflow'`).
 */
export let DALTON_PROFILE: DaltonProfile = getDaltonProfile();

export let isCoreProfileBuild: boolean = getIsCoreProfileBuild();

/**
 * Resolved from runtime capabilities / public-config with `VITE_BRAND_NAME` build-time fallback
 * (defaults to `'Dalton'` in core profile builds, `'LangAlpha'` otherwise).
 */
export let BRAND_NAME: string = getBrandName();

/**
 * Resolved from runtime public-config with `VITE_BRAND_MARK` build-time fallback
 * (defaults to `'langalpha'`).
 */
export let BRAND_MARK: BrandMarkKind = getBrandMark();

/**
 * Whether this is a Dalton build. Controlled by `VITE_DALTON_UI` with backward-compatible
 * fallback to `BRAND_MARK === 'everflow'` or `DALTON_PROFILE === 'core'`.
 */
export let isDaltonBuild: boolean = resolveIsDaltonBuild();

subscribePublicConfig(() => {
  DALTON_PROFILE = getDaltonProfile();
  isCoreProfileBuild = getIsCoreProfileBuild();
  BRAND_NAME = getBrandName();
  BRAND_MARK = getBrandMark();
  isDaltonBuild = resolveIsDaltonBuild();
});

/**
 * Resolved favicon path for the active brand mark and theme.
 */
export function faviconHref(theme: 'light' | 'dark'): string {
  if (getBrandMark() === 'everflow') {
    return theme === 'light' ? '/everflow/favicon.svg' : '/everflow/favicon-dark.svg';
  }
  return theme === 'light' ? '/logo-favicon.svg' : '/logo-favicon-dark.svg';
}
=======
/**
 * The product's name as a person reads it. A variant built on this app names
 * itself with `VITE_BRAND_NAME`; copy reaches it as `{{brand}}`, which
 * `src/i18n.ts` fills in for every string. Identifiers keep their own spelling
 * whatever the name is (`langalpha://` links, storage and cookie keys, the
 * `la:` bridge), since stored data and other programs depend on them.
 */
export const BRAND_NAME: string = import.meta.env.VITE_BRAND_NAME || 'LangAlpha';
>>>>>>> upstream/main
