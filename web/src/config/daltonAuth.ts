import { getDaltonPublicConfig, readSupabaseCreds, subscribePublicConfig } from './publicConfig';

export type DaltonAuthMode = 'oss' | 'supabase' | 'local';

function hasRuntimeAuthEnv(): boolean {
  const { url, key } = readSupabaseCreds();
  return Boolean(url && key);
}

export function getDaltonAuthMode(): DaltonAuthMode {
  const runtime = getDaltonPublicConfig().auth_mode;
  if (runtime) return runtime;
  return import.meta.env.VITE_DALTON_AUTH === 'supabase'
    ? 'supabase'
    : import.meta.env.VITE_DALTON_AUTH === 'local'
      ? 'local'
      : 'oss';
}

export function getIsDaltonSupabaseAuth(): boolean {
  return getDaltonAuthMode() === 'supabase' && hasRuntimeAuthEnv();
}

export function getIsDaltonLocalAuth(): boolean {
  return getDaltonAuthMode() === 'local';
}

export function getIsDaltonAuth(): boolean {
  return getIsDaltonSupabaseAuth() || getIsDaltonLocalAuth();
}

export let DALTON_AUTH_MODE: DaltonAuthMode = getDaltonAuthMode();

/**
 * Dalton Supabase login switch for OSS deployments (`VITE_HOST_MODE=oss`).
 * Requires `auth_mode=supabase` alongside `SUPABASE_URL` and
 * `SUPABASE_PUBLISHABLE_KEY`.
 */
export let isDaltonSupabaseAuth: boolean = getIsDaltonSupabaseAuth();

/**
 * Standalone core local account login switch (`auth_mode=local`).
 * Uses backend `/api/v1/dalton/auth/local/*` and `/api/v1/dalton/bootstrap/*`.
 */
export let isDaltonLocalAuth: boolean = getIsDaltonLocalAuth();

/**
 * True whenever Dalton multi-user auth (Supabase or local accounts) is active.
 */
export let isDaltonAuth: boolean = getIsDaltonAuth();

export const DEFAULT_DALTON_INVITE_EMAIL_DOMAIN = 'team.dalton.local';

export function getDaltonInviteEmailDomain(override?: string): string {
  const raw = (
    override ??
    getDaltonPublicConfig().invite_email_domain ??
    import.meta.env.VITE_DALTON_INVITE_EMAIL_DOMAIN ??
    ''
  )
    .trim()
    .toLowerCase()
    .replace(/^@+/, '');
  return raw || DEFAULT_DALTON_INVITE_EMAIL_DOMAIN;
}

export let DALTON_INVITE_EMAIL_DOMAIN: string = getDaltonInviteEmailDomain();

subscribePublicConfig(() => {
  DALTON_AUTH_MODE = getDaltonAuthMode();
  isDaltonSupabaseAuth = getIsDaltonSupabaseAuth();
  isDaltonLocalAuth = getIsDaltonLocalAuth();
  isDaltonAuth = getIsDaltonAuth();
  DALTON_INVITE_EMAIL_DOMAIN = getDaltonInviteEmailDomain();
});

/**
 * Resolve a login input ("email or username") into an email address for Supabase login.
 * If the trimmed identifier contains no `@`, appends `@{DALTON_INVITE_EMAIL_DOMAIN}`.
 */
export function resolveDaltonLoginEmail(identifier: string, domainOverride?: string): string {
  const trimmed = identifier.trim();
  if (!trimmed || trimmed.includes('@')) {
    return trimmed;
  }
  return `${trimmed.toLowerCase()}@${getDaltonInviteEmailDomain(domainOverride)}`;
}

