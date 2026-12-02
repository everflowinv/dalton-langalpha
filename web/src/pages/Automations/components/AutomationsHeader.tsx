import React, { useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { SegmentedControl } from '@/components/ui/segmented-control';
import { SkeletonBar } from '@/components/ui/skeleton';
import type { Automation } from '@/types/automation';
// DALTON-HOOK(automations-ux): accept unified manage census override and company-only presence for the view switcher
import { automationCensus, type AutomationCensus } from '../utils/status';
import type { TemplateId } from '../utils/templates';
import { NewAutomationMenu } from './NewAutomationMenu';
import { SidebarReveal } from '@/components/Sidebar/SidebarReveal';

export type AutomationsView = 'feed' | 'manage';

interface AutomationsHeaderProps {
  automations: Automation[];
  /** The list is still being read: the header holds the shape it has with
   *  automations, the census to come and the actions in place, so it does
   *  not change height or grow its actions when they land. */
  loading?: boolean;
  view: AutomationsView;
  onViewChange: (view: AutomationsView) => void;
  onNew: (template: TemplateId) => void;
  // DALTON-HOOK(automations-ux): unified census across scopes and company-only switcher visibility
  censusOverride?: AutomationCensus | null;
  hasCompanyTasks?: boolean;
}

/** Title, a one-line census of what is set up, and the two ways to look at it. */
export default function AutomationsHeader({
  automations,
  loading = false,
  view,
  onViewChange,
  onNew,
  censusOverride = null,
  hasCompanyTasks = false,
}: AutomationsHeaderProps) {
  const { t } = useTranslation();

  // What is set up, so a finished automation is left out. Paused and switched
  // off are counted apart, which matches the collapsible Paused subgroup below.
  const census = useMemo(() => {
    const { running, scheduled, watching, paused, off, attention } = censusOverride ?? automationCensus(automations);
    const parts: string[] = [];
    if (running) parts.push(t('automation:censusRunning', { count: running }));
    if (scheduled) parts.push(t('automation:censusScheduled', { count: scheduled }));
    if (watching) parts.push(t('automation:censusWatching', { count: watching }));
    if (paused) parts.push(t('automation:censusPaused', { count: paused }));
    if (off) parts.push(t('automation:censusOff', { count: off }));
    if (attention) parts.push(t('automation:censusAttention', { count: attention }));
    return parts;
  }, [automations, censusOverride, t]);

  // With nothing set up the page below is the invitation, so the header
  // carries no actions of its own (the workspace gallery does the same).
  // DALTON-HOOK(automations-ux): members with only company tasks keep the Feed/Manage switcher.
  const empty = !loading && automations.length === 0 && !hasCompanyTasks;

  return (
    <header className="automations-header">
      <div className="min-w-0">
        <div className="flex items-center gap-3">
          <SidebarReveal />
          <h1 className="title-font automations-title">{t('automation:automations')}</h1>
        </div>
        {loading ? (
          <p className="automation-mono automations-census"><SkeletonBar className="w-28" /></p>
        ) : census.length > 0 ? (
          <p className="automation-mono automations-census">{census.join(' · ')}</p>
        ) : (
          <p className="automations-tagline">{t('automation:tagline')}</p>
        )}
      </div>
      {!empty && (
        <div className="flex items-center gap-2.5">
          <SegmentedControl<AutomationsView>
            value={view}
            onChange={onViewChange}
            label={t('automation:viewLabel')}
            options={[
              { value: 'feed', label: t('automation:viewFeed') },
              { value: 'manage', label: t('automation:viewManage') },
            ]}
          />
          <NewAutomationMenu onPick={onNew} />
        </div>
      )}
    </header>
  );
}
