import type { AntigravitySeriesEntry } from '@/api/model';
import type { CustomModelEntry, ProviderModelsData } from '@/components/model/types';
import { getModelDisplayName } from '@/components/ui/chat-input.helpers';
import { customPairKey, type ModelMetadataEntry } from '@/hooks/useFilteredModels';
import { EFFORT_ORDER, effortLabelFor, resolveEffort } from '@/lib/modelTuning';

export const ANTIGRAVITY_PROVIDER = 'antigravity-oauth';

export interface AntigravitySeriesCatalog {
  series: readonly AntigravitySeriesEntry[];
  bySeriesId: Readonly<Record<string, AntigravitySeriesEntry>>;
  bySeriesPrefix: Readonly<Record<string, AntigravitySeriesEntry>>;
  byVariantKey: Readonly<Record<string, { series: AntigravitySeriesEntry; effort: string }>>;
}

export const EMPTY_ANTIGRAVITY_SERIES_CATALOG: AntigravitySeriesCatalog = {
  series: [],
  bySeriesId: {},
  bySeriesPrefix: {},
  byVariantKey: {},
};

export interface SavedAntigravityMatch {
  series: AntigravitySeriesEntry;
  effort: string;
  displayName: string;
  qualifiedDisplayName: string;
}

export interface SelectableAntigravitySeries {
  series: AntigravitySeriesEntry;
  seriesId: string;
  displayName: string;
  qualifiedDisplayName: string;
  efforts: string[];
  variants: Record<string, string>;
  defaultEffort: string;
  defaultVariantKey: string;
}

export interface InspectAntigravityOptions {
  seriesCatalog?: AntigravitySeriesCatalog | null;
  rawMetadata?: Record<string, { provider?: string } | undefined> | null;
  customModels?: readonly CustomModelEntry[] | null;
}

export function buildSeriesCatalog(
  seriesList?: readonly AntigravitySeriesEntry[] | null,
): AntigravitySeriesCatalog {
  if (!seriesList || seriesList.length === 0) {
    return EMPTY_ANTIGRAVITY_SERIES_CATALOG;
  }
  const bySeriesId: Record<string, AntigravitySeriesEntry> = {};
  const bySeriesPrefix: Record<string, AntigravitySeriesEntry> = {};
  const byVariantKey: Record<string, { series: AntigravitySeriesEntry; effort: string }> = {};
  for (const entry of seriesList) {
    bySeriesId[entry.series_id] = entry;
    bySeriesPrefix[entry.series_prefix] = entry;
    for (const [effort, variantKey] of Object.entries(entry.variants ?? {})) {
      byVariantKey[variantKey] = { series: entry, effort };
    }
  }
  return {
    series: seriesList,
    bySeriesId,
    bySeriesPrefix,
    byVariantKey,
  };
}

/**
 * Inspect a saved or displayed model key using the unfiltered `seriesCatalog`.
 *
 * Returns `null` when shadowed by a user custom model or when `rawMetadata`
 * indicates the key is not a built-in `antigravity-oauth` entry.
 */
export function inspectSavedAntigravityModel(
  modelKey: string | null | undefined,
  { seriesCatalog, rawMetadata, customModels }: InspectAntigravityOptions,
): SavedAntigravityMatch | null {
  if (!modelKey || !seriesCatalog?.byVariantKey) return null;
  if (customModels?.some((cm) => cm.name === modelKey)) return null;
  const hit = seriesCatalog.byVariantKey[modelKey];
  if (!hit) return null;
  if (rawMetadata?.[modelKey]?.provider !== ANTIGRAVITY_PROVIDER) return null;
  return {
    series: hit.series,
    effort: hit.effort,
    displayName: hit.series.display_name,
    qualifiedDisplayName: hit.series.qualified_display_name,
  };
}

export function sameAntigravitySeries(
  a: string | null | undefined,
  b: string | null | undefined,
  options: InspectAntigravityOptions,
): boolean {
  if (!a || !b) return false;
  const hitA = inspectSavedAntigravityModel(a, options);
  if (!hitA) return false;
  const hitB = inspectSavedAntigravityModel(b, options);
  return !!hitB && hitA.series.series_id === hitB.series.series_id;
}

export function buildSelectableAntigravitySeries(
  seriesCatalog: AntigravitySeriesCatalog | null | undefined,
  pool: Record<string, ProviderModelsData> | null | undefined,
  options?: {
    rawMetadata?: Record<string, ModelMetadataEntry> | null;
    customModels?: readonly CustomModelEntry[] | null;
    customPairs?: ReadonlySet<string> | null;
  },
): SelectableAntigravitySeries[] {
  if (!seriesCatalog || seriesCatalog.series.length === 0 || !pool) return [];
  const customNameSet = new Set(
    (options?.customModels ?? []).map((cm) => cm.name).filter((n): n is string => Boolean(n)),
  );
  const rawMetadata = options?.rawMetadata;
  const customPairs = options?.customPairs;

  const availableBuiltinKeys = new Set<string>();
  for (const [groupKey, groupData] of Object.entries(pool)) {
    for (const modelKey of groupData?.models ?? []) {
      if (customNameSet.has(modelKey)) continue;
      if (customPairs?.has(customPairKey(groupKey, modelKey))) continue;
      if (rawMetadata && rawMetadata[modelKey]?.provider !== ANTIGRAVITY_PROVIDER) continue;
      availableBuiltinKeys.add(modelKey);
    }
  }

  const out: SelectableAntigravitySeries[] = [];
  for (const series of seriesCatalog.series) {
    const rawEfforts = Object.keys(series.variants ?? {});
    const orderedEfforts = [
      ...EFFORT_ORDER.filter((lv) => rawEfforts.includes(lv)),
      ...rawEfforts.filter((lv) => !EFFORT_ORDER.includes(lv)),
    ];
    const availableEfforts = orderedEfforts.filter((lv) => {
      const variantKey = series.variants[lv];
      return !!variantKey && availableBuiltinKeys.has(variantKey);
    });
    if (availableEfforts.length === 0) continue;

    const availableVariants: Record<string, string> = {};
    for (const lv of availableEfforts) {
      availableVariants[lv] = series.variants[lv];
    }
    const defaultEffort =
      resolveEffort(series.default_effort, availableEfforts) ?? availableEfforts[0];
    const defaultVariantKey =
      availableVariants[defaultEffort] ?? availableVariants[availableEfforts[0]];

    out.push({
      series,
      seriesId: series.series_id,
      displayName: series.display_name,
      qualifiedDisplayName: series.qualified_display_name,
      efforts: availableEfforts,
      variants: availableVariants,
      defaultEffort,
      defaultVariantKey,
    });
  }
  return out;
}

export function indexSelectableSeries(
  list?: readonly SelectableAntigravitySeries[] | null,
): Readonly<Record<string, SelectableAntigravitySeries>> {
  const map: Record<string, SelectableAntigravitySeries> = {};
  for (const item of list ?? []) {
    map[item.seriesId] = item;
  }
  return map;
}

/**
 * Resolve the variant key for a fixed-low slot (e.g. Background model):
 * prefers the `'low'` tier when selectable, otherwise falls back to the
 * series' lowest available tier.
 */
export function resolveLowEffortVariantKey(
  series: SelectableAntigravitySeries | undefined,
): string | undefined {
  if (!series || series.efforts.length === 0) return undefined;
  return series.variants.low ?? series.variants[series.efforts[0]];
}

/**
 * Return the variant keys of `series` that are currently in `favorites` and
 * still resolve to this built-in series via `inspectSavedAntigravityModel`
 * (excluding any key shadowed by a same-name custom model or non-Antigravity
 * metadata entry).
 */
export function favoriteAntigravitySeriesVariants(
  series: AntigravitySeriesEntry,
  favorites: ReadonlySet<string> | readonly string[],
  options: InspectAntigravityOptions,
): string[] {
  const hasFav = Array.isArray(favorites)
    ? (k: string) => favorites.includes(k)
    : (k: string) => (favorites as ReadonlySet<string>).has(k);
  return Object.values(series.variants).filter((variantKey) => {
    if (!hasFav(variantKey)) return false;
    const match = inspectSavedAntigravityModel(variantKey, options);
    return match !== null && match.series.series_id === series.series_id;
  });
}

/**
 * Format an unshadowed built-in Antigravity variant as `"Series"` or
 * `"Series · Effort"`; returns `null` when the key is not an unshadowed
 * built-in Antigravity variant.
 */
export function formatAntigravityVariantLabel(
  modelKey: string | null | undefined,
  options: InspectAntigravityOptions & {
    t?: (key: string) => string;
    includeEffort?: boolean;
  },
): string | null {
  const hit = inspectSavedAntigravityModel(modelKey, options);
  if (!hit) return null;
  if (!options.includeEffort) return hit.displayName;
  const effortText =
    (options.t ? effortLabelFor(options.t, hit.effort) : null) ??
    (hit.effort ? hit.effort.charAt(0).toUpperCase() + hit.effort.slice(1) : '');
  return effortText ? `${hit.displayName} · ${effortText}` : hit.displayName;
}

export interface SelectorModelDisplayOptions extends InspectAntigravityOptions {
  metadata?: Record<string, ModelMetadataEntry> | null;
  /** Optional server-provided fallback display name (e.g. hidden/retired models absent from frontend catalog). */
  fallbackDisplayName?: string | null;
}

export interface SelectorModelDisplay {
  /** Full human-readable model name, identical to the composer model selector. */
  name: string;
  /** Reasoning effort encoded in an Antigravity variant key, if applicable. */
  seriesEffort: string | null;
  /** Whether the model resolved to a known catalog/series name or explicit fallbackDisplayName. */
  hasCatalogName: boolean;
}

/**
 * Single source of truth for resolving a model's display name (and Antigravity
 * variant effort) across the composer model selector and subagent rows.
 *
 * Resolution order:
 * 1. Built-in Antigravity series (`inspectSavedAntigravityModel`), returning the
 *    series display name and variant effort.
 * 2. Authored catalog `metadata[modelKey].display_name`.
 * 3. Non-Antigravity catalog entry present in `metadata`, formatted via
 *    `getModelDisplayName` (matches composer selector for entries like Muse
 *    that omit an explicit `display_name`).
 * 4. Server-provided `fallbackDisplayName` (covers hidden/retired models absent
 *    from `GET /api/v1/models` and Antigravity variants before `antigravity_series` loads).
 * 5. Otherwise fall back to `getModelDisplayName` (matches the composer model
 *    selector for retired historical records that carry only model ID + provider).
 */
export function resolveSelectorModelDisplay(
  modelKey: string | null | undefined,
  options: SelectorModelDisplayOptions,
): SelectorModelDisplay {
  const { metadata, fallbackDisplayName } = options;
  if (!modelKey) {
    return { name: '', seriesEffort: null, hasCatalogName: false };
  }
  const seriesMatch = inspectSavedAntigravityModel(modelKey, {
    seriesCatalog: options.seriesCatalog,
    rawMetadata: options.rawMetadata ?? metadata,
    customModels: options.customModels,
  });
  if (seriesMatch) {
    return {
      name: seriesMatch.displayName,
      seriesEffort: seriesMatch.effort,
      hasCatalogName: true,
    };
  }
  const authored = metadata?.[modelKey]?.display_name;
  if (authored) {
    return { name: authored, seriesEffort: null, hasCatalogName: Boolean(authored.trim()) };
  }
  const derived = getModelDisplayName(modelKey, metadata ?? undefined);
  const inCatalog = !!metadata && Object.hasOwn(metadata, modelKey);
  if (inCatalog && metadata[modelKey]?.provider !== ANTIGRAVITY_PROVIDER) {
    return { name: derived, seriesEffort: null, hasCatalogName: Boolean(derived.trim()) };
  }
  const fallback = fallbackDisplayName?.trim();
  if (fallback) {
    return { name: fallback, seriesEffort: null, hasCatalogName: true };
  }
  return { name: derived, seriesEffort: null, hasCatalogName: Boolean(derived.trim()) };
}
