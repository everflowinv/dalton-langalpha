<<<<<<< HEAD
import type {
  Automation,
  AutomationPayload,
  AutomationUpdatePayload,
  PriceCondition,
  PriceTriggerConfig,
  // DALTON-HOOK(report-delivery): optional report_profile config carried by the automation form
  ReportProfileConfig,
  TriggerType,
} from '@/types/automation';
import type { ComposerScope } from '@/components/ui/chat-input.types';
// DALTON-HOOK(report-delivery): extract and compare metadata.report_profile
import { extractReportProfile, reportProfilesEqual, serializeReportProfileForPayload } from '@/lib/dalton/reportProfileUtils';
=======
import type { Automation, AutomationPayload, AutomationUpdatePayload, BaseTriggerType, TriggerType } from '@/types/automation';
import type { ComposerScope } from '@/components/ui/chat-input.types';
import type { TriggerBody } from '@/packs/slots/automationForms';
import type { PackAutomationFormFields } from '@/packs/wire';
>>>>>>> upstream/main
import { deviceTimezone } from '@/lib/deviceTimezone';
import { DEFAULT_CRON } from './cron';
import { rezone } from './moments';
import { runsInHome } from './place';
<<<<<<< HEAD
import { MIN_COOLDOWN_MINUTES, isIndexSymbol, isPctCondition, isValidSymbol, normalizeSymbol } from './price';
// DALTON-HOOK(watchlist): detect Richard owner-watchlist company automations for metadata.watchlist_owner_user_id editing
import { isOwnerWatchlistCompanyTask } from '@/lib/dalton/industryReportRadar';
=======
import { INSTRUCTION_RULES, triggerForm } from './triggerForms';
import { TRIGGER_CHOICES, isBaseTriggerType } from './triggerKinds';
>>>>>>> upstream/main

// ── Form State ─────────────────────────────────────────────

/** The Chief of Staff as the form holds it, in the composer's word for that
 *  scope. Only a save turns it into Home's id, so the form never waits on
 *  Home to open. */
export const ALL_WORKSPACES = 'all' satisfies ComposerScope;

/** The form as it is edited: these fields, and the ones the packs' trigger
 *  editors add (`PackAutomationFormFields`). */
interface BaseFormState {
  name: string;
  description: string;
  trigger_type: TriggerType;
  cron_expression: string;
  timezone: string;
  next_run_at: string;
  /** Where it runs: ALL_WORKSPACES, a workspace's id, or empty until the
   *  reader picks one. */
  place: string;
  // DALTON-HOOK(automation-model): per-automation model selection
  llm_model: string | null;
  // DALTON-HOOK(automation-effort): per-automation reasoning effort override
  reasoning_effort: string | null;
  instruction: string;
  thread_strategy: Automation['thread_strategy'];
  max_failures: number;
  /** Every channel the automation delivers to. The form offers one of Slack
   *  or Discord, but the agent can set others, and an edit keeps them. */
  delivery_methods: string[];
<<<<<<< HEAD
  price_symbol: string;
  price_condition_type: PriceCondition['type'];
  price_value: string;
  price_reference: NonNullable<PriceCondition['reference']>;
  price_retrigger_mode: Retrigger;
  price_cooldown_minutes: string;
  // DALTON-HOOK(report-delivery): optional metadata.report_profile edited in the form
  report_profile?: ReportProfileConfig | null;
  // DALTON-HOOK(watchlist): optional metadata.watchlist_owner_user_id for company automations
  watchlist_owner_user_id?: string;
=======
>>>>>>> upstream/main
}

export type FormState = BaseFormState & PackAutomationFormFields;

export type FormPatch = <K extends keyof FormState>(key: K, value: FormState[K]) => void;

/** Each pack type's fields, as a new form holds them, after the base ones. */
function packDefaults(): Partial<FormState> {
  return Object.assign({}, ...TRIGGER_CHOICES.map(({ id }) => triggerForm(id)?.defaults));
}

export const INITIAL_FORM: FormState = {
  name: '',
  description: '',
  trigger_type: 'cron',
  // The builder's own starting schedule, so a form nobody touched reads as
  // untouched rather than as changed by the builder filling it in.
  cron_expression: DEFAULT_CRON,
  timezone: deviceTimezone(),
  next_run_at: '',
  place: '',
  // DALTON-HOOK(automation-model): default to account default model (null)
  llm_model: null,
  // DALTON-HOOK(automation-effort): default to unset (null)
  reasoning_effort: null,
  instruction: '',
  thread_strategy: 'continue',
  max_failures: 3,
  delivery_methods: [],
  ...packDefaults(),
} as FormState;

/** `homeId` is Home's id, which a row in Home names, so the row opens on All
 *  workspaces. */
export function automationToFormState(automation: Automation, timezone = deviceTimezone(), homeId?: string): FormState {
  // Every pack type's fields, so the form keeps one shape: the automation's
  // own type reads them from it, and the rest start as a new form's.
  const packFields = TRIGGER_CHOICES.map(({ id }) => {
    const kind = triggerForm(id);
    return kind && id === automation.trigger_type ? { ...kind.defaults, ...kind.read(automation) } : kind?.defaults;
  });
  return {
    name: automation.name,
    description: automation.description ?? '',
    trigger_type: automation.trigger_type,
    cron_expression: automation.cron_expression ?? '',
    timezone: automation.timezone || timezone,
    // The instant as the server sent it. Cutting it to a wall-clock string
    // read UTC digits back as local time and moved the run by the offset.
    next_run_at: automation.next_run_at ?? '',
    place: runsInHome(automation, homeId) ? ALL_WORKSPACES : automation.workspace_id ?? '',
    // DALTON-HOOK(automation-model): backfill saved llm_model
    llm_model: automation.llm_model ?? null,
    // DALTON-HOOK(automation-effort): backfill saved reasoning_effort
    reasoning_effort: automation.reasoning_effort ?? null,
    instruction: automation.instruction,
    thread_strategy: automation.thread_strategy,
    max_failures: automation.max_failures,
    delivery_methods: automation.delivery_config?.methods ?? [],
<<<<<<< HEAD
    price_symbol: tc?.symbol ?? '',
    price_condition_type: condition?.type ?? 'price_above',
    price_value: condition?.value != null ? String(condition.value) : '',
    price_reference: condition?.reference ?? 'previous_close',
    price_retrigger_mode: mode === 'recurring' || mode === 'cooldown' ? 'recurring' : 'one_shot',
    price_cooldown_minutes: cooldown ? String(Math.round(cooldown / 60)) : '',
    // DALTON-HOOK(report-delivery): backfill saved metadata.report_profile when present
    ...(extractReportProfile(automation.metadata) ? { report_profile: extractReportProfile(automation.metadata) } : {}),
    // DALTON-HOOK(watchlist): backfill saved metadata.watchlist_owner_user_id only for Richard owner-watchlist company automations
    ...(isOwnerWatchlistCompanyTask(automation)
      ? {
          watchlist_owner_user_id:
            typeof automation.metadata?.watchlist_owner_user_id === 'string'
              ? automation.metadata.watchlist_owner_user_id.trim()
              : '',
        }
      : {}),
  };
=======
    ...Object.assign({}, ...packFields),
  } as FormState;
>>>>>>> upstream/main
}

/** A new zone for the form. A one-time run keeps the time it reads: 2:15 PM
 *  stays 2:15 PM in the new zone, so the moment itself moves. */
export function withZone(form: FormState, timezone: string): FormState {
  const at = form.trigger_type === 'once' && form.next_run_at ? new Date(form.next_run_at) : null;
  const moved = at && !Number.isNaN(at.getTime()) ? rezone(at, form.timezone, timezone).toISOString() : form.next_run_at;
  return { ...form, timezone, next_run_at: moved };
}

/** Whether the form differs from what it opened with, which is what makes
 *  leaving it a loss worth asking about. */
export function isFormChanged(initial: FormState, form: FormState): boolean {
  // DALTON-HOOK(report-delivery): compare optional report_profile canonically
  if (!reportProfilesEqual(initial.report_profile ?? null, form.report_profile ?? null)) return true;
  // DALTON-HOOK(watchlist): compare optional company watchlist_owner_user_id trimmed
  if ((initial.watchlist_owner_user_id ?? '').trim() !== (form.watchlist_owner_user_id ?? '').trim()) return true;
  return (Object.keys(initial) as (keyof FormState)[]).some((key) => {
    if (key === 'report_profile' || key === 'watchlist_owner_user_id') return false;
    const a = initial[key];
    const b = form[key];
    if (Array.isArray(a) && Array.isArray(b)) return a.length !== b.length || a.some((v, i) => v !== b[i]);
    return a !== b;
  });
}

// ── Validation ─────────────────────────────────────────────

/** Where a form that cannot be saved goes wrong: the message to show, and
 *  the part of the form holding the field, so a folded part can open. */
export interface FormProblem {
  messageKey: string;
  section: 'when' | 'instruction' | 'more';
}

/** The instruction as it is saved, with what a pack's template leaves open filled in. */
function filledInstruction(form: FormState): string {
  return INSTRUCTION_RULES.reduce((text, rule) => rule.fill(form, text), form.instruction);
}

/**
 * The server's own rules, checked before the round trip so the reader gets
 * a sentence and the field instead of a 422. `initial` is what an edit
 * opened with: a one-time moment left alone is not the edit's to judge, so
 * a finished run can still be renamed. The place picker offers All
 * workspaces beside the workspaces, so a missing place is asked for as either.
 */
export function validateForm(
  form: FormState,
  now = Date.now(),
  initial?: FormState,
): FormProblem | null {
  if (form.trigger_type === 'once' && form.next_run_at !== initial?.next_run_at) {
    const at = Date.parse(form.next_run_at);
    if (Number.isNaN(at)) return { messageKey: 'automation:onceHint', section: 'when' };
    if (at <= now) return { messageKey: 'automation:oncePassed', section: 'when' };
  }
  const kindProblem = triggerForm(form.trigger_type)?.validate(form);
  if (kindProblem) return kindProblem;
  for (const rule of INSTRUCTION_RULES) {
    const problem = rule.check(form);
    if (problem) return problem;
  }
  if (!form.place) return { messageKey: 'agents.workspaceRequired', section: 'more' };
  return null;
}

// ── Payloads ───────────────────────────────────────────────

type Settings = Pick<
  AutomationPayload,
  'name' | 'workspace_id' | 'instruction' | 'thread_strategy' | 'max_failures' | 'delivery_config'
>;

/** What every save states, whatever starts the automation. `workspaceId` is
 *  where it runs, Home's id for the Chief of Staff. */
function settingsPayload(form: FormState, workspaceId: string): Settings {
  return {
    name: form.name,
    workspace_id: workspaceId,
    instruction: filledInstruction(form),
    thread_strategy: form.thread_strategy,
    max_failures: form.max_failures,
    delivery_config: { methods: form.delivery_methods },
  };
}

/** What starts the automation. A schedule and a moment are read in their
 *  zone, so the zone goes with them. A type nothing in this build claims
 *  says nothing, which an edit's patch reads as leaving it as it is. */
function triggerPayload(form: FormState): TriggerBody {
  switch (form.trigger_type) {
    case 'cron':
      return { cron_expression: form.cron_expression, timezone: form.timezone };
    case 'once':
      return form.next_run_at ? { next_run_at: new Date(form.next_run_at).toISOString(), timezone: form.timezone } : {};
    default:
      return triggerForm(form.trigger_type)?.body(form) ?? {};
  }
}

export function formStateToPayload(
  form: FormState,
  workspaceId: string,
  // DALTON-HOOK(automation-effort): distinguish omitted vs explicit null reasoning_effort on create
  options?: { explicitNullEffort?: boolean },
): AutomationPayload {
  return {
    ...settingsPayload(form, workspaceId),
    ...(form.description ? { description: form.description } : {}),
    // DALTON-HOOK(automation-model): include llm_model when selected
    ...(form.llm_model ? { llm_model: form.llm_model } : {}),
    // DALTON-HOOK(automation-effort): include reasoning_effort when set or explicitly cleared to follow default
    ...(form.reasoning_effort
      ? { reasoning_effort: form.reasoning_effort }
      : options?.explicitNullEffort
        ? { reasoning_effort: null }
        : {}),
    trigger_type: form.trigger_type,
    timezone: form.timezone,
    ...triggerPayload(form),
    // DALTON-HOOK(report-delivery): include metadata.report_profile when configured on create
    ...(form.report_profile && form.report_profile.profile.trim()
      ? {
          metadata: {
            report_profile: serializeReportProfileForPayload(form.report_profile),
          },
        }
      : {}),
  };
}

/** The fields each base type is built from. */
const BASE_TRIGGER_FIELDS: Record<BaseTriggerType, readonly (keyof FormState)[]> = {
  cron: ['cron_expression', 'timezone'],
  once: ['next_run_at', 'timezone'],
};

function triggerFields(type: TriggerType): readonly (keyof FormState)[] {
  if (isBaseTriggerType(type)) return BASE_TRIGGER_FIELDS[type];
  return triggerForm(type)?.fields ?? [];
}

/**
 * An edit as the patch the server applies: the settings every save restates,
 * and the trigger only where it changed. A schedule restated unchanged would
 * still make the server recompute the next run, and a pack's trigger is laid
 * over what the automation keeps (`TriggerForm.update`), since the form
 * may not show all of it. The description always goes, since an emptied one
 * is a change to clear it.
 */
export function formStateToUpdatePayload(
  form: FormState,
  initial: FormState,
  original: Automation,
  workspaceId: string,
): AutomationUpdatePayload {
<<<<<<< HEAD
  // DALTON-HOOK(watchlist): merge optional report_profile and watchlist_owner_user_id metadata updates cleanly
  const reportProfileChanged = !reportProfilesEqual(initial.report_profile ?? null, form.report_profile ?? null);
  const nextWatchlistOwner = (form.watchlist_owner_user_id ?? '').trim();
  const prevWatchlistOwner = (initial.watchlist_owner_user_id ?? '').trim();
  const watchlistOwnerChanged = nextWatchlistOwner !== prevWatchlistOwner;
  const nextMetadata: Record<string, unknown> | undefined =
    reportProfileChanged || watchlistOwnerChanged
      ? {
          ...(original.metadata && typeof original.metadata === 'object' ? original.metadata : {}),
          ...(reportProfileChanged
            ? {
                report_profile:
                  form.report_profile && form.report_profile.profile.trim()
                    ? serializeReportProfileForPayload(form.report_profile)
                    : null,
              }
            : {}),
          ...(watchlistOwnerChanged
            ? { watchlist_owner_user_id: nextWatchlistOwner || null }
            : {}),
        }
      : undefined;

  const payload: AutomationUpdatePayload = {
    ...settingsPayload(form, workspaceId),
    description: form.description,
    // DALTON-HOOK(automation-model): send llm_model only when changed (null clears override)
    ...(form.llm_model !== initial.llm_model ? { llm_model: form.llm_model } : {}),
    // DALTON-HOOK(automation-effort): send reasoning_effort only when changed (null clears override)
    ...(form.reasoning_effort !== initial.reasoning_effort ? { reasoning_effort: form.reasoning_effort } : {}),
    // DALTON-HOOK(report-delivery): send updated metadata.report_profile only when changed
    ...(nextMetadata ? { metadata: nextMetadata } : {}),
  };
  if (!TRIGGER_FIELDS[form.trigger_type].some((k) => form[k] !== initial[k])) return payload;
  const trigger = triggerPayload(form);
  const saved = original.trigger_config;
  if (trigger.trigger_config && saved) trigger.trigger_config = mergePriceConfig(saved, trigger.trigger_config, form, initial);
  return { ...payload, ...trigger };
=======
  const payload: AutomationUpdatePayload = { ...settingsPayload(form, workspaceId), description: form.description };
  if (!triggerFields(form.trigger_type).some((k) => form[k] !== initial[k])) return payload;
  const kind = triggerForm(form.trigger_type);
  return { ...payload, ...(kind ? kind.update(form, initial, original) : triggerPayload(form)) };
>>>>>>> upstream/main
}
