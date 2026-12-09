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
import { useQueryClient } from '@tanstack/react-query';
import { Check, Plus, Radar } from 'lucide-react';
import { toast } from '@/components/ui/use-toast';
import { normalizeIndustryRadarTicker } from '@/lib/dalton/industryReportRadar';
import {
  mutateWatchlist,
  previewWatchlistMutation,
  type WatchlistMutateResponse,
  type WatchlistPreviewResponse,
} from '@/lib/dalton/watchlist';
import { queryKeys } from '@/lib/queryKeys';

interface IndustryRadarQuickAddProps {
  tickers: string[];
}

export function IndustryRadarQuickAdd({ tickers }: IndustryRadarQuickAddProps): React.ReactElement | null {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [verifiedTickers, setVerifiedTickers] = useState<string[]>([]);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [addedTickers, setAddedTickers] = useState<Set<string>>(() => new Set());
  const [pendingConfirm, setPendingConfirm] = useState<{
    tickers: string[];
    preview: WatchlistPreviewResponse;
  } | null>(null);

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
        setVerifiedTickers(Array.from(new Set(confirmed)));
      })
      .catch(() => {
        if (!cancelled) setVerifiedTickers([]);
      });
    return () => {
      cancelled = true;
    };
  }, [normalizedKey]);

  if (verifiedTickers.length === 0) return null;

  const remainingTickers = verifiedTickers.filter((tk) => !addedTickers.has(tk));

  const applyMutationOutcome = (res: WatchlistMutateResponse) => {
    const added = Array.from(
      new Set(
        [...(res.added_tickers ?? []), ...(res.updated ?? [])]
          .map((tk) => normalizeIndustryRadarTicker(tk))
          .filter(Boolean),
      ),
    );
    const notFound = Array.from(
      new Set((res.not_found ?? []).map((tk) => normalizeIndustryRadarTicker(tk)).filter(Boolean)),
    );

    if (added.length > 0) {
      setAddedTickers((prev) => {
        const next = new Set(prev);
        for (const tk of added) next.add(tk);
        return next;
      });
      void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlist() });
      void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlistMetricsAll() });
    }

    if (added.length > 0 && notFound.length > 0) {
      toast({
        description: t('automation:radarQuickAddPartial', {
          added: added.join(', '),
          notFound: notFound.join(', '),
          defaultValue: `已加入本人雷达档：${added.join(', ')}；未找到：${notFound.join(', ')}`,
        }),
      });
    } else if (added.length > 0) {
      toast({
        description: t('automation:radarQuickAddSuccess', {
          tickers: added.join(', '),
          defaultValue: `已加入本人雷达档：${added.join(', ')}`,
        }),
      });
    } else if (notFound.length > 0) {
      toast({
        variant: 'destructive',
        description: t('automation:radarQuickAddNotFound', {
          notFound: notFound.join(', '),
          defaultValue: `未找到以下股票代码：${notFound.join(', ')}`,
        }),
      });
    } else {
      toast({
        description:
          res.notice ||
          t('automation:radarQuickAddNoChange', {
            defaultValue: '未产生新的雷达档变动',
          }),
      });
    }
  };

  const handleRequestAdd = async (batch: string[], key: string) => {
    if (batch.length === 0 || busyKey !== null) return;
    setBusyKey(key);
    setPendingConfirm(null);
    try {
      const preview = await previewWatchlistMutation({
        action: 'add',
        tickers: batch,
        tier: 'radar',
      });
      const confirmedTargets = (preview.target_tickers ?? [])
        .map((tk) => normalizeIndustryRadarTicker(tk))
        .filter(Boolean);
      const previewNotFound = (preview.not_found ?? [])
        .map((tk) => normalizeIndustryRadarTicker(tk))
        .filter(Boolean);

      if (confirmedTargets.length === 0) {
        toast({
          variant: 'destructive',
          description: t('automation:radarQuickAddNotFound', {
            notFound: (previewNotFound.length > 0 ? previewNotFound : batch).join(', '),
            defaultValue: `未找到以下股票代码：${(previewNotFound.length > 0 ? previewNotFound : batch).join(', ')}`,
          }),
        });
        return;
      }

      if (preview.requires_confirmation && preview.snapshot_id) {
        setPendingConfirm({ tickers: confirmedTargets, preview });
        return;
      }

      const res = await mutateWatchlist({
        action: 'add',
        tickers: confirmedTargets,
        tier: 'radar',
      });
      applyMutationOutcome({
        ...res,
        not_found: Array.from(new Set([...(res.not_found ?? []), ...previewNotFound])),
      });
    } catch (err) {
      const message = err instanceof Error ? err.message : t('automation:actionFailed');
      toast({ variant: 'destructive', description: message });
    } finally {
      setBusyKey(null);
    }
  };

  const handleConfirmPending = async () => {
    if (!pendingConfirm || busyKey !== null) return;
    const { preview } = pendingConfirm;
    setBusyKey('confirm');
    try {
      const res = await mutateWatchlist({
        action: 'add',
        snapshot_id: preview.snapshot_id ?? undefined,
      });
      applyMutationOutcome(res);
      setPendingConfirm(null);
    } catch (err) {
      const message = err instanceof Error ? err.message : t('automation:actionFailed');
      toast({ variant: 'destructive', description: message });
    } finally {
      setBusyKey(null);
    }
  };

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
              onClick={() => void handleRequestAdd([ticker], ticker)}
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
          <button
            type="button"
            disabled={busyKey !== null}
            onClick={() => void handleRequestAdd(remainingTickers, 'all')}
            className="ml-auto inline-flex items-center gap-1 rounded px-2 py-0.5 pointer-coarse:py-2 text-[11px] font-medium transition-colors disabled:opacity-60"
            style={{
              backgroundColor: 'var(--color-accent-soft)',
              color: 'var(--color-accent-primary)',
            }}
          >
            {t('automation:radarQuickAddAll', {
              count: remainingTickers.length,
              defaultValue: `全部加入雷达 (${remainingTickers.length})`,
            })}
          </button>
        )}
      </div>

      {pendingConfirm && (
        <div
          className="flex flex-wrap items-center justify-between gap-2 border-t pt-1.5"
          style={{ borderColor: 'var(--color-border-muted)' }}
          data-testid="industry-radar-confirm"
        >
          <span style={{ color: 'var(--color-text-secondary)' }}>
            {pendingConfirm.preview.card_description ||
              t('automation:radarQuickAddConfirmHint', {
                count: pendingConfirm.tickers.length,
                defaultValue: `确认将 ${pendingConfirm.tickers.length} 家公司加入本人雷达档？`,
              })}
          </span>
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              disabled={busyKey !== null}
              onClick={() => setPendingConfirm(null)}
              className="rounded border px-2 py-0.5 pointer-coarse:py-2 text-[11px]"
              style={{ borderColor: 'var(--color-border-default)' }}
            >
              {t('common.cancel', { defaultValue: '取消' })}
            </button>
            <button
              type="button"
              disabled={busyKey !== null}
              onClick={() => void handleConfirmPending()}
              className="rounded px-2 py-0.5 pointer-coarse:py-2 text-[11px] font-medium"
              style={{
                backgroundColor: 'var(--color-accent-primary)',
                color: 'var(--color-bg-card)',
              }}
            >
              {t('automation:radarQuickAddConfirmBtn', { defaultValue: '确认加入雷达' })}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
