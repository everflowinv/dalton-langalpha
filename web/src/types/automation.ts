/** Automation types: the wire shapes of `/api/v1/automations*` (src/server/models/automation.py). */

import type { PackAutomationTriggers } from '@/packs/wire';
import type { ExecutionDataGap } from '@/lib/dalton/executionDataGaps'; // DALTON-HOOK(execution-data-gaps)

export interface DeliveryConfig {
  methods: string[];
}

/** `executing` is an automation a pack's trigger fired, mid-run; cron and
 *  once automations stay `active` while they run, and only their execution
 *  row says `running`. */
export type AutomationStatus = 'active' | 'paused' | 'completed' | 'disabled' | 'executing';

/** `waiting` is a firing held until the turn running in its thread ends, or
 *  until the computer its turn runs on can be reached (`wait_reason`);
 *  `skipped` is one that never ran, and is not a failure. */
export type ExecutionStatus = 'pending' | 'waiting' | 'running' | 'completed' | 'failed' | 'timeout' | 'skipped';

/** Why a run was skipped: the reader chose to, its thread stayed busy (or an
 *  earlier firing was already waiting), the server stopped mid-wait, the
 *  user's own computer it runs on could not be reached, or precheck skipped it. */
export type SkipReason = 'user' | 'thread_busy' | 'interrupted' | 'computer_unreachable' | 'precheck'; // DALTON-HOOK(precheck-label)

/** What a waiting run waits for: the turn running in its thread, the
 *  computer its turn runs on, or server capacity to open. Kept once the wait
 *  ends; null on a run that never waited, or from a server that predates it. */
export type WaitReason = 'thread_busy' | 'computer_unreachable' | 'capacity_limit'; // DALTON-HOOK(automation-capacity-retry)

/** A failed run's cause, where the server knows it: a usage limit refused
 *  the firing or paused its run (`error_message` is then the quota service's
 *  own words), a Claude plan's or another subscription's usage limit ended
 *  it, the model provider rejected the user's own key, the run failed
 *  on the server's side, or the server cut it off. Only the first two are the
 *  reader's to act on. */
export type FailureReason = 'usage_limit' | 'claude_plan' | 'plan_limit' | 'provider_auth' | 'server_error' | 'interrupted';

/** Why the server switched an automation off. Cleared by a resume. */
export type DisableReason = 'provider_auth' | 'max_failures';

/** The trigger types the server has with no pack. */
export type BaseTriggerType = 'cron' | 'once';

/** A base type, a pack's, or one this build has no word for (a newer
 *  server's, or a pack's the build does not carry). */
export type TriggerType = BaseTriggerType | keyof PackAutomationTriggers | (string & {});

/** What a pack's trigger keeps in `trigger_config`; a type nothing in the
 *  build claims keeps a record nobody here reads. */
export type TriggerConfig = PackAutomationTriggers[keyof PackAutomationTriggers] | Readonly<Record<string, unknown>>;

/** How a run's result reached a chat: the agent sent it, its final answer
 *  was posted for it, or a notice said the run didn't finish. */
export type DeliveryVia = 'agent' | 'fallback' | 'notice';

/** One delivery entry's outcome for a run. A run delivered through the
 *  messaging service names the chat it landed in, how, and why it failed;
 *  an older run carries only `method` and `success`. */
export interface DeliveryAttempt {
  /** The entry as the automation stores it. */
  method: string;
  success: boolean;
  address?: string | null;
  name?: string | null;
  via?: DeliveryVia | null;
  error?: string | null;
  // DALTON-HOOK(execution-delivery-status): persisted sender retry decision for failed attempts
  retrying?: boolean | null;
}

// DALTON-HOOK(execution-delivery-status): structured delivery summary attached by backend
export type ExecutionDeliveryStatus = 'delivered' | 'failed' | 'partial_failed' | 'retrying' | 'skipped';

export interface ExecutionDeliveryTarget {
  target?: string | null;
  channel?: string | null;
  name?: string | null;
  status: 'sent' | 'failed' | 'retrying';
  error_code?: string | null;
  error_message?: string | null;
  attempt_count?: number;
  max_attempts?: number;
}

export interface ExecutionDeliverySummary {
  status: ExecutionDeliveryStatus;
  total_targets: number;
  sent_count: number;
  failed_count: number;
  retrying_count: number;
  awaiting_receipt?: boolean;
  failure_code?: string | null;
  failure_reason?: string | null;
  failure_reasons?: string[];
  targets?: ExecutionDeliveryTarget[];
}

/** A chat an app offers as a delivery target. `kind` is e.g. `dm` or `channel`. */
export interface DeliveryChat {
  address: string;
  name: string;
  kind: string;
}

/** Where an app's bare entry lands now: this workspace's default output,
 *  the app's preferred chat, or the DM. */
export interface DeliveryDefault {
  address: string;
  name: string;
  via: 'workspace' | 'preferred' | 'dm';
}

export interface DeliveryApp {
  chats: DeliveryChat[];
  default: DeliveryDefault | null;
  error: string | null;
}

/** `GET /api/v1/automations/delivery-options`. `enabled` is false where no
 *  messaging service is connected, and then `apps` says nothing. */
export interface DeliveryOptions {
  enabled: boolean;
  apps: Record<string, DeliveryApp>;
  /** The workspace whose default chat an app-only entry follows. Null when
   *  the run has none: no workspace, or Home. */
  workspace_id: string | null;
}

/** One run as the server sends it: a list row's newest execution, an
 *  automation's history and the cross-automation feed all read the same
 *  columns. */
export interface AutomationExecution {
  automation_execution_id: string;
  automation_id: string;
  status: ExecutionStatus;
  conversation_thread_id: string | null;
  scheduled_at: string;
  started_at: string | null;
  completed_at: string | null;
  error_message: string | null;
  skip_reason: SkipReason | null;
  /** Absent from a server that predates it. */
  wait_reason?: WaitReason | null;
  failure_reason: FailureReason | null;
  delivery_result: DeliveryAttempt[] | null;
  // DALTON-HOOK(execution-delivery-status): aggregated delivery status across notify ledger and delivery_result
  delivery_summary?: ExecutionDeliverySummary | null;
  // DALTON-HOOK(execution-data-gaps): reported data gaps on this execution (null/absent when complete)
  data_gaps?: ExecutionDataGap[] | null;
  created_at: string;
  /** The start of the run's final answer, as plain text, when it gave one. */
  excerpt: string | null;
  /** When the reader dismissed this run's failure. Only a failed or timed
   *  out run can carry one. */
  dismissed_at: string | null;
}

export interface Automation {
  automation_id: string;
  user_id: string;
  name: string;
  description: string | null;

  trigger_type: TriggerType;
  cron_expression: string | null;
  timezone: string;
  trigger_config: TriggerConfig | null;

  next_run_at: string | null;
  last_run_at: string | null;

  instruction: string;
  /** Where it runs: Home's id for the Chief of Staff, else that workspace's. */
  workspace_id: string | null;
  llm_model: string | null;
  // DALTON-HOOK(automation-effort): optional per-automation reasoning effort override
  reasoning_effort?: string | null;

  thread_strategy: 'new' | 'continue';
  conversation_thread_id: string | null;

  status: AutomationStatus;
  max_failures: number;
  failure_count: number;
  disable_reason?: DisableReason | null;

  delivery_config: DeliveryConfig | null;
  metadata?: Record<string, unknown> | null;
  created_at: string;
  updated_at: string;
  /** Set while the task is in the recycle bin. Absent on a live row. */
  deleted_at?: string | null;
  /** Server config version; required by soft delete, restore and rollback. */
  config_version?: number;
  deleted_by?: string | null;

  last_execution: AutomationExecution | null;
  // DALTON-HOOK(dalton-notify): pushable category, effective value, source, and custom route targets returned by backend
  dalton_notify_category?: string | null;
  dalton_notify_effective?: boolean | null;
  dalton_notify_source?: string | null;
  dalton_notify_route_targets?: string[] | null;
  // DALTON-HOOK(automations-ux): report delivery and route confirmation warnings returned by backend
  report_delivery_warning?: string | null;
  route_warning?: string | null;
}

// DALTON-HOOK(report-delivery): structured metadata.report_profile shape & one-time confirmation credential
export interface ReportProfileConfig {
  profile: string;
  report_targets: string[];
  text_targets?: string[] | null;
  failure_targets?: string[] | null;
}

/** The settings the form writes: every field on a create, and the whole set
 *  again on an edit, which the server applies as a patch. */
export interface AutomationPayload {
  name: string;
  description?: string;
  trigger_type: TriggerType;
  cron_expression?: string;
  timezone: string;
  trigger_config?: TriggerConfig;
  next_run_at?: string;
  instruction: string;
  /** Home's id for the Chief of Staff, else the workspace's. */
  workspace_id: string;
  // DALTON-HOOK(automation-model): optional per-automation model override (null clears override)
  llm_model?: string | null;
  // DALTON-HOOK(automation-effort): optional per-automation reasoning effort override (null clears override)
  reasoning_effort?: string | null;
  thread_strategy: Automation['thread_strategy'];
  max_failures: number;
  delivery_config: DeliveryConfig;
  // DALTON-HOOK(report-delivery): optional metadata (including report_profile) and one-time confirmation credential
  metadata?: Record<string, unknown> | null;
  report_delivery_confirmation_token?: string;
}

/** What an edit sends, applied by the server as a patch: only the fields
 *  the edit changed need to be there. An automation keeps its kind of
 *  trigger for life, so there is no `trigger_type`. */
export type AutomationUpdatePayload = Partial<Omit<AutomationPayload, 'trigger_type'>>;

/** Schedule change for one company script. Unknown fields are refused.
 *  `expected_config_version` is the detail's current `config_version`. */
export interface CompanyScriptUpdatePayload {
  cron_expression?: string;
  timezone?: string;
  expected_config_version: number;
}

/** One entry of the cross-automation run feed: a run and the identity of
 *  the automation it belongs to. */
export interface AutomationRun extends AutomationExecution {
  automation_name: string;
  trigger_type: TriggerType;
  workspace_id: string | null;
}

/** A list or feed filter. Omitted on the request, the list stays the caller's
 *  own personal and research tasks and does not ask for company tasks. */
export type AutomationScope = 'personal' | 'research_tracking' | 'company';

/** Normalized list key. `null` is the omitted filter, not a fourth scope and
 *  not an empty string. */
export interface AutomationReadListQuery {
  scope: AutomationScope | null;
  status: string | null;
  limit: number;
  offset: number;
  /** Present only on a recycle-bin key. Live list keys omit it. */
  includeDeleted?: true;
}

/** Normalized feed key. `thread_id` null means the request left it off. */
export interface AutomationRunReadQuery {
  scope: AutomationScope | null;
  status: string | null;
  thread_id: string | null;
  limit: number;
  offset: number;
}

/** Normalized page key for one task's runs or its modification history. */
export interface AutomationReadPageQuery {
  limit: number;
  offset: number;
}

// DALTON-HOOK(company-automations): agent and script read models. Write payloads stay agent-only.

/** An agent task as the read API returns it. `last_execution` is the execution
 *  row from the list: it has no `engine_kind`. */
export interface AgentAutomationRead extends Automation {
  engine_kind: 'agent';
  scope: AutomationScope;
  notify_storage_mode: string;
  config_version: number;
  active_version: number;
  created_by: string | null;
  updated_by: string | null;
  additional_context: Record<string, unknown>[] | null;
}

/** One script run nested on a script task. Status stays the stored word
 *  (`succeeded`, `timed_out`, …). There is no conversation to open. */
export interface ScriptExecutionRead {
  automation_execution_id: string;
  automation_id: string;
  status: string;
  scheduled_at: string;
  created_at: string;
  engine_kind: 'script';
  conversation_thread_id: null;
  started_at: string | null;
  completed_at: string | null;
  exit_code: number | null;
  failure_reason: string | null;
  notify_status: string | null;
  // DALTON-HOOK(execution-delivery-status): aggregated delivery summary for script runs
  delivery_summary?: ExecutionDeliverySummary | null;
  // DALTON-HOOK(execution-data-gaps): reported data gaps on this script run (null/absent when complete)
  data_gaps?: ExecutionDataGap[] | null;
  triggered_by_user_id: string | null;
  log_tail: string | null;
  trigger_source: string | null;
  // DALTON-HOOK(automations-ux): viewer-scoped dismissal timestamp for company script runs
  dismissed_at?: string | null;
}

/** A company manifest script. Agent fields (instruction, trigger, user,
 *  workspace, model) are absent. `description` is always null. */
export interface ScriptAutomationRead {
  automation_id: string;
  name: string;
  status: string;
  enabled: boolean;
  paused_by_user: boolean;
  cron_expression: string;
  timezone: string;
  config_version: number;
  active_version: number;
  updated_at: string;
  notify_storage_mode: string;
  engine_kind: 'script';
  scope: 'company';
  description: null;
  next_run_at: string | null;
  last_run_at: string | null;
  updated_by: string | null;
  /** Set while the script is in the recycle bin. Absent on a live row. */
  deleted_at?: string | null;
  deleted_by?: string | null;
  dalton_notify_category: string | null;
  dalton_notify_effective: boolean | null;
  dalton_notify_source: string | null;
  dalton_notify_route_targets: string[] | null;
  last_execution: ScriptExecutionRead | null;
}

/** One task from the scoped list or the detail route. */
export type AutomationRead = AgentAutomationRead | ScriptAutomationRead;

/** An agent run in the feed or in one task's run page. */
export interface AgentAutomationRunRead extends AutomationRun {
  engine_kind: 'agent';
}

/** A script run in the feed or in one task's run page. `trigger_type` is
 *  absent. `workspace_id` and `excerpt` are null. */
export interface ScriptAutomationRunRead extends ScriptExecutionRead {
  automation_name: string;
  workspace_id: null;
  excerpt: null;
}

/** One row of the shared run page. */
export type AutomationRunRead = AgentAutomationRunRead | ScriptAutomationRunRead;

/** `{automations, total, truncated?}` from `GET /api/v1/automations`. */
export interface AutomationReadList {
  automations: AutomationRead[];
  /** Server total for the filter, not `automations.length`. */
  total: number;
  /** True when an unpaginated `status=attention` read hit the server hard cap. */
  truncated?: boolean;
}

/** `{executions, has_more}` from the feed and from one task's run page. */
export interface AutomationRunReadList {
  executions: AutomationRunRead[];
  /** Server flag. A short page can still have more, and a full page can be the last. */
  has_more: boolean;
}

/** One field's before and after on a modification-history entry. */
export interface AutomationFieldChange {
  old: unknown;
  new: unknown;
}

/** One stored version. Nullable columns stay nullable. */
export interface AutomationHistoryEntry {
  version: number;
  prev_version: number | null;
  restored_from_version: number | null;
  actor_user_id: string | null;
  changed_at: string | null;
  action: string;
  // DALTON-HOOK(company-task-channel-approval): server-recorded approval source ("web" or "channel_button")
  approved_via?: 'web' | 'channel_button' | null;
  changes: Record<string, AutomationFieldChange>;
  snapshot: Record<string, unknown>;
}

/** `GET /api/v1/automations/{id}/history`. */
export interface AutomationHistory {
  automation_id: string;
  scope: string;
  engine_kind: 'agent' | 'script';
  config_version: number;
  active_version: number;
  entries: AutomationHistoryEntry[];
  total: number;
  limit: number;
  offset: number;
}
