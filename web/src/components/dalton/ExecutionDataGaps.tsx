/** Dalton execution data gaps UI: warning-toned TagBadge for list/feed/script
 *  rows and inline gap list expanded directly inside run detail views. */
import type { CSSProperties } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle } from 'lucide-react';
import { TagBadge } from '@/components/mcp/McpPrimitives';
import {
  isCompletedWithDataGaps,
  type DataGapRunLike,
} from '@/lib/dalton/executionDataGaps';
import { cn } from '@/lib/utils';

const WARNING_BADGE_FILL: CSSProperties = {
  ['--tag-badge-fill' as string]: 'var(--color-warning-soft)',
};

export interface ExecutionDataGapsBadgeProps {
  run: DataGapRunLike | null | undefined;
  /** Hide the leading icon when the surrounding row already renders an AlertTriangle glyph. */
  showIcon?: boolean;
  className?: string;
}

/** Compact warning TagBadge ("Data incomplete") using `--color-warning-soft`. */
export function ExecutionDataGapsBadge({
  run,
  showIcon = true,
  className,
}: ExecutionDataGapsBadgeProps) {
  const { t } = useTranslation();
  if (!isCompletedWithDataGaps(run)) return null;

  return (
    <span
      className={cn('inline-flex max-w-full w-fit self-start align-middle', className)}
      style={WARNING_BADGE_FILL}
      data-testid="execution-data-gaps-badge"
    >
      <TagBadge tone="warning" soft>
        <span className="inline-flex items-center gap-1 whitespace-normal break-words leading-tight">
          {showIcon && <AlertTriangle className="h-3 w-3 shrink-0" aria-hidden="true" />}
          <span>{t('automation:dataGapsBadge')}</span>
        </span>
      </TagBadge>
    </span>
  );
}

export interface ExecutionDataGapsListProps {
  run: DataGapRunLike | null | undefined;
  className?: string;
}

/** Inline expanded list of reported data gaps (source, item, reason) for run detail views. */
export function ExecutionDataGapsList({ run, className }: ExecutionDataGapsListProps) {
  const { t } = useTranslation();
  if (!isCompletedWithDataGaps(run) || !run?.data_gaps) return null;

  return (
    <div
      className={cn('max-w-full whitespace-normal break-words rounded-md border px-3 py-2 text-xs', className)}
      style={{
        backgroundColor: 'var(--color-warning-soft)',
        borderColor: 'color-mix(in srgb, var(--color-warning) 30%, transparent)',
      }}
      data-testid="execution-data-gaps-list"
    >
      <div
        className="flex items-center gap-1.5 font-medium leading-tight"
        style={{ color: 'var(--color-warning)' }}
      >
        <AlertTriangle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        <span>{t('automation:dataGapsHeading')}</span>
      </div>
      <ul
        className="mt-1.5 flex flex-col gap-1.5 list-none p-0 m-0"
        aria-label={t('automation:dataGapsListAria')}
      >
        {run.data_gaps.map((gap, idx) => (
          <li
            key={`${gap.source ?? ''}|${gap.item ?? ''}|${gap.reason ?? ''}|${idx}`}
            className="flex flex-wrap items-baseline gap-x-1.5 gap-y-0.5 leading-relaxed min-w-0"
          >
            {gap.source && (
              <TagBadge soft>
                <span className="whitespace-normal break-all">
                  {t('automation:dataGapSourceLabel', { source: gap.source })}
                </span>
              </TagBadge>
            )}
            {(gap.item || gap.reason) && (
              <span className="min-w-0 break-words" style={{ color: 'var(--color-text-secondary)' }}>
                {gap.item && (
                  <span className="font-medium" style={{ color: 'var(--color-text-primary)' }}>
                    {gap.item}
                  </span>
                )}
                {gap.reason &&
                  (gap.item ? t('automation:dataGapReasonInline', { reason: gap.reason }) : gap.reason)}
              </span>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}
