import React, { useId, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { ChevronDown, Plus, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { CheckboxChoice } from '@/components/ui/choice';
import { Input } from '@/components/ui/input';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { useCapabilities } from '@/hooks/useCapabilities';
import { usePreferences } from '@/hooks/usePreferences';
import { modelPrefs } from '@/lib/modelPreferences';
import { queryKeys } from '@/lib/queryKeys';
import {
  fetchDaltonChannelBindings,
  fetchDaltonFeishuGroups,
  type DaltonFeishuGroup,
} from '@/pages/Settings/utils/daltonApi';

export type ChannelTargetChannel = 'feishu' | 'discord' | 'weixin';

export interface ChannelTargetOption {
  target: string;
  label: string;
}

export interface ChannelTargetGroup {
  id: ChannelTargetChannel;
  title: string;
  options: ChannelTargetOption[];
}

export interface ChannelTargetDirectory {
  groups: ChannelTargetGroup[];
  /** Readable name for a known target, or null when no name is available. */
  resolveTargetLabel: (target: string) => string | null;
  /** Readable name when known, otherwise the raw target ID unchanged. */
  formatTargetLabel: (target: string) => string;
  isLoading: boolean;
}

export interface ChannelTargetPickerProps {
  value: string[];
  onChange: (next: string[]) => void;
  id?: string;
  ariaLabel?: string;
  placeholder?: string;
  disabled?: boolean;
  /** Restrict selectable dropdown options to specific channels (already-loaded values are kept intact). */
  channels?: readonly ChannelTargetChannel[];
  /** Whether group/channel targets (Feishu groups, Discord channels) appear in the dropdown. Defaults to true. */
  includeGroups?: boolean;
}

function parseManualTargets(raw: string): string[] {
  return raw
    .split(/[\n,]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

/**
 * Shared directory of selectable channel targets (Feishu, Discord, WeChat) and
 * their human-readable labels, gated per channel by `useCapabilities()`.
 */
export function useChannelTargetDirectory(
  options: {
    enabled?: boolean;
    channels?: readonly ChannelTargetChannel[];
    includeGroups?: boolean;
  } = {},
): ChannelTargetDirectory {
  const { enabled = true, channels, includeGroups = true } = options;
  const { t } = useTranslation();
  const { hasCapability } = useCapabilities();
  const canFeishu = hasCapability('channel_feishu') && (!channels || channels.includes('feishu'));
  const canDiscord = hasCapability('channel_discord') && (!channels || channels.includes('discord'));
  const canWeixin = hasCapability('channel_weixin') && (!channels || channels.includes('weixin'));

  const { preferences } = usePreferences();
  const prefLabels = modelPrefs(preferences).dalton_notify_target_labels ?? {};

  const bindingsQuery = useQuery({
    queryKey: queryKeys.dalton.channelBindings(),
    queryFn: () =>
      typeof fetchDaltonChannelBindings === 'function'
        ? fetchDaltonChannelBindings()
        : Promise.resolve(null),
    enabled: enabled && (canFeishu || canDiscord || canWeixin),
    staleTime: 5 * 60_000,
    retry: false,
  });

  const groupsQuery = useQuery({
    queryKey: queryKeys.dalton.feishuGroups(),
    queryFn: () =>
      typeof fetchDaltonFeishuGroups === 'function'
        ? fetchDaltonFeishuGroups()
        : Promise.resolve({ ok: true, groups: [] }),
    enabled: enabled && canFeishu && includeGroups,
    staleTime: 5 * 60_000,
    retry: false,
  });

  const labelMap = new Map<string, string>();
  const groups: ChannelTargetGroup[] = [];

  if (canFeishu) {
    const feishuOptions: ChannelTargetOption[] = [];
    const seen = new Set<string>();

    const feishuBinding = bindingsQuery.data?.bindings?.feishu;
    if (feishuBinding?.linked && feishuBinding.platform_user_id) {
      const tgt = `feishu:user:${feishuBinding.platform_user_id}`;
      const username = feishuBinding.platform_username?.trim() ?? '';
      const baseLabel = username
        ? t('automation:channelTargetMyFeishuDmNamed', { name: username })
        : t('automation:channelTargetMyFeishuDm');
      const label = prefLabels[tgt]?.trim() || baseLabel;
      labelMap.set(tgt, label);
      feishuOptions.push({ target: tgt, label });
      seen.add(tgt);
    }

    if (includeGroups) {
      const feishuGroups: DaltonFeishuGroup[] = groupsQuery.data?.groups ?? [];
      for (const group of feishuGroups) {
        if (!group?.chat_id) continue;
        const tgt = `feishu:chat:${group.chat_id}`;
        if (seen.has(tgt)) continue;
        seen.add(tgt);
        const prefLabel = prefLabels[tgt]?.trim() ?? '';
        const groupName = group.name?.trim() ?? '';
        const resolved = prefLabel || groupName;
        if (resolved) {
          labelMap.set(tgt, resolved);
        }
        feishuOptions.push({
          target: tgt,
          label: resolved || t('automation:notifyUnnamedGroup'),
        });
      }
    }

    if (feishuOptions.length > 0) {
      groups.push({
        id: 'feishu',
        title: t('automation:channelGroupFeishu'),
        options: feishuOptions,
      });
    }
  }

  if (canDiscord) {
    const discordOptions: ChannelTargetOption[] = [];
    const seen = new Set<string>();

    const discordBinding = bindingsQuery.data?.bindings?.discord;
    if (discordBinding?.linked && discordBinding.platform_user_id) {
      const tgt = `discord:user:${discordBinding.platform_user_id}`;
      const username = discordBinding.platform_username?.trim() ?? '';
      const baseLabel = username
        ? t('automation:channelTargetMyDiscordDmNamed', { name: username })
        : t('automation:channelTargetMyDiscordDm');
      const label = prefLabels[tgt]?.trim() || baseLabel;
      labelMap.set(tgt, label);
      discordOptions.push({ target: tgt, label });
      seen.add(tgt);
    }

    if (includeGroups) {
      const discordChannelNames = new Map<string, string>();
      if (bindingsQuery.data) {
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
          for (const entry of bindingsQuery.data.chat_bindings) {
            if (
              !entry ||
              typeof entry !== 'object' ||
              (entry as { platform?: unknown }).platform !== 'discord' ||
              typeof (entry as { chat_address?: unknown }).chat_address !== 'string'
            ) {
              continue;
            }
            const binding = entry as { chat_address: string; chat_name?: unknown };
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

      for (const [tgt, chName] of discordChannelNames.entries()) {
        if (seen.has(tgt)) continue;
        seen.add(tgt);
        const id = tgt.replace(/^discord:channel:/, '');
        const label = prefLabels[tgt]?.trim() || chName || `Discord #${id}`;
        labelMap.set(tgt, label);
        discordOptions.push({ target: tgt, label });
      }
    }

    if (discordOptions.length > 0) {
      groups.push({
        id: 'discord',
        title: t('automation:channelGroupDiscord'),
        options: discordOptions,
      });
    }
  }

  if (canWeixin) {
    const wxAccount = bindingsQuery.data?.weixin_account;
    if (
      wxAccount &&
      wxAccount.status === 'active' &&
      wxAccount.channel_enabled !== false &&
      wxAccount.member_allowed !== false &&
      wxAccount.platform_user_id
    ) {
      const tgt = `weixin:user:${wxAccount.platform_user_id}`;
      const wxName = (
        wxAccount.ilink_username ||
        wxAccount.platform_username ||
        wxAccount.masked_ilink_user_id ||
        ''
      ).trim();
      const baseLabel = wxName
        ? t('automation:channelTargetMyWeixinDmNamed', { name: wxName })
        : t('automation:channelTargetMyWeixinDm');
      const label = prefLabels[tgt]?.trim() || baseLabel;
      labelMap.set(tgt, label);
      groups.push({
        id: 'weixin',
        title: t('automation:channelGroupWeixin'),
        options: [{ target: tgt, label }],
      });
    }
  }

  const resolveTargetLabel = (target: string): string | null => {
    const trimmed = target.trim();
    if (!trimmed) return null;
    const fromDirectory = labelMap.get(trimmed);
    if (fromDirectory) return fromDirectory;
    const fromPrefs = prefLabels[trimmed]?.trim();
    if (fromPrefs) return fromPrefs;
    return null;
  };

  const formatTargetLabel = (target: string): string => resolveTargetLabel(target) ?? target;

  const isLoading =
    (canFeishu && includeGroups && groupsQuery.isLoading) ||
    ((canFeishu || canDiscord || canWeixin) && bindingsQuery.isLoading);

  return {
    groups,
    resolveTargetLabel,
    formatTargetLabel,
    isLoading,
  };
}

export interface TargetPickerOption {
  target: string;
  label: string;
  checked: boolean;
}

export interface TargetPickerSection {
  id: string;
  title: string;
  options: TargetPickerOption[];
}

const CHIP_STYLE: React.CSSProperties = {
  borderColor: 'var(--color-border-muted)',
  backgroundColor: 'var(--color-bg-subtle, var(--color-bg-elevated))',
  color: 'var(--color-text-primary)',
};

/** One selected target. Without `onRemove` it is read-only. */
export function TargetChip({
  label,
  title,
  onRemove,
  removeDisabled = false,
}: {
  label: string;
  title?: string;
  onRemove?: () => void;
  removeDisabled?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <span
      title={title ?? label}
      className="inline-flex max-w-full items-center gap-1 rounded-full border px-2.5 py-0.5 text-xs"
      style={CHIP_STYLE}
    >
      <span className="max-w-[200px] truncate">{label}</span>
      {onRemove && (
        <button
          type="button"
          onClick={onRemove}
          disabled={removeDisabled}
          aria-label={t('automation:notifyRemoveTarget', { name: label })}
          className="tap-target [--tap-target-w:28px] -my-0.5 -mr-1 inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full hover:bg-(--color-bg-hover) disabled:opacity-50"
          style={{ color: 'var(--color-text-tertiary)' }}
        >
          <X className="h-3 w-3" aria-hidden="true" />
        </button>
      )}
    </span>
  );
}

/**
 * The "pick targets" button and its checklist, shared by every place that
 * picks push targets. Callers decide which targets are offered and what a
 * toggle saves; this only draws them.
 */
export function TargetPickerPopover({
  open,
  onOpenChange,
  triggerId,
  triggerAriaLabel,
  triggerDisabled = false,
  hint,
  notice,
  sections,
  onToggle,
  optionsDisabled = false,
  empty,
  footer,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  triggerId?: string;
  triggerAriaLabel: string;
  triggerDisabled?: boolean;
  hint: string;
  notice?: React.ReactNode;
  sections: TargetPickerSection[];
  onToggle: (target: string) => void;
  optionsDisabled?: boolean;
  /** Shown in place of the list when no section has an option. */
  empty?: React.ReactNode;
  footer?: React.ReactNode;
}) {
  const { t } = useTranslation();
  // Each target appears once, so every row has its own key and current state.
  const visible = sections
    .map((section) => {
      const seen = new Set<string>();
      return {
        ...section,
        options: section.options.filter((opt) => {
          if (seen.has(opt.target)) return false;
          seen.add(opt.target);
          return true;
        }),
      };
    })
    .filter((section) => section.options.length > 0);
  return (
    <Popover open={open} onOpenChange={onOpenChange}>
      <PopoverTrigger asChild>
        <button
          id={triggerId}
          type="button"
          disabled={triggerDisabled}
          aria-label={triggerAriaLabel}
          className="inline-flex items-center gap-1 rounded-full border border-dashed px-2.5 py-0.5 text-xs hover:bg-(--color-bg-hover) disabled:opacity-50"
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
          {hint}
        </p>
        {notice}
        {visible.length > 0 ? (
          <div className="max-h-60 overflow-y-auto" aria-busy={optionsDisabled || undefined}>
            {visible.map((section, index) => (
              <div key={section.id} className={index > 0 ? 'mt-1.5' : undefined}>
                <p
                  className="px-2 pt-1 pb-0.5 text-[11px] font-semibold"
                  style={{ color: 'var(--color-text-secondary)' }}
                >
                  {section.title}
                </p>
                <div className="flex flex-col">
                  {section.options.map((opt) => (
                    <CheckboxChoice
                      key={opt.target}
                      checked={opt.checked}
                      disabled={optionsDisabled}
                      onCheckedChange={() => onToggle(opt.target)}
                      className="min-h-10 items-start gap-2 rounded px-2 py-1.5 text-left text-xs hover:bg-(--color-bg-hover)"
                      markClassName="mt-0.5"
                    >
                      <span className="flex min-w-0 flex-col">
                        <span
                          className="line-clamp-2 break-words"
                          title={opt.label}
                          style={{ color: 'var(--color-text-primary)' }}
                        >
                          {opt.label}
                        </span>{' '}
                        <span
                          className="line-clamp-2 break-all font-mono text-[11px]"
                          title={opt.target}
                          style={{ color: 'var(--color-text-tertiary)' }}
                        >
                          {opt.target}
                        </span>
                      </span>
                    </CheckboxChoice>
                  ))}
                </div>
              </div>
            ))}
          </div>
        ) : (
          empty
        )}
        {footer}
      </PopoverContent>
    </Popover>
  );
}

export default function ChannelTargetPicker({
  value,
  onChange,
  id,
  ariaLabel,
  placeholder,
  disabled = false,
  channels,
  includeGroups = true,
}: ChannelTargetPickerProps) {
  const { t } = useTranslation();
  const pickerUid = useId();
  const [open, setOpen] = useState(false);
  const [manualOpen, setManualOpen] = useState(false);
  const [manualInput, setManualInput] = useState('');

  const { groups, resolveTargetLabel, isLoading } = useChannelTargetDirectory({
    enabled: open || value.length > 0,
    channels,
    includeGroups,
  });

  const toggleTarget = (target: string) => {
    if (disabled) return;
    if (value.includes(target)) {
      onChange(value.filter((item) => item !== target));
    } else {
      onChange([...value, target]);
    }
  };

  const handleAddManual = () => {
    if (disabled) return;
    const parsed = parseManualTargets(manualInput);
    if (parsed.length === 0) return;
    const next = [...value];
    for (const item of parsed) {
      if (!next.includes(item)) {
        next.push(item);
      }
    }
    onChange(next);
    setManualInput('');
  };

  const showManualEditor = manualOpen || manualInput.length > 0 || groups.length === 0;

  return (
    <div role="group" aria-label={ariaLabel} className="flex flex-wrap items-center gap-1.5">
      {value.map((tgt) => {
        const resolved = resolveTargetLabel(tgt);
        const labelText = resolved ?? tgt;
        return (
          <TargetChip
            key={tgt}
            label={labelText}
            title={resolved ? `${labelText} (${tgt})` : tgt}
            onRemove={disabled ? undefined : () => toggleTarget(tgt)}
          />
        );
      })}

      <TargetPickerPopover
        open={open}
        onOpenChange={(nextOpen) => {
          if (!nextOpen) {
            handleAddManual();
            setManualOpen(false);
            setManualInput('');
          }
          setOpen(nextOpen);
        }}
        triggerId={id}
        triggerDisabled={disabled}
        triggerAriaLabel={
          ariaLabel
            ? `${ariaLabel} · ${t('automation:notifyPickTargets')}`
            : t('automation:notifyPickTargets')
        }
        hint={t('automation:channelTargetPopoverHint')}
        sections={groups.map((group) => ({
          id: group.id,
          title: group.title,
          options: group.options.map((opt) => ({
            target: opt.target,
            label: opt.label,
            checked: value.includes(opt.target),
          })),
        }))}
        onToggle={toggleTarget}
        empty={
          <p className="px-2 py-1.5 text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
            {isLoading
              ? t('automation:channelTargetLoading')
              : t('automation:channelTargetEmptyHint')}
          </p>
        }
        footer={
          <div
            className="mt-1.5 border-t pt-1.5"
            style={{ borderColor: 'var(--color-border-muted)' }}
          >
            {showManualEditor ? (
              <div className="space-y-1.5 px-1.5 py-1">
                <label
                  htmlFor={`${pickerUid}-manual`}
                  className="block text-[11px] font-medium"
                  style={{ color: 'var(--color-text-secondary)' }}
                >
                  {t('automation:channelTargetManualTitle')}
                </label>
                <div className="flex items-center gap-1.5">
                  <Input
                    id={`${pickerUid}-manual`}
                    aria-label={t('automation:channelTargetManualInputLabel')}
                    value={manualInput}
                    onChange={(e) => setManualInput(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        e.preventDefault();
                        handleAddManual();
                      }
                    }}
                    placeholder={placeholder || t('automation:channelTargetManualPlaceholder')}
                    className="h-7 font-mono text-xs"
                  />
                  <Button
                    type="button"
                    size="sm"
                    variant="secondary"
                    className="tap-target h-7 shrink-0 px-2.5 text-xs"
                    disabled={manualInput.trim().length === 0}
                    onClick={handleAddManual}
                  >
                    {t('automation:channelTargetManualAdd')}
                  </Button>
                </div>
                <p className="text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
                  {t('automation:channelTargetManualAutoAddHint')}
                </p>
              </div>
            ) : (
              <button
                type="button"
                onClick={() => setManualOpen(true)}
                className="flex w-full items-center gap-1.5 rounded px-2 py-1 text-left text-xs hover:bg-(--color-bg-hover)"
                style={{ color: 'var(--color-text-secondary)' }}
              >
                <Plus className="h-3 w-3 shrink-0" aria-hidden="true" />
                <span>{t('automation:channelTargetManualToggle')}</span>
              </button>
            )}
          </div>
        }
      />
    </div>
  );
}
