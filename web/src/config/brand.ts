import {
  getDaltonPublicConfig,
  getRuntimeBrandName,
  resolveBotName,
  resolveDaltonProfile,
  subscribePublicConfig,
} from './publicConfig';

export type BrandMarkKind = 'langalpha' | 'everflow';
export type DaltonProfile = 'core' | 'everflow';

// DALTON-HOOK(standalone-core): the deployment form is resolved in one place (`resolveDaltonProfile`)
export function getDaltonProfile(): DaltonProfile {
  return resolveDaltonProfile();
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

/** The chat bot's name in UI copy: `resolveBotName()`, else the brand name. */
export function getBotName(): string {
  return resolveBotName() || getBrandName();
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
 * (defaults to `'Dalton'` in core profile builds, the default product name otherwise).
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
