// DALTON-HOOK(deployment-credentials): read runtime public-config with build-time VITE_* fallback
import { getDaltonPublicConfig, readSupabaseCreds, subscribePublicConfig } from './publicConfig';

export function getLocalUserId(): string {
  return (
    getDaltonPublicConfig().auth_user_id ||
    ((import.meta.env.VITE_AUTH_USER_ID as string | undefined) ?? '').trim() ||
    'local-dev-user'
  );
}

export function getHasAuthEnv(): boolean {
  const { url, key } = readSupabaseCreds();
  return Boolean(url && key);
}

/**
 * The user the app presents when it runs without an auth client: OSS mode, or a
 * platform build missing its Supabase env. `VITE_AUTH_USER_ID` overrides it.
 */
export let LOCAL_USER_ID: string = getLocalUserId();

/**
 * Whether the build carries the env `lib/supabase` builds its auth client from.
 * Read off the env rather than the client, so asking does not load the SDK.
 */
export let hasAuthEnv: boolean = getHasAuthEnv();

// DALTON-HOOK(deployment-credentials): refresh live bindings after loadDaltonPublicConfig()
subscribePublicConfig(() => {
  LOCAL_USER_ID = getLocalUserId();
  hasAuthEnv = getHasAuthEnv();
});
