import { detectLocale, isSupported, type Locale } from '../locale';
import { DALTON_DEFAULT_USER_LOCALE, resolveDefaultUserLocale } from '../../config/publicConfig';

/**
 * Everflow's default for an account that never picked a language; keep in step
 * with `DEFAULT_USER_LOCALE` in `src/dalton/user_locale.py`.
 */
export { DALTON_DEFAULT_USER_LOCALE };

/**
 * The deployment's language for an account with no saved one: a locale, or
 * `''` to follow the browser / `locale` cookie (resolved in the config layer).
 */
export function deploymentDefaultUserLocale(): string {
  return resolveDefaultUserLocale();
}

/**
 * The language a signed-in user's UI should be in:
 * - Their saved `users.locale` when it names a catalog we ship (the account
 *   value outranks the browser's `locale` cookie so the choice follows the
 *   user across browsers and devices).
 * - Otherwise the deployment default (`deploymentDefaultUserLocale()`).
 * - When that is `''`, the browser / `locale` cookie language via `detectLocale()`.
 */
export function daltonUserLocale(
  stored: string | null | undefined,
  fallback: string = deploymentDefaultUserLocale(),
): Locale {
  if (isSupported(stored)) return stored;
  if (isSupported(fallback)) return fallback;
  return detectLocale();
}
