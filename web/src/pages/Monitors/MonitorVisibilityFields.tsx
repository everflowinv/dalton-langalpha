import React, { useMemo } from 'react';
import { Check } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Loader } from '@/components/ui/loader';
import { SegmentedControl } from '@/components/ui/segmented-control';
import { useIsMobile } from '@/hooks/useIsMobile';
import { cn } from '@/lib/utils';
import type { CompanyMemberOption, MonitorVisibility } from './api';
import { getMonitorVisibilityOptions } from './monitorVisibility';

export interface MonitorVisibilityFieldsProps {
  value: MonitorVisibility | null;
  onChange: (value: MonitorVisibility) => void;
  selectedMembers: readonly string[];
  onToggleMember: (memberId: string) => void;
  companyMembers: readonly CompanyMemberOption[];
  companyMembersLoading: boolean;
  companyMembersError?: boolean;
  onRetryCompanyMembers?: () => void;
  isExternal: boolean;
  isAdmin: boolean;
  publicAllowed?: boolean;
  disabled?: boolean;
  isMobile?: boolean;
  visibilityGridTestId?: string;
  showExternalOwnHint?: boolean;
  visibilityNotices?: React.ReactNode;
  membersInvalid?: boolean;
}

export function MonitorVisibilityFields({
  value,
  onChange,
  selectedMembers,
  onToggleMember,
  companyMembers,
  companyMembersLoading,
  companyMembersError = false,
  onRetryCompanyMembers,
  isExternal,
  isAdmin,
  publicAllowed = true,
  disabled = false,
  isMobile: isMobileProp,
  visibilityGridTestId = 'monitor-visibility-grid',
  showExternalOwnHint = true,
  visibilityNotices,
  membersInvalid: membersInvalidProp,
}: MonitorVisibilityFieldsProps): React.ReactElement {
  const { t } = useTranslation();
  const detectedMobile = useIsMobile();
  const isMobile = isMobileProp ?? detectedMobile;

  const visibilityOptions = useMemo(
    () => getMonitorVisibilityOptions({ isExternal, isAdmin, publicAllowed, t }),
    [isExternal, isAdmin, publicAllowed, t],
  );

  const membersInvalid = membersInvalidProp ?? (value === 'members' && selectedMembers.length === 0);

  return (
    <>
      <div className="flex flex-col gap-1.5">
        <span className="text-xs font-medium" style={{ color: 'var(--color-text-secondary)' }}>
          {t('monitors:dialog.visibilityField')}
        </span>
        {isMobile ? (
          <div
            role="group"
            aria-label={t('monitors:dialog.visibilityField')}
            data-testid={visibilityGridTestId}
            className="grid grid-cols-2 gap-1.5"
          >
            {visibilityOptions.map((option) => {
              const selected = option.value === value;
              return (
                <button
                  key={option.value}
                  type="button"
                  aria-pressed={selected}
                  disabled={disabled || option.disabled}
                  onClick={() => onChange(option.value)}
                  data-testid={option.testId}
                  className={cn(
                    'flex min-h-10 items-center justify-center gap-1.5 rounded-md border px-2.5 py-2 text-xs font-medium transition-colors disabled:cursor-default',
                    option.disabled
                      ? 'text-(--color-text-quaternary)'
                      : selected
                        ? 'text-(--color-text-primary)'
                        : 'text-(--color-text-secondary)',
                  )}
                  style={{
                    borderColor: selected
                      ? 'var(--color-border-strong, var(--color-text-tertiary))'
                      : 'var(--color-border-muted)',
                    backgroundColor: selected
                      ? 'var(--color-shell-fill, var(--color-bg-tag))'
                      : 'transparent',
                  }}
                >
                  {option.label}
                </button>
              );
            })}
          </div>
        ) : (
          <SegmentedControl
            value={value}
            onChange={onChange}
            options={visibilityOptions}
            label={t('monitors:dialog.visibilityField')}
            disabled={disabled}
            size="compact"
          />
        )}
        {isExternal && showExternalOwnHint && (
          <p className="text-[0.6875rem]" style={{ color: 'var(--color-text-tertiary)' }}>
            {t('monitors:dialog.externalOwnOnlyHint')}
          </p>
        )}
        {visibilityNotices}
      </div>

      {!isExternal && value === 'members' && (
        <div className="flex flex-col gap-1.5">
          <span className="text-xs font-medium" style={{ color: 'var(--color-text-secondary)' }}>
            {t('monitors:dialog.membersField')}
          </span>
          {companyMembersLoading ? (
            <div className="flex items-center gap-2 py-2 text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
              <Loader size={14} />
              {t('monitors:dialog.membersLoading')}
            </div>
          ) : companyMembersError ? (
            <div className="flex items-center justify-between gap-2 py-1 text-xs" style={{ color: 'var(--color-warning)' }}>
              <span>{t('monitors:visibilityDialog.membersLoadFailed')}</span>
              {onRetryCompanyMembers && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="h-6 px-2 text-xs"
                  onClick={onRetryCompanyMembers}
                >
                  {t('common.retry')}
                </Button>
              )}
            </div>
          ) : companyMembers.length === 0 ? (
            <p className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
              {t('monitors:dialog.membersEmpty')}
            </p>
          ) : (
            <div
              className="max-h-32 pointer-coarse:max-h-56 overflow-y-auto rounded-md border divide-y"
              style={{ borderColor: 'var(--color-border-muted)' }}
            >
              {companyMembers.map((member) => {
                const selected = selectedMembers.includes(member.user_id);
                const labelText = member.name
                  ? `${member.name} (${member.email || member.user_id})`
                  : member.email || member.user_id;
                return (
                  <button
                    key={member.user_id}
                    type="button"
                    onClick={() => onToggleMember(member.user_id)}
                    disabled={disabled}
                    aria-pressed={selected}
                    className="flex w-full items-center justify-between gap-2 px-2.5 py-1.5 pointer-coarse:py-3 text-left text-xs hover:bg-(--color-bg-hover) disabled:opacity-50 disabled:cursor-not-allowed"
                    style={{ color: 'var(--color-text-primary)' }}
                  >
                    <span className="truncate">{labelText}</span>
                    {selected && <Check className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--color-success)' }} />}
                  </button>
                );
              })}
            </div>
          )}
          {membersInvalid && (
            <p className="text-[0.6875rem]" style={{ color: 'var(--color-warning)' }}>
              {t('monitors:dialog.membersRequired')}
            </p>
          )}
        </div>
      )}
    </>
  );
}
