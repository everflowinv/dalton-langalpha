import { isPlatformMode } from '@/config/hostMode';
import { isDesktopShell } from '@/lib/desktop';
<<<<<<< HEAD
// DALTON-HOOK(onboarding-tasks): Dalton build check
import { isDaltonBuild } from '@/config/brand';
import { PAGE_INTROS } from './pageIntros';
import { GETTING_STARTED_TASKS } from './gettingStarted';
=======
import { perOffered } from '@/packs/offered';
import { PAGE_INTROS, introsFor } from './pageIntros';
import { GETTING_STARTED_TASKS, tasksFor } from './gettingStarted';
>>>>>>> upstream/main
import type { GettingStartedTaskDef, PageIntroDef } from './types';

export { ANNOUNCEMENTS, announcementsFor } from './announcements';
export { PAGE_INTROS, GETTING_STARTED_TASKS, introsFor, tasksFor };
export * from './types';

/**
 * Tasks offered in this deployment and this app: channel integrations are
 * platform-hosted, the desktop app is offered in a browser, and remote control
 * in the app (whether this Mac can be a computer is the provider's to read).
 */
export const deployedTasksFor = perOffered((offered): GettingStartedTaskDef[] => tasksFor(offered).filter(
  (t) =>
    // DALTON-HOOK(onboarding-tasks): Dalton does not ship the desktop app or
    // Remote control for this Mac, so both are hidden; progress follows DEPLOYED_TASKS.
    t.id !== 'desktopApp' &&
    (!isDaltonBuild || t.id !== 'remoteControl') &&
    // DALTON-HOOK(help): omit tasks whose target URL is null in this build
    t.to !== null &&
    (!t.platformOnly || isPlatformMode) &&
    (t.offeredOn !== 'browser' || !isDesktopShell()) &&
    (t.offeredOn !== 'thisMac' || isDesktopShell())
));

/** `deployedTasksFor` with the build's packs. */
export const DEPLOYED_TASKS: GettingStartedTaskDef[] = deployedTasksFor();

/** Intros as this deployment shows them: platform-only steps drop off a
 *  self-hosted build. A first step cannot be platform-only, so none empties. */
export const deployedIntrosFor = perOffered((offered): PageIntroDef[] => introsFor(offered).map(
  ({ steps: [first, ...rest], ...intro }) => ({
    ...intro,
    // DALTON-HOOK(onboarding-tasks): drop platform-only and Dalton-hidden intro steps
    steps: [first, ...rest.filter((s) => (!s.platformOnly || isPlatformMode) && (!s.hideInDalton || !isDaltonBuild))],
  })
));

/** `deployedIntrosFor` with the build's packs. */
export const DEPLOYED_INTROS: PageIntroDef[] = deployedIntrosFor();
