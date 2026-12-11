// DALTON-HOOK(company-automations): a company script has schedule controls and no agent actions.
import React, { useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { EyeOff, Pause, Pencil, Play, RotateCcw, Trash2, Undo2 } from 'lucide-react'; // DALTON-HOOK(automations-ux)
import { HeaderButton, ListSkeleton } from '@/components/mcp/McpPrimitives';
import { useCapabilities } from '@/hooks/useCapabilities'; // DALTON-HOOK(automations-ux)
import { useLocale } from '@/hooks/useLocale';
import { formatTimezoneName } from '@/lib/format'; // DALTON-HOOK(ui-unify)
import type { ScriptAutomationRead } from '@/types/automation';
import { useModificationHistory } from '../hooks/useModificationHistory';
import { useAutomationExecutionReads } from '../hooks/useAutomationReads';
import { useAutomationMutations } from '../hooks/useAutomationMutations';
import { cronToHuman } from '../utils/cron'; // DALTON-HOOK(ui-unify)
import { formatDeliveryFailureReason } from '@/lib/dalton/executionDelivery';
import { scriptDeliveryPollMs } from '../utils/polling';
import { formatDateTimeShort } from '../utils/time';
import { isCompanyTask, isDeletedTask, isForbiddenError, runStatusKey, scriptCanDismiss, scriptStatusLabelKey } from '../utils/taskKind'; // DALTON-HOOK(automations-ux)
import { DeletedMeta, ModificationHistory, RecordTabs, RollbackDialog } from './ModificationHistory';
// DALTON-HOOK(dalton-notify): render per-script push notification settings in detail inspector
import { AutomationNotifySection } from '@/components/dalton/AutomationNotifySection';
// DALTON-HOOK(execution-data-gaps): render data-incomplete tag and inline gap list on script runs
import { ExecutionDataGapsBadge, ExecutionDataGapsList } from '@/components/dalton/ExecutionDataGaps';
import './AutomationInspector.css';

interface ScriptInspectorProps {
  script: ScriptAutomationRead;
  runId: string | null;
  /** Detail `config_version`. Pause, resume, and save stay off until it is known. */
  configVersion: number | null;
  onEdit: (script: ScriptAutomationRead) => void;
  onDelete: (script: ScriptAutomationRead) => void;
  /** Company run list returned 403. The page clears that task's cached reads. */
  onRunsForbidden: (automationId: string) => void;
  /** After a recycle-bin restore succeeds. The page closes that group's bin. */
  onRestored?: () => void;
}

export default function ScriptInspector({ script, runId, configVersion, onEdit, onDelete, onRunsForbidden, onRestored }: ScriptInspectorProps) {
  const { t } = useTranslation();
  const { deliveryDismissSupported = false } = useCapabilities();
  const locale = useLocale();
  const { pause, resume, dismiss, busy } = useAutomationMutations();
  const deleted = isDeletedTask(script);
  const history = useModificationHistory(script, isCompanyTask(script), onRunsForbidden, onRestored);
  const runs = useAutomationExecutionReads(script.automation_id, {
    limit: 20,
    offset: 0,
    enabled: !deleted,
    refetchInterval: (data) =>
      scriptDeliveryPollMs((data?.executions ?? []).filter((run) => run.engine_kind === 'script')),
  });
  const runsForbidden = isCompanyTask(script) && isForbiddenError(runs.error);
  useEffect(() => {
    if (runsForbidden) onRunsForbidden(script.automation_id);
  }, [runsForbidden, onRunsForbidden, script.automation_id]);
  const statusKey = scriptStatusLabelKey(script);
  const versionReady = configVersion != null;
  const canPause = script.enabled && !script.paused_by_user;
  const canResume = !script.enabled || script.paused_by_user;
  const canDismiss = scriptCanDismiss(script, { allowDeliveryDismiss: deliveryDismissSupported });
  const target = () => (configVersion == null ? null : { id: script.automation_id, expectedConfigVersion: configVersion });
  const executions = runs.data?.executions ?? [];
  const opened = runId ? executions.find((run) => run.automation_execution_id === runId) ?? null : null;

  if (runsForbidden || history.historyForbidden) {
    return (
      <article className="automation-inspector">
        <p className="automations-quiet-note">{t('automation:detailForbidden')}</p>
      </article>
    );
  }

  return (
    <article className="automation-inspector">
      <div className="automations-kicker">
        {t('automation:taskScript')}
        {statusKey ? ` · ${t(statusKey)}` : script.status ? ` · ${script.status}` : ''}
      </div>
      <h2 className="title-font automation-inspector-title">{script.name}</h2>
      {deleted && <DeletedMeta deletedAt={script.deleted_at} deletedBy={script.deleted_by} />}
      <dl className="automation-details">
        <dt>{t('automation:scriptStatus')}</dt>
        <dd>{statusKey ? t(statusKey) : script.status}</dd>
        <dt>{t('automation:scriptCron')}</dt>
        {/* DALTON-HOOK(ui-unify): render human-readable schedule and timezone name */}
        <dd title={script.cron_expression}>{cronToHuman(script.cron_expression, t, locale)}</dd>
        <dt>{t('automation:scriptTimezone')}</dt>
        <dd title={script.timezone}>{formatTimezoneName(script.timezone, locale)}</dd>
        {script.next_run_at && (
          <>
            <dt>{t('automation:scriptNextRun')}</dt>
            <dd>{formatDateTimeShort(script.next_run_at, locale)}</dd>
          </>
        )}
        {script.last_run_at && (
          <>
            <dt>{t('automation:scriptLastRun')}</dt>
            <dd>{formatDateTimeShort(script.last_run_at, locale)}</dd>
          </>
        )}
        {configVersion != null && (
          <>
            <dt>{t('automation:versionLabel')}</dt>
            <dd className="automation-mono">{configVersion}</dd>
          </>
        )}
      </dl>

      {deleted ? (
        <div className="automation-inspector-actions">
          <HeaderButton
            variant="primary"
            icon={RotateCcw}
            disabled={busy || history.version == null}
            onClick={() => void history.restoreTask()}
          >
            {busy ? t('automation:restoring') : t('automation:restoreTask')}
          </HeaderButton>
        </div>
      ) : (
      <div className="automation-inspector-actions">
        {canPause && (
          <HeaderButton
            variant="secondary"
            icon={Pause}
            disabled={busy || !versionReady}
            onClick={() => {
              const id = target();
              if (id) pause.mutate(id);
            }}
          >
            {t('automation:pause')}
          </HeaderButton>
        )}
        {canResume && (
          <HeaderButton
            variant="secondary"
            icon={Play}
            disabled={busy || !versionReady}
            onClick={() => {
              const id = target();
              if (id) resume.mutate(id);
            }}
          >
            {t('automation:resume')}
          </HeaderButton>
        )}
        {canDismiss && script.last_execution && (
          <HeaderButton
            variant="secondary"
            icon={EyeOff}
            disabled={busy}
            title={t('automation:dismissHint')}
            onClick={() =>
              dismiss.mutate({
                automationId: script.automation_id,
                executionId: script.last_execution!.automation_execution_id,
              })
            }
          >
            {t('automation:dismiss')}
          </HeaderButton>
        )}
        <HeaderButton variant="secondary" icon={Pencil} disabled={!versionReady} onClick={() => onEdit(script)}>
          {t('automation:edit')}
        </HeaderButton>
        {history.prevVersion != null && (
          <HeaderButton
            variant="secondary"
            icon={Undo2}
            disabled={busy || history.version == null}
            onClick={() => history.setRollbackOpen(true)}
          >
            {t('automation:rollbackButton', { version: history.prevVersion })}
          </HeaderButton>
        )}
        <HeaderButton
          variant="ghost"
          icon={Trash2}
          className="ml-auto hover:text-(color:--color-icon-danger)"
          disabled={busy || history.version == null}
          onClick={() => onDelete(script)}
        >
          {t('automation:moveToRecycle')}
        </HeaderButton>
      </div>
      )}

      {/* DALTON-HOOK(dalton-notify): per-script notification switch, targets, and content description */}
      <AutomationNotifySection automation={script} expectedConfigVersion={configVersion} />

      <section className="automation-inspector-section">
        <RecordTabs value={history.recordTab} onChange={history.setRecordTab} />
        {history.recordTab === 'history' ? (
          <ModificationHistory
            history={history.history}
            loading={history.historyLoading}
            failed={history.historyFailed}
            prevVersion={history.prevVersion}
            onRollback={history.version == null ? null : () => history.setRollbackOpen(true)}
          />
        ) : (
        <>
        {runId && !opened && !runs.isLoading && <p className="automations-quiet-note">{t('automation:runNotFound')}</p>}
        {runs.isLoading ? (
          <ListSkeleton rows={2} />
        ) : executions.length === 0 && !script.last_execution ? (
          <p className="automations-quiet-note">{t('automation:noRunsForThis')}</p>
        ) : (
          <ul className="automation-details">
            {(executions.length > 0 ? executions : script.last_execution ? [script.last_execution] : []).map((run) => {
              const delivery = run.delivery_summary;
              const deliveryLabel =
                run.status === 'succeeded' && delivery
                  ? delivery.status === 'failed'
                    ? t('automation:deliveryStatusFailed')
                    : delivery.status === 'partial_failed'
                      ? t('automation:deliveryStatusPartialFailed')
                      : delivery.status === 'retrying'
                        ? t('automation:deliveryStatusRetrying')
                        : null
                  : null;
              const deliveryReason =
                delivery && (delivery.status === 'failed' || delivery.status === 'partial_failed')
                  ? formatDeliveryFailureReason(delivery.failure_code, delivery.failure_reason, t)
                  : null;
              return (
                <li key={run.automation_execution_id} className="automation-mono">
                  {runStatusKey(run.status) ? t(runStatusKey(run.status)!) : run.status}
                  {deliveryLabel ? ` · ${deliveryLabel}` : ''}
                  {deliveryReason ? ` (${deliveryReason})` : ''}
                  {run.started_at ? ` · ${formatDateTimeShort(run.started_at, locale)}` : ''}
                  {run.completed_at ? ` · ${formatDateTimeShort(run.completed_at, locale)}` : ''}
                  {/* DALTON-HOOK(execution-data-gaps): append data-incomplete badge and inline gap list */}
                  <ExecutionDataGapsBadge run={run} className="ml-1.5" />
                  <ExecutionDataGapsList run={run} className="mt-1.5" />
                </li>
              );
            })}
          </ul>
        )}
        </>
        )}
      </section>

      <RollbackDialog
        open={history.rollbackOpen}
        version={history.prevVersion}
        snapshot={history.targetSnapshot}
        ready={history.snapshotReady}
        pending={history.snapshotPending}
        loading={busy}
        onOpenChange={history.setRollbackOpen}
        onConfirm={() => void history.confirmRollback()}
      />
    </article>
  );
}
