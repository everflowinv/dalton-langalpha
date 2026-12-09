import React, { useEffect, useRef, useState } from 'react';
import { AlertTriangle, Plus } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { useSheetSwipeHold } from '@/lib/dalton/sheetSwipeHold';
import {
  WATCHLIST_TIERS,
  previewWatchlistMutation,
  mutateWatchlist,
  type WatchlistPreviewResponse,
  type WatchlistTier,
} from '@/lib/dalton/watchlist';
import { apiErrorDetailMessage, apiErrorStatus } from '@/api/errors';

interface WatchlistAddModalProps {
  open: boolean;
  onClose: () => void;
  onSuccess: () => void;
}

const TIER_KEY_MAP: Record<WatchlistTier, string> = {
  core: 'marketView:watchlist.tiers.core',
  watch: 'marketView:watchlist.tiers.watch',
  radar: 'marketView:watchlist.tiers.radar',
};

export function WatchlistAddModal({
  open,
  onClose,
  onSuccess,
}: WatchlistAddModalProps): React.ReactElement {
  const { t } = useTranslation();
  const [tickersInput, setTickersInput] = useState('');
  const [tier, setTier] = useState<WatchlistTier>('watch');
  const [preview, setPreview] = useState<WatchlistPreviewResponse | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const swipeHold = useSheetSwipeHold(submitting);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  // Every request and every close takes a new number; a reply whose number is
  // no longer current belongs to a closed dialog and is dropped.
  const requestSeqRef = useRef(0);

  useEffect(() => {
    if (open) return;
    requestSeqRef.current += 1;
    setTickersInput('');
    setTier('watch');
    setPreview(null);
    setErrorMsg(null);
    setSubmitting(false);
  }, [open]);

  // A request still out when the page goes away must not go on to change the list.
  useEffect(() => () => {
    requestSeqRef.current += 1;
  }, []);

  const parsedTickers = Array.from(
    new Set(
      tickersInput
        .split(/[\r\n\s,，;；\t]+/)
        .map((s) => s.trim().toUpperCase())
        .filter(Boolean),
    ),
  );
  const isBatchInput = /[\r\n]/.test(tickersInput) || parsedTickers.length > 1;

  const resetAndClose = () => {
    requestSeqRef.current += 1;
    setTickersInput('');
    setTier('watch');
    setPreview(null);
    setErrorMsg(null);
    setSubmitting(false);
    onClose();
  };

  // The person's own ways out (Esc, X, overlay, swipe, Cancel) wait for a
  // request in flight; a success closes through resetAndClose directly.
  const requestClose = () => {
    if (!submitting) resetAndClose();
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!parsedTickers.length) return;
    const seq = ++requestSeqRef.current;
    setSubmitting(true);
    setErrorMsg(null);
    try {
      const prev = await previewWatchlistMutation({
        action: 'add',
        tickers: parsedTickers,
        tier,
      });
      if (seq !== requestSeqRef.current) return;
      if (!prev.ok || prev.precheck_error) {
        setErrorMsg(prev.precheck_error || t('marketView:watchlist.errors.previewFailed'));
        return;
      }
      if (prev.requires_confirmation || isBatchInput) {
        setPreview(prev);
        return;
      }
      // Exempt single-ticker add: submit raw request without snapshot_id
      await mutateWatchlist({
        action: 'add',
        tickers: prev.target_tickers.length > 0 ? prev.target_tickers : parsedTickers,
        tier,
      });
      if (seq !== requestSeqRef.current) return;
      onSuccess();
      resetAndClose();
    } catch (err) {
      if (seq !== requestSeqRef.current) return;
      const status = apiErrorStatus(err);
      const detail = apiErrorDetailMessage(err);
      if (status === 409) {
        setPreview(null);
        setErrorMsg(t('marketView:watchlist.errors.scopeChanged'));
      } else {
        setErrorMsg(detail || t('marketView:watchlist.errors.mutateFailed'));
      }
    } finally {
      if (seq === requestSeqRef.current) setSubmitting(false);
    }
  };

  const handleConfirmPreview = async () => {
    if (!preview) return;
    const seq = ++requestSeqRef.current;
    setSubmitting(true);
    setErrorMsg(null);
    try {
      const payload =
        preview.requires_confirmation && preview.snapshot_id
          ? {
              action: 'add' as const,
              snapshot_id: preview.snapshot_id,
            }
          : {
              action: 'add' as const,
              tickers: preview.target_tickers.length > 0 ? preview.target_tickers : parsedTickers,
              tier,
            };
      await mutateWatchlist(payload);
      if (seq !== requestSeqRef.current) return;
      onSuccess();
      resetAndClose();
    } catch (err) {
      if (seq !== requestSeqRef.current) return;
      const status = apiErrorStatus(err);
      if (status === 409) {
        setPreview(null);
        setErrorMsg(t('marketView:watchlist.errors.scopeChanged'));
      } else {
        setErrorMsg(apiErrorDetailMessage(err) || t('marketView:watchlist.errors.mutateFailed'));
      }
    } finally {
      if (seq === requestSeqRef.current) setSubmitting(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={(next) => !next && requestClose()}>
      <DialogContent
        {...swipeHold}
        className="sm:max-w-md"
        style={{
          backgroundColor: 'var(--color-bg-card)',
          borderColor: 'var(--color-border-muted)',
        }}
      >
        <DialogHeader className="text-left">
          <DialogTitle className="text-base" style={{ color: 'var(--color-text-primary)' }}>
            {t('marketView:watchlist.addModal.title')}
          </DialogTitle>
        </DialogHeader>

        <div>
        {!preview ? (
          <form onSubmit={handleSubmit} className="space-y-4">
            <div>
              <label
                htmlFor="watchlist-add-tickers-input"
                className="block text-xs font-medium mb-1.5"
                style={{ color: 'var(--color-text-secondary)' }}
              >
                {t('marketView:watchlist.addModal.tickersLabel')}
              </label>
              <textarea
                id="watchlist-add-tickers-input"
                data-testid="watchlist-add-tickers-textarea"
                rows={4}
                value={tickersInput}
                onChange={(e) => setTickersInput(e.target.value)}
                onKeyDown={(e) => {
                  if ((e.metaKey || e.ctrlKey) && e.key === 'Enter' && parsedTickers.length > 0 && !submitting) {
                    e.preventDefault();
                    e.currentTarget.form?.requestSubmit();
                  }
                }}
                placeholder={t('marketView:watchlist.addModal.tickersPlaceholder')}
                className="w-full px-3 py-2 text-sm font-mono rounded-md border resize-y min-h-[88px] focus:outline-none"
                style={{
                  backgroundColor: 'var(--color-bg-input)',
                  borderColor: 'var(--color-border-muted)',
                  color: 'var(--color-text-primary)',
                }}
                autoFocus
              />
              {parsedTickers.length > 0 && (
                <div
                  data-testid="watchlist-add-parsed-count"
                  className="mt-1 text-[11px] truncate"
                  style={{ color: 'var(--color-text-tertiary)' }}
                >
                  {t('marketView:watchlist.addModal.parsedCount', { count: parsedTickers.length })}
                  {' · '}
                  <span className="font-mono">{parsedTickers.slice(0, 8).join(', ')}{parsedTickers.length > 8 ? '…' : ''}</span>
                </div>
              )}
            </div>

            <div>
              <span className="block text-xs font-medium mb-1.5" style={{ color: 'var(--color-text-secondary)' }}>
                {t('marketView:watchlist.addModal.tierLabel')}
              </span>
              <div className="grid grid-cols-3 gap-2">
                {WATCHLIST_TIERS.map((tierOpt) => {
                  const active = tier === tierOpt;
                  return (
                    <button
                      key={tierOpt}
                      type="button"
                      onClick={() => setTier(tierOpt)}
                      aria-pressed={active}
                      className="px-3 py-2 rounded-md text-xs font-medium border transition-colors"
                      style={{
                        backgroundColor: active ? 'var(--color-btn-primary-bg)' : 'var(--color-bg-page)',
                        color: active ? 'var(--color-btn-primary-text)' : 'var(--color-text-secondary)',
                        borderColor: active ? 'var(--color-btn-primary-bg)' : 'var(--color-border-muted)',
                      }}
                    >
                      {t(TIER_KEY_MAP[tierOpt])}
                    </button>
                  );
                })}
              </div>
            </div>

            {errorMsg && (
              <div className="flex items-start gap-2 text-xs p-2.5 rounded-md border" style={{ borderColor: 'var(--color-warning)', color: 'var(--color-text-primary)' }}>
                <AlertTriangle className="h-4 w-4 shrink-0" style={{ color: 'var(--color-warning)' }} />
                <span>{errorMsg}</span>
              </div>
            )}

            <div className="flex justify-end gap-2 pt-2">
              <button
                type="button"
                disabled={submitting}
                onClick={requestClose}
                className="px-3.5 py-2 rounded-md text-xs font-medium disabled:opacity-50"
                style={{ backgroundColor: 'var(--color-bg-hover)', color: 'var(--color-text-secondary)' }}
              >
                {t('common.cancel')}
              </button>
              <button
                type="submit"
                disabled={submitting || parsedTickers.length === 0}
                className="inline-flex items-center gap-1.5 px-4 py-2 rounded-md text-xs font-medium disabled:opacity-50"
                style={{ backgroundColor: 'var(--color-btn-primary-bg)', color: 'var(--color-btn-primary-text)' }}
              >
                <Plus className="h-3.5 w-3.5" />
                {submitting ? t('marketView:watchlist.submitting') : t('marketView:watchlist.addModal.submit')}
              </button>
            </div>
          </form>
        ) : (
          <div className="space-y-3">
            <div className="text-sm font-medium" style={{ color: 'var(--color-text-primary)' }}>
              {preview.card_title || t('marketView:watchlist.confirmModal.title')}
            </div>
            <p className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
              {preview.card_description ||
                t('marketView:watchlist.addModal.batchPreviewSummary', {
                  count: preview.target_tickers.length || parsedTickers.length,
                  tier: t(TIER_KEY_MAP[tier]),
                })}
            </p>
            {preview.not_found && preview.not_found.length > 0 && (
              <div
                data-testid="watchlist-add-preview-not-found"
                className="text-xs"
                style={{ color: 'var(--color-warning)' }}
              >
                {t('marketView:watchlist.addModal.notFoundTickers', {
                  tickers: preview.not_found.join(', '),
                })}
              </div>
            )}
            <div className="rounded-md border p-2.5 space-y-1.5 max-h-48 overflow-y-auto" style={{ borderColor: 'var(--color-border-muted)' }}>
              {preview.affected_tickers.map((item) => (
                <div key={item.ticker} className="flex items-center justify-between text-xs">
                  <span className="font-mono font-medium" style={{ color: 'var(--color-text-primary)' }}>
                    {item.ticker}
                  </span>
                  <span style={{ color: 'var(--color-text-tertiary)' }}>
                    {item.old_tier ? `${t(TIER_KEY_MAP[item.old_tier])} → ` : ''}
                    {item.new_tier ? t(TIER_KEY_MAP[item.new_tier]) : ''}
                  </span>
                </div>
              ))}
            </div>
            {preview.affected_workspaces.length > 0 && (
              <div className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
                {t('marketView:watchlist.confirmModal.affectedWorkspaces', {
                  count: preview.affected_workspaces.length,
                })}
              </div>
            )}
            {errorMsg && (
              <div className="text-xs" style={{ color: 'var(--color-warning)' }}>
                {errorMsg}
              </div>
            )}
            <div className="flex justify-end gap-2 pt-2">
              <button
                type="button"
                disabled={submitting}
                onClick={() => setPreview(null)}
                className="px-3.5 py-2 rounded-md text-xs font-medium disabled:opacity-50"
                style={{ backgroundColor: 'var(--color-bg-hover)', color: 'var(--color-text-secondary)' }}
              >
                {t('common.back')}
              </button>
              <button
                type="button"
                disabled={submitting}
                onClick={handleConfirmPreview}
                className="px-4 py-2 rounded-md text-xs font-medium disabled:opacity-50"
                style={{ backgroundColor: 'var(--color-btn-primary-bg)', color: 'var(--color-btn-primary-text)' }}
              >
                {submitting ? t('marketView:watchlist.submitting') : t('marketView:watchlist.confirmModal.confirm')}
              </button>
            </div>
          </div>
        )}
        </div>
      </DialogContent>
    </Dialog>
  );
}
