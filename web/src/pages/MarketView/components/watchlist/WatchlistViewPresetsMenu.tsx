import React, { useRef, useState } from 'react';
import { Bookmark, Check, Plus, RefreshCw, Trash2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { focusIsLost } from '@/lib/inputModality';
import type { WatchlistViewPreset } from '@/lib/dalton/watchlist';

export interface WatchlistViewPresetsMenuProps {
  views: readonly WatchlistViewPreset[];
  activeViewId: string | null;
  busy?: boolean;
  onSelectView: (view: WatchlistViewPreset) => void;
  onCreateView: (name: string) => Promise<boolean>;
  onUpdateActiveView: () => Promise<void>;
  onDeleteView: (view: WatchlistViewPreset) => Promise<void>;
}

export function WatchlistViewPresetsMenu({
  views,
  activeViewId,
  busy = false,
  onSelectView,
  onCreateView,
  onUpdateActiveView,
  onDeleteView,
}: WatchlistViewPresetsMenuProps): React.ReactElement {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [draftName, setDraftName] = useState('');
  const triggerRef = useRef<HTMLButtonElement>(null);
  const pickedViewRef = useRef(false);

  // Inside the phone More menu, picking a preset hands focus back to this
  // button so the next key press starts from here, unless another control
  // (the Columns panel opened during the exit animation) already holds it.
  const handleCloseAutoFocus = (event: Event) => {
    const picked = pickedViewRef.current;
    pickedViewRef.current = false;
    const trigger = triggerRef.current;
    if (picked && trigger?.closest('[data-slot="popover"]')) {
      event.preventDefault();
      if (focusIsLost()) trigger.focus();
    }
  };

  const activeView = views.find((v) => v.view_id === activeViewId) ?? null;

  const handleSaveNew = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = draftName.trim();
    if (!trimmed || busy) return;
    const ok = await onCreateView(trimmed);
    if (ok) {
      setDraftName('');
    }
  };

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          ref={triggerRef}
          type="button"
          data-testid="watchlist-presets-button"
          aria-label={t('marketView:watchlist.presets.button')}
          className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md text-xs font-medium border transition-colors hover:bg-(--color-bg-hover)"
          style={{
            backgroundColor: activeView ? 'var(--color-bg-hover)' : 'var(--color-bg-card)',
            borderColor: 'var(--color-border-muted)',
            color: 'var(--color-text-secondary)',
          }}
        >
          <Bookmark className="h-3.5 w-3.5" />
          <span className="max-w-[110px] truncate">
            {activeView ? activeView.name : t('marketView:watchlist.presets.button')}
          </span>
        </button>
      </PopoverTrigger>

      <PopoverContent
        align="end"
        sideOffset={6}
        onCloseAutoFocus={handleCloseAutoFocus}
        collisionPadding={8}
        aria-label={t('marketView:watchlist.presets.title')}
        className="w-64 max-w-[calc(100vw-16px)] rounded-lg p-2.5 shadow-lg space-y-2"
        style={{
          backgroundColor: 'var(--color-bg-elevated)',
          borderColor: 'var(--color-border-muted)',
        }}
      >
          <div
            className="flex items-center justify-between pb-1.5 border-b"
            style={{ borderColor: 'var(--color-border-muted)' }}
          >
            <span className="text-xs font-medium" style={{ color: 'var(--color-text-primary)' }}>
              {t('marketView:watchlist.presets.title')}
            </span>
            {activeView && (
              <button
                type="button"
                disabled={busy}
                onClick={() => void onUpdateActiveView()}
                className="inline-flex items-center gap-1 text-[11px] hover:underline disabled:opacity-50"
                style={{ color: 'var(--color-accent-light)' }}
              >
                <RefreshCw className="h-3 w-3" />
                {t('marketView:watchlist.presets.updateCurrent')}
              </button>
            )}
          </div>

          <div className="flex flex-col gap-1 max-h-48 overflow-y-auto">
            {views.length === 0 ? (
              <p className="text-[11px] px-1.5 py-1" style={{ color: 'var(--color-text-tertiary)' }}>
                {t('marketView:watchlist.presets.empty')}
              </p>
            ) : (
              views.map((view) => {
                const isActive = view.view_id === activeViewId;
                return (
                  <div
                    key={view.view_id}
                    className="flex items-center justify-between gap-1 px-1.5 py-1 rounded text-xs hover:bg-(--color-bg-hover)"
                  >
                    <button
                      type="button"
                      data-testid={`watchlist-preset-item-${view.view_id}`}
                      onClick={() => {
                        pickedViewRef.current = true;
                        onSelectView(view);
                        setOpen(false);
                      }}
                      className="flex items-center gap-1.5 min-w-0 flex-1 text-left"
                      style={{ color: 'var(--color-text-primary)' }}
                    >
                      <span className="w-3.5 shrink-0 flex items-center justify-center">
                        {isActive && <Check className="h-3 w-3" style={{ color: 'var(--color-accent-light)' }} />}
                      </span>
                      <span className="truncate">{view.name}</span>
                    </button>
                    <button
                      type="button"
                      disabled={busy}
                      aria-label={t('marketView:watchlist.presets.deleteAria', { name: view.name })}
                      onClick={(e) => {
                        e.stopPropagation();
                        void onDeleteView(view);
                      }}
                      className="p-0.5 rounded opacity-60 hover:opacity-100 disabled:opacity-30 shrink-0"
                      style={{ color: 'var(--color-text-tertiary)' }}
                    >
                      <Trash2 className="h-3 w-3" />
                    </button>
                  </div>
                );
              })
            )}
          </div>

          <form
            onSubmit={handleSaveNew}
            className="pt-2 border-t flex items-center gap-1.5"
            style={{ borderColor: 'var(--color-border-muted)' }}
          >
            <input
              type="text"
              data-testid="watchlist-preset-name-input"
              value={draftName}
              onChange={(e) => setDraftName(e.target.value)}
              maxLength={80}
              placeholder={t('marketView:watchlist.presets.namePlaceholder')}
              className="flex-1 min-w-0 px-2 py-1 text-xs placeholder:text-xs rounded border focus:outline-none"
              style={{
                backgroundColor: 'var(--color-bg-input)',
                borderColor: 'var(--color-border-muted)',
                color: 'var(--color-text-primary)',
              }}
            />
            <button
              type="submit"
              data-testid="watchlist-preset-save-btn"
              disabled={busy || !draftName.trim()}
              className="inline-flex items-center gap-1 px-2 py-1 rounded text-xs font-medium disabled:opacity-50 shrink-0"
              style={{
                backgroundColor: 'var(--color-btn-primary-bg)',
                color: 'var(--color-btn-primary-text)',
              }}
            >
              <Plus className="h-3 w-3" />
              <span>{t('marketView:watchlist.presets.saveNew')}</span>
            </button>
          </form>
      </PopoverContent>
    </Popover>
  );
}
