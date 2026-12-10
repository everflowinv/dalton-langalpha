import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import type {
  DaltonMemberItem,
  DaltonMemberRemovalMode,
} from '@/pages/Settings/utils/daltonApi';

export interface MemberRemoveDialogProps {
  member: DaltonMemberItem | null;
  internalTransferEnabled?: boolean;
  busy?: boolean;
  confirmDisabled?: boolean;
  /** ``expectedMode`` is the outcome this dialog showed; the server refuses a different one. */
  onConfirm: (keepData: boolean, expectedMode: DaltonMemberRemovalMode) => void | Promise<void>;
  onOpenChange: (open: boolean) => void;
}

/**
 * Confirmation dialog for removing a team member: keep data (external seal, or
 * transfer to the acting admin for internal members) or 30-day trash.
 * Uses plain confirmation without requiring typed member names.
 */
export function MemberRemoveDialog({
  member,
  internalTransferEnabled = false,
  busy = false,
  confirmDisabled = false,
  onConfirm,
  onOpenChange,
}: MemberRemoveDialogProps) {
  const { t } = useTranslation('settings');
  const isExternal = member?.tier === 'external';
  const hasMultipleOptions = Boolean(isExternal || internalTransferEnabled);
  const [overrideKeepData, setOverrideKeepData] = useState<boolean | null>(null);
  const keepData = overrideKeepData ?? Boolean(isExternal);

  const displayName = member
    ? member.display_name || member.name || member.email || member.user_id
    : '';

  const handleOpenChange = (open: boolean) => {
    if (!open) {
      setOverrideKeepData(null);
    }
    onOpenChange(open);
  };

  const handleConfirm = async () => {
    if (!member || busy || confirmDisabled) return;
    const effectiveKeepData = hasMultipleOptions ? keepData : false;
    const expectedMode: DaltonMemberRemovalMode = !effectiveKeepData
      ? 'trash_30d'
      : isExternal
        ? 'seal_external'
        : 'transfer_to_admin';
    setOverrideKeepData(null);
    await onConfirm(effectiveKeepData, expectedMode);
  };

  return (
    <Dialog open={member !== null} onOpenChange={handleOpenChange}>
      <DialogContent
        data-testid="dalton-member-remove-dialog"
        className="sm:max-w-md border"
        style={{
          backgroundColor: 'var(--color-shell-float, var(--color-bg-elevated))',
          borderColor: 'var(--color-shell-edge, var(--color-border-elevated))',
        }}
      >
        <DialogHeader>
          <DialogTitle className="title-font" style={{ color: 'var(--color-text-primary)' }}>
            {t('settings:dalton.members.removeDialogTitle', { name: displayName })}
          </DialogTitle>
          <p className="text-sm" style={{ color: 'var(--color-text-secondary)' }}>
            {hasMultipleOptions
              ? t('settings:dalton.members.removeDialogSubtitle')
              : t('settings:dalton.members.removeDialogSubtitleSingle')}
          </p>
        </DialogHeader>

        <div className="space-y-2.5 pt-1">
          {hasMultipleOptions ? (
            <>
              <label
                data-testid="dalton-member-remove-option-keep"
                className="flex items-start gap-2.5 rounded-md border p-3 cursor-pointer"
                style={{
                  borderColor: keepData
                    ? 'var(--color-accent-primary, var(--color-border-default))'
                    : 'var(--color-border-muted)',
                  backgroundColor: 'var(--color-bg-card)',
                }}
              >
                <input
                  type="radio"
                  name="dalton-member-remove-mode"
                  value="keep"
                  checked={keepData}
                  onChange={() => setOverrideKeepData(true)}
                  disabled={busy}
                  className="mt-0.5 shrink-0"
                />
                <span className="space-y-1 min-w-0">
                  <span
                    className="block text-sm font-medium"
                    style={{ color: 'var(--color-text-primary)' }}
                  >
                    {isExternal
                      ? t('settings:dalton.members.removeOptionKeepExternalTitle')
                      : t('settings:dalton.members.removeOptionKeepInternalTitle')}
                  </span>
                  <span
                    className="block text-xs leading-5"
                    style={{ color: 'var(--color-text-secondary)' }}
                  >
                    {isExternal
                      ? t('settings:dalton.members.removeOptionKeepExternalDesc')
                      : t('settings:dalton.members.removeOptionKeepInternalDesc')}
                  </span>
                  {!isExternal && (
                    <ul
                      data-testid="dalton-member-remove-transfer-details"
                      className="list-disc pl-4 text-xs leading-5 space-y-0.5"
                      style={{ color: 'var(--color-text-secondary)' }}
                    >
                      <li>{t('settings:dalton.members.removeOptionKeepInternalTransferred')}</li>
                      <li>{t('settings:dalton.members.removeOptionKeepInternalDeleted')}</li>
                      <li>{t('settings:dalton.members.removeOptionKeepInternalConditions')}</li>
                    </ul>
                  )}
                </span>
              </label>

              <label
                data-testid="dalton-member-remove-option-trash"
                className="flex items-start gap-2.5 rounded-md border p-3 cursor-pointer"
                style={{
                  borderColor: !keepData
                    ? 'var(--color-accent-primary, var(--color-border-default))'
                    : 'var(--color-border-muted)',
                  backgroundColor: 'var(--color-bg-card)',
                }}
              >
                <input
                  type="radio"
                  name="dalton-member-remove-mode"
                  value="trash"
                  checked={!keepData}
                  onChange={() => setOverrideKeepData(false)}
                  disabled={busy}
                  className="mt-0.5 shrink-0"
                />
                <span className="space-y-1 min-w-0">
                  <span
                    className="block text-sm font-medium"
                    style={{ color: 'var(--color-text-primary)' }}
                  >
                    {t('settings:dalton.members.removeOptionTrashTitle')}
                  </span>
                  <span
                    className="block text-xs leading-5"
                    style={{ color: 'var(--color-text-secondary)' }}
                  >
                    {isExternal
                      ? t('settings:dalton.members.removeOptionTrashDescExternal')
                      : t('settings:dalton.members.removeOptionTrashDescInternal')}
                  </span>
                </span>
              </label>
            </>
          ) : (
            <div
              data-testid="dalton-member-remove-option-trash"
              className="rounded-md border p-3 space-y-1"
              style={{
                borderColor: 'var(--color-border-muted)',
                backgroundColor: 'var(--color-bg-card)',
              }}
            >
              <div
                className="text-sm font-medium"
                style={{ color: 'var(--color-text-primary)' }}
              >
                {t('settings:dalton.members.removeOptionTrashTitle')}
              </div>
              <div
                className="text-xs leading-5"
                style={{ color: 'var(--color-text-secondary)' }}
              >
                {t('settings:dalton.members.removeOptionTrashDescInternal')}
              </div>
            </div>
          )}
        </div>

        <DialogFooter className="gap-2 pt-4">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={busy}
            onClick={() => handleOpenChange(false)}
            data-testid="dalton-member-remove-cancel"
          >
            {t('settings:dalton.members.cancelAction')}
          </Button>
          <Button
            type="button"
            variant="destructive"
            size="sm"
            disabled={busy || confirmDisabled}
            onClick={() => void handleConfirm()}
            data-testid="dalton-member-remove-confirm"
          >
            {busy
              ? t('settings:dalton.members.removeConfirming')
              : t('settings:dalton.members.removeConfirmAction')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
