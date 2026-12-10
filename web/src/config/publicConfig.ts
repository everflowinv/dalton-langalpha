export type PublicAuthMode = 'oss' | 'supabase' | 'local';
export type PublicProfile = 'core' | 'everflow';
export type PublicBrandMark = 'langalpha' | 'everflow';

export interface DaltonPublicConfig {
  auth_mode?: PublicAuthMode;
  profile?: PublicProfile;
  brand_name?: string;
  brand_mark?: PublicBrandMark;
  /** The chat bot's name in UI copy; `''` follows the brand name. */
  bot_name?: string;
  invite_email_domain?: string;
  /** Language for an account that never picked one; `''` follows the browser. */
  default_user_locale?: string;
  /** Whether the onboarding interview starts on its own (absent: wait for a click). */
  onboarding_auto_start?: boolean;
  /** Whether an empty curated setup list leaves members with no setup models. */
  curated_empty_means_no_models?: boolean;
  supabase_url?: string;
  supabase_publishable_key?: string;
  auth_user_id?: string;
  cookie_domain?: string;
  contact_emails?: string[];
  privacy_url?: string;
}

export const PUBLIC_CONFIG_TIMEOUT_MS = 3000;

export type PublicConfigLoadStatus = 'idle' | 'loaded' | 'failed';

type Listener = () => void;

let config: DaltonPublicConfig = {};
let loadStatus: PublicConfigLoadStatus = 'idle';
let runtimeBrandName: string | null = null;
let lastAppliedTitle = '';
const listeners = new Set<Listener>();

function emit(): void {
  for (const fn of listeners) fn();
}

export function subscribePublicConfig(listener: Listener): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function getDaltonPublicConfig(): Readonly<DaltonPublicConfig> {
  return config;
}

/**
 * The one place the deployment form is resolved: a server-reported value
 * (e.g. `/api/v1/models` `dalton_profile`) first, then public-config, then
 * build-time `VITE_DALTON_PROFILE` (`'everflow'` unless it says `'core'`).
 */
export function resolveDaltonProfile(runtimeProfile?: string | null): PublicProfile {
  const runtime = runtimeProfile?.trim().toLowerCase();
  if (runtime === 'core' || runtime === 'everflow') return runtime;
  if (config.profile) return config.profile;
  return (import.meta.env.VITE_DALTON_PROFILE as string | undefined)?.trim().toLowerCase() === 'core'
    ? 'core'
    : 'everflow';
}

/** Everflow's language for an account that never picked one. */
export const DALTON_DEFAULT_USER_LOCALE = 'zh-CN';

/**
 * The deployment's language for an account with no saved one: public-config
 * `default_user_locale` (a locale, or `''` to follow the browser / `locale`
 * cookie). Without it, the build's install keeps its previous default:
 * Everflow zh-CN, core follows the browser.
 */
export function resolveDefaultUserLocale(): string {
  if (config.default_user_locale !== undefined) return config.default_user_locale;
  return resolveDaltonProfile() === 'core' ? '' : DALTON_DEFAULT_USER_LOCALE;
}

/**
 * Whether an empty curated setup list leaves members with no setup models:
 * the server's `curated_empty_means_no_models`, else the build's install
 * (Everflow yes, core no).
 */
export function curatedEmptyMeansNoModels(): boolean {
  if (config.curated_empty_means_no_models !== undefined) return config.curated_empty_means_no_models;
  return resolveDaltonProfile() !== 'core';
}

/** Everflow's chat bot name, which differs from its brand. */
export const DALTON_EVERFLOW_BOT_NAME = 'Dalton';

/**
 * The chat bot's name from the server (`bot_name`), else the build's install
 * (Everflow "Dalton", core `''`). `''` follows the brand name.
 */
export function resolveBotName(): string {
  if (config.bot_name !== undefined) return config.bot_name;
  return resolveDaltonProfile() === 'core' ? '' : DALTON_EVERFLOW_BOT_NAME;
}

/** Whether the onboarding interview starts on its own; only when the server says so. */
export function isOnboardingAutoStart(): boolean {
  return config.onboarding_auto_start === true;
}

export function getPublicConfigLoadStatus(): PublicConfigLoadStatus {
  return loadStatus;
}

export function hasBuildTimeAuthMode(): boolean {
  const buildDaltonAuth = ((import.meta.env.VITE_DALTON_AUTH as string | undefined) ?? '').trim();
  return buildDaltonAuth.length > 0 || import.meta.env.VITE_HOST_MODE === 'platform';
}

export function shouldBlockBootOnPublicConfigFailure(): boolean {
  // Only a Dalton build depends on public-config; an upstream build without
  // the Dalton routes (404) boots as it always has.
  const daltonUi = ((import.meta.env.VITE_DALTON_UI as string | undefined) ?? '').trim().toLowerCase();
  if (!['true', '1', 'yes', 'on'].includes(daltonUi)) return false;
  if (hasBuildTimeAuthMode()) return false;
  return loadStatus === 'failed' || (loadStatus === 'loaded' && !config.auth_mode);
}

/**
 * Select the Supabase URL/publishable-key pair all-or-nothing: when runtime
 * public-config carries either field, use only the runtime pair instead of
 * mixing half a runtime pair with a build-time VITE_* fallback.
 */
export function readSupabaseCreds(): { url: string; key: string } {
  if (config.supabase_url || config.supabase_publishable_key) {
    return {
      url: (config.supabase_url ?? '').trim(),
      key: (config.supabase_publishable_key ?? '').trim(),
    };
  }
  return {
    url: ((import.meta.env.VITE_SUPABASE_URL as string | undefined) ?? '').trim(),
    key: ((import.meta.env.VITE_SUPABASE_PUBLISHABLE_KEY as string | undefined) ?? '').trim(),
  };
}

export function readCookieDomain(): string {
  if (config.cookie_domain) return config.cookie_domain;
  return ((import.meta.env.VITE_COOKIE_DOMAIN as string | undefined) ?? '').trim();
}

export function readContactEmails(): string[] {
  if (config.contact_emails && config.contact_emails.length > 0) {
    return [...config.contact_emails];
  }
  return ((import.meta.env.VITE_CONTACT_EMAILS as string | undefined) ?? '')
    .split(',')
    .map((email) => email.trim())
    .filter(Boolean);
}

export function readPrivacyUrl(): string | null {
  if (config.privacy_url) return config.privacy_url;
  return readSafePrivacyUrl(import.meta.env.VITE_PRIVACY_URL) ?? null;
}

export function renderPublicConfigBootError(
  rootEl: HTMLElement,
  onRetry: () => void = () => window.location.reload(),
): void {
  const zh = (typeof navigator !== 'undefined' ? navigator.language || '' : '').startsWith('zh');
  const container = document.createElement('div');
  container.setAttribute('role', 'alert');
  container.style.cssText =
    'display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px;'
    + 'height:100vh;height:100dvh;padding:0 24px;text-align:center;'
    + 'font:14px/1.5 system-ui,sans-serif;color:#8a8a8a';

  const message = document.createElement('p');
  message.style.margin = '0';
  message.textContent = zh ? '无法连接服务器' : 'Unable to connect to the server';

  const button = document.createElement('button');
  button.type = 'button';
  button.style.cssText =
    'font:inherit;padding:8px 16px;min-height:44px;border-radius:8px;'
    + 'border:1px solid currentColor;background:transparent;color:inherit;cursor:pointer';
  button.textContent = zh ? '重试' : 'Retry';
  button.addEventListener('click', onRetry);

  container.appendChild(message);
  container.appendChild(button);
  rootEl.replaceChildren(container);
  button.focus();
}

export function getRuntimeBrandName(): string | null {
  return runtimeBrandName;
}

export function setRuntimeBrandName(name: string): void {
  const trimmed = name.trim();
  if (!trimmed || trimmed === runtimeBrandName) return;
  runtimeBrandName = trimmed;
  emit();
}

export function syncDocumentTitle(name: string, force = false): void {
  const trimmed = name.trim();
  if (!trimmed || typeof document === 'undefined') return;
  if (force || !document.title || document.title === lastAppliedTitle) {
    document.title = trimmed;
  }
  lastAppliedTitle = trimmed;
}

function readStr(value: unknown): string | undefined {
  return typeof value === 'string' && value.trim() ? value.trim() : undefined;
}

function hasControlChar(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code < 32 || code === 127) return true;
  }
  return false;
}

function readSafeCookieDomain(value: unknown): string | undefined {
  const trimmed = readStr(value);
  if (!trimmed || hasControlChar(trimmed) || /[\s;,]/.test(trimmed)) return undefined;
  return trimmed;
}

function readSafePrivacyUrl(value: unknown): string | undefined {
  const trimmed = readStr(value);
  if (!trimmed || hasControlChar(trimmed)) return undefined;
  if (trimmed.startsWith('/')) {
    // "//host" and "/\\host" both leave the site in a browser.
    return trimmed[1] === '/' || trimmed[1] === '\\' ? undefined : trimmed;
  }
  try {
    const parsed = new URL(trimmed);
    if ((parsed.protocol === 'http:' || parsed.protocol === 'https:') && !parsed.username && !parsed.password) {
      return trimmed;
    }
  } catch {
    return undefined;
  }
  return undefined;
}

function parsePublicConfig(raw: unknown): DaltonPublicConfig {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {};
  const data = raw as Record<string, unknown>;
  const out: DaltonPublicConfig = {};

  const authMode = readStr(data.auth_mode)?.toLowerCase();
  if (authMode === 'oss' || authMode === 'supabase' || authMode === 'local') {
    out.auth_mode = authMode;
  }

  const profile = readStr(data.profile)?.toLowerCase();
  if (profile === 'core' || profile === 'everflow') {
    out.profile = profile;
  }

  const brandName = readStr(data.brand_name);
  if (brandName) out.brand_name = brandName;

  const brandMark = readStr(data.brand_mark)?.toLowerCase();
  if (brandMark === 'langalpha' || brandMark === 'everflow') {
    out.brand_mark = brandMark;
  }

  if (typeof data.bot_name === 'string') out.bot_name = data.bot_name.trim();

  const inviteDomain = readStr(data.invite_email_domain)?.toLowerCase().replace(/^@+/, '');
  if (inviteDomain) out.invite_email_domain = inviteDomain;

  if (typeof data.default_user_locale === 'string') {
    out.default_user_locale = data.default_user_locale.trim();
  }

  if (typeof data.onboarding_auto_start === 'boolean') {
    out.onboarding_auto_start = data.onboarding_auto_start;
  }

  if (typeof data.curated_empty_means_no_models === 'boolean') {
    out.curated_empty_means_no_models = data.curated_empty_means_no_models;
  }

  const supabaseUrl = readStr(data.supabase_url)?.replace(/\/+$/, '');
  if (supabaseUrl) out.supabase_url = supabaseUrl;

  const supabaseKey = readStr(data.supabase_publishable_key);
  if (supabaseKey) out.supabase_publishable_key = supabaseKey;

  const authUserId = readStr(data.auth_user_id);
  if (authUserId) out.auth_user_id = authUserId;

  const cookieDomain = readSafeCookieDomain(data.cookie_domain);
  if (cookieDomain) out.cookie_domain = cookieDomain;

  if (Array.isArray(data.contact_emails)) {
    const emails = data.contact_emails
      .map((entry) => readStr(entry))
      .filter((entry): entry is string => typeof entry === 'string' && !hasControlChar(entry));
    if (emails.length > 0) out.contact_emails = emails;
  }

  const privacyUrl = readSafePrivacyUrl(data.privacy_url);
  if (privacyUrl) out.privacy_url = privacyUrl;

  return out;
}

export function applyDaltonPublicConfig(raw: unknown): Readonly<DaltonPublicConfig> {
  config = parsePublicConfig(raw);
  emit();
  return config;
}

export function resetDaltonPublicConfig(): void {
  config = {};
  loadStatus = 'idle';
  runtimeBrandName = null;
  lastAppliedTitle = '';
  emit();
}

export async function loadDaltonPublicConfig(
  timeoutMs = PUBLIC_CONFIG_TIMEOUT_MS,
): Promise<Readonly<DaltonPublicConfig>> {
  if (typeof fetch !== 'function') return config;
  const base = ((import.meta.env.VITE_API_BASE_URL as string | undefined) ?? '').replace(/\/+$/, '');
  const controller = typeof AbortController === 'function' ? new AbortController() : undefined;
  const timer = controller ? setTimeout(() => controller.abort(), timeoutMs) : undefined;
  try {
    const res = await fetch(`${base}/api/v1/dalton/public-config`, {
      cache: 'no-store',
      signal: controller?.signal,
    });
    if (!res.ok) {
      loadStatus = 'failed';
      return config;
    }
    const data: unknown = await res.json();
    if (!data || typeof data !== 'object' || Array.isArray(data)) {
      loadStatus = 'failed';
      return config;
    }
    loadStatus = 'loaded';
    return applyDaltonPublicConfig(data);
  } catch {
    loadStatus = 'failed';
    return config;
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}
