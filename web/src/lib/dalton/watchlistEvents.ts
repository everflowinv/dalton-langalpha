/**
 * Pure, browser-free watchlist chat tool-result types and parser.
 *
 * Kept separate from `@/lib/dalton/watchlist` (which imports React, React Query,
 * and `@/api/client` → `supabase`) so stream event processors and Node-environment
 * unit tests can parse watchlist tool results without loading browser globals.
 */

export type WatchlistTier = 'core' | 'watch' | 'radar';

export type WatchlistCustomColumnFormat =
  | 'number'
  | 'percent'
  | 'ratio'
  | 'multiple'
  | 'currency';

export interface WatchlistCustomColumn {
  column_id: string;
  user_id?: string;
  slug: string;
  label: string;
  description?: string | null;
  format_type: WatchlistCustomColumnFormat | string;
  decimals: number;
  formula_spec?: Record<string, unknown>;
  spec_hash?: string;
  is_pure_market_spec?: boolean;
  created_at?: string | null;
  updated_at?: string | null;
}

export type WatchlistCustomColumnKey = `custom:${string}`;

export const CUSTOM_COLUMN_PREFIX = 'custom:';

const CUSTOM_SLUG_RE = /^[a-z][a-z0-9_]{0,63}$/;

export function isCustomColumnKey(key: string): key is WatchlistCustomColumnKey {
  if (!key.startsWith(CUSTOM_COLUMN_PREFIX)) return false;
  return CUSTOM_SLUG_RE.test(key.slice(CUSTOM_COLUMN_PREFIX.length));
}

export function customColumnSlug(key: string): string | null {
  return isCustomColumnKey(key) ? key.slice(CUSTOM_COLUMN_PREFIX.length) : null;
}

export function customColumnKey(slug: string): WatchlistCustomColumnKey {
  return `${CUSTOM_COLUMN_PREFIX}${slug}`;
}

export interface WatchlistTableStateDirective {
  sort?: { column: string; direction: 'asc' | 'desc' } | null;
  show_columns?: string[] | null;
  hide_columns?: string[] | null;
  tier_filter?: WatchlistTier | 'all' | null;
  reset?: boolean;
}

export interface WatchlistTableStateEvent {
  type: 'watchlist_table_state';
  version?: number;
  table_state: WatchlistTableStateDirective;
  summary?: string;
}

export interface WatchlistCustomColumnCreatedEvent {
  type: 'watchlist_custom_column_created';
  column: WatchlistCustomColumn;
  column_key: WatchlistCustomColumnKey;
  message?: string;
}

export type WatchlistChatToolEvent =
  | WatchlistTableStateEvent
  | WatchlistCustomColumnCreatedEvent;

export function parseWatchlistToolResultEvent(content: unknown): WatchlistChatToolEvent | null {
  let parsed: Record<string, unknown> | null = null;
  if (typeof content === 'string') {
    const trimmed = content.trim();
    if (!trimmed.startsWith('{')) return null;
    try {
      const obj = JSON.parse(trimmed);
      if (obj && typeof obj === 'object' && !Array.isArray(obj)) {
        parsed = obj as Record<string, unknown>;
      }
    } catch {
      return null;
    }
  } else if (content && typeof content === 'object' && !Array.isArray(content)) {
    parsed = content as Record<string, unknown>;
  }
  if (!parsed || parsed.ok !== true) return null;

  if (
    parsed.type === 'watchlist_table_state' &&
    parsed.table_state &&
    typeof parsed.table_state === 'object' &&
    !Array.isArray(parsed.table_state)
  ) {
    return {
      type: 'watchlist_table_state',
      version: typeof parsed.version === 'number' ? parsed.version : 1,
      table_state: parsed.table_state as WatchlistTableStateDirective,
      summary: typeof parsed.summary === 'string' ? parsed.summary : undefined,
    };
  }

  if (
    typeof parsed.column_key === 'string' &&
    isCustomColumnKey(parsed.column_key) &&
    parsed.column &&
    typeof parsed.column === 'object' &&
    !Array.isArray(parsed.column) &&
    typeof (parsed.column as Record<string, unknown>).slug === 'string'
  ) {
    return {
      type: 'watchlist_custom_column_created',
      column: parsed.column as WatchlistCustomColumn,
      column_key: parsed.column_key,
      message: typeof parsed.message === 'string' ? parsed.message : undefined,
    };
  }

  return null;
}
