/**
 * "Add to Radar (N)" entry over a Markdown / HTML file open in the workspace file panel.
 * N counts the candidate tickers extracted locally from the file text with the run-report
 * extractor; nothing is asked of the server until the reader opens the entry, which then
 * runs the run report's quick-add strip (its preview drops unknown tickers). When that
 * preview confirms none, or fails, the entry goes away until the file offers a different list.
 * Loaded lazily by the file panel, so it stays out of the first-screen bundle.
 */

import React, { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronDown, ChevronRight, Radar } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { extractIndustryReportTickers } from '@/lib/dalton/industryReportRadar';
import { IndustryRadarQuickAdd } from './IndustryRadarQuickAdd';

/** How many tickers one file offers at most. */
const REPORT_FILE_MAX_TICKERS = 20;

interface ReportFileRadarEntryProps {
  content: string;
}

export function ReportFileRadarEntry({ content }: ReportFileRadarEntryProps): React.ReactElement | null {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const tickers = useMemo(() => extractIndustryReportTickers(content, REPORT_FILE_MAX_TICKERS), [content]);
  const tickerKey = tickers.join(',');
  // Remember which candidate list the preview rejected, so a rewritten file offers its new list again.
  const [rejectedKey, setRejectedKey] = useState<string | null>(null);

  if (tickers.length === 0 || rejectedKey === tickerKey) return null;

  return (
    <div className="shrink-0 px-4 pt-2 text-xs" data-testid="report-file-radar-entry">
      <Button
        type="button"
        variant="outline"
        size="sm"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="tap-target gap-1 text-xs"
      >
        {open ? <ChevronDown className="h-3 w-3" aria-hidden="true" /> : <ChevronRight className="h-3 w-3" aria-hidden="true" />}
        <Radar className="h-3.5 w-3.5" aria-hidden="true" />
        {t('automation:reportFileRadarEntry', {
          count: tickers.length,
          defaultValue: `加入 Radar（${tickers.length}）`,
        })}
      </Button>
      {open && (
        <IndustryRadarQuickAdd tickers={tickers} onVerified={(count) => {
            setRejectedKey(count === 0 ? tickerKey : null);
            if (count === 0) setOpen(false);
          }} />
      )}
    </div>
  );
}

export default ReportFileRadarEntry;
