// DALTON-HOOK(i18n): useContext reads optional QueryClient to invalidate /users/me after core first-login locale save
import { useContext, useEffect, useRef } from 'react';
import { QueryClientContext } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { useUser } from './useUser';
import { isSupported, setLocaleCookie, switchLocale } from '../lib/locale';
// DALTON-HOOK(i18n): account users.locale outranks the browser cookie; unset fallback follows deployment profile
import { updateCurrentUser } from '@/api/user';
import { authSessionCheck } from '@/lib/authResets';
import { queryKeys } from '@/lib/queryKeys';
import { getDaltonProfile } from '../config/brand';
import { daltonUserLocale } from '../lib/dalton/userLocale';

/**
 * Apply the user's DB locale once /users/me is in. Dalton: the account value
 * wins over the `locale` cookie, so the language follows the user across
 * browsers/devices. When no value is saved, the `everflow` profile defaults to
 * zh-CN while the `core` profile follows the browser / `locale` cookie
 * (`daltonUserLocale`) and persists that detected language once to the account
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
  // DALTON-HOOK(i18n): latch per user id (an account switch re-syncs), apply profile-aware fallback when users.locale is NULL
  const synced = useRef<string | null>(null);
  const userId = user ? (user.user_id ?? '') : null;
  const storedLocale = user?.locale;

  useEffect(() => {
    if (!user || synced.current === userId) return;
    synced.current = userId; // latch even if no-op, so a later refetch can't trigger sync
    const profile = getDaltonProfile();
    const target = daltonUserLocale(storedLocale, profile);
    if (i18n.language !== target) void switchLocale(i18n, target);
    // DALTON-HOOK(i18n): in core profile with empty users.locale, persist the detected UI locale once so UI and agent stay in sync
    if (profile === 'core' && !storedLocale?.trim()) {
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
    if (isSupported(storedLocale) || profile !== 'core') {
      setLocaleCookie(target);
    }
  }, [user, userId, storedLocale, i18n, queryClient]);
}
