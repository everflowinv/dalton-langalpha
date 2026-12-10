// DALTON-HOOK(i18n): useContext reads optional QueryClient to invalidate /users/me after core first-login locale save
import { useContext, useEffect, useRef } from 'react';
import { QueryClientContext } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { useUser } from './useUser';
import { isSupported, setLocaleCookie, switchLocale } from '../lib/locale';
// DALTON-HOOK(i18n): account users.locale outranks the browser cookie; unset fallback follows the deployment default
import { updateCurrentUser } from '@/api/user';
import { authSessionCheck } from '@/lib/authResets';
import { queryKeys } from '@/lib/queryKeys';
import { daltonUserLocale, deploymentDefaultUserLocale } from '../lib/dalton/userLocale';

/**
 * Apply the user's DB locale once /users/me is in. Dalton: the account value
 * wins over the `locale` cookie, so the language follows the user across
 * browsers/devices. When no value is saved, the deployment default from
 * public-config applies; where that default is to follow the browser / `locale`
 * cookie (`daltonUserLocale`), the detected language is persisted once to the account
 * so the UI and agent read the same `users.locale`. Latched per user so a later
 * /users/me refetch can't clobber a value the user just picked. Writing the
 * cookie lets the next cold load on this browser paint in that language from
 * the first frame.
 */
export function useSyncUserLocale() {
  const { user } = useUser();
  const { i18n } = useTranslation();
  // DALTON-HOOK(i18n): optional QueryClient so isolated hook tests without a provider stay self-contained
  const queryClient = useContext(QueryClientContext);
  // DALTON-HOOK(i18n): latch per user id (an account switch re-syncs), apply the deployment's fallback when users.locale is NULL
  const synced = useRef<string | null>(null);
  const userId = user ? (user.user_id ?? '') : null;
  const storedLocale = user?.locale;

  useEffect(() => {
    if (!user || synced.current === userId) return;
    synced.current = userId; // latch even if no-op, so a later refetch can't trigger sync
    const fallback = deploymentDefaultUserLocale();
    const followsBrowser = fallback === '';
    const target = daltonUserLocale(storedLocale, fallback);
    if (i18n.language !== target) void switchLocale(i18n, target);
    // DALTON-HOOK(i18n): when the deployment follows the browser and users.locale is empty, persist the detected UI locale once so UI and agent stay in sync
    if (followsBrowser && !storedLocale?.trim()) {
      const sameSession = authSessionCheck();
      void updateCurrentUser({ locale: target })
        .then(() => {
          if (!sameSession()) return;
          // No cookie write here: a language picked in Settings meanwhile owns the cookie.
          void queryClient?.invalidateQueries({ queryKey: queryKeys.user.me() });
        })
        .catch((err) => {
          console.warn('[useSyncUserLocale] failed to persist initial user locale:', err);
        });
      return;
    }
    if (isSupported(storedLocale) || !followsBrowser) {
      setLocaleCookie(target);
    }
  }, [user, userId, storedLocale, i18n, queryClient]);
}
