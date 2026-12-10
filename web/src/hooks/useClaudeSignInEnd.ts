import type { SignInLifecycle } from '@/api/oauth';
// DALTON-HOOK(standalone-core): query Claude OAuth status only once native_oauth_sync is known on
import { useCapabilities } from '@/hooks/useCapabilities';
import { useOAuthStatus } from '@/hooks/useConfiguredProviders';
import { useLocale } from '@/hooks/useLocale';
import { formatCalendarDay } from '@/lib/format';

/**
 * When the Claude sign-in the user is signed in with stops working here: the
 * day the deployment set (`endsOn`) and that day as the user's locale
 * writes it. Null where the user is not signed in with it or the deployment
 * set no day.
 */
export function useClaudeSignInEnd(): { endsOn: string; date: string } | null {
  // DALTON-HOOK(standalone-core): no end-day notice until native_oauth_sync is known on
  const { capabilityState } = useCapabilities();
  const { data } = useOAuthStatus('claude-oauth', {
    enabled: capabilityState('native_oauth_sync') === 'on',
  });
  const locale = useLocale();
  const endsOn = data?.connected ? data.ends_on : null;
  return endsOn ? { endsOn, date: formatCalendarDay(endsOn, locale) } : null;
}

/** Where the Claude sign-in stands here, whether or not the user is signed in
 *  with it: once the deployment set an end day, every place that shows it
 *  marks it legacy. */
export function useClaudeSignInLifecycle(): SignInLifecycle {
  // DALTON-HOOK(standalone-core): read as `active` until native_oauth_sync is known on
  const { capabilityState } = useCapabilities();
  return (
    useOAuthStatus('claude-oauth', {
      enabled: capabilityState('native_oauth_sync') === 'on',
    }).data?.lifecycle ?? 'active'
  );
}
