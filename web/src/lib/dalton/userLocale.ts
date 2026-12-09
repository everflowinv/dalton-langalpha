import { detectLocale, isSupported, type Locale } from '../locale';
import { getDaltonProfile, type DaltonProfile } from '../../config/brand';

/**
 * Default language for a signed-in user who has never picked one
 * (`users.locale` is NULL) in the `everflow` deployment profile.
 * In the `core` profile, an unset account follows the `locale` cookie and
 * browser language (`detectLocale()`). The server mirrors this split in
 * `src/dalton/user_locale.py`; keep `DALTON_DEFAULT_USER_LOCALE` in step
 * with `DEFAULT_USER_LOCALE`.
 */
export const DALTON_DEFAULT_USER_LOCALE: Locale = 'zh-CN';

/**
 * The language a signed-in user's UI should be in:
 * - Their saved `users.locale` when it names a catalog we ship (the account
 *   value outranks the browser's `locale` cookie so the choice follows the
 *   user across browsers and devices).
 * - Otherwise, in the `everflow` profile, `DALTON_DEFAULT_USER_LOCALE` (`zh-CN`).
 * - Otherwise, in the `core` profile, the browser / `locale` cookie language
 *   via `detectLocale()`.
 */
export function daltonUserLocale(
  stored: string | null | undefined,
  profile: DaltonProfile = getDaltonProfile(),
): Locale {
  if (isSupported(stored)) return stored;
  if (profile === 'core') return detectLocale();
  return DALTON_DEFAULT_USER_LOCALE;
}
