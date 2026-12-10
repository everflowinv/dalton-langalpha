import React, { useEffect, useId, useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useCapabilities } from '@/hooks/useCapabilities';
import { usePreferences } from '@/hooks/usePreferences';
import { modelPrefs } from '@/lib/modelPreferences';
import { queryKeys } from '@/lib/queryKeys';
import { fetchDaltonChannelBindings } from '@/pages/Settings/utils/daltonApi';
import { useReportProfileCatalog } from '@/lib/dalton/useReportProfileCatalog';
import {
  GENERAL_CARD_REPORT_PROFILE,
  selectableReportProfileIds,
} from '@/lib/dalton/reportProfileUtils';
import type { ReportProfileConfig } from '@/types/automation';
import { formatReportProfileLabel } from './AutomationNotifySection';
import ChannelTargetPicker, { type ChannelTargetChannel } from './ChannelTargetPicker';
import { DaltonAdvancedFold } from './primitives/DaltonAdvancedFold';

const REPORT_CARD_CHANNELS: readonly ChannelTargetChannel[] = ['feishu'];

interface ReportProfileFieldsProps {
  value: ReportProfileConfig | null | undefined;
  onChange: (next: ReportProfileConfig | null) => void;
}

type TextTargetMode = 'inherit' | 'custom' | 'none';
type FailureTargetMode = 'inherit' | 'custom' | 'none';

function deriveTextMode(textTargets: string[] | null | undefined): TextTargetMode {
  if (textTargets === undefined || textTargets === null) return 'inherit';
  return textTargets.length === 0 ? 'none' : 'custom';
}

function deriveFailureMode(failureTargets: string[] | null | undefined): FailureTargetMode {
  if (failureTargets === undefined || failureTargets === null) return 'inherit';
  return failureTargets.length === 0 ? 'none' : 'custom';
}

export default function ReportProfileFields({ value, onChange }: ReportProfileFieldsProps) {
  const { t } = useTranslation();
  const { isAdmin } = useCallerIdentity();
  const { hasCapability } = useCapabilities();
  const canGeneralCardReport = hasCapability('fund_automations');
  const reportProfileCatalog = useReportProfileCatalog();
  const selectableProfileIds = useMemo(() => {
    const ids = selectableReportProfileIds(reportProfileCatalog);
    return canGeneralCardReport ? ids : ids.filter((id) => id !== GENERAL_CARD_REPORT_PROFILE);
  }, [canGeneralCardReport, reportProfileCatalog]);
  const selectableProfileSet = useMemo(() => new Set<string>(selectableProfileIds), [selectableProfileIds]);
  // New delivery starts with the caller's push targets that are their own bound
  // Feishu account (the one DM the server accepts without confirmation).
  const canFeishu = hasCapability('channel_feishu');
  const { preferences, isLoaded: prefsLoaded } = usePreferences();
  const bindingsQuery = useQuery({
    queryKey: queryKeys.dalton.channelBindings(),
    queryFn: fetchDaltonChannelBindings,
    enabled: canFeishu,
    staleTime: 5 * 60_000,
    retry: false,
  });
  const feishuBinding = bindingsQuery.data?.bindings?.feishu;
  const boundFeishuTarget =
    canFeishu && feishuBinding?.linked && feishuBinding.platform_user_id
      ? `feishu:user:${feishuBinding.platform_user_id}`
      : null;
  const personalTargets = modelPrefs(preferences).dalton_notify_targets;
  const defaultReportTargets = Array.isArray(personalTargets)
    ? personalTargets.filter((tgt) => tgt === boundFeishuTarget)
    : [];
  // Until the bindings arrive (or after they fail) the own account is unknown, so wait.
  const defaultsLoading = !prefsLoaded || (canFeishu && !bindingsQuery.data);
  const uid = useId();
  const [expanded, setExpanded] = useState(!!value);
  const [textMode, setTextMode] = useState<TextTargetMode>(() => deriveTextMode(value?.text_targets));
  const [failureMode, setFailureMode] = useState<FailureTargetMode>(() => deriveFailureMode(value?.failure_targets));
  const [customTextDraft, setCustomTextDraft] = useState<string[]>(() =>
    value?.text_targets && value.text_targets.length > 0 ? value.text_targets : [],
  );
  const [customFailureDraft, setCustomFailureDraft] = useState<string[]>(() =>
    value?.failure_targets && value.failure_targets.length > 0 ? value.failure_targets : [],
  );

  useEffect(() => {
    const incoming = value?.failure_targets;
    if (incoming === undefined || incoming === null) {
      setFailureMode('inherit');
      return;
    }
    if (incoming.length === 0) {
      setFailureMode((prev) => (prev === 'custom' ? 'custom' : 'none'));
      return;
    }
    setFailureMode('custom');
    setCustomFailureDraft(incoming);
  }, [value?.failure_targets]);

  useEffect(() => {
    const incoming = value?.text_targets;
    if (incoming === undefined || incoming === null) {
      setTextMode('inherit');
      return;
    }
    if (incoming.length === 0) {
      setTextMode((prev) => (prev === 'custom' ? 'custom' : 'none'));
      return;
    }
    setTextMode('custom');
    setCustomTextDraft(incoming);
  }, [value?.text_targets]);

  const active = expanded || !!value;

  if (!active) {
    return (
      <Button
        type="button"
        variant="ghost"
        size="sm"
        className="tap-target h-7 px-2 text-xs"
        disabled={defaultsLoading}
        onClick={() => {
          setExpanded(true);
          setTextMode('inherit');
          setFailureMode('inherit');
          setCustomTextDraft([]);
          setCustomFailureDraft([]);
          onChange({
            profile: '',
            report_targets: defaultReportTargets,
          });
        }}
      >
        {t('automation:reportDeliveryConfigure', '设置报告卡片推送')}
      </Button>
    );
  }

  const current: ReportProfileConfig = value ?? {
    profile: '',
    report_targets: [],
  };

  const handleTextModeChange = (mode: TextTargetMode) => {
    setTextMode(mode);
    if (mode === 'inherit') {
      const next: ReportProfileConfig = {
        profile: current.profile,
        report_targets: current.report_targets,
        ...(current.failure_targets !== undefined && current.failure_targets !== null
          ? { failure_targets: current.failure_targets }
          : {}),
      };
      onChange(next);
      return;
    }
    if (mode === 'none') {
      onChange({ ...current, text_targets: [] });
      return;
    }
    onChange({ ...current, text_targets: customTextDraft });
  };

  const handleFailureModeChange = (mode: FailureTargetMode) => {
    setFailureMode(mode);
    if (mode === 'inherit') {
      const next: ReportProfileConfig = {
        profile: current.profile,
        report_targets: current.report_targets,
        ...(current.text_targets !== undefined && current.text_targets !== null
          ? { text_targets: current.text_targets }
          : {}),
      };
      onChange(next);
      return;
    }
    if (mode === 'none') {
      onChange({ ...current, failure_targets: [] });
      return;
    }
    onChange({ ...current, failure_targets: customFailureDraft });
  };

  const savedProfile = current.profile.trim();
  const normalizedProfile = savedProfile.toLowerCase();
  const isKnownProfile = selectableProfileSet.has(normalizedProfile);
  // A saved profile outside the catalog (e.g. a per-ticker tracker) stays selectable as itself.
  const selectProfileValue = isKnownProfile ? normalizedProfile : savedProfile;

  const handleProfileSelectChange = (selected: string) => {
    if (!selected) return;
    onChange({ ...current, profile: selected });
  };

  const hasAdvancedOverride = textMode !== 'inherit' || failureMode !== 'inherit';

  return (
    <div className="space-y-2.5 max-w-md">
      <div className="space-y-1.5">
        <label htmlFor={`${uid}-profile`} className="block text-xs" style={{ color: 'var(--color-text-secondary)' }}>
          {t('automation:reportDeliveryConfirmProfile', '报告类型')}
        </label>
        <select
          id={`${uid}-profile`}
          aria-label={t('automation:reportDeliveryConfirmProfile', '报告类型')}
          value={selectProfileValue}
          onChange={(e) => handleProfileSelectChange(e.target.value)}
          className="h-9 w-full rounded-md border px-2.5 text-xs"
          style={{
            backgroundColor: 'var(--color-bg-input, var(--color-bg-elevated))',
            borderColor: 'var(--color-border-muted)',
            color: 'var(--color-text-primary)',
          }}
        >
          <option value="" disabled={Boolean(savedProfile)}>
            {t('automation:reportDeliveryProfilePlaceholder', '请选择报告类型')}
          </option>
          {savedProfile && !isKnownProfile && (
            <option value={savedProfile}>
              {formatReportProfileLabel(savedProfile, t, reportProfileCatalog)}
            </option>
          )}
          {selectableProfileIds.map((profileId) => (
            <option key={profileId} value={profileId}>
              {formatReportProfileLabel(profileId, t, reportProfileCatalog)}
            </option>
          ))}
        </select>
        {selectProfileValue === GENERAL_CARD_REPORT_PROFILE && (
          <p className="text-[11px] leading-relaxed" style={{ color: 'var(--color-text-tertiary)' }}>
            {t(
              'automation:reportDeliveryProfileGeneralHint',
              '适用于常规定时任务：卡片发给报告卡片目标，请至少选择一个飞书卡片目标。',
            )}
          </p>
        )}
      </div>

      <div className="space-y-1">
        <label htmlFor={`${uid}-report`} className="block text-xs" style={{ color: 'var(--color-text-secondary)' }}>
          {t('automation:reportDeliveryConfirmReportTargets', '报告卡片目标')}
        </label>
        <ChannelTargetPicker
          id={`${uid}-report`}
          ariaLabel={t('automation:reportDeliveryConfirmReportTargets', '报告卡片目标')}
          value={current.report_targets}
          onChange={(next) => onChange({ ...current, report_targets: next })}
          channels={REPORT_CARD_CHANNELS}
          includeGroups={isAdmin}
          placeholder="feishu:chat:oc_... / feishu:user:ou_..."
        />
      </div>

      <DaltonAdvancedFold
        defaultOpen={hasAdvancedOverride}
        testId="report-delivery-advanced"
      >
      <div className="space-y-1.5">
        <label htmlFor={`${uid}-text-mode`} className="block text-xs" style={{ color: 'var(--color-text-secondary)' }}>
          {t('automation:reportDeliveryConfirmTextTargets', '纯文本目标')}
        </label>
        <select
          id={`${uid}-text-mode`}
          aria-label={t('automation:reportDeliveryTextMode', '纯文本发送方式')}
          value={textMode}
          onChange={(e) => handleTextModeChange(e.target.value as TextTargetMode)}
          className="h-9 w-full rounded-md border px-2.5 text-xs"
          style={{
            backgroundColor: 'var(--color-bg-input, var(--color-bg-elevated))',
            borderColor: 'var(--color-border-muted)',
            color: 'var(--color-text-primary)',
          }}
        >
          <option value="inherit">{t('automation:reportDeliveryTextModeInherit', '沿用报告卡片目标')}</option>
          <option value="custom">{t('automation:reportDeliveryTextModeCustom', '自定义纯文本目标')}</option>
          <option value="none">{t('automation:reportDeliveryTextModeNone', '不发送纯文本')}</option>
        </select>
        {textMode === 'custom' && (
          <ChannelTargetPicker
            id={`${uid}-text`}
            ariaLabel={t('automation:reportDeliveryConfirmTextTargets', '纯文本目标')}
            value={current.text_targets ?? []}
            onChange={(next) => {
              setCustomTextDraft(next);
              onChange({ ...current, text_targets: next });
            }}
            includeGroups={isAdmin}
            placeholder="feishu:chat:oc_... / discord:channel:..."
          />
        )}
      </div>

      <div className="space-y-1.5">
        <label htmlFor={`${uid}-failure-mode`} className="block text-xs" style={{ color: 'var(--color-text-secondary)' }}>
          {t('automation:reportDeliveryConfirmFailureTargets', '失败告警目标')}
        </label>
        <select
          id={`${uid}-failure-mode`}
          aria-label={t('automation:reportDeliveryFailureMode', '失败提醒方式')}
          value={failureMode}
          onChange={(e) => handleFailureModeChange(e.target.value as FailureTargetMode)}
          className="h-9 w-full rounded-md border px-2.5 text-xs"
          style={{
            backgroundColor: 'var(--color-bg-input, var(--color-bg-elevated))',
            borderColor: 'var(--color-border-muted)',
            color: 'var(--color-text-primary)',
          }}
        >
          <option value="inherit">{t('automation:reportDeliveryFailureModeInherit', '跟随全局运维通知设置')}</option>
          <option value="custom">{t('automation:reportDeliveryFailureModeCustom', '指定失败提醒目标')}</option>
          <option value="none">{t('automation:reportDeliveryFailureModeNone', '关闭失败提醒')}</option>
        </select>
        {failureMode === 'custom' && (
          <ChannelTargetPicker
            id={`${uid}-failure`}
            ariaLabel={t('automation:reportDeliveryConfirmFailureTargets', '失败告警目标')}
            value={current.failure_targets ?? []}
            onChange={(next) => {
              setCustomFailureDraft(next);
              onChange({ ...current, failure_targets: next });
            }}
            includeGroups={isAdmin}
            placeholder="feishu:chat:oc_... / discord:channel:... / feishu:user:ou_..."
          />
        )}
      </div>
      </DaltonAdvancedFold>

      <div>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="tap-target h-7 px-2 text-xs"
          onClick={() => {
            setExpanded(false);
            setTextMode('inherit');
            setFailureMode('inherit');
            setCustomTextDraft([]);
            setCustomFailureDraft([]);
            onChange(null);
          }}
        >
          {t('automation:reportDeliveryClear', '移除报告推送设置')}
        </Button>
      </div>
    </div>
  );
}
