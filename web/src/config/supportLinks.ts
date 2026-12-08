/**
 * Where a build sends a user who needs more than the app gives them: the plan
 * page of the account portal, the first support address, and the privacy
 * policy. All are deployment configuration, so each is null when the build
 * sets none, and the plan page only exists in platform mode.
 */
import { isDaltonBuild } from './brand'; // DALTON-HOOK(help)
import { isPlatformMode } from './hostMode';
// DALTON-HOOK(deployment-credentials): read contact_emails and privacy_url from runtime public-config with build-time fallback
import { readContactEmails, readPrivacyUrl, subscribePublicConfig } from './publicConfig';

/**
 * The account portal's base, from `VITE_PLATFORM_URL`: a path on this origin or
 * an absolute URL, with no trailing slash. Null outside platform mode, where the
 * portal does not exist even if the variable is set.
 */
export const PLATFORM_URL: string | null = isPlatformMode
  ? import.meta.env.VITE_PLATFORM_URL || '/account'
  : null;

/** A page of the account portal, by its path (`plans`, `integrations`); null
 *  where there is no portal. */
export function consoleUrl(path: string): string | null {
  return PLATFORM_URL && `${PLATFORM_URL}/${path}`;
}

export const PLAN_URL: string | null = consoleUrl('plans');

export const INTEGRATIONS_URL: string | null = consoleUrl('integrations');

/** The hosted onboarding questions; null where this app asks them. */
export const ONBOARDING_USE_URL: string | null = consoleUrl('onboarding/use');

// DALTON-HOOK(deployment-credentials): read contact_emails and privacy_url per call with live bindings for existing imports
export function getContactEmails(): string[] {
  return readContactEmails();
}

<<<<<<< HEAD
export function getSupportEmail(): string | null {
  return readContactEmails()[0] ?? null;
}

export function getPrivacyUrl(): string | null {
  return readPrivacyUrl();
}

export let SUPPORT_EMAIL: string | null = getSupportEmail();

// DALTON-HOOK(help): Dalton builds omit the desktop download and point docs to self-hosted /help
/** Where to get the desktop app. Null in Dalton builds where no desktop client is offered. */
export const DESKTOP_DOWNLOAD_URL: string | null = isDaltonBuild ? null : 'https://langalpha.ai/download';

/** The documentation site: getting started, self-hosting, the CLI and the concepts behind the app. */
export const DOCS_URL: string = isDaltonBuild ? '/help' : 'https://docs.langalpha.ai';

/** The docs page that weighs the hosted platform against a self-hosted install. */
// DALTON-HOOK(brand-name): upstream's own docs page; Dalton's /help has no such page and the
// Setup step that links it hides that pitch in Dalton builds, so the link never points at /help.
export const HOSTED_OR_SELF_HOSTED_URL = 'https://docs.langalpha.ai/get-started/hosted-or-self-hosted/';
=======
/**
 * A product page from its variable: the product's default where the build
 * sets none, and none where the variable is set and empty, which is how a
 * product without that page says so (`scripts/product-env.mjs`).
 */
function productPage(value: string | undefined, fallback: string): string | null {
  return value === undefined ? fallback : value.trim() || null;
}

/** Where to get the desktop app, from `VITE_DOWNLOAD_URL`, or null for a product with no download page. The page
 *  offers both editions, the hosted one and the one that connects to a self-hosted server, so one link serves
 *  every build. */
export const DESKTOP_DOWNLOAD_URL: string | null = productPage(import.meta.env.VITE_DOWNLOAD_URL, 'https://langalpha.ai/download');

/** The documentation site, from `VITE_DOCS_URL`, or null for a product with none: getting started,
 *  self-hosting, the CLI and the concepts behind the app. The app links pages under it by their paths there
 *  (`/changelog/`). */
export const DOCS_URL: string | null = productPage(import.meta.env.VITE_DOCS_URL, 'https://docs.langalpha.ai');

/** The docs page that weighs the hosted platform against a self-hosted install. */
export const HOSTED_OR_SELF_HOSTED_URL: string | null = DOCS_URL && `${DOCS_URL}/get-started/hosted-or-self-hosted/`;
>>>>>>> upstream/main

/** The portal's support page, where the contact channels live behind sign-in. Null unless the build sets
 *  `VITE_SUPPORT_CONTACT_ENABLED=true` in platform mode, so the Help menu offers it only where a channel is open. */
export const SUPPORT_URL: string | null =
  import.meta.env.VITE_SUPPORT_CONTACT_ENABLED === 'true' ? consoleUrl('support/contact') : null;

// DALTON-HOOK(deployment-credentials): live binding refreshed on public-config load
export let PRIVACY_URL: string | null = getPrivacyUrl();

subscribePublicConfig(() => {
  SUPPORT_EMAIL = getSupportEmail();
  PRIVACY_URL = getPrivacyUrl();
});
