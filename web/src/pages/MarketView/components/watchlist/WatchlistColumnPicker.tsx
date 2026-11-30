import React, { useState, useRef, useEffect } from 'react';
import { Columns3, RotateCcw, Trash2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import {
  BATCH1_WATCHLIST_COLUMNS,
  DEFAULT_WATCHLIST_COLUMNS,
  customColumnKey,
  isCustomColumnKey,
  type WatchlistAnyColumnKey,
  type WatchlistColumnKey,
  type WatchlistCustomColumn,
} from '@/lib/dalton/watchlist';

interface WatchlistColumnPickerProps {
  visibleColumns: readonly WatchlistAnyColumnKey[];
  onChange: (next: WatchlistAnyColumnKey[]) => void;
  customColumns?: readonly WatchlistCustomColumn[];
  onDeleteCustomColumn?: (col: WatchlistCustomColumn) => void;
}

const COLUMN_LABEL_KEYS: Record<WatchlistColumnKey, string> = {
  tier: 'marketView:watchlist.columns.tier',
  price: 'marketView:watchlist.columns.price',
  chg_1d: 'marketView:watchlist.columns.chg_1d',
  chg_1w: 'marketView:watchlist.columns.chg_1w',
  chg_1m: 'marketView:watchlist.columns.chg_1m',
  chg_3m: 'marketView:watchlist.columns.chg_3m',
  chg_ytd: 'marketView:watchlist.columns.chg_ytd',
  chg_1y: 'marketView:watchlist.columns.chg_1y',
  pe_fy1: 'marketView:watchlist.columns.pe_fy1',
  pe_fy2: 'marketView:watchlist.columns.pe_fy2',
  eps_growth_fy2: 'marketView:watchlist.columns.eps_growth_fy2',
  range_52w: 'marketView:watchlist.columns.range_52w',
  rsi_14d: 'marketView:watchlist.columns.rsi_14d',
  rsi_30d: 'marketView:watchlist.columns.rsi_30d',
  vol_ratio_5_20: 'marketView:watchlist.columns.vol_ratio_5_20',
  market_cap: 'marketView:watchlist.columns.market_cap',
  next_earnings: 'marketView:watchlist.columns.next_earnings',
  peer_group: 'marketView:watchlist.columns.peer_group',
  tags: 'marketView:watchlist.columns.tags',
};

export function WatchlistColumnPicker({
  visibleColumns,
  onChange,
  customColumns = [],
  onDeleteCustomColumn,
}: WatchlistColumnPickerProps): React.ReactElement {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const containerRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const handlePointerDown = (e: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    document.addEventListener('mousedown', handlePointerDown);
    return () => document.removeEventListener('mousedown', handlePointerDown);
  }, [open]);

  const visibleSet = new Set<string>(visibleColumns);

  const toggleColumn = (col: WatchlistAnyColumnKey) => {
    const next = new Set<string>(visibleSet);
    if (next.has(col)) {
      if (next.size <= 1) return;
      next.delete(col);
    } else {
      next.add(col);
    }
    const orderedBuiltins: WatchlistAnyColumnKey[] = BATCH1_WATCHLIST_COLUMNS.filter((c) => next.has(c));
    const knownCustomKeys = customColumns.map((c) => customColumnKey(c.slug));
    const orderedCustom: WatchlistAnyColumnKey[] = knownCustomKeys.filter((k) => next.has(k));
    const extraCustom: WatchlistAnyColumnKey[] = visibleColumns.filter(
      (k): k is WatchlistAnyColumnKey =>
        isCustomColumnKey(k) && next.has(k) && !orderedCustom.includes(k),
    );
    onChange([...orderedBuiltins, ...orderedCustom, ...extraCustom]);
  };

  return (
    <div ref={containerRef} className="relative">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        aria-label={t('marketView:watchlist.columnPicker')}
        className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md text-xs font-medium border transition-colors hover:bg-(--color-bg-hover)"
        style={{
          backgroundColor: 'var(--color-bg-card)',
          borderColor: 'var(--color-border-muted)',
          color: 'var(--color-text-secondary)',
        }}
      >
        <Columns3 className="h-3.5 w-3.5" />
        <span>{t('marketView:watchlist.columnPicker')}</span>
      </button>

      {open && (
        <div
          role="dialog"
          aria-label={t('marketView:watchlist.columnPickerTitle')}
          className="absolute right-0 mt-1.5 w-60 rounded-lg border p-2.5 shadow-lg z-30"
          style={{
            backgroundColor: 'var(--color-bg-elevated)',
            borderColor: 'var(--color-border-muted)',
          }}
        >
          <div className="flex items-center justify-between pb-2 mb-2 border-b" style={{ borderColor: 'var(--color-border-muted)' }}>
            <span className="text-xs font-medium" style={{ color: 'var(--color-text-primary)' }}>
              {t('marketView:watchlist.columnPickerTitle')}
            </span>
            <button
              type="button"
              onClick={() => onChange([...DEFAULT_WATCHLIST_COLUMNS])}
              className="inline-flex items-center gap-1 text-[11px] hover:underline"
              style={{ color: 'var(--color-text-tertiary)' }}
            >
              <RotateCcw className="h-3 w-3" />
              {t('marketView:watchlist.resetColumns')}
            </button>
          </div>

          <div className="flex flex-col gap-1 max-h-72 overflow-y-auto">
            {BATCH1_WATCHLIST_COLUMNS.map((col) => {
              const checked = visibleSet.has(col);
              return (
                <label
                  key={col}
                  className="flex items-center gap-2 px-1.5 py-1 rounded text-xs cursor-pointer hover:bg-(--color-bg-hover)"
                  style={{ color: 'var(--color-text-primary)' }}
                >
                  <input
                    type="checkbox"
                    checked={checked}
                    onChange={() => toggleColumn(col)}
                    className="rounded"
                  />
                  <span>{t(COLUMN_LABEL_KEYS[col])}</span>
                </label>
              );
            })}

            {customColumns.length > 0 && (
              <>
                <div
                  className="pt-2 mt-1.5 border-t text-[11px] font-medium px-1.5"
                  style={{
                    borderColor: 'var(--color-border-muted)',
                    color: 'var(--color-text-tertiary)',
                  }}
                >
                  {t('marketView:watchlist.customColumns.sectionTitle')}
                </div>
                {customColumns.map((col) => {
                  const key = customColumnKey(col.slug);
                  const checked = visibleSet.has(key);
                  return (
                    <div
                      key={key}
                      className="flex items-center justify-between gap-1 px-1.5 py-1 rounded text-xs hover:bg-(--color-bg-hover)"
                    >
                      <label
                        title={col.description || col.label}
                        className="flex items-center gap-2 min-w-0 flex-1 cursor-pointer"
                        style={{ color: 'var(--color-text-primary)' }}
                      >
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={() => toggleColumn(key)}
                          className="rounded shrink-0"
                        />
                        <span className="truncate">{col.label}</span>
                      </label>
                      {onDeleteCustomColumn && (
                        <button
                          type="button"
                          aria-label={t('marketView:watchlist.customColumns.deleteAria', { label: col.label })}
                          onClick={(e) => {
                            e.stopPropagation();
                            onDeleteCustomColumn(col);
                          }}
                          className="p-0.5 rounded opacity-60 hover:opacity-100 shrink-0"
                          style={{ color: 'var(--color-text-tertiary)' }}
                        >
                          <Trash2 className="h-3 w-3" />
                        </button>
                      )}
                    </div>
                  );
                })}
              </>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
