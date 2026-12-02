// DALTON-HOOK(company-automations): manage reads three scopes and keeps an open company draft across independent paging.
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useLocation, useSearchParams } from 'react-router';
import { useTranslation } from 'react-i18next';
import { useInfiniteQuery, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import { SwapCell } from '@/components/ui/crossfade';
import { apiErrorStatus } from '@/api/errors';
import { useAuth } from '@/contexts/AuthContext';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
// DALTON-HOOK(report-delivery): gate report_profile web confirmation card on channel_gateway capability
import { useCapabilities } from '@/hooks/useCapabilities';
import { useHomeTimezone } from '@/hooks/useHomeTimezone';
import { homeWorkspaceQuery } from '@/hooks/useHomeWorkspace';
import { ListError, ListSkeleton } from '@/components/mcp/McpPrimitives';
// DALTON-HOOK(report-delivery): confirmation dialog & precheck/issue helpers for group or non-caller DM targets
import ReportDeliveryConfirmDialog from '@/components/dalton/ReportDeliveryConfirmDialog';
import {
  changedReportProfileForSubmit,
  issueReportDeliveryConfirmation,
  precheckReportDeliveryConfirmation,
  type ReportDeliveryConfirmRequest,
  type ReportDeliveryPrecheckResponse,
} from '@/lib/dalton/reportDeliveryConfirmation';
import { queryKeys } from '@/lib/queryKeys';
import { useScrollMemory } from '@/lib/scrollMemory';
import ConfirmDialog from '@/pages/Dashboard/components/ConfirmDialog';
import type { AutomationUpdatePayload, CompanyScriptUpdatePayload } from '@/types/automation';
import AutomationsHeader, { type AutomationsView } from './components/AutomationsHeader';
import AutomationInlineForm, { type FormSubmission } from './components/AutomationInlineForm';
import ConfirmDeleteDialog from './components/ConfirmDeleteDialog';
import FeedView, { FeedSkeleton } from './components/FeedView';
import { useLastShape } from '@/lib/lastShape';
import ManageView, { type FormHost, type ManageSelection } from './components/ManageView';
import { ATTENTION_PAGE_SIZE, MANAGE_PAGE_SIZE, type AttentionPinnedMeta, type ScopePage } from './components/ManageScopes';
import type { ScriptSchedulePatch } from './components/ScriptScheduleForm';
import Starters from './components/Starters';
import { useAutomations } from './hooks/useAutomations';
import { useAutomationMutations } from './hooks/useAutomationMutations';
// DALTON-HOOK(automations-ux): progressive load-more per scope plus paginated cross-scope attention reads
import { useAutomationRead, useAutomationReadInfiniteList } from './hooks/useAutomationReads';
import { useOrderedGroups } from './hooks/useOrderedGroups';
import { recentRunsQuery } from './hooks/useRecentRuns';
import { useWatchedReadings } from './hooks/useWatchedReadings';
import { mutationErrorMessage } from './utils/errors';
import { automationToFormState } from './utils/form';
// DALTON-HOOK(company-automations): company tasks are recognized by scope, and writes use the detail config_version.
import {
  asAutomations,
  configVersionOf,
  isCompanyTask,
  isForbiddenError,
  isScriptTask,
  manageTaskCensus,
  taskNeedsAttention,
  type ManageTask,
} from './utils/taskKind';
import { AUTOMATION_TEMPLATES, type TemplateId, applyTemplate } from './utils/templates';
import type { AutomationRead } from '@/types/automation';
import { usePageTabLeaveGuard } from '@/components/PageTabs/usePageTabLeaveGuard';
import './Automations.css';

const VIEW_STORAGE_KEY = 'automations:view';

function readStoredView(): AutomationsView | null {
  try {
    const v = localStorage.getItem(VIEW_STORAGE_KEY);
    return v === 'feed' || v === 'manage' ? v : null;
  } catch {
    return null;
  }
}

function storeView(view: AutomationsView): void {
  try {
    localStorage.setItem(VIEW_STORAGE_KEY, view);
  } catch {
    // Private mode or blocked storage: the view just isn't remembered.
  }
}

type FormMode = { kind: 'create'; template: TemplateId; nonce: number } | { kind: 'edit'; automationId: string };

type ScopeName = 'company' | 'personal' | 'research_tracking';

function parseScope(value: string | null): ScopeName | null {
  return value === 'personal' || value === 'research_tracking' || value === 'company' ? value : null;
}

type ConfigConflict = {
  id: string;
  message: string;
  current: number | null;
  /** `dataUpdatedAt` of this task's detail when the conflict was recorded. */
  seenUpdatedAt: number;
  /** Detail cached at that moment. A failed refetch keeps this same page. */
  seenData: unknown;
};

// DALTON-HOOK(company-automations): a refused company run list drops that user's company lists and that task's cached reads.
function forbidCompanyTaskReads(queryClient: QueryClient, userId: string | null, automationId: string) {
  if (!userId) return;
  const error = Object.assign(new Error('Company task access was refused'), { response: { status: 403 } });
  for (const query of queryClient.getQueryCache().findAll({ queryKey: [...queryKeys.automations.all, 'read'] })) {
    const key = query.queryKey;
    if (key[3] !== userId) continue;
    const kind = key[2];
    let matches = false;
    if (kind === 'list') {
      const params = key[4];
      matches = !!params && typeof params === 'object' && (params as { scope?: unknown }).scope === 'company';
    } else if (kind === 'detail' || kind === 'executions' || kind === 'history') {
      matches = key[4] === automationId;
    }
    if (!matches) continue;
    query.setState({
      data: undefined,
      dataUpdatedAt: 0,
      status: 'error',
      error,
      fetchStatus: 'idle',
    });
  }
}

// DALTON-HOOK(company-automations): company agent saves send the detail version and omit personal delivery.
function companyAgentPatch(
  payload: AutomationUpdatePayload,
  version: number,
): AutomationUpdatePayload & { expected_config_version: number } {
  const next: AutomationUpdatePayload & { expected_config_version: number } = {
    ...payload,
    expected_config_version: version,
  };
  delete next.delivery_config;
  return next;
}

function ConfigConflictNotice({
  message,
  version,
  schedule,
}: {
  message: string;
  version: number | null;
  schedule?: { cron: string; timezone: string };
}) {
  const { t } = useTranslation();
  return (
    <div className="automations-quiet-note" role="status">
      <p>{message ? t('automation:configUpdatedDetail', { detail: message }) : t('automation:configUpdated')}</p>
      {version != null && <p>{t('automation:currentVersion', { version })}</p>}
      {schedule && <p>{t('automation:serverSchedule', { cron: schedule.cron, zone: schedule.timezone })}</p>}
    </div>
  );
}

/** The feed's scroller, which comes back where it was left. Its own
 *  component so the memory attaches to the element that actually scrolls;
 *  it mounts with the feed's skeleton and restores once the runs fill it. */
function RememberedScroll({ memoryKey, children }: { memoryKey: string; children: React.ReactNode }) {
  const ref = useRef<HTMLDivElement>(null);
  useScrollMemory(ref, memoryKey);
  return (
    <div ref={ref} className="automations-scroll">
      {children}
    </div>
  );
}

// DALTON-HOOK(company-automations): explicit retry reads a newer successful detail for the same task, not a list row or the detail cached when the refetch failed.
function laterConflictVersion(
  conflict: ConfigConflict | null,
  paneId: string | null,
  detail: { isSuccess: boolean; data?: { automation_id?: string; config_version?: unknown } | undefined },
  updatedAt: number,
): number | null {
  if (!conflict || conflict.current != null || paneId !== conflict.id || !detail.isSuccess) return null;
  const data = detail.data;
  if (!data || data.automation_id !== conflict.id) return null;
  const newer =
    updatedAt > conflict.seenUpdatedAt || (updatedAt === conflict.seenUpdatedAt && data !== conflict.seenData);
  return newer ? configVersionOf(data) : null;
}

/**
 * /automations: the same set of automations read two ways. The feed is what
 * they found, newest first, beside what is coming and what needs a hand; the
 * manage view is the list itself with one automation open beside it.
 *
 * The view, the open automation and the run its report shows live in the URL
 * (`?view=`, `?id=`, `?run=`), so a link to one automation, or to one of its
 * runs, is a link somebody can send, and the dashboard's `?id=` deep link
 * lands on it. Without a `view` the last one used wins, which is a
 * per-browser convenience and so lives in local storage.
 */
// DALTON-HOOK(company-automations): manage keeps three independent pages and the open company draft in this view.
export default function Automations() {
  const { t } = useTranslation();
  const { userId } = useAuth();
  const identity = useCallerIdentity();
  // DALTON-HOOK(report-delivery): read deployment capability via useCapabilities()
  const { hasCapability } = useCapabilities();
  const callerTierPending = identity.status === 'loading';
  const { automations, loading, loaded, error } = useAutomations();
  const lastCount = useLastShape('automations.count', loaded ? automations.length : null);
  const {
    create: { mutateAsync: createAutomation },
    update: { mutateAsync: updateAutomation },
    updateScript: { mutateAsync: updateScript },
    remove: { mutateAsync: removeAutomation },
    busy,
  } = useAutomationMutations();
  const homeZone = useHomeTimezone();
  const queryClient = useQueryClient();
  const { data: homeRow, isPending: homePending } = useQuery(homeWorkspaceQuery(queryClient));
  const readings = useWatchedReadings(automations);
  const [searchParams, setSearchParams] = useSearchParams();

  const [storedView, setStoredView] = useState(readStoredView);
  const selectedId = searchParams.get('id');
  const runId = searchParams.get('run');
  const listLoading = loading && (lastCount !== 0 || !!selectedId || !!runId);
  const urlView = searchParams.get('view');
  const requestedScope = parseScope(searchParams.get('scope'));
  // A settings link carries `scope` and no `view`. That opens manage even when the last view was the feed.
  const view: AutomationsView =
    urlView === 'feed' || urlView === 'manage'
      ? urlView
      : requestedScope || selectedId || runId
        ? 'manage'
        : storedView ?? 'feed';
  const { isPending: runsPending } = useInfiniteQuery({
    ...recentRunsQuery(),
    enabled: view === 'feed',
    notifyOnChangeProps: ['isPending'],
  });

  // DALTON-HOOK(automations-ux): each scope appends pages via load more; cross-scope attention loads independently.
  const [form, setForm] = useState<FormMode | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<ManageTask | null>(null);
  const [draftDirty, setDraftDirty] = useState(false);
  const [pendingLeave, setPendingLeave] = useState<(() => void) | null>(null);
  const [recycleOpen, setRecycleOpen] = useState<Record<ScopeName, boolean>>({
    company: false,
    personal: false,
    research_tracking: false,
  });
  const [standInId, setStandInId] = useState<string | null>(null);
  const [scopeUser, setScopeUser] = useState(userId);
  const [editVersion, setEditVersion] = useState<number | null>(null);
  const [conflict, setConflict] = useState<ConfigConflict | null>(null);
  // DALTON-HOOK(report-delivery): pending web confirmation card state for group / non-caller DM report_profile writes
  const [pendingDeliveryConfirm, setPendingDeliveryConfirm] = useState<{
    submission: FormSubmission;
    confirmReq: ReportDeliveryConfirmRequest;
    precheck: ReportDeliveryPrecheckResponse;
  } | null>(null);
  const [deliveryConfirmSubmitting, setDeliveryConfirmSubmitting] = useState(false);
  const [deliveryConfirmError, setDeliveryConfirmError] = useState<string | null>(null);
  // True once manage has shown settled groups, so loading more in one group does not replace the whole view.
  const manageSettled = useRef(false);

  if (userId !== scopeUser) {
    setScopeUser(userId);
    setRecycleOpen({ company: false, personal: false, research_tracking: false });
    setStandInId(null);
    setEditVersion(null);
    setConflict(null);
    setForm(null);
    manageSettled.current = false;
  }

  // DALTON-HOOK(company-automations): hide company automation views from external members based on caller identity
  const manageOn = view === 'manage';
  // External members never see the company group. Wait for the tier before asking, so that
  // request is not sent and then hidden. A failed credentials read is the same: hide the group
  // and skip both company requests until a later read says internal or admin. Platform and
  // single-user OSS modes resolve as internal and still ask.
  const companyHiddenByTier = !identity.isInternal;
  const companyReadsOn = manageOn && !callerTierPending && !companyHiddenByTier;
  // DALTON-HOOK(automations-ux): also probe company scope when personal feed is empty so company-only members see the view switcher.
  const companyProbeOn = !callerTierPending && !companyHiddenByTier && (manageOn || (loaded && automations.length === 0));
  const companyQuery = useAutomationReadInfiniteList({
    scope: 'company',
    limit: MANAGE_PAGE_SIZE,
    enabled: companyProbeOn,
  });
  const personalQuery = useAutomationReadInfiniteList({
    scope: 'personal',
    limit: MANAGE_PAGE_SIZE,
    enabled: manageOn,
  });
  const researchQuery = useAutomationReadInfiniteList({
    scope: 'research_tracking',
    limit: MANAGE_PAGE_SIZE,
    enabled: manageOn,
  });
  // DALTON-HOOK(automations-ux): fetch Needs attention items across all visible scopes with server-backed pagination.
  const companyAttention = useAutomationReadInfiniteList({
    scope: 'company',
    status: 'attention',
    limit: ATTENTION_PAGE_SIZE,
    enabled: companyReadsOn && !isForbiddenError(companyQuery.error),
  });
  const personalAttention = useAutomationReadInfiniteList({
    scope: 'personal',
    status: 'attention',
    limit: ATTENTION_PAGE_SIZE,
    enabled: manageOn && !isForbiddenError(personalQuery.error),
  });
  const researchAttention = useAutomationReadInfiniteList({
    scope: 'research_tracking',
    status: 'attention',
    limit: ATTENTION_PAGE_SIZE,
    enabled: manageOn && !isForbiddenError(researchQuery.error),
  });
  // Recycle counts for groups this caller can see are requested with the live lists, before a bin is opened.
  // An external member, and a failed credentials read, do not request the company list or its bin.
  const companyDeleted = useAutomationReadInfiniteList({
    scope: 'company',
    limit: MANAGE_PAGE_SIZE,
    includeDeleted: true,
    enabled: companyReadsOn && !isForbiddenError(companyQuery.error),
  });
  const personalDeleted = useAutomationReadInfiniteList({
    scope: 'personal',
    limit: MANAGE_PAGE_SIZE,
    includeDeleted: true,
    enabled: manageOn && !isForbiddenError(personalQuery.error),
  });
  const researchDeleted = useAutomationReadInfiniteList({
    scope: 'research_tracking',
    limit: MANAGE_PAGE_SIZE,
    includeDeleted: true,
    enabled: manageOn && !isForbiddenError(researchQuery.error),
  });

  const companyForbidden = isForbiddenError(companyQuery.error) || isForbiddenError(companyAttention.error);
  const personalForbidden = isForbiddenError(personalQuery.error);
  const researchForbidden = isForbiddenError(researchQuery.error);
  // A refused company list, an external member, and a failed credentials read omit the whole company group.
  const hideCompany = companyHiddenByTier || companyForbidden;
  // DALTON-HOOK(company-automations): a 503 keeps the last authorized rows. A 403 drops that scope.
  const companyTasks = !hideCompany ? companyQuery.tasks : [];
  const personalTasks = !personalForbidden ? personalQuery.tasks : [];
  const researchTasks = !researchForbidden ? researchQuery.tasks : [];
  // DALTON-HOOK(automations-ux): merge cross-scope attention queries with loaded pages, filtered by taskNeedsAttention and deduped.
  const attentionTasks = useMemo(() => {
    const seen = new Set<string>();
    const merged: AutomationRead[] = [];
    const append = (rows: readonly AutomationRead[] | undefined) => {
      if (!rows) return;
      for (const task of rows) {
        if (seen.has(task.automation_id) || !taskNeedsAttention(task)) continue;
        seen.add(task.automation_id);
        merged.push(task);
      }
    };
    if (!hideCompany) append(companyAttention.tasks);
    if (!personalForbidden) append(personalAttention.tasks);
    if (!researchForbidden) append(researchAttention.tasks);
    append(companyTasks);
    append(personalTasks);
    append(researchTasks);
    return merged;
  }, [
    hideCompany,
    personalForbidden,
    researchForbidden,
    companyAttention.tasks,
    personalAttention.tasks,
    researchAttention.tasks,
    companyTasks,
    personalTasks,
    researchTasks,
  ]);
  const companyAttentionCount = hideCompany
    ? 0
    : Math.max(companyAttention.total, companyTasks.filter(taskNeedsAttention).length);
  const personalAttentionCount = personalForbidden
    ? 0
    : Math.max(personalAttention.total, personalTasks.filter(taskNeedsAttention).length);
  const researchAttentionCount = researchForbidden
    ? 0
    : Math.max(researchAttention.total, researchTasks.filter(taskNeedsAttention).length);
  const attentionServerTotal = companyAttentionCount + personalAttentionCount + researchAttentionCount;
  const attentionTotal = Math.max(attentionTasks.length, attentionServerTotal);
  const attentionHasMore =
    (!hideCompany && companyAttention.hasNextPage) ||
    (!personalForbidden && personalAttention.hasNextPage) ||
    (!researchForbidden && researchAttention.hasNextPage);
  const attentionRemaining = attentionHasMore
    ? Math.max(
        1,
        (!hideCompany ? companyAttention.remaining : 0) +
          (!personalForbidden ? personalAttention.remaining : 0) +
          (!researchForbidden ? researchAttention.remaining : 0),
      )
    : 0;
  const attentionMeta: AttentionPinnedMeta = {
    total: attentionTotal,
    hasMore: attentionHasMore,
    remaining: attentionRemaining,
    isLoadingMore:
      (!hideCompany && companyAttention.isFetchingNextPage) ||
      (!personalForbidden && personalAttention.isFetchingNextPage) ||
      (!researchForbidden && researchAttention.isFetchingNextPage),
    isLoadMoreError:
      (!hideCompany && companyAttention.isFetchNextPageError) ||
      (!personalForbidden && personalAttention.isFetchNextPageError) ||
      (!researchForbidden && researchAttention.isFetchNextPageError),
    onLoadMore: () => {
      if (!hideCompany && companyAttention.hasNextPage) companyAttention.fetchNextPage();
      if (!personalForbidden && personalAttention.hasNextPage) personalAttention.fetchNextPage();
      if (!researchForbidden && researchAttention.hasNextPage) researchAttention.fetchNextPage();
    },
  };
  const hasCompanyTasks = !hideCompany && companyQuery.total > 0;
  // While the tier is loading, company is not settled, so the page stays on its skeleton.
  const companyListSettled = callerTierPending
    ? false
    : companyHiddenByTier || companyQuery.isSuccess || companyQuery.isError;
  const listsReady =
    companyListSettled &&
    (personalQuery.isSuccess || personalQuery.isError) &&
    (researchQuery.isSuccess || researchQuery.isError);
  if (!manageOn) manageSettled.current = false;
  else if (listsReady) manageSettled.current = true;
  const personalGroups = useOrderedGroups(asAutomations(personalTasks));
  const researchGroups = useOrderedGroups(asAutomations(researchTasks));
  const uniqueLiveTasks = useMemo(() => {
    const seen = new Set<string>();
    const all: AutomationRead[] = [];
    for (const list of [attentionTasks, companyTasks, personalTasks, researchTasks]) {
      for (const task of list) {
        if (seen.has(task.automation_id)) continue;
        seen.add(task.automation_id);
        all.push(task);
      }
    }
    return all;
  }, [attentionTasks, companyTasks, personalTasks, researchTasks]);
  const manageCensus = useMemo(
    () => manageTaskCensus(uniqueLiveTasks, { attentionTotalOverride: attentionTotal }),
    [uniqueLiveTasks, attentionTotal],
  );
  const pool = useMemo(() => {
    const deletedRows = (open: boolean, rows: readonly ManageTask[]) => (open ? rows : []);
    return [
      ...uniqueLiveTasks,
      ...deletedRows(recycleOpen.company && !hideCompany, companyDeleted.tasks),
      ...deletedRows(recycleOpen.personal && !personalForbidden, personalDeleted.tasks),
      ...deletedRows(recycleOpen.research_tracking && !researchForbidden, researchDeleted.tasks),
    ];
  }, [
    uniqueLiveTasks,
    recycleOpen,
    hideCompany,
    personalForbidden,
    researchForbidden,
    companyDeleted.tasks,
    personalDeleted.tasks,
    researchDeleted.tasks,
  ]);
  const fallback = attentionTasks[0] ?? companyTasks[0] ?? personalGroups[0]?.items[0] ?? researchGroups[0]?.items[0];
  // DALTON-HOOK(company-automations): loading more in one group keeps the task already standing in for the pane.
  const showStandIn = manageOn && !selectedId && !runId && (listsReady || standInId != null);
  const remembered = standInId ? pool.find((task) => task.automation_id === standInId) : undefined;
  const standIn = showStandIn ? remembered ?? (listsReady ? fallback : undefined) : undefined;
  const nextStandIn = standIn?.automation_id ?? null;
  if (!manageOn) {
    if (standInId !== null) setStandInId(null);
  } else if (listsReady && showStandIn && nextStandIn !== standInId) {
    setStandInId(nextStandIn);
  }

  const deletedRow = useCallback(
    (id: string): ManageTask | undefined => {
      const from = (open: boolean, hidden: boolean, rows: readonly ManageTask[]) => {
        if (!open || hidden) return undefined;
        return rows.find((task) => task.automation_id === id);
      };
      return (
        from(recycleOpen.company, hideCompany, companyDeleted.tasks) ??
        from(recycleOpen.personal, personalForbidden, personalDeleted.tasks) ??
        from(recycleOpen.research_tracking, researchForbidden, researchDeleted.tasks)
      );
    },
    [
      recycleOpen,
      hideCompany,
      companyDeleted.tasks,
      personalDeleted.tasks,
      researchDeleted.tasks,
      personalForbidden,
      researchForbidden,
    ],
  );

  const runOwner =
    !selectedId && runId
      ? pool.find((task) => !isScriptTask(task) && task.last_execution?.automation_execution_id === runId) ??
        automations.find((task) => task.last_execution?.automation_execution_id === runId)
      : undefined;
  const paneId = selectedId ?? runOwner?.automation_id ?? (runId ? null : standIn?.automation_id ?? null);
  // An open recycle bin owns its selected row. The detail cache can still hold the pre-delete task:
  // a deleted task's detail is 404, and that read keeps the last success.
  const selectedDeleted = paneId ? deletedRow(paneId) : undefined;
  const detail = useAutomationRead(paneId, { enabled: manageOn && !!paneId && selectedDeleted == null });
  // DALTON-HOOK(company-automations): a failed refetch keeps the last authorized detail. A 403 does not.
  const openDetail =
    paneId && !isForbiddenError(detail.error) && detail.data?.automation_id === paneId ? detail.data : null;
  // The company list and this detail are separate queries. Once the list is
  // refused, the cached company detail and its draft are hidden as well.
  const detailForbidden =
    (!!paneId && isForbiddenError(detail.error)) ||
    (companyForbidden && !!openDetail && isCompanyTask(openDetail));
  const detailTask = !detailForbidden ? openDetail : null;
  const pageRow = paneId ? pool.find((task) => task.automation_id === paneId) : undefined;
  // DALTON-HOOK(company-automations): a later successful detail for this same conflict fills the version explicit retry sends.
  const recoveredVersion = laterConflictVersion(
    conflict,
    paneId,
    detail,
    conflict && paneId === conflict.id
      ? queryClient.getQueryState(queryKeys.automations.readDetail(userId, conflict.id))?.dataUpdatedAt ?? 0
      : 0,
  );
  if (conflict && recoveredVersion != null) setConflict({ ...conflict, current: recoveredVersion });

  useEffect(() => {
    if (form?.kind !== 'edit') return;
    // DALTON-HOOK(company-automations): a company refusal closes that draft. A personal draft has no version here.
    // `editVersion` is set only when this draft belongs to a company task.
    // A company-list refusal drops that draft even if the stand-in pane has
    // already moved off it. A personal or research draft leaves it null.
    const lostCompanyDraft = companyForbidden && editVersion != null;
    if (!(detailForbidden && form.automationId === paneId) && !lostCompanyDraft) return;
    setForm(null);
    setConflict(null);
    setDraftDirty(false);
    setEditVersion(null);
  }, [detailForbidden, companyForbidden, editVersion, form, paneId]);

  const leaveForm = useCallback(
    (proceed: () => void) => {
      if (form && draftDirty) setPendingLeave(() => proceed);
      else proceed();
    },
    [form, draftDirty],
  );
  // A page tab switched or closed asks the same, since it unmounts the form.
  usePageTabLeaveGuard(form && draftDirty ? leaveForm : null);

  const scopeDenied = requestedScope === 'company' && !callerTierPending && (companyHiddenByTier || companyForbidden);
  const activeScope: ScopeName | null = scopeDenied ? 'personal' : requestedScope;
  useEffect(() => {
    if (view !== 'manage' || requestedScope !== 'company' || !scopeDenied) return;
    const params = new URLSearchParams(searchParams);
    params.set('scope', 'personal');
    if (params.get('view') !== 'feed' && params.get('view') !== 'manage') params.set('view', 'manage');
    setSearchParams(params, { replace: true });
  }, [view, requestedScope, scopeDenied, searchParams, setSearchParams]);

  const onRunsForbidden = useCallback(
    (automationId: string) => {
      forbidCompanyTaskReads(queryClient, userId, automationId);
    },
    [queryClient, userId],
  );

  // DALTON-HOOK(company-automations): leaving an open draft asks first. The view, task, and run stay in the URL.
  const navigateTo = useCallback(
    (next: AutomationsView, id: string | null, run: string | null = null) => {
      const params = new URLSearchParams(searchParams);
      params.set('view', next);
      if (id) params.set('id', id);
      else params.delete('id');
      if (id && run) params.set('run', run);
      else params.delete('run');
      storeView(next);
      setStoredView(next);
      setSearchParams(params, { replace: next === view });
    },
    [searchParams, setSearchParams, view],
  );

  const openAutomation = useCallback(
    (id: string | null) =>
      leaveForm(() => {
        setForm(null);
        setConflict(null);
        navigateTo('manage', id);
      }),
    [leaveForm, navigateTo],
  );

  // DALTON-HOOK(company-automations): opening a selected company run clears the config conflict before navigation.
  const openRun = useCallback(
    (id: string, run: string | null) =>
      leaveForm(() => {
        setForm(null);
        setConflict(null);
        navigateTo('manage', id, run);
      }),
    [leaveForm, navigateTo],
  );

  const changeView = useCallback(
    (next: AutomationsView) =>
      leaveForm(() => {
        setForm(null);
        setConflict(null);
        navigateTo(next, next === 'manage' ? selectedId : null);
      }),
    [leaveForm, navigateTo, selectedId],
  );

  const startCreate = useCallback(
    (template: TemplateId) =>
      leaveForm(() => {
        setConflict(null);
        setForm({ kind: 'create', template, nonce: Date.now() });
        if (view !== 'manage') navigateTo('manage', selectedId);
      }),
    [leaveForm, navigateTo, selectedId, view],
  );

  // DALTON-HOOK(company-automations): company writes use this detail version, never the list row's version.
  const writeVersion = detailTask && isCompanyTask(detailTask) ? configVersionOf(detailTask) : null;
  const taskById = useCallback(
    (id: string): ManageTask | null => {
      const deleted = deletedRow(id);
      if (deleted) return deleted;
      if (detailTask?.automation_id === id) return detailTask;
      return pool.find((task) => task.automation_id === id) ?? null;
    },
    [deletedRow, detailTask, pool],
  );

  // `?new=<template>` opens the create form, for a link from elsewhere (the
  // command palette's "New automation"). Consumed at once, so a reload or a
  // step back does not open a second form. Opened during render rather than
  // through `startCreate` in an effect, which would set state there and keep
  // the compiler off this page.
  const newTemplate = searchParams.get('new');
  const location = useLocation();
  const [newFrom, setNewFrom] = useState<string | null>(null);
  if (newTemplate && newFrom !== location.key) {
    setNewFrom(location.key);
    const template = AUTOMATION_TEMPLATES.find((tpl) => tpl.id === newTemplate)?.id ?? 'custom';
    // A fresh nonce without reading the clock in render: one past the form it replaces.
    leaveForm(() => setForm((prev) => ({ kind: 'create', template, nonce: (prev?.kind === 'create' ? prev.nonce : 0) + 1 })));
    setStoredView('manage');
  }
  useEffect(() => {
    if (!newTemplate) return;
    const params = new URLSearchParams(searchParams);
    params.delete('new');
    params.set('view', 'manage');
    storeView('manage');
    setSearchParams(params, { replace: true });
  }, [newTemplate, searchParams, setSearchParams]);

  const versionFor = useCallback(
    (id: string): number | null => {
      if (conflict?.id === id) return conflict.current;
      return editVersion;
    },
    [conflict, editVersion],
  );

  const rememberConflict = useCallback(
    async (id: string, err: unknown) => {
      const message = mutationErrorMessage(err, '');
      const remembered = queryClient.getQueryState(queryKeys.automations.readDetail(userId, id));
      // DALTON-HOOK(company-automations): a failed conflict refetch leaves retry off until a later successful detail for this same task.
      setConflict({
        id,
        message,
        current: null,
        seenUpdatedAt: remembered?.dataUpdatedAt ?? 0,
        seenData: remembered?.data,
      });
      const read = await detail.refetch();
      setConflict((current) => {
        if (!current || current.id !== id || !read.isSuccess || read.data?.automation_id !== id) return current;
        return { ...current, current: configVersionOf(read.data) };
      });
    },
    [detail, queryClient, userId],
  );

  const startEdit = useCallback(
    (task: ManageTask) => {
      if (isCompanyTask(task) && (detailTask?.automation_id !== task.automation_id || writeVersion == null)) return;
      setEditVersion(isCompanyTask(task) ? writeVersion : null);
      setConflict(null);
      setForm({ kind: 'edit', automationId: task.automation_id });
    },
    [detailTask, writeVersion],
  );

  const executeSubmission = useCallback(
    async (submission: FormSubmission, confirmationToken?: string) => {
      if (submission.kind === 'edit' && form?.kind === 'edit') {
        const id = form.automationId;
        const task = taskById(id);
        const company = !!task && isCompanyTask(task);
        let data: AutomationUpdatePayload & { expected_config_version?: number } = {
          ...submission.payload,
          ...(confirmationToken ? { report_delivery_confirmation_token: confirmationToken } : {}),
        };
        if (company) {
          const version = versionFor(id);
          if (version == null) return;
          // DALTON-HOOK(company-automations): company agent updates carry the detail version and no delivery config.
          data = companyAgentPatch(data, version);
        }
        try {
          await updateAutomation({ id, data });
          setForm(null);
          setConflict(null);
        } catch (err) {
          if (apiErrorStatus(err) === 409) await rememberConflict(id, err);
          throw err;
        }
        return;
      }
      if (submission.kind === 'create') {
        const payload = confirmationToken
          ? { ...submission.payload, report_delivery_confirmation_token: confirmationToken }
          : submission.payload;
        const created = await createAutomation(payload);
        setForm(null);
        if (created?.automation_id) navigateTo('manage', created.automation_id);
      }
    },
    [form, taskById, versionFor, updateAutomation, rememberConflict, createAutomation, navigateTo],
  );

  // DALTON-HOOK(report-delivery): precheck group / non-caller DM report_profile changes and require web confirmation card before POST/PATCH
  const handleSubmit = useCallback(
    async (submission: FormSubmission) => {
      if (hasCapability('channel_gateway')) {
        const editingTask =
          submission.kind === 'edit' && form?.kind === 'edit' ? taskById(form.automationId) : null;
        const originalMetadata =
          editingTask && !isScriptTask(editingTask) ? editingTask.metadata : null;
        const changedProfile = changedReportProfileForSubmit(
          submission.kind,
          submission.payload.metadata,
          originalMetadata,
        );
        if (changedProfile) {
          const action: 'create' | 'update' = submission.kind === 'create' ? 'create' : 'update';
          const confirmReq: ReportDeliveryConfirmRequest = {
            action,
            ...(action === 'update' && form?.kind === 'edit'
              ? {
                  automation_id: form.automationId,
                  expected_config_version:
                    editingTask && !isScriptTask(editingTask)
                      ? configVersionOf(editingTask) ?? undefined
                      : undefined,
                }
              : {}),
            name: submission.payload.name ?? (editingTask ? editingTask.name : undefined),
            instruction:
              submission.payload.instruction ??
              (editingTask && !isScriptTask(editingTask) ? editingTask.instruction : undefined),
            report_profile: changedProfile,
          };
          const { data: precheck } = await precheckReportDeliveryConfirmation(confirmReq);
          if (precheck.needs_confirmation) {
            setDeliveryConfirmError(null);
            setPendingDeliveryConfirm({
              submission,
              confirmReq: {
                ...confirmReq,
                expected_config_version: precheck.config_version ?? confirmReq.expected_config_version,
              },
              precheck,
            });
            return;
          }
        }
      }
      await executeSubmission(submission);
    },
    [hasCapability, form, taskById, executeSubmission],
  );

  const handleConfirmReportDelivery = useCallback(async () => {
    if (!pendingDeliveryConfirm) return;
    setDeliveryConfirmSubmitting(true);
    setDeliveryConfirmError(null);
    try {
      const { data: issued } = await issueReportDeliveryConfirmation(pendingDeliveryConfirm.confirmReq);
      await executeSubmission(
        pendingDeliveryConfirm.submission,
        issued.confirmation_token ?? undefined,
      );
      setPendingDeliveryConfirm(null);
    } catch (err) {
      setDeliveryConfirmError(mutationErrorMessage(err, t('automation:actionFailed')));
    } finally {
      setDeliveryConfirmSubmitting(false);
    }
  }, [pendingDeliveryConfirm, executeSubmission, t]);

  const submitScript = useCallback(
    async (id: string, patch: ScriptSchedulePatch) => {
      const version = versionFor(id);
      if (version == null) return;
      // DALTON-HOOK(company-automations): a script patch sends the detail version and only a changed cron or timezone.
      const data: CompanyScriptUpdatePayload = { expected_config_version: version };
      if (patch.cron_expression) data.cron_expression = patch.cron_expression;
      if (patch.timezone) data.timezone = patch.timezone;
      if (!data.cron_expression && !data.timezone) return;
      try {
        await updateScript({ id, data });
        setForm(null);
        setConflict(null);
      } catch (err) {
        if (apiErrorStatus(err) === 409) await rememberConflict(id, err);
        throw err;
      }
    },
    [versionFor, updateScript, rememberConflict],
  );

  const handleConfirmDelete = useCallback(async () => {
    if (!deleteTarget) return;
    const version = configVersionOf(deleteTarget);
    if (version == null) return;
    const id = deleteTarget.automation_id;
    try {
      await removeAutomation({ id, expectedConfigVersion: version });
      // The detail read of a deleted task is 404 and would keep this success. Drop it for both UUID and data: ids.
      queryClient.removeQueries({ queryKey: queryKeys.automations.readDetail(userId, id), exact: true });
      if (id === selectedId) navigateTo('manage', null);
      setDeleteTarget(null);
    } catch (err) {
      // Reported by the mutation hook. A conflict closes the confirm so the refreshed row can be read.
      if (apiErrorStatus(err) === 409) setDeleteTarget(null);
    }
  }, [deleteTarget, removeAutomation, navigateTo, selectedId, queryClient, userId]);

  const editing = form?.kind === 'edit' ? taskById(form.automationId) : null;
  const held = conflict && editing && conflict.id === editing.automation_id ? conflict : null;
  const formBlocked = !!editing && detailForbidden && editing.automation_id === paneId;

  const formHost: FormHost | null = useMemo(() => {
    if (!form || formBlocked) return null;
    if (form.kind === 'edit') {
      if (!editing) return null;
      if (isScriptTask(editing)) {
        return {
          kind: 'script',
          key: `script:${editing.automation_id}`,
          props: {
            // DALTON-HOOK(company-automations): the script form keeps its typed cron until this task changes.
            cronExpression: editing.cron_expression,
            timezone: editing.timezone,
            loading: busy,
            submitDisabled: !!held && held.current == null,
            submitLabel: held ? t('automation:retryWithCurrent') : undefined,
            notice: held ? (
              <ConfigConflictNotice
                message={held.message}
                version={held.current}
                schedule={{ cron: editing.cron_expression, timezone: editing.timezone }}
              />
            ) : undefined,
            onSubmit: (patch) => submitScript(editing.automation_id, patch),
            onCancel: () => {
              setForm(null);
              setConflict(null);
            },
            onDirtyChange: setDraftDirty,
          },
        };
      }
      if (homePending) return null;
      return {
        kind: 'agent',
        key: `edit:${editing.automation_id}`,
        props: {
          onSubmit: handleSubmit,
          onCancel: () => {
            setForm(null);
            setConflict(null);
          },
          onDirtyChange: setDraftDirty,
          loading: busy,
          submitDisabled: !!held && held.current == null,
          submitLabel: held ? t('automation:retryWithCurrent') : undefined,
          // DALTON-HOOK(company-automations): a company agent edit does not offer personal delivery.
          omitDelivery: isCompanyTask(editing),
          notice: held ? <ConfigConflictNotice message={held.message} version={held.current} /> : undefined,
          initialValues: automationToFormState(editing, homeZone, homeRow?.workspace_id),
          original: editing,
        },
      };
    }
    return {
      kind: 'agent',
      key: `create:${form.template}:${form.nonce}`,
      props: {
        onSubmit: handleSubmit,
        onCancel: () => setForm(null),
        onDirtyChange: setDraftDirty,
        loading: busy,
        initialValues: applyTemplate(form.template, t, homeZone),
        original: null,
      },
    };
  }, [form, formBlocked, editing, held, busy, submitScript, handleSubmit, homePending, homeZone, homeRow, t]);

  // DALTON-HOOK(company-automations): a ready detail stays up while another group is still loading its page.
  const selection = useMemo((): ManageSelection => {
    const linked = !!(selectedId || runId);
    if (paneId && detailForbidden && !selectedDeleted) return { kind: 'forbidden' };
    // The open bin's row wins over a detail cached before the delete.
    const task = selectedDeleted ?? detailTask ?? (!detailForbidden ? pageRow : undefined);
    if (task) return linked ? { kind: 'chosen', task, runId } : { kind: 'first', task };
    if (paneId && !selectedDeleted && (detail.isLoading || detail.isFetching)) return { kind: 'loading' };
    if (selectedId || runId) return { kind: 'missing', runId };
    if (!listsReady && !manageSettled.current) return { kind: 'loading' };
    return { kind: 'none' };
  }, [paneId, detailForbidden, selectedDeleted, detailTask, pageRow, detail.isLoading, detail.isFetching, listsReady, selectedId, runId]);

  const taskScope = useCallback((id: string): ScopeName | null => {
    const has = (tasks: readonly { automation_id: string }[] | undefined) =>
      !!tasks?.some((task) => task.automation_id === id);
    if (!hideCompany && (has(companyTasks) || has(companyDeleted.tasks))) return 'company';
    if (has(personalTasks) || has(personalDeleted.tasks)) return 'personal';
    if (has(researchTasks) || has(researchDeleted.tasks)) return 'research_tracking';
    // DALTON-HOOK(automations-ux): resolve scope for off-page attention items as well
    const pinned = attentionTasks.find((task) => task.automation_id === id);
    if (pinned && (pinned.scope === 'company' || pinned.scope === 'personal' || pinned.scope === 'research_tracking')) {
      return pinned.scope;
    }
    if (openDetail?.automation_id === id) {
      const scope = openDetail.scope;
      if (scope === 'company' || scope === 'personal' || scope === 'research_tracking') return scope;
    }
    return null;
  }, [hideCompany, companyTasks, personalTasks, researchTasks, attentionTasks, companyDeleted.tasks, personalDeleted.tasks, researchDeleted.tasks, openDetail]);

  const handleRestored = useCallback(
    (id: string) => {
      const scope = taskScope(id);
      if (!scope) return;
      setRecycleOpen((current) => ({ ...current, [scope]: false }));
    },
    [taskScope],
  );

  // DALTON-HOOK(automations-ux): build progressive load-more ScopePage descriptors from infinite scope queries
  const scopePage = (
    scope: ScopeName,
    titleKey: string,
    liveTasks: ScopePage['tasks'],
    liveQuery: ReturnType<typeof useAutomationReadInfiniteList>,
    forbidden: boolean,
    deletedQuery: ReturnType<typeof useAutomationReadInfiniteList>,
    scopeAttentionTotal: number,
  ): ScopePage => {
    const open = recycleOpen[scope] && !forbidden;
    const query = open ? deletedQuery : liveQuery;
    const tasks = open ? deletedQuery.tasks : liveTasks;
    const retained = !forbidden && query.hasData;
    return {
      scope,
      titleKey,
      tasks: retained ? tasks : [],
      total: retained ? query.total : 0,
      attentionTotal: open ? 0 : scopeAttentionTotal,
      hasMore: retained && query.hasNextPage,
      remaining: retained ? query.remaining : 0,
      isLoading: !forbidden && !retained && (query.isLoading || (query.isFetching && !query.isSuccess)),
      isLoadingMore: !forbidden && query.isFetchingNextPage,
      isLoadMoreError: !forbidden && retained && query.isFetchNextPageError,
      isForbidden: forbidden,
      isError: !forbidden && query.isError && !retained,
      // DALTON-HOOK(automations-ux): progressive in-group load-more callback and per-scope attention count
      onLoadMore: () => query.fetchNextPage(),
      recycleCount: !forbidden && deletedQuery.isSuccess ? deletedQuery.total : 0,
      recycleReady: !forbidden && deletedQuery.isSuccess,
      recycleOpen: open,
      showingDeleted: open,
      onToggleRecycle: () => setRecycleOpen((current) => ({ ...current, [scope]: !current[scope] })),
    };
  };

  const pages: ScopePage[] = [
    scopePage(
      'company',
      'automation:groupCompany',
      companyTasks,
      companyQuery,
      companyForbidden,
      companyDeleted,
      companyAttentionCount,
    ),
    scopePage(
      'personal',
      'automation:groupMine',
      personalTasks,
      personalQuery,
      personalForbidden,
      personalDeleted,
      personalAttentionCount,
    ),
    scopePage(
      'research_tracking',
      'automation:groupResearch',
      researchTasks,
      researchQuery,
      researchForbidden,
      researchDeleted,
      researchAttentionCount,
    ),
  ].filter((page) => page.scope !== 'company' || !hideCompany);

  const visibleCount = companyTasks.length + personalTasks.length + researchTasks.length + attentionTasks.length;
  const deletedCount =
    (companyHiddenByTier || companyForbidden ? 0 : companyDeleted.total) +
    (personalForbidden ? 0 : personalDeleted.total) +
    (researchForbidden ? 0 : researchDeleted.total);
  const binsSettled =
    (companyHiddenByTier || companyForbidden || companyDeleted.isSuccess || companyDeleted.isError) &&
    (personalForbidden || personalDeleted.isSuccess || personalDeleted.isError) &&
    (researchForbidden || researchDeleted.isSuccess || researchDeleted.isError);
  // DALTON-HOOK(company-automations): starters only when every visible group loaded empty on its real page.
  // A refused company list hides that group. Another failed read keeps its group.
  // A recycle bin with rows keeps the groups too, so those rows can be restored.
  const liveEmptySuccess =
    !callerTierPending &&
    (companyHiddenByTier || companyQuery.isSuccess) &&
    personalQuery.isSuccess &&
    researchQuery.isSuccess &&
    visibleCount === 0;
  const waitingForBins = manageOn && !selectedId && !runId && liveEmptySuccess && !binsSettled;
  const successfulEmpty = liveEmptySuccess && binsSettled && deletedCount === 0;
  let body: React.ReactNode;
  if (view === 'feed') {
    if (error && automations.length === 0) {
      body = (
        <div className="automations-scroll">
          <div className="automations-frame">
            <ListError>{t('automation:loadFailed')}</ListError>
          </div>
        </div>
      );
    } else {
      const feedState = listLoading || (runsPending && automations.length > 0) ? 'loading' : automations.length === 0 ? 'empty' : 'feed';
      body = (
        <RememberedScroll memoryKey="page:automations:feed">
          <div className="automations-frame">
            <SwapCell as="div" swapKey={feedState}>
              {feedState === 'loading' ? (
                <FeedSkeleton />
              ) : feedState === 'empty' ? (
                <Starters onPick={startCreate} />
              ) : (
                <FeedView
                  automations={automations}
                  readings={readings}
                  onOpenAutomation={openAutomation}
                  onOpenRun={openRun}
                  onManage={() => changeView('manage')}
                  onNew={startCreate}
                />
              )}
            </SwapCell>
          </div>
        </RememberedScroll>
      );
    }
  } else if (!selectedId && !runId && ((!listsReady && !manageSettled.current) || waitingForBins)) {
    // DALTON-HOOK(company-automations): the first manage load uses a page skeleton. A later page of one group does not.
    body = (
      <div className="automations-scroll">
        <div className="automations-frame">
          <ListSkeleton rows={5} />
        </div>
      </div>
    );
  } else if (!selectedId && !runId && successfulEmpty) {
    body = (
      <div className="automations-scroll">
        <div className="automations-frame">
          {formHost?.kind === 'agent' ? (
            <div className="automation-form-pane automations-zero-form">
              <h2 className="title-font automation-form-title">{t('automation:newAutomation')}</h2>
              <AutomationInlineForm key={formHost.key} {...formHost.props} />
            </div>
          ) : (
            <Starters onPick={startCreate} />
          )}
        </div>
      </div>
    );
  } else {
    // DALTON-HOOK(automations-ux): pass pinned attention tasks and pagination meta alongside progressive scope pages.
    body = (
      <div className="automations-frame automations-frame-fill">
        <ManageView
          pages={pages}
          attentionTasks={attentionTasks}
          attentionMeta={attentionMeta}
          readings={readings}
          selection={selection}
          writeVersion={writeVersion}
          onSelect={openAutomation}
          onOpenRun={openRun}
          form={formHost}
          onEdit={startEdit}
          onDelete={setDeleteTarget}
          onRunsForbidden={onRunsForbidden}
          onRestored={handleRestored}
          activeScope={activeScope}
        />
      </div>
    );
  }

  return (
    <div className="automations-page">
      <div className="chrome-drag-strip" aria-hidden="true" />
      <div className="automations-frame">
        {/* DALTON-HOOK(automations-ux): unify header census with manage groups and keep view switcher for company-only members */}
        <AutomationsHeader
          automations={automations}
          loading={listLoading || (!manageOn && loaded && automations.length === 0 && companyProbeOn && companyQuery.isLoading)}
          view={view}
          onViewChange={changeView}
          onNew={startCreate}
          censusOverride={manageOn && manageSettled.current ? manageCensus : null}
          hasCompanyTasks={hasCompanyTasks}
        />
      </div>
      <div className="automations-body">{body}</div>

      <ConfirmDeleteDialog
        open={!!deleteTarget}
        onOpenChange={(open: boolean) => !open && setDeleteTarget(null)}
        onConfirm={handleConfirmDelete}
        automationName={deleteTarget?.name}
        loading={busy}
      />

      {/* DALTON-HOOK(report-delivery): web confirmation card before submitting group or non-caller DM report_profile */}
      <ReportDeliveryConfirmDialog
        open={!!pendingDeliveryConfirm}
        precheck={pendingDeliveryConfirm?.precheck ?? null}
        loading={deliveryConfirmSubmitting || busy}
        error={deliveryConfirmError}
        onCancel={() => {
          setPendingDeliveryConfirm(null);
          setDeliveryConfirmError(null);
        }}
        onConfirm={handleConfirmReportDelivery}
      />

      <ConfirmDialog
        open={!!pendingLeave}
        title={t('automation:discardDraftTitle')}
        message={t('automation:discardDraftMessage')}
        confirmLabel={t('automation:discardDraft')}
        onConfirm={() => {
          const proceed = pendingLeave;
          setPendingLeave(null);
          setDraftDirty(false);
          proceed?.();
        }}
        onOpenChange={(open) => {
          if (!open) setPendingLeave(null);
        }}
      />
    </div>
  );
}
