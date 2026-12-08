<<<<<<< HEAD
import { lazy, Suspense, useEffect, useRef } from 'react';
import { Navigate, useLocation, useNavigate, useSearchParams } from 'react-router';
=======
import { lazy, Suspense, useEffect, useRef, type ComponentType } from 'react';
import { Navigate, useLocation, useSearchParams } from 'react-router';
>>>>>>> upstream/main
import { useScrollMemory } from '@/lib/scrollMemory';
import { useUser } from '@/hooks/useUser';
import { useServerPacks } from '@/hooks/useServerPacks';
import { usePreferences } from '@/hooks/usePreferences';
import { useTranslation } from 'react-i18next';
<<<<<<< HEAD
import { BRAND_NAME } from '@/config/brand'; // DALTON-HOOK(brand-name)
import { isDaltonAuth } from '@/config/daltonAuth'; // DALTON-HOOK(settings-reorg)
=======
import settingsParts from 'virtual:packs/settings';
>>>>>>> upstream/main
import { SwapCell } from '@/components/ui/crossfade';
import { SkeletonBar } from '@/components/ui/skeleton';
import { AccountPanel } from './panels/AccountPanel';
import { GeneralPanel } from './panels/GeneralPanel';
import { ChatPanel } from './panels/ChatPanel';
import { ComputersPanel } from './panels/ComputersPanel';
import { ModelsPanel } from './panels/ModelsPanel';
<<<<<<< HEAD
=======
import { ExperimentsPanel } from './panels/ExperimentsPanel';
import { PlanPanel } from './panels/PlanPanel';
>>>>>>> upstream/main
import { IntegrationsPanel } from './panels/IntegrationsPanel';
// DALTON-HOOK(settings-reorg): consolidated Dalton settings panels & permission guards
import { DaltonBudgetPanel } from './panels/dalton/DaltonBudgetPanel';
import { DaltonCoveragePanel } from './panels/dalton/DaltonCoveragePanel';
import { DaltonTeamModelsPanel } from './panels/dalton/DaltonTeamModelsPanel';
import { DaltonTeamMembersPanel } from './panels/dalton/DaltonTeamMembersPanel';
import { DaltonTeamOpsPanel } from './panels/dalton/DaltonTeamOpsPanel';
import { DaltonInlineNotice } from '@/components/dalton/primitives';
import { SettingsRail, useDaltonSettingsVisibility } from './components/SettingsRail';
import { usePortalHost, type PortalStatus } from '@/components/AccountPortal/PortalHost';
import { ExternalRedirect } from '@/components/ExternalRedirect';
import { PORTAL_TAB, portalSettingsPath, portalUrl } from '@/components/AccountPortal/portalPaths';
import { cn } from '@/lib/utils';
import ComputersDialogHost from '@/pages/ChatAgent/components/ComputersDialogHost';
import { closeComputerSpec, closeComputersPanel, useCloseComputersOnLeave } from '@/pages/ChatAgent/hooks/computerPanelStore';
<<<<<<< HEAD
import {
  portalPageFor,
  readSettingsView,
  resolveRequestedSection,
  resolveScrollAnchor,
  sectionDescKey, // DALTON-HOOK(standalone-core)
  SECTIONS,
  tierSatisfies,
  type Section,
  type SectionMeta,
} from './sections';
=======
import { KeyOwners } from '@/packs/merge';
import { BASE_OWNER, PackClash } from '@/packs/types';
import { isBaseSection, PACK_SECTION_OWNERS, portalPageFor, readSettingsView, SECTIONS, type Section } from './sections';
>>>>>>> upstream/main
import { arrivesAway, noteFramed } from './arrivedAway';
import '@/styles/pageRail.css';
import './Settings.css';

// A self-hosted server's own settings, which a hosted build never opens.
const ServerPanel = lazy(() => import('./panels/ServerPanel'));
// DALTON-HOOK(deployment-credentials): lazy-load deployment credentials panel to protect first-load bundle budget
const DaltonDeploymentCredentialsPanel = lazy(() => import('./panels/dalton/DaltonDeploymentCredentialsPanel'));
// DALTON-HOOK(research-source-access): lazy-load admin data source access panel
const DaltonDataSourceAccessPanel = lazy(() => import('./panels/dalton/DaltonDataSourceAccessPanel'));

/**
 * The panel of each section a pack adds. A pack draws exactly the sections its
 * own `settingsMeta` adds, so a section is never listed without a body nor a
 * body left with no way to it.
 */
function packPanels(): ReadonlyMap<string, { Panel: ComponentType }> {
  const owners = new KeyOwners('settings panels');
  const panels = new Map<string, { Panel: ComponentType }>();
  for (const id of Object.keys(SECTIONS)) if (isBaseSection(id)) owners.claim(id, BASE_OWNER);
  for (const { pack, part } of settingsParts) {
    for (const [id, Panel] of Object.entries(part.panels)) {
      owners.claim(id, pack);
      const adds = PACK_SECTION_OWNERS.get(id);
      if (adds !== pack) {
        throw new PackClash(`settings panels: ${pack} draws "${id}", which ${adds ? `${adds} adds` : 'no section of its own names'}`);
      }
      panels.set(id, { Panel });
    }
  }
  for (const [id, pack] of PACK_SECTION_OWNERS) {
    if (!panels.has(id)) throw new PackClash(`settings panels: ${pack} adds the section "${id}" and draws no panel for it`);
  }
  return panels;
}

const PACK_PANELS = packPanels();

/** A section's rows while the account is read on a cold load: a name and a
 *  line under it on the left, the control on the right, as the rows lay theirs
 *  out. */
function SettingsSkeleton() {
  const { t } = useTranslation();
  return (
    <div className="settings-card" aria-busy="true">
      <span className="sr-only">{t('common.loading')}</span>
      {[30, 22, 36, 26].map((width) => (
        <div key={width} className="settings-row" aria-hidden="true">
          <div className="settings-row-text">
            <div className="text-[0.8125rem]"><SkeletonBar style={{ width: `${width}%` }} /></div>
            <div className="mt-1 text-xs"><SkeletonBar style={{ width: `${width + 25}%` }} /></div>
          </div>
          <SkeletonBar className="h-7 w-28 rounded-md" />
        </div>
      ))}
    </div>
  );
}

// DALTON-HOOK(settings-reorg): render consolidated Personal + Team Management panels
function SectionBody({ section }: { section: Section }) {
  if (!isBaseSection(section)) {
    const pack = PACK_PANELS.get(section);
    return pack ? <pack.Panel /> : null;
  }
  switch (section) {
    case 'account': return <AccountPanel />;
<<<<<<< HEAD
    case 'preferences': return <InvestingProfilePanel />;
=======
    case 'plan': return <PlanPanel />;
>>>>>>> upstream/main
    case 'general': return <GeneralPanel />;
    case 'chat': return <ChatPanel />;
    case 'computers': return <ComputersPanel />;
    case 'model': return <ModelsPanel />;
    case 'budget': return <DaltonBudgetPanel />;
    case 'server': return <Suspense fallback={<SettingsSkeleton />}><ServerPanel /></Suspense>;
    case 'integrations': return <IntegrationsPanel />;
<<<<<<< HEAD
    case 'coverage': return <DaltonCoveragePanel />;
    case 'teamModels': return <DaltonTeamModelsPanel />;
    case 'teamMembers': return <DaltonTeamMembersPanel />;
    case 'teamChannels': return <DaltonTeamOpsPanel />;
    // DALTON-HOOK(research-source-access): render lazy admin data source access panel
    case 'dataSourceAccess': return <Suspense fallback={<SettingsSkeleton />}><DaltonDataSourceAccessPanel /></Suspense>;
    // DALTON-HOOK(deployment-credentials): render lazy deployment credentials panel
    case 'deploymentCredentials': return <Suspense fallback={<SettingsSkeleton />}><DaltonDeploymentCredentialsPanel /></Suspense>;
    // DALTON-HOOK(hide-trading): Dalton hides live brokerage trading section
    case 'trading': return <AccountPanel />;
    // DALTON-HOOK(hide-experiments): Dalton hides experimental labs section
    case 'experiments': return <AccountPanel />;
=======
    case 'experiments': return <ExperimentsPanel />;
>>>>>>> upstream/main
  }
}

/**
 * Where the account portal's frame is laid (components/AccountPortal/PortalHost),
 * and what shows until the portal is ready: a section's head and rows, so a
 * cold start reads as the section loading rather than an empty page.
 */
function PortalSlot({ status, setSlot, page }: { status: PortalStatus; setSlot: (el: HTMLElement | null) => void; page: string }) {
  const { t } = useTranslation();
  return (
    <div ref={setSlot} className="settings-portal-slot">
      {/* A column like a native section's, never seen: the portal's page is
          laid out in its padding, so the two line up to the pixel. */}
      <div data-portal-probe className="settings-column settings-portal-probe" aria-hidden="true" />
      {status === 'stuck' ? (
        <div className="settings-portal-status">
          <p>{t('settings:portal.unavailable')}</p>
          <a href={portalUrl(page)} target="_blank" rel="noopener noreferrer">{t('settings:portal.openInNewTab')}</a>
        </div>
      ) : status !== 'ready' && (
        <div className="settings-column" aria-busy="true">
          <header className="settings-head" aria-hidden="true">
            <div className="page-head-title"><SkeletonBar style={{ width: '28%' }} /></div>
            <div className="settings-head-def mt-2"><SkeletonBar style={{ width: '52%' }} /></div>
          </header>
          <SettingsSkeleton />
        </div>
      )}
    </div>
  );
}

/**
 * A rail of sections beside one content column, as Plugins lays out. The URL
 * is the whole state: `?tab=` the section, and a hash the setting the search
 * jumped to, which is brought into view and marked for a moment.
 */
function Settings() {
  useCloseComputersOnLeave('settings');
  const [searchParams] = useSearchParams();
  const location = useLocation();
  const navigate = useNavigate();
  const { hash } = location;
  const locationState = location.state as { focusSetting?: boolean; deniedMessage?: string } | null;
  const focusSetting = locationState?.focusSetting === true;
  const deniedMessage = locationState?.deniedMessage;
  const { isLoading: isUserLoading } = useUser();
  const { isLoading: isPrefsLoading } = usePreferences();
  // DALTON-HOOK(settings-reorg): force-revalidate caller identity whenever opening a Team Management section
  const requestedSection = resolveRequestedSection(searchParams, hash);
  const requestedMeta: SectionMeta | undefined = requestedSection ? SECTIONS[requestedSection] : undefined;
  const isTeamManagementSection = Boolean(requestedMeta?.minTier);
  const daltonVisibility = useDaltonSettingsVisibility({
    revalidateOnOpen: true,
    open: isTeamManagementSection,
  });
  const { t } = useTranslation();
  const portal = usePortalHost();
<<<<<<< HEAD
  const view = readSettingsView(searchParams, hash, portal !== null, daltonVisibility);
=======
  // A section of a pack the server does not run opens the default one, as an unknown `?tab=` does.
  const view = readSettingsView(searchParams, hash, portal !== null, useServerPacks());
>>>>>>> upstream/main
  // Arriving on a portal page where its pages do not open here goes to the
  // portal itself. A window narrowed past the phone width on one keeps the
  // app, on Settings' own first section, rather than unloading it.
  const arrivedAway = arrivesAway(view, location.key);
  useEffect(() => {
    if (view.kind === 'portal') noteFramed(location.key);
  }, [view.kind, location.key]);
  const section = view.kind === 'section' ? view.section : null;

  // DALTON-HOOK(settings-reorg): hold skeleton while tier/coverage permission resolves; redirect unauthorized direct visits cleanly using unified visibility
  // DALTON-HOOK(standalone-core): hold lightweight skeleton only during Core build initial capability fetch
  // DALTON-HOOK(deployment-credentials): allow single-user OSS mode to open static guidance page without redirect
  const allowOssDeploymentCredentials = requestedSection === 'deploymentCredentials' && daltonVisibility.isSingleUserOss === true;
  const awaitingTier = Boolean(view.kind === 'section' && requestedMeta?.minTier && !allowOssDeploymentCredentials && daltonVisibility.callerTierPending);
  const awaitingCoverage = Boolean(view.kind === 'section' && requestedMeta?.coverageUnitsOnly && daltonVisibility.coverageUnitsPending);
  const awaitingCapabilities = Boolean(view.kind === 'section' && daltonVisibility.capabilitiesLoading);
  const unauthorizedDaltonAuth = Boolean(view.kind === 'section' && requestedMeta?.daltonAuthOnly && !isDaltonAuth);
  const unauthorizedTier = Boolean(
    view.kind === 'section' &&
    requestedMeta?.minTier &&
    !allowOssDeploymentCredentials &&
    !daltonVisibility.callerTierPending &&
    !tierSatisfies(daltonVisibility.callerTier, requestedMeta.minTier),
  );
  const disabledCoverage = Boolean(
    view.kind === 'section' &&
    requestedMeta?.coverageUnitsOnly &&
    !daltonVisibility.coverageUnitsPending &&
    daltonVisibility.coverageUnitsEnabled !== true,
  );
  const accessDenied = unauthorizedTier || unauthorizedDaltonAuth;

  const displaySection =
    section !== null && (awaitingTier || awaitingCoverage) && requestedSection
      ? requestedSection
      : section;
  // A section the portal's own pages have replaced (a bookmarked `?tab=plan`)
  // opens the page that replaced it.
  const replacedBy = displaySection && portal?.nav ? portalPageFor(displaySection) : undefined;
  // Settings lists the portal's pages, so the portal starts loading as it opens.
  const want = portal?.want;
  useEffect(() => want?.(), [want]);
  const pageRef = useRef<HTMLDivElement>(null);
  useScrollMemory(pageRef, `page:settings:${displaySection ?? PORTAL_TAB}`);
  // A dialog opened from a section (Change spec's upgrade link) would cover
  // the portal page it led to.
  useEffect(() => {
    if (view.kind !== 'portal') return;
    closeComputersPanel();
    closeComputerSpec();
  }, [view.kind]);
  const isLoading =
    isUserLoading || isPrefsLoading || awaitingTier || awaitingCoverage || awaitingCapabilities;

  // DALTON-HOOK(settings-reorg): replace unauthorized deep link onto account tab with OSS-specific or tier-specific notice
  useEffect(() => {
    if (!accessDenied && !disabledCoverage) return;
    const message = unauthorizedDaltonAuth
      ? t('settings:daltonAuthOnly', { brand: BRAND_NAME }) // DALTON-HOOK(brand-name)
      : unauthorizedTier
        ? t(
            requestedMeta?.minTier === 'admin'
              ? 'settings:adminRequired'
              : 'settings:internalRequired',
          )
        : undefined;
    navigate('?tab=account', {
      replace: true,
      state: message ? { deniedMessage: message } : undefined,
    });
  }, [
    accessDenied,
    disabledCoverage,
    unauthorizedDaltonAuth,
    unauthorizedTier,
    requestedMeta?.minTier,
    navigate,
    t,
  ]);

  // The setting is brought into view as soon as it is drawn: a section that
  // waits on its own query (Experiments, Trading permission) draws it later. Keyed on
  // the navigation, not the hash alone, so finding the same setting twice
  // marks it twice.
  useEffect(() => {
    const anchor = resolveScrollAnchor(hash); // DALTON-HOOK(settings-reorg)
    const page = pageRef.current;
    if (isLoading || !anchor || !page) return;
    let marked: HTMLElement | null = null;
    const mark = (target: HTMLElement) => {
      marked = target;
      target.scrollIntoView?.({ block: 'center' });
      if (focusSetting) {
        // The row itself where it is the control, else the control it names
        // as its own, else in a group of choices the one picked now, else
        // the first control. A body with none of its
        // own, like the investing answers, hands focus to its group's action.
        const control = 'input, select, button, a[href], [tabindex]:not([tabindex="-1"])';
        ((target.matches(control) ? target : null)
          ?? target.querySelector<HTMLElement>('[data-search-focus]')
          ?? target.querySelector<HTMLElement>('input:checked')
          ?? target.querySelector<HTMLElement>(control)
          ?? target.closest('.settings-group')?.querySelector<HTMLElement>(control))
          ?.focus({ preventScroll: true });
      }
      // Off and on again with a layout between, so a repeat restarts the mark.
      target.removeAttribute('data-found');
      void target.offsetWidth;
      target.setAttribute('data-found', '');
    };
    const drawn = document.getElementById(anchor);
    const observer = drawn ? null : new MutationObserver(() => {
      const target = document.getElementById(anchor);
      if (!target) return;
      observer?.disconnect();
      mark(target);
    });
    if (drawn) mark(drawn);
    else observer?.observe(page, { childList: true, subtree: true });
    return () => {
      observer?.disconnect();
      marked?.removeAttribute('data-found');
    };
  }, [location.key, hash, section, isLoading, focusSetting]);

  if (view.kind === 'away') return arrivedAway ? <ExternalRedirect to={portalUrl(view.page)} /> : <Navigate to="/settings" replace />;
  if (replacedBy) return <Navigate to={portalSettingsPath(replacedBy)} replace />;

  const railView =
    view.kind === 'section' && displaySection
      ? { kind: 'section' as const, section: displaySection }
      : view;

  return (
    <div className="settings-page">
      {/* Doubles as the window titlebar in the desktop shell; inert
          elsewhere. Above the rail and the scroll port rather than inside
          them, so it stays put once the page is scrolled. */}
      <div className="chrome-drag-strip" aria-hidden="true" />
      <div className="settings-body">
        <SettingsRail view={railView} />
        <div ref={pageRef} className={cn('settings-scroll', view.kind === 'portal' && 'settings-scroll--portal')}>
          {view.kind === 'section' && displaySection && <div className="settings-column">
            <header className="settings-head">
              <h1 className="page-head-title">{t(SECTIONS[displaySection].labelKey)}</h1>
              <p className="settings-head-def">{t(sectionDescKey(displaySection, daltonVisibility), { brand: BRAND_NAME })}</p> {/* DALTON-HOOK(brand-name) DALTON-HOOK(standalone-core) */}
            </header>
            {/* DALTON-HOOK(settings-reorg): keep skeleton while resolving tier and never mount unauthorized sections */}
            {deniedMessage && (
              <DaltonInlineNotice
                tone="warning"
                testId="settings-permission-denied"
                className="mb-4"
              >
                {deniedMessage}
              </DaltonInlineNotice>
            )}
            <SwapCell as="div" swapKey={isLoading ? 'loading' : 'ready'}>
              {/* DALTON-HOOK(settings-reorg): guard unauthorized or disabled section body before mount */}
              {isLoading || accessDenied || disabledCoverage ? (
                <SettingsSkeleton />
              ) : (
                <div key={displaySection} className="settings-content">
                  <SectionBody section={displaySection} />
                </div>
              )}
            </SwapCell>
          </div>}
          {view.kind === 'portal' && portal && <PortalSlot status={portal.status} setSlot={portal.setSlot} page={view.page} />}
        </div>
      </div>
      {/* The Computers panel, opened from the Computers section's rows, and
          Change spec, opened over Claude Code's view in Model access, so the
          user stays where they started while the computer changes. */}
      {/* DALTON-HOOK(page-host-status-fanout): Settings has no fan-out above its host, so the host hears machines out itself */}
      <ComputersDialogHost overSheet planInPlace statusFanout />
    </div>
  );
}

export default Settings;
