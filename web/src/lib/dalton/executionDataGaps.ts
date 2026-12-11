/** Dalton execution data gaps: types and status-overlay helper kept inside
 *  Dalton so upstream files only carry minimal hooks. */
import { AlertTriangle } from 'lucide-react';
import type { StatusUi } from '@/pages/Automations/utils/status';

export interface ExecutionDataGap {
  item: string;
  reason: string;
  source?: string | null;
}

export interface DataGapRunLike {
  status?: string | null;
  data_gaps?: readonly ExecutionDataGap[] | null;
}

export const COMPLETED_DATA_INCOMPLETE_UI: StatusUi = {
  labelKey: 'automation:runCompletedDataIncomplete',
  Icon: AlertTriangle,
  color: 'var(--color-warning)',
};

/** True when a completed agent run or succeeded script run carries a non-empty `data_gaps` array. */
export function isCompletedWithDataGaps(run: DataGapRunLike | null | undefined): boolean {
  if (!run) return false;
  if (run.status !== 'completed' && run.status !== 'succeeded') return false;
  return Array.isArray(run.data_gaps) && run.data_gaps.length > 0;
}

/** Overlay `COMPLETED_DATA_INCOMPLETE_UI` onto a completed run when no higher-priority overlay applied. */
export function resolveDataGapRunUi(
  run: DataGapRunLike | null | undefined,
  fallbackUi: StatusUi,
): StatusUi {
  return isCompletedWithDataGaps(run) ? COMPLETED_DATA_INCOMPLETE_UI : fallbackUi;
}
