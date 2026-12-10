import React from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle } from 'lucide-react';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Button } from '@/components/ui/button';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import type { ReportDeliveryPrecheckResponse } from '@/lib/dalton/reportDeliveryConfirmation';
import { useReportProfileCatalog } from '@/lib/dalton/useReportProfileCatalog';
import { formatReportProfileLabel } from './AutomationNotifySection';
import { useChannelTargetDirectory } from './ChannelTargetPicker';

export interface ReportDeliveryConfirmDialogProps {
  open: boolean;
  precheck: ReportDeliveryPrecheckResponse | null;
  loading: boolean;
  error?: string | null;
  onCancel: () => void;
  onConfirm: () => void;
}

function TargetList({
  label,
  note,
  targets,
  labels,
  resolveTargetLabel,
  emptyText,
}: {
  label: string;
  note?: string | null;
  targets: string[] | null;
  labels: Record<string, string>;
  resolveTargetLabel: (target: string) => string | null;
  emptyText: string;
}) {
  return (
    <div className="space-y-1 text-sm">
      <div className="font-medium flex items-center gap-1.5" style={{ color: 'var(--color-text-secondary)' }}>
        <span>{label}</span>
        {note && (
          <span className="text-xs font-normal" style={{ color: 'var(--color-text-tertiary)' }}>
            （{note}）
          </span>
        )}
      </div>
      {targets && targets.length > 0 ? (
        <ul className="list-disc pl-5 space-y-0.5" style={{ color: 'var(--color-text-primary)' }}>
          {targets.map((target) => {
            const displayName = labels[target]?.trim() || resolveTargetLabel(target) || target;
            return (
              <li
                key={target}
                className="break-all"
                title={displayName !== target ? target : undefined}
              >
                {displayName}
              </li>
            );
          })}
        </ul>
      ) : (
        <div style={{ color: 'var(--color-text-tertiary)' }}>{emptyText}</div>
      )}
    </div>
  );
}

export default function ReportDeliveryConfirmDialog({
  open,
  precheck,
  loading,
  error,
  onCancel,
  onConfirm,
}: ReportDeliveryConfirmDialogProps) {
  const { t } = useTranslation();
  const reportProfileCatalog = useReportProfileCatalog();
  const { isAdmin } = useCallerIdentity({ enabled: open && !!precheck });
  const { resolveTargetLabel } = useChannelTargetDirectory({
    enabled: open && !!precheck,
    includeGroups: isAdmin,
  });

  if (!precheck) return null;

  const isCreate = precheck.action === 'create';
  const labels = precheck.target_labels || {};
  const profileLabel = precheck.profile ? formatReportProfileLabel(precheck.profile, t, reportProfileCatalog) : '';
  const profileDisplay =
    precheck.profile && profileLabel && profileLabel !== precheck.profile
      ? `${profileLabel} (${precheck.profile})`
      : precheck.profile;

  return (
    <Dialog open={open} onOpenChange={(next) => { if (!next && !loading) onCancel(); }}>
      <DialogContent
        className="sm:max-w-lg border"
        style={{
          backgroundColor: 'var(--color-shell-float, var(--color-bg-elevated))',
          borderColor: 'var(--color-shell-edge, var(--color-border-elevated))',
        }}
      >
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2" style={{ color: 'var(--color-text-primary)' }}>
            <AlertTriangle className="h-4 w-4 shrink-0" style={{ color: 'var(--color-warning)' }} />
            {t('automation:reportDeliveryConfirmTitle', '确认定时报告外发对象')}
          </DialogTitle>
          <DialogDescription style={{ color: 'var(--color-text-secondary)' }}>
            {t(
              'automation:reportDeliveryConfirmDesc',
              '本次配置包含群聊/频道或非本人私信接收对象。请核对以下信息并确认后再提交。',
            )}
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-3 py-2">
          <div className="grid grid-cols-[5.5rem_1fr] gap-y-1.5 text-sm">
            <span style={{ color: 'var(--color-text-secondary)' }}>
              {t('automation:reportDeliveryConfirmTask', '任务名称')}
            </span>
            <span className="font-medium break-words" style={{ color: 'var(--color-text-primary)' }}>
              {precheck.automation_name}
              {precheck.config_version != null ? ` (v${precheck.config_version})` : ''}
            </span>
            <span style={{ color: 'var(--color-text-secondary)' }}>
              {t('automation:reportDeliveryConfirmProfile', '报告类型')}
            </span>
            <span className="text-xs self-center break-all" style={{ color: 'var(--color-text-primary)' }}>
              {profileDisplay}
            </span>
          </div>

          <div
            className="rounded-md border p-3 space-y-2.5"
            style={{ borderColor: 'var(--color-border-muted)' }}
          >
            <TargetList
              label={t('automation:reportDeliveryConfirmReportTargets', '报告卡片目标')}
              targets={precheck.report_targets}
              labels={labels}
              resolveTargetLabel={resolveTargetLabel}
              emptyText={t('automation:reportDeliveryTargetNone', '无')}
            />
            <TargetList
              label={t('automation:reportDeliveryConfirmTextTargets', '纯文本目标')}
              note={
                precheck.text_targets === null && precheck.report_targets.length > 0
                  ? t('automation:reportDeliveryTextInheritedNote', '沿用报告卡片目标')
                  : null
              }
              targets={
                precheck.text_targets === null
                  ? precheck.report_targets
                  : precheck.text_targets
              }
              labels={labels}
              resolveTargetLabel={resolveTargetLabel}
              emptyText={t('automation:reportDeliveryTextDisabled', '不发送纯文本')}
            />
            <TargetList
              label={t('automation:reportDeliveryConfirmFailureTargets', '失败告警目标')}
              targets={precheck.failure_targets}
              labels={labels}
              resolveTargetLabel={resolveTargetLabel}
              emptyText={
                precheck.failure_targets === null
                  ? t('automation:reportDeliveryFailureInherited', '跟随全局运维通知设置')
                  : t('automation:reportDeliveryFailureDisabled', '已关闭（不发送失败提醒）')
              }
            />
          </div>

          {error && (
            <p className="text-sm" role="alert" style={{ color: 'var(--color-loss)' }}>
              {error}
            </p>
          )}
        </div>

        <DialogFooter className="gap-2 sm:gap-0">
          <Button
            type="button"
            variant="ghost"
            onClick={onCancel}
            disabled={loading}
            style={{ color: 'var(--color-text-primary)' }}
          >
            {t('common.cancel')}
          </Button>
          <Button
            type="button"
            onClick={onConfirm}
            disabled={loading}
            style={{
              backgroundColor: 'var(--color-btn-primary-bg)',
              color: 'var(--color-btn-primary-text)',
            }}
          >
            {loading
              ? t('common.saving')
              : isCreate
                ? t('automation:reportDeliveryConfirmCreate', '确认并创建')
                : t('automation:reportDeliveryConfirmSave', '确认并保存')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
