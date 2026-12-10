import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ChevronDown } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { apiErrorDetail } from '@/api/errors';
import { Button } from '@/components/ui/button';
import { Disclosure } from '@/components/ui/Disclosure';
import { Input } from '@/components/ui/input';
import { Select } from '@/components/ui/select';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useLocale } from '@/hooks/useLocale';
import { useAllWorkspaces } from '@/hooks/useAllWorkspaces';
import { formatTimestamp } from '@/lib/format';
import {
  useDaltonBudget,
  useDaltonBudgetToday,
  useDeleteDaltonTaskCap,
  useUpdateDaltonBudget,
  useUpsertDaltonTaskCap,
} from '../../hooks/useOpenClaw';
import type { DaltonBudgetSettings } from '../../utils/daltonApi';
import { SettingRow } from '@/pages/Settings/components/SettingsLayout';
import {
  DaltonActionConfirmButton,
  DaltonInlineNotice,
  DaltonItemRow,
  DaltonKeyValueGrid,
  DaltonKeyValueList,
  DaltonLoadingRow,
  DaltonRefreshButton,
  DaltonSettingsCard,
  DaltonStatusBadge,
} from '@/components/dalton/primitives';

function formatUsd(n: number | null | undefined): string {
  const val = typeof n === 'number' && Number.isFinite(n) ? n : 0;
  return `$${val.toFixed(2)}`;
}

/**
 * Personal daily USD budget & per-workspace task cap settings card.
 * Scoped to the current signed-in user per `/api/v1/dalton/budget*` backend routes.
 */
export function DaltonBudgetCard() {
  const { t } = useTranslation();
  const locale = useLocale();
  const { isAdmin } = useCallerIdentity();

  const budgetQuery = useDaltonBudget(true);
  const todayQuery = useDaltonBudgetToday(true);
  const workspacesQuery = useAllWorkspaces({ includeHome: false });
  const updateBudget = useUpdateDaltonBudget();
  const upsertCap = useUpsertDaltonTaskCap();
  const deleteCap = useDeleteDaltonTaskCap();

  const [dailyCapInput, setDailyCapInput] = useState('');
  const [defaultTaskCapInput, setDefaultTaskCapInput] = useState('');
  const [unattendedCashCapInput, setUnattendedCashCapInput] = useState('');
  const [companyUnattendedCashCapInput, setCompanyUnattendedCashCapInput] = useState('');
  const [unattendedCashCapDirty, setUnattendedCashCapDirty] = useState(false);
  const [companyUnattendedCashCapDirty, setCompanyUnattendedCashCapDirty] = useState(false);
  const [newMemberCapInput, setNewMemberCapInput] = useState('');

  const [selectedWorkspaceId, setSelectedWorkspaceId] = useState('');
  const [wsCapInput, setWsCapInput] = useState('');
  const [capError, setCapError] = useState<string | null>(null);
  const [budgetSaved, setBudgetSaved] = useState(false);
  const [budgetError, setBudgetError] = useState<string | null>(null);
  const [runsOpen, setRunsOpen] = useState(false);

  const settings = budgetQuery.data;
  const today = todayQuery.data;
  const workspaces = useMemo(() => {
    const items = workspacesQuery.data?.workspaces ?? [];
    return items.filter((w) => !w.is_home);
  }, [workspacesQuery.data?.workspaces]);

  // What the inputs were last set from: the loaded budget, then each save's response.
  // A save sends only the fields that differ from it. A ref, read only when saving,
  // so setting it never re-renders.
  const baselineRef = useRef<DaltonBudgetSettings | null>(null);

  const applySettings = useCallback((loaded: DaltonBudgetSettings) => {
    baselineRef.current = loaded;
    setDailyCapInput(
      loaded.daily_cap_usd != null ? String(loaded.daily_cap_usd) : '0',
    );
    setDefaultTaskCapInput(
      loaded.default_task_cap_usd != null ? String(loaded.default_task_cap_usd) : '',
    );
    setUnattendedCashCapInput(
      loaded.unattended_cash_daily_cap_usd != null
        ? String(loaded.unattended_cash_daily_cap_usd)
        : '2',
    );
    if (loaded.company_unattended_cash_daily_cap_usd !== undefined) {
      setCompanyUnattendedCashCapInput(
        loaded.company_unattended_cash_daily_cap_usd != null
          ? String(loaded.company_unattended_cash_daily_cap_usd)
          : '10',
      );
    } else {
      setCompanyUnattendedCashCapInput('');
    }
    setNewMemberCapInput(
      loaded.new_member_daily_cap_usd != null ? String(loaded.new_member_daily_cap_usd) : '',
    );
    setUnattendedCashCapDirty(false);
    setCompanyUnattendedCashCapDirty(false);
  }, []);

  useEffect(() => {
    if (settings) applySettings(settings);
  }, [settings, applySettings]);

  const cashFallbackEnabled = settings?.unattended_cash_fallback_enabled === true;
  const showCompanyCashCap =
    cashFallbackEnabled &&
    (isAdmin || settings?.company_unattended_cash_daily_cap_usd !== undefined);
  // The backend returns the team value to admins only.
  const showNewMemberCap = settings?.new_member_daily_cap_usd !== undefined;

  const handleSaveBudget = async () => {
    setBudgetSaved(false);
    setBudgetError(null);
    const baseline = baselineRef.current;
    const parsedDaily = Number(dailyCapInput.trim() || '0');
    if (!Number.isFinite(parsedDaily) || parsedDaily < 0) {
      setBudgetError(t('settings:dalton.budget.errors.invalidCap'));
      return;
    }
    // Personal fields are sent only when changed, so saving a team value alone
    // leaves the caller's own budget untouched.
    const dailyChanged = parsedDaily !== (baseline?.daily_cap_usd ?? 0);
    let parsedTaskCap: number | null = null;
    if (defaultTaskCapInput.trim() !== '') {
      const n = Number(defaultTaskCapInput.trim());
      if (!Number.isFinite(n) || n <= 0) {
        setBudgetError(t('settings:dalton.budget.errors.invalidTaskCap'));
        return;
      }
      parsedTaskCap = n;
    }
    const taskCapChanged = parsedTaskCap !== (baseline?.default_task_cap_usd ?? null);
    let parsedUnattendedCashCap: number | undefined;
    if (cashFallbackEnabled && unattendedCashCapDirty) {
      const trimmed = unattendedCashCapInput.trim();
      if (trimmed !== '') {
        const n = Number(trimmed);
        if (!Number.isFinite(n) || n < 0) {
          setBudgetError(t('settings:dalton.budget.errors.invalidCap'));
          return;
        }
        if (
          baseline?.unattended_cash_daily_cap_usd == null ||
          n !== baseline.unattended_cash_daily_cap_usd
        ) {
          parsedUnattendedCashCap = n;
        }
      }
    }
    let parsedCompanyUnattendedCashCap: number | undefined;
    if (cashFallbackEnabled && showCompanyCashCap && companyUnattendedCashCapDirty) {
      const trimmed = companyUnattendedCashCapInput.trim();
      if (trimmed !== '') {
        const n = Number(trimmed);
        if (!Number.isFinite(n) || n < 0) {
          setBudgetError(t('settings:dalton.budget.errors.invalidCap'));
          return;
        }
        if (
          baseline?.company_unattended_cash_daily_cap_usd == null ||
          n !== baseline.company_unattended_cash_daily_cap_usd
        ) {
          parsedCompanyUnattendedCashCap = n;
        }
      }
    }
    let parsedNewMemberCap: number | null | undefined;
    if (showNewMemberCap) {
      const trimmed = newMemberCapInput.trim();
      let n: number | null = null;
      if (trimmed !== '') {
        n = Number(trimmed);
        if (!Number.isFinite(n) || n < 0) {
          setBudgetError(t('settings:dalton.budget.errors.invalidCap'));
          return;
        }
      }
      if (n !== (baseline?.new_member_daily_cap_usd ?? null)) {
        parsedNewMemberCap = n;
      }
    }
    try {
      const saved = await updateBudget.mutateAsync({
        ...(dailyChanged ? { daily_cap_usd: parsedDaily } : {}),
        ...(taskCapChanged ? { default_task_cap_usd: parsedTaskCap } : {}),
        ...(parsedUnattendedCashCap !== undefined
          ? { unattended_cash_daily_cap_usd: parsedUnattendedCashCap }
          : {}),
        ...(parsedCompanyUnattendedCashCap !== undefined
          ? { company_unattended_cash_daily_cap_usd: parsedCompanyUnattendedCashCap }
          : {}),
        ...(parsedNewMemberCap !== undefined
          ? { new_member_daily_cap_usd: parsedNewMemberCap }
          : {}),
      });
      applySettings(saved);
      setBudgetSaved(true);
    } catch (err) {
      const detail = apiErrorDetail(err);
      setBudgetError(
        typeof detail === 'string' && detail.trim()
          ? detail
          : t('settings:dalton.budget.errors.saveFailed'),
      );
    }
  };

  const handleUpsertCap = async () => {
    setCapError(null);
    if (!selectedWorkspaceId) {
      setCapError(t('settings:dalton.budget.errors.selectWorkspace'));
      return;
    }
    const rawCap = wsCapInput.trim();
    if (!rawCap) {
      setCapError(t('settings:dalton.budget.errors.emptyCap'));
      return;
    }
    const parsed = Number(rawCap);
    if (!Number.isFinite(parsed) || parsed <= 0) {
      setCapError(t('settings:dalton.budget.errors.invalidTaskCap'));
      return;
    }
    try {
      await upsertCap.mutateAsync({
        scopeKind: 'workspace',
        scopeId: selectedWorkspaceId,
        capUsd: parsed,
      });
      setWsCapInput('');
    } catch {
      setCapError(t('settings:dalton.budget.errors.saveFailed'));
    }
  };

  const handleDeleteCap = async (scopeId: string) => {
    setCapError(null);
    try {
      await deleteCap.mutateAsync({ scopeKind: 'workspace', scopeId });
    } catch {
      setCapError(t('settings:dalton.budget.errors.deleteFailed'));
    }
  };

  const gateEnabled = today?.budget_gate_enabled !== false;
  const runs = today?.runs ?? [];
  const taskCaps = settings?.task_caps ?? [];
  const capCount = settings?.daily_cap_usd ?? today?.cap_usd ?? 0;

  return (
    <DaltonSettingsCard
      id="dalton-budget"
      testId="dalton-budget-card"
      title={t('settings:dalton.budget.title')}
      description={t('settings:dalton.budget.description')}
      layout="padded"
      bodyClassName="space-y-5"
      action={
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          {today && (
            <DaltonStatusBadge
              dot
              tone={gateEnabled ? 'success' : 'warning'}
              label={
                gateEnabled
                  ? t('settings:dalton.budget.gateOnLabel')
                  : t('settings:dalton.budget.gateOffLabel')
              }
            />
          )}
          <DaltonRefreshButton
            busy={budgetQuery.isFetching || todayQuery.isFetching}
            onClick={() => {
              void budgetQuery.refetch();
              void todayQuery.refetch();
            }}
          />
        </div>
      }
    >
      {budgetQuery.isLoading && todayQuery.isLoading ? (
        <DaltonLoadingRow label={t('dalton.common.loading')} />
      ) : budgetQuery.isError ? (
        <DaltonInlineNotice tone="error">{t('dalton.common.loadFailed')}</DaltonInlineNotice>
      ) : (
        <>
          <DaltonKeyValueGrid
            columns={2}
            items={[
              {
                testId: 'dalton-budget-cash-today',
                label: t('settings:dalton.budget.todayCashLabel'),
                value: `${formatUsd(today?.spent_usd)} / ${formatUsd(capCount)}`,
                hint: t('settings:dalton.budget.todayCashNote'),
              },
              {
                testId: 'dalton-budget-sub-today',
                label: t('settings:dalton.budget.todaySubEquivLabel'),
                value: formatUsd(today?.subscription_notional_usd),
              },
            ]}
          />

          {today && !gateEnabled && (
            <DaltonInlineNotice tone="warning" testId="dalton-budget-gate-off">
              {isAdmin ? t('settings:dalton.budget.gateOffAdminDesc') : t('settings:dalton.budget.gateOffMemberDesc')}
            </DaltonInlineNotice>
          )}

          <div
            className="rounded-md border divide-y"
            style={{
              borderColor: 'var(--color-border-muted)',
              backgroundColor: 'var(--color-bg-elevated)',
            }}
          >
            <SettingRow
              id="dalton-budget-daily-cap"
              label={t('settings:dalton.budget.dailyCapLabel')}
              description={t('settings:dalton.budget.dailyCapHint')}
              htmlFor="dalton-budget-daily-cap-input"
            >
              <Input
                id="dalton-budget-daily-cap-input"
                type="number"
                min="0"
                step="0.5"
                value={dailyCapInput}
                onChange={(e) => {
                  setDailyCapInput(e.target.value);
                  setBudgetSaved(false);
                }}
                className="w-full md:w-36 h-9 md:h-8 text-xs tabular-nums"
              />
            </SettingRow>

            <SettingRow
              id="dalton-budget-task-cap"
              label={t('settings:dalton.budget.defaultTaskCapLabel')}
              description={t('settings:dalton.budget.defaultTaskCapHint')}
              htmlFor="dalton-budget-task-cap-input"
            >
              <Input
                id="dalton-budget-task-cap-input"
                type="number"
                min="0"
                step="0.5"
                placeholder="—"
                value={defaultTaskCapInput}
                onChange={(e) => {
                  setDefaultTaskCapInput(e.target.value);
                  setBudgetSaved(false);
                }}
                className="w-full md:w-36 h-9 md:h-8 text-xs tabular-nums"
              />
            </SettingRow>

            {cashFallbackEnabled && (
              <SettingRow
                id="dalton-budget-unattended-cash-cap"
                label={t('settings:dalton.budget.unattendedCashCapLabel')}
                description={t('settings:dalton.budget.unattendedCashCapHint')}
                htmlFor="dalton-budget-unattended-cash-cap-input"
              >
                <Input
                  id="dalton-budget-unattended-cash-cap-input"
                  data-testid="dalton-budget-unattended-cash-cap-input"
                  type="number"
                  min="0"
                  step="0.5"
                  value={unattendedCashCapInput}
                  onChange={(e) => {
                    setUnattendedCashCapInput(e.target.value);
                    setUnattendedCashCapDirty(true);
                    setBudgetSaved(false);
                  }}
                  className="w-full md:w-36 h-9 md:h-8 text-xs tabular-nums"
                />
              </SettingRow>
            )}

            {showCompanyCashCap && (
              <SettingRow
                id="dalton-budget-company-unattended-cash-cap"
                label={t('settings:dalton.budget.companyUnattendedCashCapLabel')}
                description={t('settings:dalton.budget.companyUnattendedCashCapHint')}
                htmlFor="dalton-budget-company-unattended-cash-cap-input"
              >
                <Input
                  id="dalton-budget-company-unattended-cash-cap-input"
                  data-testid="dalton-budget-company-unattended-cash-cap-input"
                  type="number"
                  min="0"
                  step="1"
                  value={companyUnattendedCashCapInput}
                  onChange={(e) => {
                    setCompanyUnattendedCashCapInput(e.target.value);
                    setCompanyUnattendedCashCapDirty(true);
                    setBudgetSaved(false);
                  }}
                  className="w-full md:w-36 h-9 md:h-8 text-xs tabular-nums"
                />
              </SettingRow>
            )}

            {showNewMemberCap && (
              <SettingRow
                id="dalton-budget-new-member-cap"
                label={t('settings:dalton.budget.newMemberDailyCapLabel')}
                description={t('settings:dalton.budget.newMemberDailyCapHint')}
                htmlFor="dalton-budget-new-member-cap-input"
              >
                <Input
                  id="dalton-budget-new-member-cap-input"
                  data-testid="dalton-budget-new-member-cap-input"
                  type="number"
                  min="0"
                  step="1"
                  value={newMemberCapInput}
                  onChange={(e) => {
                    setNewMemberCapInput(e.target.value);
                    setBudgetSaved(false);
                  }}
                  className="w-full md:w-36 h-9 md:h-8 text-xs tabular-nums"
                />
              </SettingRow>
            )}
          </div>

          <div className="flex flex-wrap items-center justify-between gap-3">
            <p className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
              {t('settings:dalton.budget.byokCashNote')}
            </p>
            <div className="flex items-center gap-2">
              {budgetSaved && (
                <DaltonStatusBadge tone="success" label={t('settings:dalton.budget.saved')} />
              )}
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="h-8 text-xs"
                disabled={updateBudget.isPending}
                onClick={() => void handleSaveBudget()}
                data-testid="dalton-budget-save"
              >
                {updateBudget.isPending ? t('dalton.common.saving') : t('dalton.common.save')}
              </Button>
            </div>
          </div>

          {budgetError && (
            <DaltonInlineNotice tone="error">{budgetError}</DaltonInlineNotice>
          )}

          {/* Per-workspace task cap overrides using workspace dropdown */}
          <div className="space-y-2.5 pt-2 border-t" style={{ borderColor: 'var(--color-border-muted)' }}>
            <div>
              <h4 className="text-xs font-medium" style={{ color: 'var(--color-text-primary)' }}>
                {t('settings:dalton.budget.workspaceCapsTitle')}
              </h4>
              <p className="text-xs mt-0.5" style={{ color: 'var(--color-text-tertiary)' }}>
                {t('settings:dalton.budget.workspaceCapsDesc')}
              </p>
            </div>

            {workspaces.length === 0 ? (
              <DaltonInlineNotice tone="info">
                {t('settings:dalton.budget.noWorkspacesAvailable')}
              </DaltonInlineNotice>
            ) : (
              <div className="flex flex-wrap items-center gap-2">
                <Select
                  value={selectedWorkspaceId}
                  onChange={(e) => setSelectedWorkspaceId(e.target.value)}
                  aria-label={t('settings:dalton.budget.workspaceSelectPlaceholder')}
                  data-testid="dalton-budget-workspace-select"
                  className="w-full md:w-56 h-9 md:h-8 text-xs"
                >
                  <option value="">{t('settings:dalton.budget.workspaceSelectPlaceholder')}</option>
                  {workspaces.map((ws) => (
                    <option key={ws.workspace_id} value={ws.workspace_id}>
                      {ws.name}
                    </option>
                  ))}
                </Select>

                <Input
                  type="number"
                  min="0"
                  step="0.5"
                  placeholder={t('settings:dalton.budget.workspaceCapPlaceholder')}
                  value={wsCapInput}
                  onChange={(e) => setWsCapInput(e.target.value)}
                  data-testid="dalton-budget-workspace-cap-input"
                  className="h-9 md:h-8 w-full md:w-44 text-xs tabular-nums"
                />

                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="h-8 text-xs"
                  disabled={upsertCap.isPending}
                  onClick={() => void handleUpsertCap()}
                  data-testid="dalton-budget-workspace-cap-save"
                >
                  {t('settings:dalton.budget.addOrUpdateCap')}
                </Button>
              </div>
            )}

            {capError && <DaltonInlineNotice tone="error">{capError}</DaltonInlineNotice>}

            {taskCaps.length > 0 && (
              <DaltonKeyValueList>
                {taskCaps.map((cap) => {
                  const matchedWs = workspaces.find((w) => w.workspace_id === cap.scope_id);
                  const displayName = cap.scope_name || matchedWs?.name || cap.scope_id;
                  return (
                    <DaltonItemRow
                      key={`${cap.scope_kind}:${cap.scope_id}`}
                      title={displayName}
                      trailing={
                        <div className="flex flex-wrap items-center gap-2">
                          <span
                            className="text-xs font-medium tabular-nums"
                            style={{ color: 'var(--color-text-secondary)' }}
                          >
                            {t('settings:dalton.budget.capUnit', { amount: cap.cap_usd.toFixed(2) })}
                          </span>
                          <DaltonActionConfirmButton
                            label={t('settings:dalton.budget.removeCapLabel')}
                            confirmTitle={t('settings:dalton.budget.removeCapTitle')}
                            confirmMessage={t('settings:dalton.budget.removeCapConfirm', {
                              name: displayName,
                            })}
                            confirmLabel={t('dalton.common.delete')}
                            busy={deleteCap.isPending}
                            onConfirm={() => handleDeleteCap(cap.scope_id)}
                            testId={`dalton-budget-cap-delete-${cap.scope_id}`}
                          />
                        </div>
                      }
                    />
                  );
                })}
              </DaltonKeyValueList>
            )}
          </div>

          {/* Collapsible today spend ledger */}
          <div className="pt-2 border-t" style={{ borderColor: 'var(--color-border-muted)' }}>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-8 px-1.5 text-xs gap-1"
              onClick={() => setRunsOpen((v) => !v)}
              data-testid="dalton-budget-runs-toggle"
            >
              <ChevronDown
                className={`h-3.5 w-3.5 transition-transform ${runsOpen ? 'rotate-180' : ''}`}
              />
              <span>{t('settings:dalton.budget.runsTitle', { count: runs.length })}</span>
            </Button>

            <Disclosure open={runsOpen}>
              <div className="mt-2">
                <DaltonKeyValueList
                  isEmpty={runs.length === 0}
                  empty={t('settings:dalton.budget.runsEmpty')}
                >
                  {runs.map((run) => {
                    const matchedWs = workspaces.find((w) => w.workspace_id === run.workspace_id);
                    const statusLabel =
                      run.state === 'open'
                        ? t('settings:dalton.budget.statusActive')
                        : run.state === 'released'
                          ? t('settings:dalton.budget.statusRolledBack')
                          : t('settings:dalton.budget.statusFinalized');
                    const statusTone =
                      run.state === 'open'
                        ? 'accent'
                        : run.state === 'settled'
                          ? 'success'
                          : 'neutral';
                    return (
                      <DaltonItemRow
                        key={run.run_ref}
                        title={
                          <span className="text-xs font-mono">
                            {matchedWs?.name ?? run.run_ref.slice(0, 12)}
                          </span>
                        }
                        meta={formatTimestamp(run.created_at, locale)}
                        trailing={
                          <div className="flex items-center gap-2">
                            <DaltonStatusBadge tone={statusTone} label={statusLabel} />
                            <span className="text-xs tabular-nums font-medium">
                              {formatUsd(run.charge_usd)}
                            </span>
                          </div>
                        }
                      />
                    );
                  })}
                </DaltonKeyValueList>
              </div>
            </Disclosure>
          </div>
        </>
      )}
    </DaltonSettingsCard>
  );
}
