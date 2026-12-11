/**
 * One-click "Add to Radar" quick strip for highlighted companies in vertical industry weekly reports.
 * Reuses the existing personal watchlist preview + mutate endpoints (`/api/v1/dalton/watchlist/*`).
 *
 * Only renders action buttons for tickers confirmed to exist by the preview endpoint,
 * normalizes extracted symbols with `displaySpelling`, and reports outcomes strictly
 * from the server's `added_tickers` / `not_found` response.
 */

import React, { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Plus, Radar } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { normalizeIndustryRadarTicker } from '@/lib/dalton/industryReportRadar';
import { formatRadarConfirmMessage, useRadarWatchlistAdd } from '@/lib/dalton/useRadarWatchlistAdd';
import { previewWatchlistMutation } from '@/lib/dalton/watchlist';

interface IndustryRadarQuickAddProps {
  tickers: string[];
}

export function IndustryRadarQuickAdd({ tickers }: IndustryRadarQuickAddProps): React.ReactElement | null {
  const { t } = useTranslation();
  const [verifiedTickers, setVerifiedTickers] = useState<string[]>([]);
  const {
    busyKey,
    addedTickers,
    pendingConfirm,
    requestAdd,
    confirmPending,
    cancelPending,
  } = useRadarWatchlistAdd({ showToast: true });

  const normalizedTickers = useMemo(() => {
    const out: string[] = [];
    const seen = new Set<string>();
    for (const raw of tickers) {
      const norm = normalizeIndustryRadarTicker(raw);
      if (norm && !seen.has(norm)) {
        seen.add(norm);
        out.push(norm);
      }
    }
    return out;
  }, [tickers]);

  const normalizedKey = normalizedTickers.join(',');

  useEffect(() => {
    let cancelled = false;
    if (normalizedTickers.length === 0) {
      setVerifiedTickers([]);
      return;
    }
    setVerifiedTickers([]);
    void previewWatchlistMutation({
      action: 'add',
      tickers: normalizedTickers,
      tier: 'radar',
    })
      .then((preview) => {
        if (cancelled) return;
        const notFoundSet = new Set(
          (preview.not_found ?? []).map((tk) => normalizeIndustryRadarTicker(tk)),
        );
        const confirmed = (preview.target_tickers ?? [])
          .map((tk) => normalizeIndustryRadarTicker(tk))
          .filter((tk) => tk && !notFoundSet.has(tk));
        const unique = Array.from(new Set(confirmed));
        setVerifiedTickers(unique);
      })
      .catch(() => {
        if (cancelled) return;
        setVerifiedTickers([]);
      });
    return () => {
      cancelled = true;
    };
  }, [normalizedKey]);

  if (verifiedTickers.length === 0) return null;

  const remainingTickers = verifiedTickers.filter((tk) => !addedTickers.has(tk));

  return (
    <div
      className="mt-2 flex flex-col gap-1.5 rounded-md border px-2.5 py-2 text-xs"
      style={{
        borderColor: 'var(--color-border-muted)',
        backgroundColor: 'var(--color-bg-subtle)',
      }}
      data-testid="industry-radar-quick-add"
    >
      <div className="flex flex-wrap items-center gap-1.5 pointer-coarse:gap-y-3">
        <span
          className="inline-flex items-center gap-1 font-medium"
          style={{ color: 'var(--color-text-secondary)' }}
        >
          <Radar className="h-3.5 w-3.5" aria-hidden="true" />
          {t('automation:radarQuickAddLabel', { defaultValue: '一键加入本人雷达档' })}
        </span>
        {verifiedTickers.map((ticker) => {
          const added = addedTickers.has(ticker);
          return (
            <button
              key={ticker}
              type="button"
              disabled={added || busyKey !== null}
              onClick={() => void requestAdd([ticker], ticker)}
              className="inline-flex items-center gap-1 rounded border px-1.5 py-0.5 pointer-coarse:py-2 font-mono text-[11px] transition-colors disabled:opacity-60"
              style={{
                borderColor: added ? 'var(--color-accent-primary)' : 'var(--color-border-default)',
                color: added ? 'var(--color-accent-primary)' : 'var(--color-text-primary)',
              }}
              aria-label={t('automation:radarQuickAddOne', {
                ticker,
                defaultValue: `将 ${ticker} 加入雷达档`,
              })}
            >
              {added ? (
                <Check className="h-3 w-3" aria-hidden="true" />
              ) : (
                <Plus className="h-3 w-3" aria-hidden="true" />
              )}
              {ticker}
            </button>
          );
        })}
        {remainingTickers.length > 1 && (
          <Button
            type="button"
            size="sm"
            disabled={busyKey !== null}
            onClick={() => void requestAdd(remainingTickers, 'all')}
            className="ml-auto h-auto gap-1 px-2 py-0.5 pointer-coarse:py-2 text-[11px]"
          >
            {t('automation:radarQuickAddAll', {
              count: remainingTickers.length,
              defaultValue: `全部加入雷达 (${remainingTickers.length})`,
            })}
          </Button>
        )}
      </div>

      {pendingConfirm && (
        <div
          className="flex flex-wrap items-center justify-between gap-2 border-t pt-1.5"
          style={{ borderColor: 'var(--color-border-muted)' }}
          data-testid="industry-radar-confirm"
        >
          <span style={{ color: 'var(--color-text-secondary)' }}>
            {formatRadarConfirmMessage(pendingConfirm, t)}
          </span>
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              disabled={busyKey !== null}
              onClick={cancelPending}
              className="rounded border px-2 py-0.5 pointer-coarse:py-2 text-[11px]"
              style={{ borderColor: 'var(--color-border-default)' }}
            >
              {t('common.cancel', { defaultValue: '取消' })}
            </button>
            <Button
              type="button"
              size="sm"
              disabled={busyKey !== null}
              onClick={() => void confirmPending()}
              className="h-auto px-2 py-0.5 pointer-coarse:py-2 text-[11px]"
            >
              {t('automation:radarQuickAddConfirmBtn', { defaultValue: '确认加入雷达' })}
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}
