/**
 * "Add to Radar (N)" entry over a Markdown / HTML file open in the workspace file panel.
 * N counts the candidate tickers extracted locally from the file text; opening the
 * Popover calls the preview endpoint once to classify each candidate into addable
 * (checked by default), already in the user's watchlist (Core / Watch / Radar, disabled),
 * or unrecognized (disabled). The trigger stays visible regardless of preview outcome,
 * each open uses the fresh preview as ground truth, and submitting reuses the shared
 * add/confirm hook. Loaded lazily by `ReportFileRadarSlot`, staying out of first-screen JS.
 */

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronDown, Radar } from 'lucide-react';
import { TagBadge } from '@/components/mcp/McpPrimitives';
import { Button } from '@/components/ui/button';
import { CheckboxChoice } from '@/components/ui/choice';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { extractIndustryReportTickers } from '@/lib/dalton/industryReportRadar';
import {
  classifyRadarPreviewCandidates,
  formatRadarAddOutcome,
  formatRadarConfirmMessage,
  useRadarWatchlistAdd,
  type RadarAddOutcome,
  type RadarCandidateRow,
} from '@/lib/dalton/useRadarWatchlistAdd';
import { previewWatchlistMutation, type WatchlistTier } from '@/lib/dalton/watchlist';
import { DaltonInlineNotice, DaltonLoadingRow } from './primitives';

/** How many tickers one file offers at most. */
const REPORT_FILE_MAX_TICKERS = 20;

interface ReportFileRadarEntryProps {
  content: string;
}

interface SettledPreview {
  key: string;
  phase: 'ready' | 'error';
  error: string | null;
  rows: RadarCandidateRow[];
}

const EXISTING_TIER_BADGE_KEY: Record<WatchlistTier, string> = {
  core: 'automation:reportFileRadarInCore',
  watch: 'automation:reportFileRadarInWatch',
  radar: 'automation:reportFileRadarInRadar',
};

export function ReportFileRadarEntry({ content }: ReportFileRadarEntryProps): React.ReactElement | null {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [requestSeq, setRequestSeq] = useState(0);
  const [settled, setSettled] = useState<SettledPreview | null>(null);
  const [selectedTickers, setSelectedTickers] = useState<Set<string>>(() => new Set());

  const tickers = useMemo(
    () => extractIndustryReportTickers(content, REPORT_FILE_MAX_TICKERS),
    [content],
  );
  const tickerKey = tickers.join(',');
  const activeRequestKey = open && tickerKey ? `${tickerKey}#${requestSeq}` : '';

  const handleOutcome = useCallback((outcome: RadarAddOutcome) => {
    if (outcome.added.length === 0) return;
    setSelectedTickers((prev) => {
      const next = new Set(prev);
      for (const tk of outcome.added) next.delete(tk);
      return next;
    });
  }, []);

  const handleExistingDetected = useCallback((existing: ReadonlyMap<string, WatchlistTier>) => {
    if (existing.size === 0) return;
    setSelectedTickers((prev) => {
      const next = new Set(prev);
      for (const tk of existing.keys()) next.delete(tk);
      return next;
    });
  }, []);

  const {
    busyKey,
    addedTickers,
    discoveredExisting,
    pendingConfirm,
    lastOutcome,
    submitError,
    requestAdd,
    confirmPending,
    cancelPending,
  } = useRadarWatchlistAdd({
    showToast: false,
    sessionKey: activeRequestKey,
    skipExisting: true,
    onOutcome: handleOutcome,
    onExistingDetected: handleExistingDetected,
  });

  // Fetch a fresh preview whenever the Popover opens, the user retries, or the file's
  // extracted ticker list changes while the Popover is open.
  useEffect(() => {
    if (!open || !tickerKey) return;
    let cancelled = false;
    const targetTickers = tickerKey.split(',');
    const reqKey = `${tickerKey}#${requestSeq}`;

    void previewWatchlistMutation({
      action: 'add',
      tickers: targetTickers,
      tier: 'radar',
    })
      .then((preview) => {
        if (cancelled) return;
        const classified = classifyRadarPreviewCandidates(targetTickers, preview);
        setSettled({
          key: reqKey,
          phase: 'ready',
          error: null,
          rows: classified,
        });
        setSelectedTickers(
          new Set(
            classified
              .filter((row) => row.status === 'addable')
              .map((row) => row.ticker),
          ),
        );
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setSettled({
          key: reqKey,
          phase: 'error',
          error: err instanceof Error && err.message ? err.message : '',
          rows: [],
        });
        setSelectedTickers(new Set());
      });

    return () => {
      cancelled = true;
    };
  }, [open, tickerKey, requestSeq]);

  if (tickers.length === 0) return null;

  const isSettledCurrent = settled !== null && settled.key === activeRequestKey;
  const previewPhase: 'loading' | 'ready' | 'error' = isSettledCurrent ? settled.phase : 'loading';
  const previewError = isSettledCurrent ? settled.error : null;
  const rows = isSettledCurrent ? settled.rows : [];
  const isBusy = busyKey !== null;
  const isConfirming = pendingConfirm !== null;
  // Keyboard users land on the confirm row once it appears (the submit button is disabled).
  const confirmCancelRef = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (isConfirming) confirmCancelRef.current?.focus();
  }, [isConfirming]);

  const handleOpenChange = (nextOpen: boolean) => {
    setOpen(nextOpen);
    if (nextOpen) {
      setRequestSeq((n) => n + 1);
    }
  };

  const handleRetry = () => {
    setRequestSeq((n) => n + 1);
  };

  const effectiveRow = (row: RadarCandidateRow): RadarCandidateRow => {
    const discoveredTier = discoveredExisting.get(row.ticker);
    if (discoveredTier) {
      return { ...row, status: 'existing', existingTier: discoveredTier };
    }
    if (row.status === 'addable' && addedTickers.has(row.ticker)) {
      return { ...row, status: 'existing', existingTier: 'radar' };
    }
    return row;
  };

  const addableTickers = rows
    .filter((row) => effectiveRow(row).status === 'addable')
    .map((row) => row.ticker);
  const selectedAddable = addableTickers.filter((tk) => selectedTickers.has(tk));
  const selectedCount = selectedAddable.length;
  const allAddableSelected = addableTickers.length > 0 && selectedCount === addableTickers.length;

  const toggleTicker = (ticker: string, checked: boolean) => {
    if (isBusy || isConfirming) return;
    setSelectedTickers((prev) => {
      const next = new Set(prev);
      if (checked) next.add(ticker);
      else next.delete(ticker);
      return next;
    });
  };

  const handleToggleAll = () => {
    if (isBusy || isConfirming || addableTickers.length === 0) return;
    if (allAddableSelected) {
      setSelectedTickers(new Set());
    } else {
      setSelectedTickers(new Set(addableTickers));
    }
  };

  const handleSubmit = () => {
    if (selectedCount === 0 || isBusy || isConfirming) return;
    void requestAdd(selectedAddable, 'submit');
  };

  const formattedOutcome = lastOutcome ? formatRadarAddOutcome(lastOutcome, t) : null;

  return (
    <div className="shrink-0 px-4 pt-2 text-xs" data-testid="report-file-radar-entry">
      <Popover open={open} onOpenChange={handleOpenChange}>
        <PopoverTrigger asChild>
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="tap-target h-9 md:h-7 gap-1.5 text-xs"
          >
            <Radar className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span>{t('automation:reportFileRadarEntry', { count: tickers.length })}</span>
            <ChevronDown className="h-3 w-3 shrink-0" aria-hidden="true" />
          </Button>
        </PopoverTrigger>

        <PopoverContent
          align="start"
          className="w-[min(20rem,calc(100vw-1.5rem))] max-h-[min(70dvh,var(--radix-popover-content-available-height,70dvh))] overflow-y-auto p-0"
          data-testid="report-file-radar-popover"
        >
          <div
            className="border-b px-3 py-2"
            style={{ borderColor: 'var(--color-border-muted)' }}
          >
            <p className="text-xs font-medium" style={{ color: 'var(--color-text-primary)' }}>
              {t('automation:reportFileRadarTitle')}
            </p>
          </div>

          {previewPhase === 'loading' && (
            <div className="px-3 py-4" aria-busy="true" data-testid="report-file-radar-loading">
              <DaltonLoadingRow label={t('automation:reportFileRadarLoading')} />
            </div>
          )}

          {previewPhase === 'error' && (
            <div className="p-3" data-testid="report-file-radar-preview-error">
              <DaltonInlineNotice
                tone="error"
                action={
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={handleRetry}
                    className="tap-target h-9 md:h-7 px-2.5 text-xs"
                  >
                    {t('common.retry')}
                  </Button>
                }
              >
                {previewError
                  ? t('automation:reportFileRadarPreviewFailed', { reason: previewError })
                  : t('automation:reportFileRadarPreviewFailedGeneric')}
              </DaltonInlineNotice>
            </div>
          )}

          {previewPhase === 'ready' && (
            <>
              <div
                role="group"
                aria-label={t('automation:reportFileRadarListAria')}
                className="max-h-[40dvh] overflow-y-auto p-1.5"
                data-testid="report-file-radar-list"
              >
                <div className="flex flex-col gap-0.5">
                  {rows.map((rawRow) => {
                    const row = effectiveRow(rawRow);
                    const isAddable = row.status === 'addable';
                    return (
                      <CheckboxChoice
                        key={row.ticker}
                        checked={isAddable && selectedTickers.has(row.ticker)}
                        disabled={!isAddable || isBusy || isConfirming}
                        onCheckedChange={(checked) => toggleTicker(row.ticker, checked)}
                        className="min-h-10 md:min-h-8 items-start gap-2 rounded px-2 py-1.5 text-left text-xs hover:bg-(--color-bg-hover)"
                        markClassName="mt-0.5"
                      >
                        <span className="flex min-w-0 flex-1 items-start justify-between gap-2">
                          <span className="flex min-w-0 flex-col">
                            <span
                              className="font-mono font-medium"
                              style={{ color: 'var(--color-text-primary)' }}
                            >
                              {row.ticker}
                            </span>
                            {row.name && (
                              <span
                                className="break-words text-[11px]"
                                style={{ color: 'var(--color-text-tertiary)' }}
                              >
                                {row.name}
                              </span>
                            )}
                          </span>
                          {row.status === 'existing' && row.existingTier && (
                            <span className="shrink-0">
                              <TagBadge soft>
                                {t(EXISTING_TIER_BADGE_KEY[row.existingTier])}
                              </TagBadge>
                            </span>
                          )}
                          {row.status === 'unknown' && (
                            <span className="shrink-0">
                              <TagBadge soft>
                                {t('automation:reportFileRadarUnknown')}
                              </TagBadge>
                            </span>
                          )}
                        </span>
                      </CheckboxChoice>
                    );
                  })}
                </div>
              </div>

              {pendingConfirm && (
                <div
                  className="space-y-2 border-t px-3 py-2 text-xs"
                  style={{
                    borderColor: 'var(--color-border-muted)',
                    backgroundColor: 'var(--color-bg-subtle)',
                  }}
                  data-testid="report-file-radar-confirm"
                  aria-live="polite"
                >
                  <p className="break-words" style={{ color: 'var(--color-text-secondary)' }}>
                    {formatRadarConfirmMessage(pendingConfirm, t)}
                  </p>
                  <div className="flex items-center justify-end gap-1.5">
                    <Button
                      ref={confirmCancelRef}
                      type="button"
                      variant="outline"
                      size="sm"
                      disabled={isBusy}
                      onClick={cancelPending}
                      className="tap-target h-9 md:h-7 px-2.5 text-xs"
                    >
                      {t('common.cancel')}
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      disabled={isBusy}
                      onClick={() => void confirmPending()}
                      className="tap-target h-9 md:h-7 px-2.5 text-xs"
                    >
                      {t('automation:radarQuickAddConfirmBtn')}
                    </Button>
                  </div>
                </div>
              )}

              {submitError && (
                <div
                  className="border-t px-3 py-2"
                  style={{ borderColor: 'var(--color-border-muted)' }}
                >
                  <DaltonInlineNotice tone="error" testId="report-file-radar-submit-error">
                    {submitError}
                  </DaltonInlineNotice>
                </div>
              )}

              {!submitError && formattedOutcome && (
                <div
                  className="border-t px-3 py-2"
                  style={{ borderColor: 'var(--color-border-muted)' }}
                >
                  <DaltonInlineNotice
                    tone={formattedOutcome.tone}
                    testId="report-file-radar-result"
                  >
                    {formattedOutcome.text}
                  </DaltonInlineNotice>
                </div>
              )}

              <div
                className="flex items-center justify-between gap-2 border-t px-3 py-2"
                style={{ borderColor: 'var(--color-border-muted)' }}
              >
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={addableTickers.length === 0 || isBusy || isConfirming}
                  onClick={handleToggleAll}
                  className="tap-target h-9 md:h-7 px-2 text-xs"
                >
                  {allAddableSelected
                    ? t('automation:reportFileRadarDeselectAll')
                    : t('automation:reportFileRadarSelectAll')}
                </Button>
                <Button
                  type="button"
                  size="sm"
                  disabled={selectedCount === 0 || isBusy || isConfirming}
                  onClick={handleSubmit}
                  className="tap-target h-9 md:h-7 px-3 text-xs"
                >
                  {isBusy
                    ? t('automation:reportFileRadarAdding')
                    : t('automation:reportFileRadarSubmit', { count: selectedCount })}
                </Button>
              </div>
            </>
          )}
        </PopoverContent>
      </Popover>
    </div>
  );
}

export default ReportFileRadarEntry;
