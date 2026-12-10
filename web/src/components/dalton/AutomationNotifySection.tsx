import React, { useEffect, useRef, useState } from 'react';
import { Link, useInRouterContext } from 'react-router';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { ArrowUpRight, Check, ChevronDown, Plus, X } from 'lucide-react';
import i18n from '@/i18n';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { ToggleSwitch } from '@/components/ui/switch';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useCapabilities } from '@/hooks/useCapabilities';
import { useLocale } from '@/hooks/useLocale';
import { usePreferences } from '@/hooks/usePreferences';
import { useUpdatePreferences } from '@/hooks/useUpdatePreferences';
import { formatUnitList } from '@/lib/format';
import { queryKeys } from '@/lib/queryKeys';
import {
  modelPrefs,
  resolveDaltonAutomationNotifyState,
  splitPreferenceWrite,
} from '@/lib/modelPreferences';
import { resolveNotifyRouteEntry } from '@/lib/dalton/notifyRouteEntry';
import {
  fetchDaltonChannelBindings,
  fetchDaltonFeishuGroups,
  updateCompanyAutomationNotify,
  type DaltonFeishuGroup,
} from '@/pages/Settings/utils/daltonApi';
import {
  GENERAL_CARD_REPORT_PROFILE,
  KNOWN_REPORT_PROFILE_IDS,
  extractReportProfile,
} from '@/lib/dalton/reportProfileUtils';
import {
  catalogProfileLabel,
  getReportProfileCatalog,
  type ReportProfileCatalog,
} from '@/lib/dalton/reportProfileCatalog';
import { useReportProfileCatalog } from '@/lib/dalton/useReportProfileCatalog';
import type { Automation } from '@/types/automation';

const NOTIFY_CHANNEL_CAPABILITIES = [
  'channel_gateway',
  'channel_feishu',
  'channel_discord',
  'channel_weixin',
] as const;

const EXCLUDED_AUTO_RE = /^dalton-(?:[a-z0-9.]+-(?:watch|delta)|director-daily|data-health)$/i;

const NOTIFY_SETTINGS_PATH = '/settings?tab=integrations#dalton-notify-targets';
const CHANNEL_BIND_PATH = '/settings?tab=integrations#dalton-channel-bindings';

type NotifyRoutes = Record<string, string[] | null>;

export type NotifySectionTask = Pick<
  Automation,
  | 'automation_id'
  | 'name'
  | 'dalton_notify_category'
  | 'dalton_notify_effective'
  | 'dalton_notify_source'
  | 'dalton_notify_route_targets'
  | 'deleted_at'
> & {
  metadata?: Record<string, unknown> | null;
  scope?: 'company' | 'personal' | 'research_tracking';
  engine_kind?: 'agent' | 'script';
  notify_storage_mode?: string;
  config_version?: number;
};

export interface AutomationNotifySectionProps {
  automation: NotifySectionTask;
  /** Authoritative config_version for company writes (from open detail read). */
  expectedConfigVersion?: number | null;
}

function isChatTarget(target: string): boolean {
  return target.startsWith('feishu:chat:');
}

function isDiscordChannelTarget(target: string): boolean {
  return target.startsWith('discord:channel:');
}

function isGroupOrChannelTarget(target: string): boolean {
  return isChatTarget(target) || isDiscordChannelTarget(target);
}

function isWeixinUserTarget(target: string): boolean {
  return target.startsWith('weixin:user:');
}

export function extractValidReportProfileId(automation: NotifySectionTask): string | null {
  const meta = automation.metadata;
  if (!meta || typeof meta !== 'object' || Array.isArray(meta)) return null;
  const raw = (meta as Record<string, unknown>).report_profile;
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const rp = raw as Record<string, unknown>;
  const profile = typeof rp.profile === 'string' ? rp.profile.trim() : '';
  if (!profile) return null;
  const reportTargets = Array.isArray(rp.report_targets)
    ? rp.report_targets.filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
    : null;
  const hasFailureKey = Object.prototype.hasOwnProperty.call(rp, 'failure_targets');
  const failureTargets = hasFailureKey
    ? Array.isArray(rp.failure_targets)
      ? rp.failure_targets
      : null
    : null;
  if (!reportTargets || (hasFailureKey && failureTargets === null)) return null;
  const hasTextKey = Object.prototype.hasOwnProperty.call(rp, 'text_targets');
  const textTargets = hasTextKey
    ? Array.isArray(rp.text_targets)
      ? rp.text_targets.filter((item): item is string => typeof item === 'string' && item.trim().length > 0)
      : null
    : null;
  if (hasTextKey && textTargets === null) return null;
  if (reportTargets.length === 0 && (!textTargets || textTargets.length === 0)) return null;
  return profile;
}

export function formatReportProfileLabel(
  profileId: string,
  translate: (key: string, opts?: Record<string, unknown>) => string = (key, opts) =>
    i18n.t(key, opts),
  catalog: ReportProfileCatalog = getReportProfileCatalog(),
): string {
  const cleaned = profileId.trim();
  if (!cleaned) return cleaned;
  const lower = cleaned.toLowerCase();
  const declared = catalogProfileLabel(lower, catalog);
  if (declared) return declared;
  if (KNOWN_REPORT_PROFILE_IDS.has(lower)) {
    return translate(`automation:notifyReportProfiles.${lower}`, { defaultValue: cleaned });
  }
  if (lower.endsWith('-tracker') && cleaned.length > '-tracker'.length) {
    const ticker = cleaned.slice(0, -'-tracker'.length).toUpperCase();
    return translate('automation:notifyReportProfileTracker', {
      ticker,
      defaultValue: `${ticker} Bull/Bear Tracker Report`,
    });
  }
  return cleaned;
}

function SettingsNavLink({ to, children }: { to: string; children: React.ReactNode }) {
  const inRouter = useInRouterContext();
  const className = 'automation-link inline-flex items-center gap-1 text-xs font-medium';
  if (inRouter) {
    return (
      <Link to={to} className={className}>
        {children}
        <ArrowUpRight className="h-3 w-3 shrink-0" aria-hidden="true" />
      </Link>
    );
  }
  return (
    <a href={to} className={className}>
      {children}
      <ArrowUpRight className="h-3 w-3 shrink-0" aria-hidden="true" />
    </a>
  );
}

export function AutomationNotifySection({
  automation,
  expectedConfigVersion = null,
}: AutomationNotifySectionProps): React.ReactElement | null {
  const { t } = useTranslation();
  const locale = useLocale();
  const reportProfileCatalog = useReportProfileCatalog();
  const { hasCapability } = useCapabilities();
  const canNotifyChannels = hasCapability(NOTIFY_CHANNEL_CAPABILITIES);
  const canFeishu = hasCapability('channel_feishu');
  const canDiscord = hasCapability('channel_discord');
  const canWeixin = hasCapability('channel_weixin');

  const isCompany =
    automation.scope === 'company' ||
    automation.notify_storage_mode === 'task_row' ||
    automation.dalton_notify_source === 'task_row' ||
    automation.engine_kind === 'script';
  const isDeleted = Boolean(automation.deleted_at);
  const isExcluded =
    !automation.dalton_notify_category || EXCLUDED_AUTO_RE.test(automation.name.trim());
  const isCustom = automation.dalton_notify_category === 'custom';
  const isPriceMove = automation.dalton_notify_category === 'price_move';

  const identity = useCallerIdentity({ enabled: canNotifyChannels && isCompany && !isExcluded });
  const isAdmin = identity.isAdmin;

  const { preferences, isLoading: prefsLoading, isLoaded: prefsLoaded } = usePreferences();
  const updatePreferences = useUpdatePreferences();
  const queryClient = useQueryClient();

  const [popoverOpen, setPopoverOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [localPersonalTargets, setLocalPersonalTargets] = useState<string[] | null>(null);
  const confirmedPersonalRef = useRef<string[] | null>(null);
  const [localCompanyEnabled, setLocalCompanyEnabled] = useState<boolean | null>(null);
  const [localCompanyTargets, setLocalCompanyTargets] = useState<string[] | null>(null);
  const [localCompanyVersion, setLocalCompanyVersion] = useState<number | null>(null);

  useEffect(() => {
    setLocalPersonalTargets(null);
    confirmedPersonalRef.current = null;
  }, [automation.automation_id, automation.dalton_notify_route_targets]);

  useEffect(() => {
    setLocalCompanyEnabled(null);
    setLocalCompanyTargets(null);
    setLocalCompanyVersion(null);
  }, [
    automation.automation_id,
    automation.dalton_notify_effective,
    automation.dalton_notify_route_targets,
    automation.config_version,
    expectedConfigVersion,
  ]);

  useEffect(() => {
    setSaveError(null);
    setPopoverOpen(false);
  }, [automation.automation_id]);

  const prefsReady = Boolean(prefsLoaded) && !prefsLoading && canNotifyChannels;
  const prefs = modelPrefs(preferences);
  const masterEnabled = prefs.dalton_notify_enabled === true;
  const globalTargets = Array.isArray(prefs.dalton_notify_targets)
    ? prefs.dalton_notify_targets
    : [];
  const labels = prefs.dalton_notify_target_labels ?? {};
  const routes = (prefs.dalton_notify_routes ?? {}) as NotifyRoutes;
  const overrides = prefs.dalton_notify_overrides;

  const companyEnabled = localCompanyEnabled ?? automation.dalton_notify_effective === true;
  const companyTargets =
    localCompanyTargets ??
    (Array.isArray(automation.dalton_notify_route_targets)
      ? automation.dalton_notify_route_targets
      : []);
  const companyChats = companyTargets.filter(isChatTarget);
  const companyDiscordChannels = companyTargets.filter(isDiscordChannelTarget);
  const companyPersonalTargets = companyTargets.filter((tgt) => !isGroupOrChannelTarget(tgt));

  const bindingsQuery = useQuery({
    queryKey: queryKeys.dalton.channelBindings(),
    queryFn: () =>
      typeof fetchDaltonChannelBindings === 'function'
        ? fetchDaltonChannelBindings()
        : Promise.resolve(null),
    enabled:
      canNotifyChannels &&
      !isExcluded &&
      (isCompany
        ? isAdmin &&
          !isDeleted &&
          (popoverOpen || companyDiscordChannels.length > 0 || companyPersonalTargets.length > 0)
        : prefsReady && masterEnabled && canWeixin),
    staleTime: 5 * 60_000,
    retry: false,
  });

  const wxAccount = bindingsQuery.data?.weixin_account;
  const connectedWeixinTarget =
    canWeixin &&
    wxAccount &&
    wxAccount.status === 'active' &&
    wxAccount.channel_enabled !== false &&
    wxAccount.member_allowed !== false &&
    wxAccount.platform_user_id
      ? `weixin:user:${wxAccount.platform_user_id}`
      : null;
  const connectedWeixinLabel = connectedWeixinTarget
    ? wxAccount?.ilink_username ||
      wxAccount?.platform_username ||
      wxAccount?.masked_ilink_user_id ||
      t('dalton.notifyTargets.platformWeixin', '微信')
    : '';

  const discordChannelNames = new Map<string, string>();
  if (canDiscord && bindingsQuery.data) {
    const rawApps = bindingsQuery.data.settings?.apps;
    const rawDiscordChats =
      rawApps && typeof rawApps === 'object' && !Array.isArray(rawApps)
        ? (rawApps as Record<string, { chats?: Record<string, { name?: string | null }> }>)
            .discord?.chats
        : undefined;
    if (rawDiscordChats && typeof rawDiscordChats === 'object') {
      for (const [addr, cfg] of Object.entries(rawDiscordChats)) {
        const match = /^discord:([0-9]+)$/.exec(addr.trim());
        if (!match) continue;
        const tgt = `discord:channel:${match[1]}`;
        const cfgName = cfg && typeof cfg.name === 'string' ? cfg.name.trim() : '';
        discordChannelNames.set(tgt, cfgName);
      }
    }
    if (Array.isArray(bindingsQuery.data.chat_bindings)) {
      for (const binding of bindingsQuery.data.chat_bindings) {
        if (
          !binding ||
          binding.platform !== 'discord' ||
          typeof binding.chat_address !== 'string'
        ) {
          continue;
        }
        const match = /^discord:([0-9]+)$/.exec(binding.chat_address.trim());
        if (!match) continue;
        const tgt = `discord:channel:${match[1]}`;
        const existing = discordChannelNames.get(tgt) ?? '';
        const bindingName = typeof binding.chat_name === 'string' ? binding.chat_name.trim() : '';
        if (!discordChannelNames.has(tgt) || (!existing && bindingName)) {
          discordChannelNames.set(tgt, existing || bindingName);
        }
      }
    }
  }

  const boundPersonalTargets: string[] = [];
  const boundAccountLabels: Record<string, string> = {};
  const feishuBinding = bindingsQuery.data?.bindings?.feishu;
  if (canFeishu && feishuBinding?.linked && feishuBinding.platform_user_id) {
    const tgt = `feishu:user:${feishuBinding.platform_user_id}`;
    boundPersonalTargets.push(tgt);
    boundAccountLabels[tgt] = feishuBinding.platform_username || feishuBinding.platform_user_id;
  }
  const discordBinding = bindingsQuery.data?.bindings?.discord;
  if (canDiscord && discordBinding?.linked && discordBinding.platform_user_id) {
    const tgt = `discord:user:${discordBinding.platform_user_id}`;
    boundPersonalTargets.push(tgt);
    boundAccountLabels[tgt] = discordBinding.platform_username || discordBinding.platform_user_id;
  }
  if (connectedWeixinTarget) {
    boundPersonalTargets.push(connectedWeixinTarget);
    boundAccountLabels[connectedWeixinTarget] = connectedWeixinLabel;
  }

  const effectiveLabels: Record<string, string> = {
    ...boundAccountLabels,
    ...labels,
  };

  const effectivePersonalAutomation =
    isCustom && localPersonalTargets !== null
      ? { ...automation, dalton_notify_route_targets: localPersonalTargets }
      : automation;
  const routeEntry = !isCompany
    ? resolveNotifyRouteEntry(effectivePersonalAutomation, routes)
    : null;
  const routeList = routeEntry ? routeEntry.list : [];
  const inheritsCategory = routeEntry?.source === 'category';
  const weixinStatusKnown =
    !canWeixin || (bindingsQuery.data !== undefined && !bindingsQuery.isError);

  const serverRoutePersonal =
    !isCompany && isCustom && Array.isArray(automation.dalton_notify_route_targets)
      ? automation.dalton_notify_route_targets.filter(
          (tgt) =>
            !isGroupOrChannelTarget(tgt) &&
            (!weixinStatusKnown || !isWeixinUserTarget(tgt) || tgt === connectedWeixinTarget),
        )
      : [];

  const selectedPersonal: string[] | null = routeEntry
    ? routeList.filter((tgt) =>
        isCustom
          ? !isGroupOrChannelTarget(tgt) &&
            (!weixinStatusKnown || !isWeixinUserTarget(tgt) || tgt === connectedWeixinTarget)
          : globalTargets.includes(tgt) || tgt === connectedWeixinTarget,
      )
    : null;
  const selectedPersonalChats: string[] = routeEntry ? routeList.filter(isChatTarget) : [];
  const selectedPersonalDiscordChannels: string[] = routeEntry
    ? routeList.filter(isDiscordChannelTarget)
    : [];

  const personalOptions = Array.from(
    new Set([
      ...globalTargets.filter(
        (tgt) => !weixinStatusKnown || !isWeixinUserTarget(tgt) || tgt === connectedWeixinTarget,
      ),
      ...(connectedWeixinTarget ? [connectedWeixinTarget] : []),
      ...(isCustom ? [...serverRoutePersonal, ...(selectedPersonal ?? [])] : []),
    ]),
  );

  const companyDiscordOptions = Array.from(
    new Set([...discordChannelNames.keys(), ...companyDiscordChannels]),
  );
  const companyPersonalOptions = Array.from(
    new Set([
      ...globalTargets.filter(
        (tgt) =>
          !isGroupOrChannelTarget(tgt) &&
          (!weixinStatusKnown || !isWeixinUserTarget(tgt) || tgt === connectedWeixinTarget),
      ),
      ...boundPersonalTargets,
      ...companyPersonalTargets,
    ]),
  );

  const mayQueryGroups =
    canNotifyChannels &&
    !isExcluded &&
    (isCompany
      ? popoverOpen || companyChats.length > 0
      : prefsReady &&
        masterEnabled &&
        (popoverOpen || selectedPersonalChats.length > 0 || personalOptions.length === 0));

  const groupsQuery = useQuery({
    queryKey: queryKeys.dalton.feishuGroups(),
    queryFn: () =>
      typeof fetchDaltonFeishuGroups === 'function'
        ? fetchDaltonFeishuGroups()
        : Promise.resolve({ ok: true, groups: [] }),
    enabled: mayQueryGroups,
    staleTime: 5 * 60_000,
    retry: false,
  });

  if (!canNotifyChannels) {
    return null;
  }

  const groups: DaltonFeishuGroup[] = groupsQuery.data?.groups ?? [];
  const groupNames = new Map(groups.map((g) => [g.chat_id, g.name]));
  const groupName = (target: string) => groupNames.get(target.replace(/^feishu:chat:/, '')) ?? '';

  const formatTargetLabel = (target: string): string => {
    if (effectiveLabels[target]) return effectiveLabels[target];
    if (isChatTarget(target)) {
      const name = groupName(target);
      if (name) return name;
      return target.replace(/^feishu:chat:/, '');
    }
    if (isDiscordChannelTarget(target)) {
      const chName = discordChannelNames.get(target);
      if (chName) return chName;
      return `Discord #${target.replace(/^discord:channel:/, '')}`;
    }
    return target;
  };

  const validProfileId = extractValidReportProfileId(automation);
  const contentDescription =
    validProfileId === GENERAL_CARD_REPORT_PROFILE
      ? t('automation:notifyContentGeneralCardReport', '推送内容：按任务指令生成的通用飞书卡片')
      : validProfileId
        ? t('automation:notifyContentReportProfile', {
            name: formatReportProfileLabel(validProfileId, t, reportProfileCatalog),
          })
        : t('automation:notifyContentSummaryCard');
  // Report cards (set in the task's edit form) are listed here too, so one
  // section shows everywhere a run's results go.
  const reportCardTargets = validProfileId
    ? (extractReportProfile(automation.metadata)?.report_targets ?? [])
    : [];

  // 1. Excluded background patrol tasks (dalton-*-watch, dalton-*-delta, dalton-director-daily, dalton-data-health)
  if (isExcluded) {
    return (
      <section className="automation-inspector-section" data-testid="automation-notify-section">
        <h3 className="automations-kicker">{t('automation:notifySectionTitle')}</h3>
        <div className="automation-report">
          <p className="text-xs leading-relaxed" style={{ color: 'var(--color-text-secondary)' }}>
            {t('automation:notifyBackgroundPatrolReason')}
          </p>
        </div>
      </section>
    );
  }

  const formatSaveErr = (err: unknown): string => {
    const detail = err instanceof Error && err.message ? err.message : '';
    return detail
      ? t('automation:notifySaveFailedWithReason', { reason: detail })
      : t('automation:notifySaveFailed');
  };

  const renderChip = (
    target: string,
    labelText: string,
    removable: boolean,
    onRemove?: () => void,
  ) => (
    <span
      key={target}
      title={labelText}
      className="inline-flex max-w-full items-center gap-1 rounded-full border px-2.5 py-0.5 text-xs"
      style={{
        borderColor: 'var(--color-border-muted)',
        backgroundColor: 'var(--color-bg-subtle, var(--color-bg-elevated))',
        color: 'var(--color-text-primary)',
      }}
    >
      <span className="max-w-[200px] truncate">{labelText}</span>
      {removable && onRemove && (
        <button
          type="button"
          onClick={onRemove}
          disabled={saving}
          aria-label={t('automation:notifyRemoveTarget', { name: labelText })}
          className="tap-target [--tap-target-w:28px] inline-flex h-3.5 w-3.5 shrink-0 items-center justify-center rounded-full hover:bg-black/10 disabled:opacity-50"
          style={{ color: 'var(--color-text-tertiary)' }}
        >
          <X className="h-2.5 w-2.5" aria-hidden="true" />
        </button>
      )}
    </span>
  );

  const renderOptionRow = (
    key: string,
    title: string,
    sub: string,
    checked: boolean,
    onToggle: () => void,
    ariaLabel: string,
  ) => (
    <button
      key={key}
      type="button"
      role="checkbox"
      aria-checked={checked}
      aria-label={ariaLabel}
      onClick={onToggle}
      disabled={saving}
      aria-busy={saving}
      className="flex items-start gap-2 rounded px-2 py-1.5 text-left text-xs hover:bg-popover disabled:opacity-60"
    >
      <span
        aria-hidden="true"
        className="mt-0.5 flex h-3.5 w-3.5 shrink-0 items-center justify-center rounded-sm border"
        style={{
          borderColor: 'var(--color-border-muted)',
          backgroundColor: checked ? 'var(--color-accent-primary)' : 'transparent',
        }}
      >
        {checked && <Check className="h-3 w-3 text-white" />}
      </span>
      <span className="flex min-w-0 flex-col">
        <span className="truncate" title={title} style={{ color: 'var(--color-text-primary)' }}>
          {title}
        </span>
        <span
          className="truncate font-mono text-[11px]"
          title={sub}
          style={{ color: 'var(--color-text-tertiary)' }}
        >
          {sub}
        </span>
      </span>
    </button>
  );

  const contentDescriptionBlock = (
    <div
      className="mt-3 space-y-1 border-t pt-2.5 text-xs"
      style={{
        borderColor: 'var(--color-shell-divider, var(--color-border-muted))',
        color: 'var(--color-text-tertiary)',
      }}
    >
      <p data-testid="automation-notify-content-desc">{contentDescription}</p>
      {reportCardTargets.length > 0 && (
        <p data-testid="automation-notify-report-targets">
          {/* Company tasks are edited elsewhere, so only personal tasks get the "change in Edit" pointer. */}
          {t(isCompany ? 'automation:notifyReportCardTargetsReadOnly' : 'automation:notifyReportCardTargets', {
            targets: formatUnitList(reportCardTargets.map(formatTargetLabel), locale),
          })}
        </p>
      )}
      {isPriceMove && (
        <p data-testid="automation-notify-price-move-note">{t('automation:notifyPriceMoveNote')}</p>
      )}
    </div>
  );

  // 2. Company shared tasks: admin editable, member read-only
  if (isCompany) {
    const canAdminEdit = isAdmin && !isDeleted;
    const effectiveVersion =
      localCompanyVersion ?? expectedConfigVersion ?? automation.config_version ?? null;
    const versionReady = effectiveVersion != null;
    const staleCompanyChats = companyChats.filter((tgt) => !groupName(tgt));

    const saveCompanyPatch = (patch: { notify_enabled?: boolean; notify_routes?: string[] }) => {
      if (saving || !canAdminEdit) return;
      const prevEnabled = companyEnabled;
      const prevTargets = companyTargets;
      setSaveError(null);
      setSaving(true);
      if (patch.notify_enabled !== undefined) setLocalCompanyEnabled(patch.notify_enabled);
      if (patch.notify_routes !== undefined) setLocalCompanyTargets(patch.notify_routes);
      void updateCompanyAutomationNotify(automation.automation_id, {
        ...patch,
        ...(effectiveVersion != null ? { expected_config_version: effectiveVersion } : {}),
      })
        .then((res) => {
          setLocalCompanyEnabled(res.dalton_notify_effective);
          setLocalCompanyTargets(res.dalton_notify_route_targets);
          setLocalCompanyVersion(res.config_version);
          void queryClient.invalidateQueries({ queryKey: queryKeys.automations.all });
        })
        .catch((err: unknown) => {
          setLocalCompanyEnabled(prevEnabled);
          setLocalCompanyTargets(prevTargets);
          setSaveError(formatSaveErr(err));
        })
        .finally(() => setSaving(false));
    };

    const toggleCompanyTarget = (target: string) => {
      const nextRaw = companyTargets.includes(target)
        ? companyTargets.filter((item) => item !== target)
        : [...companyTargets, target];
      const nextRoutes = [
        ...nextRaw.filter((item) => !isGroupOrChannelTarget(item)),
        ...nextRaw.filter(isGroupOrChannelTarget),
      ];
      saveCompanyPatch({ notify_routes: nextRoutes });
    };

    return (
      <section className="automation-inspector-section" data-testid="automation-notify-section">
        <h3 className="automations-kicker">{t('automation:notifySectionTitle')}</h3>
        <div className="automation-report">
          <div className="flex items-center justify-between gap-3">
            <span className="text-xs font-medium" style={{ color: 'var(--color-text-primary)' }}>
              {t('automation:notifySendAfterRun')}
            </span>
            {canAdminEdit ? (
              <ToggleSwitch
                checked={companyEnabled}
                onChange={() => saveCompanyPatch({ notify_enabled: !companyEnabled })}
                disabled={saving || !versionReady}
                ariaLabel={`${t('automation:notifySectionTitle')} ${automation.name}`}
              />
            ) : (
              <span
                className="rounded-full border px-2 py-0.5 text-[11px]"
                data-testid="automation-notify-readonly-status"
                style={{
                  borderColor: 'var(--color-border-muted)',
                  color: companyEnabled
                    ? 'var(--color-text-primary)'
                    : 'var(--color-text-tertiary)',
                }}
              >
                {t(companyEnabled ? 'automation:notifyStatusOn' : 'automation:notifyStatusOff')}
              </span>
            )}
          </div>

          {(companyEnabled || companyTargets.length > 0) && (
            <div className="mt-3 space-y-1.5">
              <div className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                {t('automation:notifySendTo')}
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                {companyTargets.length > 0 ? (
                  companyTargets.map((tgt) =>
                    renderChip(
                      tgt,
                      formatTargetLabel(tgt),
                      canAdminEdit,
                      canAdminEdit ? () => toggleCompanyTarget(tgt) : undefined,
                    ),
                  )
                ) : (
                  <span className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                    {t(
                      canAdminEdit
                        ? 'automation:notifyPickTargetsHint'
                        : 'automation:notifyNoTargetsConfigured',
                    )}
                  </span>
                )}
                {canAdminEdit && (
                  <Popover open={popoverOpen} onOpenChange={setPopoverOpen}>
                    <PopoverTrigger asChild>
                      <button
                        type="button"
                        disabled={saving || !versionReady}
                        aria-label={`${t('automation:notifyPickTargets')} ${automation.name}`}
                        className="inline-flex items-center gap-1 rounded-full border border-dashed px-2.5 py-0.5 text-xs hover:bg-black/5 disabled:opacity-50"
                        style={{
                          borderColor: 'var(--color-border-muted)',
                          color: 'var(--color-text-secondary)',
                        }}
                      >
                        <Plus className="h-3 w-3" aria-hidden="true" />
                        <span>{t('automation:notifyPickTargets')}</span>
                        <ChevronDown className="h-3 w-3" aria-hidden="true" />
                      </button>
                    </PopoverTrigger>
                    <PopoverContent align="start" className="w-72 p-1.5">
                      <p className="px-2 py-1 text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                        {t('automation:notifyPopoverHint')}
                      </p>
                      {(groups.length > 0 || staleCompanyChats.length > 0) && (
                        <>
                          <p
                            className="px-2 pt-1 pb-0.5 text-[11px] font-semibold"
                            style={{ color: 'var(--color-text-secondary)' }}
                          >
                            {t('automation:notifyFeishuGroups')}
                          </p>
                          <div className="flex flex-col">
                            {groups.map((group) => {
                              const tgt = `feishu:chat:${group.chat_id}`;
                              return renderOptionRow(
                                tgt,
                                group.name || t('automation:notifyUnnamedGroup'),
                                tgt,
                                companyChats.includes(tgt),
                                () => toggleCompanyTarget(tgt),
                                `${t('automation:notifyFeishuGroups')} ${group.name || group.chat_id}`,
                              );
                            })}
                            {staleCompanyChats.map((tgt) => {
                              const id = tgt.replace(/^feishu:chat:/, '');
                              return renderOptionRow(
                                tgt,
                                `${id}（${t('dalton.notify.targetsGroupLeft', '已退群')}）`,
                                tgt,
                                true,
                                () => toggleCompanyTarget(tgt),
                                `${t('automation:notifyFeishuGroups')} ${id}`,
                              );
                            })}
                          </div>
                        </>
                      )}
                      {companyDiscordOptions.length > 0 && (
                        <>
                          <p
                            className="px-2 pt-2 pb-0.5 text-[11px] font-semibold"
                            style={{ color: 'var(--color-text-secondary)' }}
                          >
                            {t('automation:notifyDiscordChannels')}
                          </p>
                          <div className="flex flex-col">
                            {companyDiscordOptions.map((tgt) => {
                              const id = tgt.replace(/^discord:channel:/, '');
                              const label =
                                effectiveLabels[tgt] ||
                                discordChannelNames.get(tgt) ||
                                `Discord #${id}`;
                              return renderOptionRow(
                                tgt,
                                label,
                                tgt,
                                companyDiscordChannels.includes(tgt),
                                () => toggleCompanyTarget(tgt),
                                `${t('automation:notifyDiscordChannels')} ${label}`,
                              );
                            })}
                          </div>
                        </>
                      )}
                      {companyPersonalOptions.length > 0 && (
                        <>
                          <p
                            className="px-2 pt-2 pb-0.5 text-[11px] font-semibold"
                            style={{ color: 'var(--color-text-secondary)' }}
                          >
                            {t('automation:notifyPersonalGroup')}
                          </p>
                          <div className="flex flex-col">
                            {companyPersonalOptions.map((tgt) =>
                              renderOptionRow(
                                tgt,
                                effectiveLabels[tgt] || tgt,
                                tgt,
                                companyPersonalTargets.includes(tgt),
                                () => toggleCompanyTarget(tgt),
                                `${t('automation:notifyPersonalGroup')} ${effectiveLabels[tgt] || tgt}`,
                              ),
                            )}
                          </div>
                        </>
                      )}
                      {groups.length === 0 &&
                        staleCompanyChats.length === 0 &&
                        companyDiscordOptions.length === 0 &&
                        companyPersonalOptions.length === 0 && (
                          <p className="px-2 py-2 text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                            {t('automation:notifyNoTargetsConfigured')}
                          </p>
                        )}
                    </PopoverContent>
                  </Popover>
                )}
              </div>
            </div>
          )}

          {!canAdminEdit && (
            <p
              className="mt-2.5 text-xs"
              data-testid="automation-notify-readonly-reason"
              style={{ color: 'var(--color-text-tertiary)' }}
            >
              {t(
                isDeleted
                  ? 'automation:notifyDeletedReadonly'
                  : 'automation:notifyCompanyMemberReadonly',
              )}
            </p>
          )}

          {saveError && (
            <p
              role="alert"
              className="mt-2 text-xs"
              style={{ color: 'var(--color-loss, var(--color-icon-danger))' }}
              data-testid="automation-notify-save-error"
            >
              {saveError}
            </p>
          )}

          {contentDescriptionBlock}
        </div>
      </section>
    );
  }

  // 3. Personal & research tasks
  const { enabled: taskEnabled } = resolveDaltonAutomationNotifyState(automation, overrides);
  const autoId = automation.automation_id?.trim();
  const overrideKey =
    autoId && automation.dalton_notify_category !== 'data_task'
      ? `automation:${autoId}`
      : automation.name;
  const routeKey = autoId ? `automation:${autoId}` : automation.name;

  const stalePersonalChats = selectedPersonalChats.filter((tgt) => !groupName(tgt));
  const selectedTargets = [
    ...(selectedPersonal ?? []),
    ...selectedPersonalChats,
    ...selectedPersonalDiscordChannels,
  ];
  const usesDefaultPersonal = !isCustom && routeEntry === null;

  const needsMasterSwitch = prefsReady && !masterEnabled;
  const needsChannelBind =
    prefsReady &&
    masterEnabled &&
    personalOptions.length === 0 &&
    groups.length === 0 &&
    routeList.length === 0 &&
    !groupsQuery.isLoading;
  const blockEnableForBind = needsChannelBind && !taskEnabled;

  const handlePersonalToggle = () => {
    if (!prefsReady || !masterEnabled || saving || isDeleted) return;
    if (!taskEnabled && needsChannelBind) return;
    setSaveError(null);
    setSaving(true);
    void updatePreferences
      .mutateAsync(
        splitPreferenceWrite({
          dalton_notify_overrides: {
            [overrideKey]: !taskEnabled,
          },
        }),
      )
      .then(() => {
        void queryClient.invalidateQueries({ queryKey: queryKeys.user.preferences() });
        void queryClient.invalidateQueries({ queryKey: queryKeys.automations.all });
      })
      .catch((err: unknown) => {
        setSaveError(formatSaveErr(err));
      })
      .finally(() => setSaving(false));
  };

  const togglePersonalTarget = (target: string) => {
    if (saving || isDeleted || !prefsReady || !masterEnabled) return;
    const rawBase = routeEntry !== null ? [...routeList] : isCustom ? [] : [...globalTargets];
    const baseRoute = weixinStatusKnown
      ? rawBase.filter((tgt) => !isWeixinUserTarget(tgt) || tgt === connectedWeixinTarget)
      : rawBase;
    const nextRaw = baseRoute.includes(target)
      ? baseRoute.filter((tgt) => tgt !== target)
      : [...baseRoute, target];
    const nextRoute = [
      ...nextRaw.filter((tgt) => !isGroupOrChannelTarget(tgt)),
      ...nextRaw.filter(isGroupOrChannelTarget),
    ];
    setSaveError(null);
    setSaving(true);
    if (isCustom) {
      setLocalPersonalTargets(nextRoute);
    }
    void updatePreferences
      .mutateAsync(
        splitPreferenceWrite({
          dalton_notify_routes: {
            [routeKey]: nextRoute,
          },
        }),
      )
      .then(() => {
        if (isCustom) confirmedPersonalRef.current = nextRoute;
        void queryClient.invalidateQueries({ queryKey: queryKeys.user.preferences() });
        void queryClient.invalidateQueries({ queryKey: queryKeys.automations.all });
      })
      .catch((err: unknown) => {
        if (isCustom) {
          setLocalPersonalTargets(confirmedPersonalRef.current);
        }
        setSaveError(formatSaveErr(err));
      })
      .finally(() => setSaving(false));
  };

  const defaultPersonalTooltip =
    globalTargets.length > 0
      ? globalTargets.map((tgt) => effectiveLabels[tgt] || tgt).join('、')
      : t('automation:notifyDefaultPersonalTargets');

  return (
    <section className="automation-inspector-section" data-testid="automation-notify-section">
      <h3 className="automations-kicker">{t('automation:notifySectionTitle')}</h3>
      <div className="automation-report">
        <div className="flex items-center justify-between gap-3">
          <span className="text-xs font-medium" style={{ color: 'var(--color-text-primary)' }}>
            {t('automation:notifySendAfterRun')}
          </span>
          {isDeleted ? (
            <span
              className="rounded-full border px-2 py-0.5 text-[11px]"
              data-testid="automation-notify-readonly-status"
              style={{
                borderColor: 'var(--color-border-muted)',
                color: taskEnabled
                  ? 'var(--color-text-primary)'
                  : 'var(--color-text-tertiary)',
              }}
            >
              {t(taskEnabled ? 'automation:notifyStatusOn' : 'automation:notifyStatusOff')}
            </span>
          ) : (
            <ToggleSwitch
              checked={taskEnabled}
              onChange={handlePersonalToggle}
              disabled={!prefsReady || needsMasterSwitch || blockEnableForBind || saving}
              ariaLabel={`${t('automation:notifySectionTitle')} ${automation.name}`}
              className={
                !prefsReady || needsMasterSwitch || blockEnableForBind
                  ? 'cursor-not-allowed opacity-50'
                  : undefined
              }
            />
          )}
        </div>

        {isDeleted ? (
          <>
            {(taskEnabled || selectedTargets.length > 0) && (
              <div className="mt-3 space-y-1.5">
                <div className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                  {t('automation:notifySendTo')}
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  {usesDefaultPersonal
                    ? renderChip(
                        'default-personal',
                        t('automation:notifyDefaultPersonalTargets'),
                        false,
                      )
                    : selectedTargets.length > 0
                      ? selectedTargets.map((tgt) =>
                          renderChip(tgt, formatTargetLabel(tgt), false),
                        )
                      : (
                        <span className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                          {t('automation:notifyNoTargetsConfigured')}
                        </span>
                      )}
                </div>
              </div>
            )}
            <p
              className="mt-2.5 text-xs"
              data-testid="automation-notify-readonly-reason"
              style={{ color: 'var(--color-text-tertiary)' }}
            >
              {t('automation:notifyDeletedReadonly')}
            </p>
          </>
        ) : needsMasterSwitch ? (
          <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2">
            <p
              className="text-xs"
              data-testid="automation-notify-master-off-reason"
              style={{ color: 'var(--color-text-secondary)' }}
            >
              {t('automation:notifyMasterOffReason')}
            </p>
            <SettingsNavLink to={NOTIFY_SETTINGS_PATH}>
              {t('automation:notifyGoToNotifySettings')}
            </SettingsNavLink>
          </div>
        ) : needsChannelBind ? (
          <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2">
            <p
              className="text-xs"
              data-testid="automation-notify-bind-channel-reason"
              style={{ color: 'var(--color-text-secondary)' }}
            >
              {t('automation:notifyBindChannelReason')}
            </p>
            <SettingsNavLink to={CHANNEL_BIND_PATH}>
              {t('automation:notifyGoToChannelBind')}
            </SettingsNavLink>
          </div>
        ) : (
          (taskEnabled || selectedTargets.length > 0) && (
            <div className="mt-3 space-y-1.5">
              <div className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                {t('automation:notifySendTo')}
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                {usesDefaultPersonal ? (
                  <span
                    title={defaultPersonalTooltip}
                    className="inline-flex max-w-full items-center rounded-full border px-2.5 py-0.5 text-xs"
                    style={{
                      borderColor: 'var(--color-border-muted)',
                      backgroundColor: 'var(--color-bg-subtle, var(--color-bg-elevated))',
                      color: 'var(--color-text-primary)',
                    }}
                  >
                    <span className="max-w-[200px] truncate">
                      {t('automation:notifyDefaultPersonalTargets')}
                    </span>
                  </span>
                ) : selectedTargets.length > 0 ? (
                  selectedTargets.map((tgt) =>
                    renderChip(tgt, formatTargetLabel(tgt), true, () => togglePersonalTarget(tgt)),
                  )
                ) : (
                  <span className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                    {t('automation:notifyPickTargetsHint')}
                  </span>
                )}
                <Popover open={popoverOpen} onOpenChange={setPopoverOpen}>
                  <PopoverTrigger asChild>
                    <button
                      type="button"
                      disabled={!prefsReady || saving}
                      aria-label={`${t('automation:notifyPickTargets')} ${automation.name}`}
                      className="inline-flex items-center gap-1 rounded-full border border-dashed px-2.5 py-0.5 text-xs hover:bg-black/5 disabled:opacity-50"
                      style={{
                        borderColor: 'var(--color-border-muted)',
                        color: 'var(--color-text-secondary)',
                      }}
                    >
                      <Plus className="h-3 w-3" aria-hidden="true" />
                      <span>{t('automation:notifyPickTargets')}</span>
                      <ChevronDown className="h-3 w-3" aria-hidden="true" />
                    </button>
                  </PopoverTrigger>
                  <PopoverContent align="start" className="w-72 p-1.5">
                    <p className="px-2 py-1 text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                      {t('automation:notifyPopoverHint')}
                    </p>
                    {inheritsCategory && (
                      <p
                        className="px-2 pb-1 text-[11px]"
                        style={{ color: 'var(--color-text-tertiary)' }}
                        data-testid="automation-notify-inherits-category"
                      >
                        {t('dalton.notify.targetsInheritCategory')}
                      </p>
                    )}
                    {personalOptions.length > 0 && (
                      <>
                        <p
                          className="px-2 pt-1 pb-0.5 text-[11px] font-semibold"
                          style={{ color: 'var(--color-text-secondary)' }}
                        >
                          {t('automation:notifyPersonalGroup')}
                        </p>
                        <div className="flex flex-col">
                          {personalOptions.map((tgt) =>
                            renderOptionRow(
                              tgt,
                              effectiveLabels[tgt] ||
                                (globalTargets.includes(tgt)
                                  ? t('automation:notifyUnnamedTarget')
                                  : tgt),
                              tgt,
                              selectedPersonal === null
                                ? globalTargets.includes(tgt)
                                : selectedPersonal.includes(tgt),
                              () => togglePersonalTarget(tgt),
                              `${t('automation:notifyPersonalGroup')} ${tgt}`,
                            ),
                          )}
                        </div>
                      </>
                    )}
                    {(groups.length > 0 || stalePersonalChats.length > 0) && (
                      <>
                        <p
                          className="px-2 pt-2 pb-0.5 text-[11px] font-semibold"
                          style={{ color: 'var(--color-text-secondary)' }}
                        >
                          {t('automation:notifyFeishuGroups')}
                        </p>
                        <div className="flex flex-col">
                          {groups.map((group) => {
                            const tgt = `feishu:chat:${group.chat_id}`;
                            return renderOptionRow(
                              tgt,
                              group.name || t('automation:notifyUnnamedGroup'),
                              tgt,
                              selectedPersonalChats.includes(tgt),
                              () => togglePersonalTarget(tgt),
                              `${t('automation:notifyFeishuGroups')} ${group.name || group.chat_id}`,
                            );
                          })}
                          {stalePersonalChats.map((tgt) => {
                            const id = tgt.replace(/^feishu:chat:/, '');
                            return renderOptionRow(
                              tgt,
                              `${id}（${t('dalton.notify.targetsGroupLeft', '已退群')}）`,
                              tgt,
                              true,
                              () => togglePersonalTarget(tgt),
                              `${t('automation:notifyFeishuGroups')} ${id}`,
                            );
                          })}
                        </div>
                      </>
                    )}
                    {selectedPersonalDiscordChannels.length > 0 && (
                      <>
                        <p
                          className="px-2 pt-2 pb-0.5 text-[11px] font-semibold"
                          style={{ color: 'var(--color-text-secondary)' }}
                        >
                          {t('automation:notifyDiscordChannels')}
                        </p>
                        <div className="flex flex-col">
                          {selectedPersonalDiscordChannels.map((tgt) => {
                            const id = tgt.replace(/^discord:channel:/, '');
                            return renderOptionRow(
                              tgt,
                              effectiveLabels[tgt] || `Discord #${id}`,
                              tgt,
                              routeList.includes(tgt),
                              () => togglePersonalTarget(tgt),
                              `${t('automation:notifyDiscordChannels')} ${id}`,
                            );
                          })}
                        </div>
                      </>
                    )}
                  </PopoverContent>
                </Popover>
              </div>
            </div>
          )
        )}

        {saveError && (
          <p
            role="alert"
            className="mt-2 text-xs"
            style={{ color: 'var(--color-loss, var(--color-icon-danger))' }}
            data-testid="automation-notify-save-error"
          >
            {saveError}
          </p>
        )}

        {contentDescriptionBlock}
      </div>
    </section>
  );
}
