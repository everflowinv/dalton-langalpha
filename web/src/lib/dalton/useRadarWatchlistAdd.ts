/**
 * Shared Radar watchlist add & confirmation workflow used by both
 * `IndustryRadarQuickAdd` (automation run reports) and `ReportFileRadarEntry`
 * (workspace file panel Markdown/HTML reports).
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useQueryClient } from '@tanstack/react-query';
import type { TFunction } from 'i18next';
import { apiErrorCoded, apiErrorStatus } from '@/api/errors';
import { toast } from '@/components/ui/use-toast';
import { normalizeIndustryRadarTicker } from '@/lib/dalton/industryReportRadar';
import {
  WATCHLIST_TIERS,
  mutateWatchlist,
  previewWatchlistMutation,
  type WatchlistAffectedTicker,
  type WatchlistMutateResponse,
  type WatchlistPreviewResponse,
  type WatchlistTier,
} from '@/lib/dalton/watchlist';
import { queryKeys } from '@/lib/queryKeys';

export type RadarCandidateStatus = 'addable' | 'existing' | 'unknown';

export interface RadarCandidateRow {
  ticker: string;
  name?: string;
  status: RadarCandidateStatus;
  /** Present when `status === 'existing'` (user already tracks this ticker in `core`, `watch`, or `radar`). */
  existingTier?: WatchlistTier;
}

export interface RadarAddOutcome {
  added: string[];
  notFound: string[];
  skippedExisting?: string[];
  notice: string | null;
}

export interface PendingRadarConfirm {
  tickers: string[];
  preview: WatchlistPreviewResponse;
  skippedExisting?: string[];
  notFound?: string[];
}

export interface UseRadarWatchlistAddOptions {
  /** Emit toast notifications for mutation outcomes and errors (default: true). */
  showToast?: boolean;
  /** Scopes local state (`addedTickers`, `discoveredExisting`, `pendingConfirm`, `lastOutcome`, `submitError`) to a session key. */
  sessionKey?: string;
  /**
   * When true, any ticker whose submit-time preview reports a non-null `old_tier`
   * is excluded from confirmation/write and recorded in `discoveredExisting`.
   */
  skipExisting?: boolean;
  /** Called whenever a mutation settles with a structured outcome. */
  onOutcome?: (outcome: RadarAddOutcome) => void;
  /** Called when a submit-time preview discovers tickers already on the user's watchlist. */
  onExistingDetected?: (existing: ReadonlyMap<string, WatchlistTier>) => void;
}

export interface UseRadarWatchlistAddResult {
  busyKey: string | null;
  addedTickers: ReadonlySet<string>;
  discoveredExisting: ReadonlyMap<string, WatchlistTier>;
  pendingConfirm: PendingRadarConfirm | null;
  lastOutcome: RadarAddOutcome | null;
  submitError: string | null;
  requestAdd: (batch: string[], key?: string) => Promise<RadarAddOutcome | null>;
  confirmPending: () => Promise<RadarAddOutcome | null>;
  cancelPending: () => void;
}

interface SessionState {
  sessionKey: string;
  busyKey: string | null;
  addedTickers: Set<string>;
  discoveredExisting: Map<string, WatchlistTier>;
  pendingConfirm: PendingRadarConfirm | null;
  lastOutcome: RadarAddOutcome | null;
  submitError: string | null;
}

const EMPTY_TICKERS: ReadonlySet<string> = new Set();
const EMPTY_EXISTING: ReadonlyMap<string, WatchlistTier> = new Map();
const WATCHLIST_TIER_SET: ReadonlySet<string> = new Set(WATCHLIST_TIERS);

function createSessionState(sessionKey: string): SessionState {
  return {
    sessionKey,
    busyKey: null,
    addedTickers: new Set(),
    discoveredExisting: new Map(),
    pendingConfirm: null,
    lastOutcome: null,
    submitError: null,
  };
}

function isWatchlistTier(value: unknown): value is WatchlistTier {
  return typeof value === 'string' && WATCHLIST_TIER_SET.has(value);
}

/**
 * Classify candidate tickers against a `previewWatchlistMutation` response
 * (shared by both Popover open preview and submit-time existing-tier filtering):
 * - `existing`: already in the user's watchlist (`WATCHLIST_TIERS`) — disabled, never auto-checked
 * - `addable`: recognized by preview and not yet in the user's watchlist
 * - `unknown`: reported in `not_found` or absent from confirmed targets
 */
export function classifyRadarPreviewCandidates(
  candidates: readonly string[],
  preview: WatchlistPreviewResponse,
): RadarCandidateRow[] {
  const affectedByTicker = new Map<string, WatchlistAffectedTicker>();
  for (const item of preview.affected_tickers ?? []) {
    const norm = normalizeIndustryRadarTicker(item.ticker);
    if (norm && !affectedByTicker.has(norm)) {
      affectedByTicker.set(norm, item);
    }
  }

  const targetSet = new Set(
    (preview.target_tickers ?? [])
      .map((tk) => normalizeIndustryRadarTicker(tk))
      .filter(Boolean),
  );
  const notFoundSet = new Set(
    (preview.not_found ?? [])
      .map((tk) => normalizeIndustryRadarTicker(tk))
      .filter(Boolean),
  );

  const out: RadarCandidateRow[] = [];
  const seen = new Set<string>();
  for (const raw of candidates) {
    const ticker = normalizeIndustryRadarTicker(raw);
    if (!ticker || seen.has(ticker)) continue;
    seen.add(ticker);

    const affected = affectedByTicker.get(ticker);
    const isUnknown = notFoundSet.has(ticker) || (!targetSet.has(ticker) && !affected);
    if (isUnknown) {
      out.push({ ticker, status: 'unknown' });
      continue;
    }

    const rawName = affected?.name?.trim();
    const name =
      rawName && rawName.toUpperCase() !== ticker.toUpperCase() ? rawName : undefined;
    if (isWatchlistTier(affected?.old_tier)) {
      out.push({ ticker, name, status: 'existing', existingTier: affected.old_tier });
      continue;
    }
    out.push({ ticker, name, status: 'addable' });
  }
  return out;
}

function existingTierMapFromPreview(
  targets: readonly string[],
  preview: WatchlistPreviewResponse,
): Map<string, WatchlistTier> {
  const existing = new Map<string, WatchlistTier>();
  for (const row of classifyRadarPreviewCandidates(targets, preview)) {
    if (row.status === 'existing' && row.existingTier) {
      existing.set(row.ticker, row.existingTier);
    }
  }
  return existing;
}

/** Build a localized confirmation sentence from preview fields (never leaks backend Chinese `card_description`). */
export function formatRadarConfirmMessage(
  pending: PendingRadarConfirm,
  t: TFunction,
): string {
  const count = pending.tickers.length;
  const existing = existingTierMapFromPreview(pending.tickers, pending.preview);
  let tierChangeCount = 0;
  for (const tier of existing.values()) {
    if (tier !== 'radar') tierChangeCount += 1;
  }
  if (tierChangeCount > 0) {
    return t('automation:reportFileRadarConfirmWithTierChange', {
      count,
      tierChangeCount,
    });
  }
  return t('automation:reportFileRadarConfirmCount', { count });
}

export function isWatchlistConflictError(err: unknown): boolean {
  return apiErrorStatus(err) === 409 || apiErrorCoded(err, 'scope_changed') !== null;
}

export function formatRadarMutationError(err: unknown, t: TFunction): string {
  if (isWatchlistConflictError(err)) {
    return t('automation:reportFileRadarScopeChanged');
  }
  if (err instanceof Error && err.message) {
    return err.message;
  }
  return t('automation:actionFailed');
}

/** Format a mutation outcome into a user-facing summary line and semantic notice tone. */
export function formatRadarAddOutcome(
  outcome: RadarAddOutcome,
  t: TFunction,
): { text: string; tone: 'success' | 'warning' | 'error' | 'info' } {
  const { added, notFound, notice } = outcome;
  const skipped = outcome.skippedExisting ?? [];
  if (added.length > 0 && notFound.length > 0 && skipped.length > 0) {
    return {
      tone: 'warning',
      text: t('automation:reportFileRadarPartialAndSkipped', {
        added: added.join(', '),
        notFound: notFound.join(', '),
        skipped: skipped.join(', '),
      }),
    };
  }
  if (added.length > 0 && skipped.length > 0) {
    return {
      tone: 'info',
      text: t('automation:reportFileRadarAddedAndSkipped', {
        added: added.join(', '),
        skipped: skipped.join(', '),
      }),
    };
  }
  if (notFound.length > 0 && skipped.length > 0) {
    return {
      tone: 'warning',
      text: t('automation:reportFileRadarNotFoundAndSkipped', {
        notFound: notFound.join(', '),
        skipped: skipped.join(', '),
      }),
    };
  }
  if (skipped.length > 0) {
    return {
      tone: 'info',
      text: t('automation:reportFileRadarSkippedExisting', {
        tickers: skipped.join(', '),
      }),
    };
  }
  if (added.length > 0 && notFound.length > 0) {
    return {
      tone: 'warning',
      text: t('automation:radarQuickAddPartial', {
        added: added.join(', '),
        notFound: notFound.join(', '),
        defaultValue: `已加入本人雷达档：${added.join(', ')}；未找到：${notFound.join(', ')}`,
      }),
    };
  }
  if (added.length > 0) {
    return {
      tone: 'success',
      text: t('automation:radarQuickAddSuccess', {
        tickers: added.join(', '),
        defaultValue: `已加入本人雷达档：${added.join(', ')}`,
      }),
    };
  }
  if (notFound.length > 0) {
    return {
      tone: 'error',
      text: t('automation:radarQuickAddNotFound', {
        notFound: notFound.join(', '),
        defaultValue: `未找到以下股票代码：${notFound.join(', ')}`,
      }),
    };
  }
  return {
    tone: 'info',
    text:
      notice ||
      t('automation:radarQuickAddNoChange', {
        defaultValue: '未产生新的雷达档变动',
      }),
  };
}

export function useRadarWatchlistAdd(
  options: UseRadarWatchlistAddOptions = {},
): UseRadarWatchlistAddResult {
  const {
    showToast = true,
    sessionKey = '',
    skipExisting = false,
    onOutcome,
    onExistingDetected,
  } = options;
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const [state, setState] = useState<SessionState>(() => createSessionState(sessionKey));
  const activeSessionRef = useRef(sessionKey);

  useEffect(() => {
    activeSessionRef.current = sessionKey;
  }, [sessionKey]);

  const isCurrent = state.sessionKey === sessionKey;
  const busyKey = isCurrent ? state.busyKey : null;
  const addedTickers: ReadonlySet<string> = isCurrent ? state.addedTickers : EMPTY_TICKERS;
  const discoveredExisting: ReadonlyMap<string, WatchlistTier> = isCurrent
    ? state.discoveredExisting
    : EMPTY_EXISTING;
  const pendingConfirm = isCurrent ? state.pendingConfirm : null;
  const lastOutcome = isCurrent ? state.lastOutcome : null;
  const submitError = isCurrent ? state.submitError : null;

  const updateCurrentSession = useCallback(
    (callKey: string, updater: (prev: SessionState) => SessionState) => {
      setState((prev) => {
        if (activeSessionRef.current !== callKey) return prev;
        const base = prev.sessionKey === callKey ? prev : createSessionState(callKey);
        return updater(base);
      });
    },
    [],
  );

  const recordDiscoveredExisting = useCallback(
    (callKey: string, found: ReadonlyMap<string, WatchlistTier>) => {
      if (found.size === 0 || activeSessionRef.current !== callKey) return;
      updateCurrentSession(callKey, (prev) => {
        const next = new Map(prev.discoveredExisting);
        for (const [tk, tier] of found.entries()) next.set(tk, tier);
        return { ...prev, discoveredExisting: next };
      });
      onExistingDetected?.(found);
    },
    [onExistingDetected, updateCurrentSession],
  );

  const applyMutationOutcome = useCallback(
    (
      callKey: string,
      res: WatchlistMutateResponse,
      skippedExisting: readonly string[] = [],
      previewNotFound: readonly string[] = [],
    ): RadarAddOutcome => {
      const added = Array.from(
        new Set(
          [...(res.added_tickers ?? []), ...(res.updated ?? [])]
            .map((tk) => normalizeIndustryRadarTicker(tk))
            .filter(Boolean),
        ),
      );
      const notFound = Array.from(
        new Set(
          [...(res.not_found ?? []), ...previewNotFound]
            .map((tk) => normalizeIndustryRadarTicker(tk))
            .filter(Boolean),
        ),
      );
      const outcome: RadarAddOutcome = {
        added,
        notFound,
        ...(skippedExisting.length > 0 ? { skippedExisting: [...skippedExisting] } : {}),
        notice: res.notice ?? null,
      };

      if (added.length > 0) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlist() });
        void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.watchlistMetricsAll() });
      }

      if (activeSessionRef.current === callKey) {
        updateCurrentSession(callKey, (prev) => {
          const nextAdded = added.length > 0 ? new Set(prev.addedTickers) : prev.addedTickers;
          if (added.length > 0) {
            for (const tk of added) nextAdded.add(tk);
          }
          return {
            ...prev,
            addedTickers: nextAdded,
            lastOutcome: outcome,
          };
        });
        onOutcome?.(outcome);

        if (showToast) {
          const formatted = formatRadarAddOutcome(outcome, t);
          toast({
            ...(formatted.tone === 'error' ? { variant: 'destructive' as const } : {}),
            description: formatted.text,
          });
        }
      }

      return outcome;
    },
    [onOutcome, queryClient, showToast, t, updateCurrentSession],
  );

  const requestAdd = useCallback(
    async (batch: string[], key = 'submit'): Promise<RadarAddOutcome | null> => {
      if (batch.length === 0 || busyKey !== null) return null;
      const callKey = sessionKey;
      updateCurrentSession(callKey, (prev) => ({
        ...prev,
        busyKey: key,
        pendingConfirm: null,
        submitError: null,
        lastOutcome: null,
      }));
      try {
        let preview = await previewWatchlistMutation({
          action: 'add',
          tickers: batch,
          tier: 'radar',
        });
        if (activeSessionRef.current !== callKey) return null;

        let confirmedTargets = (preview.target_tickers ?? [])
          .map((tk) => normalizeIndustryRadarTicker(tk))
          .filter(Boolean);
        let previewNotFound = (preview.not_found ?? [])
          .map((tk) => normalizeIndustryRadarTicker(tk))
          .filter(Boolean);
        let skippedExisting: string[] = [];

        if (skipExisting) {
          const foundExisting = existingTierMapFromPreview(confirmedTargets, preview);
          if (foundExisting.size > 0) {
            recordDiscoveredExisting(callKey, foundExisting);
            skippedExisting = Array.from(foundExisting.keys());
            const netNewTargets = confirmedTargets.filter((tk) => !foundExisting.has(tk));

            if (netNewTargets.length === 0) {
              const outcome: RadarAddOutcome = {
                added: [],
                notFound: previewNotFound,
                skippedExisting,
                notice: null,
              };
              updateCurrentSession(callKey, (prev) => ({ ...prev, lastOutcome: outcome }));
              onOutcome?.(outcome);
              if (showToast) {
                const formatted = formatRadarAddOutcome(outcome, t);
                toast({
                  ...(formatted.tone === 'error' ? { variant: 'destructive' as const } : {}),
                  description: formatted.text,
                });
              }
              return outcome;
            }

            // Re-preview ONLY the remaining net-new tickers so any confirmation snapshot
            // or direct write excludes tickers that moved onto the user's watchlist.
            preview = await previewWatchlistMutation({
              action: 'add',
              tickers: netNewTargets,
              tier: 'radar',
            });
            if (activeSessionRef.current !== callKey) return null;

            confirmedTargets = (preview.target_tickers ?? [])
              .map((tk) => normalizeIndustryRadarTicker(tk))
              .filter(Boolean);
            previewNotFound = Array.from(
              new Set([
                ...previewNotFound,
                ...(preview.not_found ?? [])
                  .map((tk) => normalizeIndustryRadarTicker(tk))
                  .filter(Boolean),
              ]),
            );

            const foundExisting2 = existingTierMapFromPreview(confirmedTargets, preview);
            if (foundExisting2.size > 0) {
              recordDiscoveredExisting(callKey, foundExisting2);
              skippedExisting = Array.from(new Set([...skippedExisting, ...foundExisting2.keys()]));
              confirmedTargets = confirmedTargets.filter((tk) => !foundExisting2.has(tk));
              if (confirmedTargets.length === 0) {
                const outcome: RadarAddOutcome = {
                  added: [],
                  notFound: previewNotFound,
                  skippedExisting,
                  notice: null,
                };
                updateCurrentSession(callKey, (prev) => ({ ...prev, lastOutcome: outcome }));
                onOutcome?.(outcome);
                return outcome;
              }
              if (preview.requires_confirmation) {
                const message = t('automation:reportFileRadarScopeChanged');
                updateCurrentSession(callKey, (prev) => ({ ...prev, submitError: message }));
                if (showToast) toast({ variant: 'destructive', description: message });
                return null;
              }
            }
          }
        }

        if (confirmedTargets.length === 0) {
          const outcome: RadarAddOutcome = {
            added: [],
            notFound: previewNotFound.length > 0 ? previewNotFound : batch,
            ...(skippedExisting.length > 0 ? { skippedExisting } : {}),
            notice: null,
          };
          updateCurrentSession(callKey, (prev) => ({ ...prev, lastOutcome: outcome }));
          onOutcome?.(outcome);
          if (showToast) {
            const formatted = formatRadarAddOutcome(outcome, t);
            toast({ variant: 'destructive', description: formatted.text });
          }
          return outcome;
        }

        if (preview.requires_confirmation && preview.snapshot_id) {
          updateCurrentSession(callKey, (prev) => ({
            ...prev,
            pendingConfirm: {
              tickers: confirmedTargets,
              preview,
              ...(skippedExisting.length > 0 ? { skippedExisting } : {}),
              ...(previewNotFound.length > 0 ? { notFound: previewNotFound } : {}),
            },
          }));
          return null;
        }

        const res = await mutateWatchlist({
          action: 'add',
          tickers: confirmedTargets,
          tier: 'radar',
        });
        return applyMutationOutcome(callKey, res, skippedExisting, previewNotFound);
      } catch (err) {
        if (activeSessionRef.current !== callKey) return null;
        const message = formatRadarMutationError(err, t);
        updateCurrentSession(callKey, (prev) => ({
          ...prev,
          submitError: message,
        }));
        if (showToast) {
          toast({ variant: 'destructive', description: message });
        }
        return null;
      } finally {
        updateCurrentSession(callKey, (prev) => ({ ...prev, busyKey: null }));
      }
    },
    [
      applyMutationOutcome,
      busyKey,
      onOutcome,
      recordDiscoveredExisting,
      sessionKey,
      showToast,
      skipExisting,
      t,
      updateCurrentSession,
    ],
  );

  const confirmPending = useCallback(async (): Promise<RadarAddOutcome | null> => {
    if (!pendingConfirm || busyKey !== null) return null;
    const callKey = sessionKey;
    const { preview, skippedExisting = [], notFound: pendingNotFound = [] } = pendingConfirm;
    updateCurrentSession(callKey, (prev) => ({
      ...prev,
      busyKey: 'confirm',
      submitError: null,
    }));
    try {
      const res = await mutateWatchlist({
        action: 'add',
        snapshot_id: preview.snapshot_id ?? undefined,
      });
      const outcome = applyMutationOutcome(callKey, res, skippedExisting, pendingNotFound);
      updateCurrentSession(callKey, (prev) => ({ ...prev, pendingConfirm: null }));
      return outcome;
    } catch (err) {
      if (activeSessionRef.current !== callKey) return null;
      const message = formatRadarMutationError(err, t);
      const conflict = isWatchlistConflictError(err);
      updateCurrentSession(callKey, (prev) => ({
        ...prev,
        submitError: message,
        pendingConfirm: conflict ? null : prev.pendingConfirm,
      }));
      if (showToast) {
        toast({ variant: 'destructive', description: message });
      }
      return null;
    } finally {
      updateCurrentSession(callKey, (prev) => ({ ...prev, busyKey: null }));
    }
  }, [applyMutationOutcome, busyKey, pendingConfirm, sessionKey, showToast, t, updateCurrentSession]);

  const cancelPending = useCallback(() => {
    updateCurrentSession(sessionKey, (prev) => ({ ...prev, pendingConfirm: null }));
  }, [sessionKey, updateCurrentSession]);

  return {
    busyKey,
    addedTickers,
    discoveredExisting,
    pendingConfirm,
    lastOutcome,
    submitError,
    requestAdd,
    confirmPending,
    cancelPending,
  };
}
