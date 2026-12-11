import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { ChevronDown, ChevronRight, RefreshCw, RotateCcw, Save } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { apiErrorDetailMessage, apiErrorStatus } from '@/api/errors';
import { Button } from '@/components/ui/button';
import { CheckboxChoice } from '@/components/ui/choice';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { SegmentedControl } from '@/components/ui/segmented-control';
import { Select } from '@/components/ui/select';
import { ToggleSwitch } from '@/components/ui/switch';
import {
  DaltonInlineNotice,
  DaltonLoadingRow,
  DaltonSettingsCard,
  DaltonStatusBadge,
} from '@/components/dalton/primitives';
import { useLocale } from '@/hooks/useLocale';
import { useUser } from '@/hooks/useUser';
import { currentTimezoneName, isKnownTimezone } from '@/lib/deviceTimezone';
import { formatTimezoneName } from '@/lib/format';
import { queryKeys } from '@/lib/queryKeys';
import {
  WATCHLIST_TIERS,
  previewWatchlistTierPolicy,
  reconcileWatchlist,
  resetWatchlistTierPolicy,
  updateWatchlistTierPolicy,
  useWatchlistTierPolicies,
  type WatchlistCronPreset,
  type WatchlistPreviewResponse,
  type WatchlistTier,
  type WatchlistTierPolicy,
} from '@/lib/dalton/watchlist';

interface LocalCronPreset {
  id: string;
  cron: string;
  labelKey: string;
}

const DEFAULT_WATCH_PRESETS: readonly LocalCronPreset[] = [
  { id: 'every_30m', cron: '*/30 6-20 * * 1-5', labelKey: 'settings:dalton.tierPolicies.watch.presets.every_30m' },
  { id: 'hourly', cron: '0 6-20 * * 1-5', labelKey: 'settings:dalton.tierPolicies.watch.presets.hourly' },
  { id: 'every_2h', cron: '0 6-20/2 * * 1-5', labelKey: 'settings:dalton.tierPolicies.watch.presets.every_2h' },
  { id: 'premarket_daily', cron: '30 7 * * 1-5', labelKey: 'settings:dalton.tierPolicies.watch.presets.premarket_daily' },
];

const DEFAULT_DELTA_PRESETS: readonly LocalCronPreset[] = [
  { id: 'daily_trading', cron: '0 11 * * 2-6', labelKey: 'settings:dalton.tierPolicies.delta.presets.daily_trading' },
  { id: 'twice_weekly', cron: '0 11 * * 3,6', labelKey: 'settings:dalton.tierPolicies.delta.presets.twice_weekly' },
  { id: 'weekly', cron: '0 11 * * 6', labelKey: 'settings:dalton.tierPolicies.delta.presets.weekly' },
];

const WATCH_PRESET_KEY_BY_ID: Record<string, string> = Object.fromEntries(
  DEFAULT_WATCH_PRESETS.map((p) => [p.id, p.labelKey]),
);
const DELTA_PRESET_KEY_BY_ID: Record<string, string> = Object.fromEntries(
  DEFAULT_DELTA_PRESETS.map((p) => [p.id, p.labelKey]),
);

const MOVE_THRESHOLD_PRESETS = ['4', '6', '8'] as const;
type MoveThresholdPreset = (typeof MOVE_THRESHOLD_PRESETS)[number];
const EARNINGS_STAGE_ORDER = ['tm3', 't0', 'tp1'] as const;

function normalizeTimezone(tz: string | null | undefined): string | null {
  const trimmed = typeof tz === 'string' ? tz.trim() : '';
  if (!trimmed) return null;
  return isKnownTimezone(trimmed) ? currentTimezoneName(trimmed) : trimmed;
}

/**
 * Single timezone rule for Thesis Delta:
 * 1. Use the user's explicitly set personal timezone (from General -> Timezone) when valid.
 * 2. Otherwise keep the server-saved `delta_timezone` (never fall back to the device timezone).
 */
function resolveTierDeltaTimezone(
  explicitPersonalTimezone: string | null,
  savedDeltaTimezone: string | null | undefined,
): string | null {
  if (explicitPersonalTimezone) return explicitPersonalTimezone;
  return normalizeTimezone(savedDeltaTimezone);
}

const FALLBACK_POLICIES: Record<WatchlistTier, WatchlistTierPolicy> = {
  core: {
    tier: 'core',
    policy_version: 1,
    watch_enabled: true,
    watch_cron: '*/30 6-20 * * 1-5',
    delta_enabled: true,
    delta_cron: '0 11 * * 2-6',
    delta_timezone: '',
    move_enabled: true,
    move_threshold_pct: 4,
    earnings_calendar: true,
    earnings_stages: ['tm3', 't0', 'tp1'],
  },
  watch: {
    tier: 'watch',
    policy_version: 1,
    watch_enabled: true,
    watch_cron: '30 7 * * 1-5',
    delta_enabled: true,
    delta_cron: '0 11 * * 6',
    delta_timezone: '',
    move_enabled: true,
    move_threshold_pct: 4,
    earnings_calendar: true,
    earnings_stages: ['t0'],
  },
  radar: {
    tier: 'radar',
    policy_version: 1,
    watch_enabled: false,
    watch_cron: '30 7 * * 1-5',
    delta_enabled: false,
    delta_cron: '0 11 * * 6',
    delta_timezone: '',
    move_enabled: false,
    move_threshold_pct: 6,
    earnings_calendar: false,
    earnings_stages: [],
  },
};

function isFiveFieldCron(expr: string): boolean {
  const parts = expr.trim().split(/\s+/).filter(Boolean);
  return parts.length === 5;
}

function policiesEqual(
  draft: WatchlistTierPolicy,
  saved: WatchlistTierPolicy,
  effectiveDeltaTimezone: string | null,
): boolean {
  const targetTz = normalizeTimezone(effectiveDeltaTimezone);
  const savedTz = normalizeTimezone(saved.delta_timezone);
  return (
    draft.watch_enabled === saved.watch_enabled &&
    draft.watch_cron.trim() === saved.watch_cron.trim() &&
    draft.delta_enabled === saved.delta_enabled &&
    draft.delta_cron.trim() === saved.delta_cron.trim() &&
    targetTz === savedTz &&
    draft.move_enabled === saved.move_enabled &&
    Number(draft.move_threshold_pct) === Number(saved.move_threshold_pct) &&
    draft.earnings_calendar === saved.earnings_calendar &&
    JSON.stringify([...draft.earnings_stages].sort()) === JSON.stringify([...saved.earnings_stages].sort())
  );
}

interface PendingPolicyPreview {
  action: 'set_tier_policy' | 'reset_tier_policy';
  tier: WatchlistTier;
  overrideUserPause: boolean;
  preview: WatchlistPreviewResponse;
}

interface NoticeState {
  tone: 'success' | 'warning' | 'error' | 'info';
  message: string;
  partialJobId?: string | null;
}

/** Personal three-tier watchlist monitoring policy configuration card (`#dalton-tier-policies`). */
export function DaltonTierPolicyCard(): React.ReactElement {
  const { t } = useTranslation();
  const locale = useLocale();
  const isZh = locale.toLowerCase().startsWith('zh');
  const { user } = useUser();
  const rawPersonalTimezone = typeof user?.timezone === 'string' ? user.timezone.trim() : '';
  const explicitPersonalTimezone =
    rawPersonalTimezone && isKnownTimezone(rawPersonalTimezone)
      ? currentTimezoneName(rawPersonalTimezone)
      : null;
  const queryClient = useQueryClient();

  const { data, isLoading, isError, refetch } = useWatchlistTierPolicies(true);
  const [selectedTier, setSelectedTier] = useState<WatchlistTier>('core');
  const [drafts, setDrafts] = useState<Record<WatchlistTier, WatchlistTierPolicy>>(FALLBACK_POLICIES);
  const [watchAdvancedOpen, setWatchAdvancedOpen] = useState(false);
  const [deltaAdvancedOpen, setDeltaAdvancedOpen] = useState(false);
  const [previewBusy, setPreviewBusy] = useState(false);
  const [commitBusy, setCommitBusy] = useState(false);
  const [retryingJob, setRetryingJob] = useState(false);
  const [notice, setNotice] = useState<NoticeState | null>(null);
  const [pendingPreview, setPendingPreview] = useState<PendingPolicyPreview | null>(null);
  const [modalError, setModalError] = useState<string | null>(null);

  const serverPolicies = useMemo<Record<WatchlistTier, WatchlistTierPolicy>>(
    () => ({
      core: data?.policies?.core ?? FALLBACK_POLICIES.core,
      watch: data?.policies?.watch ?? FALLBACK_POLICIES.watch,
      radar: data?.policies?.radar ?? FALLBACK_POLICIES.radar,
    }),
    [data?.policies],
  );

  useEffect(() => {
    if (data?.policies) {
      setDrafts({
        core: { ...data.policies.core, earnings_stages: [...data.policies.core.earnings_stages] },
        watch: { ...data.policies.watch, earnings_stages: [...data.policies.watch.earnings_stages] },
        radar: { ...data.policies.radar, earnings_stages: [...data.policies.radar.earnings_stages] },
      });
    }
  }, [data?.policies]);

  const watchPresets: readonly (WatchlistCronPreset | LocalCronPreset)[] = data?.presets?.watch_cron?.length
    ? data.presets.watch_cron
    : DEFAULT_WATCH_PRESETS;
  const deltaPresets: readonly (WatchlistCronPreset | LocalCronPreset)[] = data?.presets?.delta_cron?.length
    ? data.presets.delta_cron
    : DEFAULT_DELTA_PRESETS;

  const activeDraft = drafts[selectedTier];
  const activeSaved = serverPolicies[selectedTier];
  const activeDeltaTimezone = resolveTierDeltaTimezone(
    explicitPersonalTimezone,
    activeSaved.delta_timezone,
  );
  const activeDeltaTimezoneName = activeDeltaTimezone
    ? formatTimezoneName(activeDeltaTimezone, locale)
    : null;
  const isDirty = !policiesEqual(activeDraft, activeSaved, activeDeltaTimezone);

  const watchPresetValue = watchPresets.some((p) => p.cron === activeDraft.watch_cron.trim())
    ? activeDraft.watch_cron.trim()
    : '__custom__';
  const deltaPresetValue = deltaPresets.some((p) => p.cron === activeDraft.delta_cron.trim())
    ? activeDraft.delta_cron.trim()
    : '__custom__';

  const patchDraft = useCallback(
    (patch: Partial<WatchlistTierPolicy>) => {
      setNotice(null);
      setDrafts((prev) => ({
        ...prev,
        [selectedTier]: {
          ...prev[selectedTier],
          ...patch,
        },
      }));
    },
    [selectedTier],
  );

  const toggleEarningsStage = useCallback(
    (stage: string) => {
      setNotice(null);
      setDrafts((prev) => {
        const cur = new Set(prev[selectedTier].earnings_stages);
        if (cur.has(stage)) cur.delete(stage);
        else cur.add(stage);
        const ordered = EARNINGS_STAGE_ORDER.filter((s) => cur.has(s));
        return {
          ...prev,
          [selectedTier]: {
            ...prev[selectedTier],
            earnings_stages: ordered,
          },
        };
      });
    },
    [selectedTier],
  );

  const runPreview = useCallback(
    async (
      action: 'set_tier_policy' | 'reset_tier_policy',
      tier: WatchlistTier,
      overrideUserPause = false,
    ) => {
      setNotice(null);
      setModalError(null);

      if (action === 'set_tier_policy') {
        const d = drafts[tier];
        if (!isFiveFieldCron(d.watch_cron)) {
          setNotice({ tone: 'error', message: t('settings:dalton.tierPolicies.errors.invalidWatchCron') });
          return;
        }
        if (!isFiveFieldCron(d.delta_cron)) {
          setNotice({ tone: 'error', message: t('settings:dalton.tierPolicies.errors.invalidDeltaCron') });
          return;
        }
        const pct = Number(d.move_threshold_pct);
        if (!Number.isFinite(pct) || pct < 1 || pct > 30) {
          setNotice({ tone: 'error', message: t('settings:dalton.tierPolicies.errors.invalidThreshold') });
          return;
        }
      }

      setPreviewBusy(true);
      try {
        const d = drafts[tier];
        const resolvedDeltaTimezone = resolveTierDeltaTimezone(
          explicitPersonalTimezone,
          serverPolicies[tier].delta_timezone,
        );
        const preview = await previewWatchlistTierPolicy({
          tier,
          action,
          ...(action === 'set_tier_policy'
            ? {
                watch_enabled: d.watch_enabled,
                watch_cron: d.watch_cron.trim(),
                delta_enabled: d.delta_enabled,
                delta_cron: d.delta_cron.trim(),
                ...(resolvedDeltaTimezone ? { delta_timezone: resolvedDeltaTimezone } : {}),
                move_enabled: d.move_enabled,
                move_threshold_pct: Number(d.move_threshold_pct),
                earnings_calendar: d.earnings_calendar,
                earnings_stages: d.earnings_stages,
              }
            : resolvedDeltaTimezone
              ? { delta_timezone: resolvedDeltaTimezone }
              : {}),
          override_user_pause: overrideUserPause,
        });
        if (!preview.ok || preview.precheck_error) {
          setNotice({
            tone: 'error',
            message: preview.precheck_error || t('settings:dalton.tierPolicies.errors.previewFailed'),
          });
          return;
        }
        setPendingPreview({ action, tier, overrideUserPause, preview });
      } catch (err) {
        setNotice({
          tone: 'error',
          message: apiErrorDetailMessage(err) || t('settings:dalton.tierPolicies.errors.previewFailed'),
        });
      } finally {
        setPreviewBusy(false);
      }
    },
    [drafts, explicitPersonalTimezone, serverPolicies, t],
  );

  const handleConfirmCommit = useCallback(async () => {
    if (!pendingPreview || !pendingPreview.preview.snapshot_id) return;
    setCommitBusy(true);
    setModalError(null);
    try {
      const payload = {
        snapshot_id: pendingPreview.preview.snapshot_id,
        expected_policy_version: pendingPreview.preview.expected_policy_version ?? undefined,
        expected_roster_hash: pendingPreview.preview.expected_roster_hash ?? undefined,
        override_user_pause: pendingPreview.overrideUserPause,
      };
      const res =
        pendingPreview.action === 'reset_tier_policy'
          ? await resetWatchlistTierPolicy(pendingPreview.tier, payload)
          : await updateWatchlistTierPolicy(pendingPreview.tier, payload);

      await Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlistTierPolicies() }),
        queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlist() }),
      ]);
      setPendingPreview(null);
      if (res.reconcile_status === 'partial') {
        setNotice({
          tone: 'warning',
          message: t('settings:dalton.tierPolicies.partialSaved'),
          partialJobId: res.job_id ?? null,
        });
      } else {
        setNotice({
          tone: 'success',
          message:
            pendingPreview.action === 'reset_tier_policy'
              ? t('settings:dalton.tierPolicies.resetSuccess')
              : t('settings:dalton.tierPolicies.saveSuccess'),
        });
      }
    } catch (err) {
      if (apiErrorStatus(err) === 409) {
        setModalError(t('settings:dalton.tierPolicies.errors.scopeChanged'));
      } else {
        setModalError(apiErrorDetailMessage(err) || t('settings:dalton.tierPolicies.errors.saveFailed'));
      }
    } finally {
      setCommitBusy(false);
    }
  }, [pendingPreview, queryClient, t]);

  const handleRetryPartial = useCallback(async () => {
    if (retryingJob) return;
    setRetryingJob(true);
    try {
      const res = await reconcileWatchlist(notice?.partialJobId ?? undefined);
      if (res?.status === 'completed') {
        setNotice({ tone: 'success', message: t('settings:dalton.tierPolicies.reconcileDone') });
      } else {
        setNotice({
          tone: 'warning',
          message: t('settings:dalton.tierPolicies.partialSaved'),
          partialJobId: notice?.partialJobId,
        });
      }
    } catch (err) {
      setNotice({
        tone: 'error',
        message: apiErrorDetailMessage(err) || t('settings:dalton.tierPolicies.errors.saveFailed'),
      });
    } finally {
      setRetryingJob(false);
    }
  }, [notice?.partialJobId, retryingJob, t]);

  const tierLabel = (tier: WatchlistTier) => t(`settings:dalton.tierPolicies.tiers.${tier}`);
  const presetLabel = (
    p: WatchlistCronPreset | LocalCronPreset,
    keyById: Record<string, string>,
  ) => {
    const key = 'labelKey' in p ? p.labelKey : keyById[p.id];
    if (key) return t(key);
    return isZh ? (p as WatchlistCronPreset).label_zh : (p as WatchlistCronPreset).label_en;
  };

  const selectedThresholdPreset: MoveThresholdPreset | null =
    MOVE_THRESHOLD_PRESETS.find((p) => Number(p) === Number(activeDraft.move_threshold_pct)) ?? null;

  return (
    <>
      <DaltonSettingsCard
        id="dalton-tier-policies"
        testId="dalton-tier-policy-card"
        title={t('settings:dalton.tierPoliciesLabel')}
        description={t('settings:dalton.tierPoliciesDesc')}
        layout="padded"
        action={
          <div className="flex items-center gap-1.5">
            <DaltonStatusBadge
              tone={isDirty ? 'warning' : 'neutral'}
              label={
                isDirty
                  ? t('settings:dalton.tierPolicies.unsavedBadge')
                  : `v${activeSaved.policy_version}`
              }
            />
          </div>
        }
        below={
          notice ? (
            <div className="mt-2">
              <DaltonInlineNotice
                tone={notice.tone}
                testId="dalton-tier-policy-notice"
                action={
                  notice.tone === 'warning' ? (
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      disabled={retryingJob}
                      onClick={() => void handleRetryPartial()}
                      className="h-9 md:h-8 text-xs"
                    >
                      <RefreshCw className="h-3 w-3 mr-1" />
                      {t('settings:dalton.tierPolicies.retryReconcile')}
                    </Button>
                  ) : undefined
                }
              >
                <span>{notice.message}</span>
              </DaltonInlineNotice>
            </div>
          ) : undefined
        }
      >
        {isLoading ? (
          <DaltonLoadingRow />
        ) : isError ? (
          <div className="flex items-center justify-between py-2 text-xs" style={{ color: 'var(--color-text-secondary)' }}>
            <span>{t('settings:dalton.tierPolicies.errors.loadFailed')}</span>
            <Button type="button" size="sm" variant="outline" className="h-9 md:h-8 text-xs" onClick={() => void refetch()}>
              {t('common.retry')}
            </Button>
          </div>
        ) : (
          <div className="space-y-4">
            {/* Tier selector */}
            <div className="flex flex-wrap items-center justify-between gap-2">
              <SegmentedControl<WatchlistTier>
                value={selectedTier}
                onChange={(tier) => {
                  setSelectedTier(tier);
                  setNotice(null);
                }}
                label={t('settings:dalton.tierPolicies.tierSelectorAria')}
                optionClassName="h-9 md:h-auto"
                options={WATCHLIST_TIERS.map((tier) => ({
                  value: tier,
                  label: tierLabel(tier),
                  testId: `tier-policy-tab-${tier}`,
                }))}
              />
              <span className="text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
                {t('settings:dalton.tierPolicies.effectiveScopeHint')}
              </span>
            </div>

            {/* 1. Intraday Watch */}
            <div className="rounded-lg border p-3 space-y-2.5" style={{ borderColor: 'var(--color-border-muted)' }}>
              <div className="flex items-center justify-between gap-3">
                <div>
                  <div className="text-xs font-medium" style={{ color: 'var(--color-text-primary)' }}>
                    {t('settings:dalton.tierPolicies.watch.title')}
                  </div>
                  <div className="text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
                    {t('settings:dalton.tierPolicies.watch.desc')}
                  </div>
                </div>
                <ToggleSwitch
                  checked={activeDraft.watch_enabled}
                  onChange={() => patchDraft({ watch_enabled: !activeDraft.watch_enabled })}
                  ariaLabel={t('settings:dalton.tierPolicies.watch.title')}
                />
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <Select
                  aria-label={t('settings:dalton.tierPolicies.watch.presetLabel')}
                  data-testid="tier-policy-watch-preset"
                  value={watchPresetValue}
                  disabled={!activeDraft.watch_enabled}
                  onChange={(e) => {
                    const val = e.target.value;
                    if (val === '__custom__') {
                      setWatchAdvancedOpen(true);
                    } else {
                      patchDraft({ watch_cron: val });
                    }
                  }}
                  className="w-full sm:w-auto sm:min-w-[240px]"
                >
                  {watchPresets.map((p) => (
                    <option key={p.id} value={p.cron}>
                      {presetLabel(p, WATCH_PRESET_KEY_BY_ID)}
                    </option>
                  ))}
                  <option value="__custom__">{t('settings:dalton.tierPolicies.customCronOption')}</option>
                </Select>
                <button
                  type="button"
                  data-testid="tier-policy-watch-advanced-toggle"
                  onClick={() => setWatchAdvancedOpen((v) => !v)}
                  className="tap-target inline-flex items-center gap-1 text-xs hover:underline"
                  style={{ color: 'var(--color-text-secondary)' }}
                >
                  {watchAdvancedOpen ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
                  {t('settings:dalton.tierPolicies.advancedCron')}
                </button>
              </div>
              {watchAdvancedOpen && (
                <div className="space-y-1 pt-1">
                  <Input
                    type="text"
                    aria-label={t('settings:dalton.tierPolicies.watch.cronInputAria')}
                    data-testid="tier-policy-watch-cron-input"
                    value={activeDraft.watch_cron}
                    onChange={(e) => patchDraft({ watch_cron: e.target.value })}
                    placeholder="*/30 6-20 * * 1-5"
                    className="h-9 md:h-8 w-full max-w-xs font-mono text-xs"
                  />
                  <div className="text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
                    {t('settings:dalton.tierPolicies.watch.dstHint')}
                  </div>
                </div>
              )}
            </div>

            {/* 2. Thesis Delta */}
            <div className="rounded-lg border p-3 space-y-2.5" style={{ borderColor: 'var(--color-border-muted)' }}>
              <div className="flex items-center justify-between gap-3">
                <div>
                  <div className="text-xs font-medium" style={{ color: 'var(--color-text-primary)' }}>
                    {t('settings:dalton.tierPolicies.delta.title')}
                  </div>
                  <div className="text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
                    {t('settings:dalton.tierPolicies.delta.desc')}
                  </div>
                </div>
                <ToggleSwitch
                  checked={activeDraft.delta_enabled}
                  onChange={() => patchDraft({ delta_enabled: !activeDraft.delta_enabled })}
                  ariaLabel={t('settings:dalton.tierPolicies.delta.title')}
                />
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <Select
                  aria-label={t('settings:dalton.tierPolicies.delta.presetLabel')}
                  data-testid="tier-policy-delta-preset"
                  value={deltaPresetValue}
                  disabled={!activeDraft.delta_enabled}
                  onChange={(e) => {
                    const val = e.target.value;
                    if (val === '__custom__') {
                      setDeltaAdvancedOpen(true);
                    } else {
                      patchDraft({ delta_cron: val });
                    }
                  }}
                  className="w-full sm:w-auto sm:min-w-[240px]"
                >
                  {deltaPresets.map((p) => (
                    <option key={p.id} value={p.cron}>
                      {presetLabel(p, DELTA_PRESET_KEY_BY_ID)}
                    </option>
                  ))}
                  <option value="__custom__">{t('settings:dalton.tierPolicies.customCronOption')}</option>
                </Select>
                <button
                  type="button"
                  data-testid="tier-policy-delta-advanced-toggle"
                  onClick={() => setDeltaAdvancedOpen((v) => !v)}
                  className="tap-target inline-flex items-center gap-1 text-xs hover:underline"
                  style={{ color: 'var(--color-text-secondary)' }}
                >
                  {deltaAdvancedOpen ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
                  {t('settings:dalton.tierPolicies.advancedCron')}
                </button>
              </div>
              {activeDeltaTimezoneName && (
                <div
                  data-testid="tier-policy-delta-timezone-info"
                  className="text-[11px]"
                  style={{ color: 'var(--color-text-tertiary)' }}
                >
                  {t(
                    explicitPersonalTimezone
                      ? 'settings:dalton.tierPolicies.delta.timezoneFollowHint'
                      : 'settings:dalton.tierPolicies.delta.timezoneSavedHint',
                    { timezone: activeDeltaTimezoneName },
                  )}
                </div>
              )}
              {deltaAdvancedOpen && (
                <div className="space-y-1.5 pt-1">
                  <Input
                    type="text"
                    aria-label={t('settings:dalton.tierPolicies.delta.cronInputAria')}
                    data-testid="tier-policy-delta-cron-input"
                    value={activeDraft.delta_cron}
                    onChange={(e) => patchDraft({ delta_cron: e.target.value })}
                    placeholder="0 11 * * 2-6"
                    className="h-9 md:h-8 w-full sm:w-48 font-mono text-xs"
                  />
                  <div className="text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
                    {activeDeltaTimezoneName
                      ? t('settings:dalton.tierPolicies.delta.dstHint', {
                          timezone: activeDeltaTimezoneName,
                        })
                      : t('settings:dalton.tierPolicies.delta.dstHintFallback')}
                  </div>
                </div>
              )}
            </div>

            {/* 3. Price Move Alert */}
            <div className="rounded-lg border p-3 space-y-2.5" style={{ borderColor: 'var(--color-border-muted)' }}>
              <div className="flex items-center justify-between gap-3">
                <div>
                  <div className="text-xs font-medium" style={{ color: 'var(--color-text-primary)' }}>
                    {t('settings:dalton.tierPolicies.move.title')}
                  </div>
                  <div className="text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
                    {t('settings:dalton.tierPolicies.move.desc')}
                  </div>
                </div>
                <ToggleSwitch
                  checked={activeDraft.move_enabled}
                  onChange={() => patchDraft({ move_enabled: !activeDraft.move_enabled })}
                  ariaLabel={t('settings:dalton.tierPolicies.move.title')}
                />
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <div
                  data-testid="tier-policy-move-presets-wrap"
                  className={!activeDraft.move_enabled ? 'opacity-50' : undefined}
                >
                  <SegmentedControl<MoveThresholdPreset>
                    value={selectedThresholdPreset}
                    onChange={(pct) => patchDraft({ move_threshold_pct: Number(pct) })}
                    disabled={!activeDraft.move_enabled}
                    label={t('settings:dalton.tierPolicies.move.presetAria')}
                    optionClassName="h-9 md:h-auto"
                    options={MOVE_THRESHOLD_PRESETS.map((pct) => ({
                      value: pct,
                      label: <span className="font-mono">±{pct}%</span>,
                      testId: `tier-policy-move-preset-${pct}`,
                    }))}
                  />
                </div>
                <div className="inline-flex items-center gap-1">
                  <span className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>±</span>
                  <Input
                    type="number"
                    min={1}
                    max={30}
                    step={0.5}
                    aria-label={t('settings:dalton.tierPolicies.move.thresholdAria')}
                    data-testid="tier-policy-move-threshold"
                    disabled={!activeDraft.move_enabled}
                    value={activeDraft.move_threshold_pct}
                    onChange={(e) => {
                      const val = parseFloat(e.target.value);
                      patchDraft({ move_threshold_pct: Number.isNaN(val) ? 0 : val });
                    }}
                    className="h-9 md:h-8 w-20 font-mono text-xs px-2 tabular-nums"
                  />
                  <span className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>%</span>
                </div>
              </div>
            </div>

            {/* 4. Earnings Calendar */}
            <div className="rounded-lg border p-3" style={{ borderColor: 'var(--color-border-muted)' }}>
              <div className="flex items-center justify-between gap-3">
                <div>
                  <div className="text-xs font-medium" style={{ color: 'var(--color-text-primary)' }}>
                    {t('settings:dalton.tierPolicies.earningsCalendar.title')}
                  </div>
                  <div className="text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
                    {t('settings:dalton.tierPolicies.earningsCalendar.desc')}
                  </div>
                </div>
                <ToggleSwitch
                  checked={activeDraft.earnings_calendar}
                  onChange={() => patchDraft({ earnings_calendar: !activeDraft.earnings_calendar })}
                  ariaLabel={t('settings:dalton.tierPolicies.earningsCalendar.title')}
                  testId="tier-policy-earnings-calendar-toggle"
                />
              </div>
            </div>

            {/* 5. Earnings Auto-Write */}
            <div className="rounded-lg border p-3 space-y-2" style={{ borderColor: 'var(--color-border-muted)' }}>
              <div>
                <div className="text-xs font-medium" style={{ color: 'var(--color-text-primary)' }}>
                  {t('settings:dalton.tierPolicies.earnings.title')}
                </div>
                <div className="text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
                  {t('settings:dalton.tierPolicies.earnings.desc')}
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-3">
                {EARNINGS_STAGE_ORDER.map((stage) => {
                  const checked = activeDraft.earnings_stages.includes(stage);
                  return (
                    <CheckboxChoice
                      key={stage}
                      checked={checked}
                      onCheckedChange={() => toggleEarningsStage(stage)}
                      className="tap-target inline-flex items-center gap-1.5 text-xs"
                      style={{ color: 'var(--color-text-primary)' }}
                    >
                      <span data-testid={`tier-policy-stage-${stage}`}>
                        {t(`settings:dalton.tierPolicies.earnings.stages.${stage}`)}
                      </span>
                    </CheckboxChoice>
                  );
                })}
              </div>
            </div>

            {/* Footer actions */}
            <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
              <Button
                type="button"
                size="sm"
                variant="outline"
                data-testid="tier-policy-reset-btn"
                disabled={previewBusy}
                onClick={() => void runPreview('reset_tier_policy', selectedTier, false)}
                className="h-9 md:h-8 text-xs"
              >
                <RotateCcw className="h-3.5 w-3.5 mr-1.5" />
                {t('settings:dalton.tierPolicies.resetDefault')}
              </Button>
              <Button
                type="button"
                size="sm"
                data-testid="tier-policy-save-btn"
                disabled={!isDirty || previewBusy}
                onClick={() => void runPreview('set_tier_policy', selectedTier, false)}
                className="h-9 md:h-8 text-xs"
              >
                <Save className="h-3.5 w-3.5 mr-1.5" />
                {previewBusy
                  ? t('settings:dalton.tierPolicies.previewing')
                  : t('settings:dalton.tierPolicies.saveChanges')}
              </Button>
            </div>
          </div>
        )}
      </DaltonSettingsCard>

      {/* Server-issued snapshot confirmation dialog */}
      <Dialog
        open={pendingPreview !== null}
        onOpenChange={(open) => {
          if (!open && !commitBusy) {
            setPendingPreview(null);
            setModalError(null);
          }
        }}
      >
        <DialogContent
          data-testid="tier-policy-confirm-modal"
          className="sm:max-w-md"
          onPointerDownOutside={(e) => {
            if (commitBusy) e.preventDefault();
          }}
          onEscapeKeyDown={(e) => {
            if (commitBusy) e.preventDefault();
          }}
        >
          {pendingPreview && (
            <>
              <DialogHeader>
                <DialogTitle style={{ color: 'var(--color-text-primary)' }}>
                  {pendingPreview.action === 'reset_tier_policy'
                    ? t('settings:dalton.tierPolicies.confirmModal.titleReset', {
                        tier: tierLabel(pendingPreview.tier),
                      })
                    : t('settings:dalton.tierPolicies.confirmModal.titleUpdate', {
                        tier: tierLabel(pendingPreview.tier),
                      })}
                </DialogTitle>
                <DialogDescription className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
                  {pendingPreview.action === 'reset_tier_policy'
                    ? t('settings:dalton.tierPolicies.confirmModal.descReset', {
                        tier: tierLabel(pendingPreview.tier),
                        companies: pendingPreview.preview.target_tickers.length,
                        workspaces: pendingPreview.preview.affected_workspaces.length,
                      })
                    : (pendingPreview.preview.policy_diff?.changed_fields?.length ?? 0) > 0
                      ? t('settings:dalton.tierPolicies.confirmModal.descUpdateWithCount', {
                          tier: tierLabel(pendingPreview.tier),
                          changes: pendingPreview.preview.policy_diff?.changed_fields?.length ?? 0,
                          companies: pendingPreview.preview.target_tickers.length,
                          workspaces: pendingPreview.preview.affected_workspaces.length,
                        })
                      : t('settings:dalton.tierPolicies.confirmModal.descUpdate', {
                          tier: tierLabel(pendingPreview.tier),
                          companies: pendingPreview.preview.target_tickers.length,
                          workspaces: pendingPreview.preview.affected_workspaces.length,
                        })}
                </DialogDescription>
              </DialogHeader>

              <div className="space-y-3">
                <div
                  className="rounded-md border p-2.5 text-xs space-y-1.5"
                  style={{ borderColor: 'var(--color-border-muted)', backgroundColor: 'var(--color-bg-page)' }}
                >
                  <div style={{ color: 'var(--color-text-primary)' }}>
                    {t('settings:dalton.tierPolicies.confirmModal.impactSummary', {
                      companies: pendingPreview.preview.target_tickers.length,
                      workspaces: pendingPreview.preview.affected_workspaces.length,
                    })}
                  </div>
                  <div className="flex flex-wrap gap-2 text-[11px]" style={{ color: 'var(--color-text-secondary)' }}>
                    <span>
                      {t('chat.watchlistConfirm.summary.create', {
                        count: pendingPreview.preview.task_summary.create_count ?? 0,
                      })}
                    </span>
                    <span>
                      {t('chat.watchlistConfirm.summary.update', {
                        count: pendingPreview.preview.task_summary.update_count ?? 0,
                      })}
                    </span>
                    <span>
                      {t('chat.watchlistConfirm.summary.resume', {
                        count: pendingPreview.preview.task_summary.resume_count ?? 0,
                      })}
                    </span>
                    <span>
                      {t('chat.watchlistConfirm.summary.pause', {
                        count: pendingPreview.preview.task_summary.pause_count ?? 0,
                      })}
                    </span>
                  </div>
                </div>

                <CheckboxChoice
                  checked={pendingPreview.overrideUserPause}
                  disabled={previewBusy || commitBusy}
                  onCheckedChange={(checked) =>
                    void runPreview(pendingPreview.action, pendingPreview.tier, checked)
                  }
                  className="tap-target items-center gap-2 text-xs"
                  style={{ color: 'var(--color-text-secondary)' }}
                >
                  <span>{t('settings:dalton.tierPolicies.confirmModal.overrideUserPause')}</span>
                </CheckboxChoice>

                {modalError && (
                  <DaltonInlineNotice
                    tone="warning"
                    action={
                      <button
                        type="button"
                        className="tap-target underline shrink-0"
                        onClick={() =>
                          void runPreview(
                            pendingPreview.action,
                            pendingPreview.tier,
                            pendingPreview.overrideUserPause,
                          )
                        }
                      >
                        {t('settings:dalton.tierPolicies.confirmModal.refreshPreview')}
                      </button>
                    }
                  >
                    <span>{modalError}</span>
                  </DaltonInlineNotice>
                )}
              </div>

              <DialogFooter className="gap-2 pt-1">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={commitBusy}
                  onClick={() => {
                    setPendingPreview(null);
                    setModalError(null);
                  }}
                  className="h-9 md:h-8 text-xs"
                >
                  {t('common.cancel')}
                </Button>
                <Button
                  type="button"
                  size="sm"
                  data-testid="tier-policy-confirm-btn"
                  disabled={commitBusy || previewBusy}
                  onClick={() => void handleConfirmCommit()}
                  className="h-9 md:h-8 text-xs"
                >
                  {commitBusy
                    ? t('settings:dalton.tierPolicies.saving')
                    : t('settings:dalton.tierPolicies.confirmModal.confirm')}
                </Button>
              </DialogFooter>
            </>
          )}
        </DialogContent>
      </Dialog>
    </>
  );
}

export default DaltonTierPolicyCard;
