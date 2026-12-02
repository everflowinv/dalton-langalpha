// DALTON-HOOK(company-automations): three scope lists with pinned Needs attention, search, running filter, and in-group load more.
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, ChevronRight, Search, X } from 'lucide-react';
import { ListSkeleton } from '@/components/mcp/McpPrimitives';
import { useHomeTimezone } from '@/hooks/useHomeTimezone';
import { useLocale } from '@/hooks/useLocale';
import { useNow } from '@/hooks/useNow';
import { relativeTime } from '@/lib/format';
import { cn } from '@/lib/utils';
import type { Automation, AutomationRead } from '@/types/automation';
import type { WatchedReading } from '../hooks/useWatchedReadings';
import { useOrderedGroups } from '../hooks/useOrderedGroups';
import { distanceLabel } from '../utils/price';
import { scheduleLine } from '../utils/schedule';
import {
  automationGroup,
  automationStatusUi,
  GROUP_LABEL_KEY,
  rowTrailing,
} from '../utils/status';
import {
  asAutomations,
  isScriptPaused,
  isScriptTask,
  scriptStatusLabelKey,
  scriptStatusUi,
  taskGroup,
  taskIsLive,
  taskMatchesSearch,
} from '../utils/taskKind';
import { formatDateTimeShort } from '../utils/time';
import { AutomationList } from './AutomationList';
import { StatusGlyph } from './StatusMark';

export const MANAGE_PAGE_SIZE = 50;
export const ATTENTION_PAGE_SIZE = 50;
const FOLD_COMPANY_PAUSED_OVER = 3;

export interface AttentionPinnedMeta {
  /** Authoritative server total across visible scopes. */
  total: number;
  hasMore: boolean;
  remaining: number;
  isLoadingMore: boolean;
  isLoadMoreError: boolean;
  onLoadMore: () => void;
}

export interface ScopePage {
  scope: 'company' | 'personal' | 'research_tracking';
  titleKey: string;
  tasks: AutomationRead[];
  total: number;
  /** Server-reported Needs attention count for this scope so the regular heading excludes pinned items. */
  attentionTotal?: number;
  hasMore: boolean;
  remaining: number;
  isLoading: boolean;
  isLoadingMore: boolean;
  isLoadMoreError: boolean;
  isForbidden: boolean;
  isError: boolean;
  onLoadMore: () => void;
  /** Deleted rows in this group. Zero until the recycle query settles. */
  recycleCount: number;
  /** False while the recycle count is still loading. */
  recycleReady: boolean;
  recycleOpen: boolean;
  showingDeleted: boolean;
  onToggleRecycle: () => void;
}

interface ManageScopesProps {
  pages: ScopePage[];
  /** Cross-scope tasks needing attention, fetched independently of scope pagination. */
  attentionTasks?: AutomationRead[];
  /** Server total and progressive load-more state for the pinned Needs attention section. */
  attentionMeta?: AttentionPinnedMeta;
  readings: Map<string, WatchedReading>;
  selectedId: string | null;
  onSelect: (id: string) => void;
  keyboardNav?: boolean;
  /** The group named by `?scope=`. Null when the URL does not name one. */
  activeScope?: ScopePage['scope'] | null;
  /** Optional scroll listener for scroll-reveal styling on the scopes scroller. */
  onScopesScroll?: React.UIEventHandler<HTMLDivElement>;
}

const EMPTY_ATTENTION: AutomationRead[] = [];

export function ManageScopes({
  pages,
  attentionTasks = EMPTY_ATTENTION,
  attentionMeta,
  readings,
  selectedId,
  onSelect,
  keyboardNav = false,
  activeScope = null,
  onScopesScroll,
}: ManageScopesProps) {
  const { t } = useTranslation();
  const navRef = useRef<HTMLDivElement>(null);
  const [searchQuery, setSearchQuery] = useState('');
  const [runningOnly, setRunningOnly] = useState(false);

  const trimmedQuery = searchQuery.trim();
  const hasFilter = trimmedQuery.length > 0 || runningOnly;

  const attentionIds = useMemo(
    () => new Set(attentionTasks.map((task) => task.automation_id)),
    [attentionTasks],
  );

  const visibleAttention = useMemo(
    () =>
      attentionTasks.filter(
        (task) => (!runningOnly || taskIsLive(task)) && taskMatchesSearch(task, trimmedQuery),
      ),
    [attentionTasks, runningOnly, trimmedQuery],
  );

  const runningCount = useMemo(() => {
    const seen = new Set<string>();
    let count = 0;
    const countList = (list: readonly AutomationRead[]) => {
      for (const task of list) {
        if (seen.has(task.automation_id)) continue;
        seen.add(task.automation_id);
        if (taskIsLive(task)) count += 1;
      }
    };
    countList(attentionTasks);
    for (const page of pages) {
      if (!page.showingDeleted && !page.isForbidden) countList(page.tasks);
    }
    return count;
  }, [attentionTasks, pages]);

  const filterScopeTasks = (page: ScopePage | undefined): AutomationRead[] => {
    if (!page) return [];
    if (page.showingDeleted) {
      if (runningOnly) return [];
      return trimmedQuery ? page.tasks.filter((task) => taskMatchesSearch(task, trimmedQuery)) : page.tasks;
    }
    return page.tasks.filter((task) => {
      if (attentionIds.has(task.automation_id)) return false;
      if (runningOnly && !taskIsLive(task)) return false;
      return taskMatchesSearch(task, trimmedQuery);
    });
  };

  const { loadedForSearch, hasUnloadedForSearch } = useMemo(() => {
    const seen = new Set<string>();
    let hasMore = Boolean(attentionMeta?.hasMore);
    for (const task of attentionTasks) seen.add(task.automation_id);
    for (const page of pages) {
      if (page.isForbidden) continue;
      if (page.hasMore) hasMore = true;
      for (const task of page.tasks) seen.add(task.automation_id);
    }
    return { loadedForSearch: seen.size, hasUnloadedForSearch: hasMore };
  }, [attentionMeta?.hasMore, attentionTasks, pages]);

  const attentionHeadingCount = hasFilter
    ? visibleAttention.length
    : Math.max(attentionTasks.length, attentionMeta?.total ?? attentionTasks.length);

  const personal = pages.find((page) => page.scope === 'personal');
  const research = pages.find((page) => page.scope === 'research_tracking');
  const personalFiltered = useMemo(
    () => filterScopeTasks(personal),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [personal?.tasks, personal?.showingDeleted, attentionIds, runningOnly, trimmedQuery],
  );
  const researchFiltered = useMemo(
    () => filterScopeTasks(research),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [research?.tasks, research?.showingDeleted, attentionIds, runningOnly, trimmedQuery],
  );
  const personalGroups = useOrderedGroups(asAutomations(personalFiltered));
  const researchGroups = useOrderedGroups(asAutomations(researchFiltered));
  const groupsFor = (scope: ScopePage['scope']) => (scope === 'personal' ? personalGroups : researchGroups);

  useEffect(() => {
    if (!keyboardNav) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.target !== document.body) return;
      if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
      const rows = [...(navRef.current?.querySelectorAll<HTMLElement>('[data-id]') ?? [])];
      const ids = rows.map((row) => row.dataset.id).filter((id): id is string => !!id);
      if (ids.length === 0) return;
      event.preventDefault();
      const index = selectedId ? ids.indexOf(selectedId) : -1;
      const delta = event.key === 'ArrowDown' ? 1 : -1;
      const next = index < 0 ? (delta > 0 ? 0 : ids.length - 1) : Math.min(Math.max(index + delta, 0), ids.length - 1);
      const id = ids[next];
      if (!id || id === selectedId) return;
      onSelect(id);
      rows.find((row) => row.dataset.id === id)?.focus({ preventScroll: true });
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [keyboardNav, onSelect, selectedId]);

  useEffect(() => {
    if (!activeScope) return;
    const node = navRef.current?.querySelector<HTMLElement>(`[data-scope="${activeScope}"]`);
    if (node && typeof node.scrollIntoView === 'function') node.scrollIntoView({ block: 'nearest' });
  }, [activeScope]);

  return (
    <div ref={navRef} className="automations-scopes" aria-label={t('automation:automations')}>
      <div className="automations-scopes-pinned">
        <div className="automations-list-toolbar">
          <div className="automations-search-box">
            <Search className="automations-search-icon" aria-hidden="true" />
            <input
              type="search"
              className="automations-search-input"
              value={searchQuery}
              onChange={(event) => setSearchQuery(event.target.value)}
              placeholder={t('automation:searchPlaceholder')}
              aria-label={t('automation:searchPlaceholder')}
            />
            {searchQuery.length > 0 && (
              <button
                type="button"
                className="automations-search-clear"
                aria-label={t('automation:clearSearch')}
                onClick={() => setSearchQuery('')}
              >
                <X className="h-3 w-3" />
              </button>
            )}
          </div>
          <button
            type="button"
            className={cn('automations-filter-pill', runningOnly && 'is-active')}
            aria-pressed={runningOnly}
            onClick={() => setRunningOnly((value) => !value)}
          >
            <span>{t('automation:filterRunning')}</span>
            {runningCount > 0 && <span className="automations-filter-pill-count">{runningCount}</span>}
          </button>
        </div>

        {hasFilter && hasUnloadedForSearch && (
          <p className="automations-search-hint" role="status">
            {t('automation:searchLoadedHint', { count: loadedForSearch })}
          </p>
        )}

        {(visibleAttention.length > 0 || (!hasFilter && Boolean(attentionMeta?.hasMore))) && (
          <section
            className="automations-attention-pinned"
            data-section="attention"
            aria-label={t('automation:groupAttention')}
          >
            <h2 className="automations-kicker automations-list-heading automations-attention-heading">
              <AlertTriangle className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--color-icon-danger)' }} aria-hidden="true" />
              <span>{t('automation:groupAttention')}</span>
              <span className="automations-list-count">{attentionHeadingCount}</span>
            </h2>
            <AttentionPinnedRows
              tasks={visibleAttention}
              readings={readings}
              selectedId={selectedId}
              onSelect={onSelect}
            />
            {attentionMeta?.hasMore && <AttentionLoadMore meta={attentionMeta} />}
          </section>
        )}
      </div>

      <div className="automations-scopes-scroll automations-scroller" onScroll={onScopesScroll}>
        {pages.map((page) => {
          const filteredTasks =
            page.scope === 'personal'
              ? personalFiltered
              : page.scope === 'research_tracking'
                ? researchFiltered
                : filterScopeTasks(page);
          const regularTotal = page.showingDeleted
            ? page.total
            : Math.max(filteredTasks.length, page.total - (page.attentionTotal ?? 0));
          const headingCount = hasFilter ? filteredTasks.length : regularTotal;
          const allPinnedToAttention =
            !page.showingDeleted &&
            !hasFilter &&
            !page.hasMore &&
            page.tasks.length > 0 &&
            filteredTasks.length === 0;
          const pagePinnedToAttention =
            !page.showingDeleted &&
            !hasFilter &&
            page.hasMore &&
            page.tasks.length > 0 &&
            filteredTasks.length === 0;
          return (
            <section
              key={page.scope}
              className="automations-scope"
              data-scope={page.scope}
              aria-label={t(page.titleKey)}
              aria-current={page.scope === activeScope ? 'true' : undefined}
            >
              <h2 className="automations-kicker automations-list-heading">
                {t(page.titleKey)}
                {!page.isForbidden && !page.isLoading && headingCount > 0 && (
                  <span className="automations-list-count">{headingCount}</span>
                )}
              </h2>
              {page.isForbidden ? (
                <p className="automations-quiet-note">
                  {t(page.scope === 'company' ? 'automation:companyUnavailable' : 'automation:detailForbidden')}
                </p>
              ) : page.isLoading ? (
                <ListSkeleton rows={3} />
              ) : page.isError ? (
                <p className="automations-quiet-note">{t('automation:scopeLoadFailed')}</p>
              ) : page.tasks.length === 0 ? (
                <p className="automations-quiet-note">
                  {t(page.showingDeleted ? 'automation:recycleEmpty' : 'automation:scopeEmpty')}
                </p>
              ) : filteredTasks.length === 0 ? (
                <p className="automations-quiet-note">
                  {t(
                    allPinnedToAttention
                      ? 'automation:scopeAllInAttention'
                      : pagePinnedToAttention
                        ? 'automation:scopePageInAttention'
                        : 'automation:searchEmpty',
                  )}
                </p>
              ) : page.showingDeleted ? (
                <DeletedRows tasks={filteredTasks} selectedId={selectedId} onSelect={onSelect} />
              ) : page.scope === 'company' ? (
                <CompanyRows
                  tasks={filteredTasks}
                  readings={readings}
                  selectedId={selectedId}
                  onSelect={onSelect}
                  expandFolded={hasFilter}
                />
              ) : (
                <>
                  <AutomationList
                    groups={groupsFor(page.scope)}
                    readings={readings}
                    selectedId={selectedId}
                    onSelect={onSelect}
                    expandFolded={hasFilter}
                    skipPrefetch={hasFilter}
                  />
                  <CompanyRows
                    tasks={filteredTasks.filter(isScriptTask)}
                    readings={readings}
                    selectedId={selectedId}
                    onSelect={onSelect}
                    expandFolded={hasFilter}
                  />
                </>
              )}
              {showLoadMore(page) && <ScopeLoadMore page={page} />}
              {!page.isForbidden && (
                <button
                  type="button"
                  className="automation-link automations-recycle-toggle"
                  aria-pressed={page.recycleOpen}
                  onClick={page.onToggleRecycle}
                >
                  {page.recycleReady
                    ? t('automation:recycleBin', { total: page.recycleCount })
                    : t('automation:recycleBinPending')}
                </button>
              )}
            </section>
          );
        })}
      </div>
    </div>
  );
}

function formatAgentTrailing(
  task: Automation,
  readings: Map<string, WatchedReading>,
  t: ReturnType<typeof useTranslation>['t'],
  locale: string,
  now: number,
): string {
  const group = automationGroup(task);
  const row = rowTrailing(task, group);
  if (!row) return '';
  switch (row.kind) {
    case 'state':
      return t(row.labelKey);
    case 'reading':
      return distanceLabel(readings.get(task.automation_id)?.reading ?? null, t, locale);
    default:
      return relativeTime(row.at, locale, now);
  }
}

function AttentionPinnedRows({
  tasks,
  readings,
  selectedId,
  onSelect,
}: {
  tasks: AutomationRead[];
  readings: Map<string, WatchedReading>;
  selectedId: string | null;
  onSelect: (id: string) => void;
}) {
  const { t } = useTranslation();
  const locale = useLocale();
  const now = useNow();
  const homeZone = useHomeTimezone();
  return (
    <>
      {tasks.map((task) => {
        const selected = task.automation_id === selectedId;
        if (isScriptTask(task)) {
          const ui = scriptStatusUi(task);
          return (
            <button
              key={task.automation_id}
              type="button"
              className="automations-list-row"
              data-id={task.automation_id}
              aria-current={selected ? 'true' : undefined}
              onClick={() => onSelect(task.automation_id)}
            >
              <span className="automations-list-glyph">
                <StatusGlyph ui={ui} label={t(ui.labelKey)} size={14} />
              </span>
              <span className="min-w-0 flex-1">
                <span className="automations-list-name">{task.name}</span>
                <span className="automation-mono automations-list-sub">
                  {t('automation:taskScript')} · {task.cron_expression}
                </span>
              </span>
              <span className="automation-mono automations-list-trailing">{t(ui.labelKey)}</span>
            </button>
          );
        }
        const ui = automationStatusUi(task);
        const trailingText = formatAgentTrailing(task, readings, t, locale, now) || t(ui.labelKey);
        return (
          <button
            key={task.automation_id}
            type="button"
            className="automations-list-row"
            data-id={task.automation_id}
            aria-current={selected ? 'true' : undefined}
            onClick={() => onSelect(task.automation_id)}
          >
            <span className="automations-list-glyph">
              <StatusGlyph ui={ui} label={t(ui.labelKey)} size={14} />
            </span>
            <span className="min-w-0 flex-1">
              <span className="automations-list-name">{task.name}</span>
              <span className="automation-mono automations-list-sub">{scheduleLine(task, t, homeZone, locale)}</span>
            </span>
            <span className="automation-mono automations-list-trailing">{trailingText}</span>
          </button>
        );
      })}
    </>
  );
}

function DeletedRows({
  tasks,
  selectedId,
  onSelect,
}: {
  tasks: AutomationRead[];
  selectedId: string | null;
  onSelect: (id: string) => void;
}) {
  const { t } = useTranslation();
  const locale = useLocale();
  return (
    <>
      {tasks.map((task) => {
        const selected = task.automation_id === selectedId;
        const actor = task.deleted_by || t('automation:unknownActor');
        const time = task.deleted_at ? formatDateTimeShort(task.deleted_at, locale) : '—';
        return (
          <button
            key={task.automation_id}
            type="button"
            className="automations-list-row"
            data-id={task.automation_id}
            aria-current={selected ? 'true' : undefined}
            onClick={() => onSelect(task.automation_id)}
          >
            <span className="min-w-0 flex-1">
              <span className="automations-list-name">{task.name}</span>
              <span className="automation-mono automations-list-sub">{t('automation:deletedMeta', { actor, time })}</span>
            </span>
          </button>
        );
      })}
    </>
  );
}

function isCompanyPausedRow(task: AutomationRead): boolean {
  return taskGroup(task) === 'paused';
}

function CompanyTaskRow({
  task,
  readings,
  selected,
  onSelect,
}: {
  task: AutomationRead;
  readings: Map<string, WatchedReading>;
  selected: boolean;
  onSelect: (id: string) => void;
}) {
  const { t } = useTranslation();
  const locale = useLocale();
  const now = useNow();
  const homeZone = useHomeTimezone();

  if (isScriptTask(task)) {
    const ui = scriptStatusUi(task);
    const statusKey = scriptStatusLabelKey(task);
    const trailing = ui.danger || ui.live || isScriptPaused(task) ? t(ui.labelKey) : statusKey ? t(statusKey) : task.status;
    return (
      <button
        type="button"
        className="automations-list-row"
        data-id={task.automation_id}
        aria-current={selected ? 'true' : undefined}
        onClick={() => onSelect(task.automation_id)}
      >
        <span className="automations-list-glyph">
          <StatusGlyph ui={ui} label={t(ui.labelKey)} size={14} />
        </span>
        <span className="min-w-0 flex-1">
          <span className="automations-list-name">{task.name}</span>
          <span className="automation-mono automations-list-sub">
            {t('automation:taskScript')} · {task.cron_expression}
          </span>
        </span>
        <span className="automation-mono automations-list-trailing">{trailing}</span>
      </button>
    );
  }

  const ui = automationStatusUi(task);
  const trailing = formatAgentTrailing(task, readings, t, locale, now);
  return (
    <button
      type="button"
      className="automations-list-row"
      data-id={task.automation_id}
      aria-current={selected ? 'true' : undefined}
      onClick={() => onSelect(task.automation_id)}
    >
      <span className="automations-list-glyph">
        <StatusGlyph ui={ui} label={t(ui.labelKey)} size={14} />
      </span>
      <span className="min-w-0 flex-1">
        <span className="automations-list-name">{task.name}</span>
        <span className="automation-mono automations-list-sub">
          {t('automation:taskAgent')} · {scheduleLine(task, t, homeZone, locale)}
        </span>
      </span>
      {trailing && <span className="automation-mono automations-list-trailing">{trailing}</span>}
    </button>
  );
}

function CompanyRows({
  tasks,
  readings,
  selectedId,
  onSelect,
  expandFolded = false,
}: {
  tasks: AutomationRead[];
  readings: Map<string, WatchedReading>;
  selectedId: string | null;
  onSelect: (id: string) => void;
  expandFolded?: boolean;
}) {
  const { t } = useTranslation();
  const [pausedToggle, setPausedToggle] = useState<boolean | null>(null);
  if (tasks.length === 0) return null;

  const activeRows: AutomationRead[] = [];
  const pausedRows: AutomationRead[] = [];
  for (const task of tasks) {
    if (isCompanyPausedRow(task)) pausedRows.push(task);
    else activeRows.push(task);
  }

  const foldable =
    pausedRows.length > 0 && (pausedRows.length > FOLD_COMPANY_PAUSED_OVER || activeRows.length > 0);
  const pausedOpen = pausedToggle ?? pausedRows.length <= FOLD_COMPANY_PAUSED_OVER;
  const showPaused = expandFolded || pausedOpen || !foldable;

  return (
    <>
      {activeRows.map((task) => (
        <CompanyTaskRow
          key={task.automation_id}
          task={task}
          readings={readings}
          selected={task.automation_id === selectedId}
          onSelect={onSelect}
        />
      ))}
      {pausedRows.length > 0 && (
        <div className="automations-list-group" data-group="paused">
          {foldable ? (
            <button
              type="button"
              className="automations-kicker automations-list-heading automations-list-fold"
              aria-expanded={showPaused}
              onClick={() => setPausedToggle(!pausedOpen)}
            >
              <ChevronRight className={cn('h-3 w-3 transition-transform', showPaused && 'rotate-90')} />
              {t(GROUP_LABEL_KEY.paused)}
              <span className="automations-list-count">{pausedRows.length}</span>
            </button>
          ) : (
            <h2 className="automations-kicker automations-list-heading">
              {t(GROUP_LABEL_KEY.paused)}
              <span className="automations-list-count">{pausedRows.length}</span>
            </h2>
          )}
          {showPaused &&
            pausedRows.map((task) => (
              <CompanyTaskRow
                key={task.automation_id}
                task={task}
                readings={readings}
                selected={task.automation_id === selectedId}
                onSelect={onSelect}
              />
            ))}
        </div>
      )}
    </>
  );
}

function AttentionLoadMore({ meta }: { meta: AttentionPinnedMeta }) {
  const { t } = useTranslation();
  const group = t('automation:groupAttention');
  const labelText = meta.isLoadingMore
    ? t('automation:loadingMore')
    : meta.isLoadMoreError
      ? t('automation:loadMoreFailed')
      : t('automation:loadMoreRemaining', { count: meta.remaining });
  return (
    <div className="automations-scope-pager">
      <button
        type="button"
        className="automation-link automations-load-more"
        disabled={meta.isLoadingMore}
        aria-label={`${labelText} ${group}`}
        onClick={meta.onLoadMore}
      >
        {labelText}
      </button>
    </div>
  );
}

function showLoadMore(page: ScopePage): boolean {
  return !page.isForbidden && !page.isLoading && !page.isError && page.hasMore;
}

function ScopeLoadMore({ page }: { page: ScopePage }) {
  const { t } = useTranslation();
  const group = t(page.titleKey);
  const labelText = page.isLoadingMore
    ? t('automation:loadingMore')
    : page.isLoadMoreError
      ? t('automation:loadMoreFailed')
      : t('automation:loadMoreRemaining', { count: page.remaining });
  return (
    <div className="automations-scope-pager">
      <button
        type="button"
        className="automation-link automations-load-more"
        disabled={page.isLoadingMore}
        aria-label={`${labelText} ${group}`}
        onClick={page.onLoadMore}
      >
        {labelText}
      </button>
    </div>
  );
}
