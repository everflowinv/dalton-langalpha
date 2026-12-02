// DALTON-HOOK(company-automations): scope and engine decide which actions a task offers.
import { AlertCircle, AlertTriangle, Clock, Pause } from 'lucide-react';
import { apiErrorStatus } from '@/api/errors';
import type { Automation, AutomationRead, ScriptAutomationRead } from '@/types/automation';
import {
  automationGroup,
  isAutomationRunning,
  needsAttention,
  type AutomationActionOptions,
  type AutomationCensus,
  type AutomationGroup,
  type StatusUi,
} from './status';

export type ManageTask = Automation | AutomationRead;

const DANGER_COLOR = 'var(--color-icon-danger)';
const ACCENT_COLOR = 'var(--color-accent-primary)';
const MUTED_COLOR = 'var(--color-text-tertiary)';

export function isForbiddenError(error: unknown): boolean {
  return apiErrorStatus(error) === 403;
}

/** True for a script read. An older agent row has no `engine_kind` and stays an agent. */
export function isScriptTask(task: ManageTask | null | undefined): task is ScriptAutomationRead {
  if (task == null || !('engine_kind' in task)) return false;
  return task.engine_kind === 'script';
}

export function isCompanyTask(task: ManageTask | null | undefined): boolean {
  return !!task && 'scope' in task && task.scope === 'company';
}

/** The detail's `config_version` when it can be sent as `expected_config_version`. */
export function configVersionOf(task: { config_version?: unknown } | null | undefined): number | null {
  const value = task?.config_version;
  return typeof value === 'number' && Number.isInteger(value) && value >= 1 ? value : null;
}

/** True when the row is in the recycle bin. A missing or blank timestamp is a live row. */
export function isDeletedTask(task: { deleted_at?: unknown } | null | undefined): boolean {
  return typeof task?.deleted_at === 'string' && task.deleted_at.length > 0;
}

/** Agent rows, including a list row that has no `engine_kind`. Scripts are left out. */
export function asAutomations(tasks: readonly ManageTask[]): Automation[] {
  const agents: Automation[] = [];
  for (const task of tasks) {
    if (!isScriptTask(task)) agents.push(task);
  }
  return agents;
}

/** Script configuration status. The latest run's status is not a substitute. */
export function scriptStatusLabelKey(task: ScriptAutomationRead): string | null {
  if (task.paused_by_user || task.status === 'paused') return 'automation:statePaused';
  if (task.status === 'disabled' || task.enabled === false) return 'automation:stateDisabled';
  if (task.status === 'active' || task.enabled) return 'automation:statusActive';
  return null;
}

export function isScriptRunning(task: ScriptAutomationRead): boolean {
  const status = task.last_execution?.status;
  return status === 'running' || status === 'pending' || status === 'starting' || status === 'queued';
}

export function isScriptWaiting(task: ScriptAutomationRead): boolean {
  return task.last_execution?.status === 'waiting';
}

export function isScriptPaused(task: ScriptAutomationRead): boolean {
  return task.paused_by_user || task.status === 'paused';
}

function isScriptRunFailed(task: ScriptAutomationRead): boolean {
  const status = task.last_execution?.status;
  return status === 'failed' || status === 'timed_out' || status === 'timeout';
}

function isScriptDeliveryFailed(task: ScriptAutomationRead): boolean {
  const dStatus = task.last_execution?.delivery_summary?.status;
  return dStatus === 'failed' || dStatus === 'partial_failed';
}

export function scriptNeedsAttention(task: ScriptAutomationRead): boolean {
  if (isScriptPaused(task) || isScriptRunning(task)) return false;
  if (task.last_execution?.dismissed_at) return false;
  if (task.status === 'disabled' || task.enabled === false) return true;
  if (isScriptRunFailed(task)) return true;
  if (isScriptDeliveryFailed(task)) return true;
  return false;
}

export function scriptCanDismiss(
  task: ScriptAutomationRead,
  options?: AutomationActionOptions,
): boolean {
  const allowDeliveryDismiss = options?.allowDeliveryDismiss ?? true;
  if (!scriptNeedsAttention(task) || !task.last_execution || task.last_execution.dismissed_at) {
    return false;
  }
  return isScriptRunFailed(task) || (allowDeliveryDismiss && isScriptDeliveryFailed(task));
}

/** Status glyph and label for a company data script row. */
export function scriptStatusUi(task: ScriptAutomationRead): StatusUi {
  if (isScriptWaiting(task)) {
    return { labelKey: 'automation:stateWaiting', Icon: Clock, color: ACCENT_COLOR };
  }
  if (isScriptRunning(task)) {
    return { labelKey: 'automation:stateRunning', Icon: null, live: true, color: ACCENT_COLOR };
  }
  if (isScriptPaused(task)) {
    return { labelKey: 'automation:statePaused', Icon: Pause, color: MUTED_COLOR };
  }
  const dismissed = Boolean(task.last_execution?.dismissed_at);
  if (task.status === 'disabled' || task.enabled === false) {
    return dismissed
      ? { labelKey: 'automation:stateDisabled', Icon: Pause, color: MUTED_COLOR }
      : { labelKey: 'automation:stateDisabled', Icon: AlertCircle, color: DANGER_COLOR, danger: true };
  }
  if (!dismissed && isScriptRunFailed(task)) {
    return { labelKey: 'automation:stateLastRunFailed', Icon: AlertCircle, color: DANGER_COLOR, danger: true };
  }
  if (!dismissed && isScriptDeliveryFailed(task)) {
    return { labelKey: 'automation:deliveryStatusFailed', Icon: AlertTriangle, color: DANGER_COLOR, danger: true };
  }
  return { labelKey: 'automation:statusActive', Icon: null, color: MUTED_COLOR };
}

export function taskNeedsAttention(task: ManageTask): boolean {
  return isScriptTask(task) ? scriptNeedsAttention(task) : needsAttention(task);
}

/** Single grouping function shared by top bar census, scope headers, and Paused subgroups. */
export function taskGroup(task: ManageTask): AutomationGroup {
  if (!isScriptTask(task)) return automationGroup(task);
  if (scriptNeedsAttention(task)) return 'attention';
  if (!isScriptRunning(task) && (isScriptPaused(task) || task.status === 'disabled' || task.enabled === false)) {
    return 'paused';
  }
  return 'scheduled';
}

/** Running tasks counted in top bar and matched by the "运行中" filter pill. */
export function taskIsLive(task: ManageTask): boolean {
  return isScriptTask(task) ? isScriptRunning(task) : isAutomationRunning(task);
}

/** Instant client-side search across task name, ticker symbol, description, and script id. */
export function taskMatchesSearch(task: ManageTask, rawQuery: string): boolean {
  const q = rawQuery.trim().toLowerCase();
  if (!q) return true;
  if (task.name.toLowerCase().includes(q)) return true;
  if (task.automation_id.toLowerCase().includes(q)) return true;
  if (!isScriptTask(task)) {
    const symbol = task.trigger_config?.symbol;
    if (symbol && symbol.toLowerCase().includes(q)) return true;
    if (task.description && task.description.toLowerCase().includes(q)) return true;
  }
  return false;
}

/** Unified census across agent and script tasks, derived directly from `taskGroup` and `taskIsLive`. */
export function manageTaskCensus(
  tasks: readonly ManageTask[],
  options?: { attentionTotalOverride?: number },
): AutomationCensus {
  const census: AutomationCensus = { running: 0, attention: 0, scheduled: 0, watching: 0, paused: 0, off: 0, finished: 0 };
  for (const task of tasks) {
    if (taskIsLive(task)) census.running += 1;
    const group = taskGroup(task);
    if (group === 'attention') census.attention += 1;
    else if (group === 'scheduled') census.scheduled += 1;
    else if (group === 'watching') census.watching += 1;
    else if (group === 'paused') census.paused += 1;
    else if (group === 'finished') census.finished += 1;
  }
  if (options?.attentionTotalOverride != null) {
    census.attention = Math.max(census.attention, options.attentionTotalOverride);
  }
  return census;
}

/** Translation key for a known run status. Unknown words are shown unchanged. */
export function runStatusKey(status: string): string | null {
  switch (status) {
    case 'succeeded':
      return 'automation:runSucceeded';
    case 'timed_out':
    case 'timeout':
      return 'automation:runTimedOut';
    case 'failed':
      return 'automation:runFailed';
    case 'running':
      return 'automation:runRunning';
    case 'pending':
      return 'automation:runQueued';
    case 'completed':
      return 'automation:runCompleted';
    case 'skipped':
      return 'automation:runSkipped';
    case 'waiting':
      return 'automation:runWaiting';
    default:
      return null;
  }
}
