/**
 * Helpers for extracting screened highlight tickers from vertical industry weekly
 * reports so users can add them to their personal Radar tier in one click
 * (reusing `/api/v1/dalton/watchlist/preview` & `/mutate`).
 */

import type { Automation } from '@/types/automation';
import { displaySpelling } from '@/lib/bars/exchanges';
import type { ManageTask } from '@/pages/Automations/utils/taskKind';

export const OWNER_WATCHLIST_PROFILES: ReadonlySet<string> = new Set([
  'richard-coverage-weekly',
  'richard-earnings',
]);

export const OWNER_WATCHLIST_SKILLS: readonly string[] = [
  'dalton-richard-coverage-weekly',
  'dalton-richard-earnings',
];

export const INDUSTRY_WEEKLY_PROFILES: ReadonlySet<string> = new Set([
  'ai-app-weekly',
  'tob-industry-weekly',
  'china-consumer-weekly',
  'global-consumer-weekly',
  'mark-weekly-newenergy',
  'humanoid-robot-weekly',
  'us-weekly-movers',
]);

export const INDUSTRY_WEEKLY_SKILLS: readonly string[] = [
  'dalton-ai-app-weekly-monitor',
  'dalton-tob-industry-weekly',
  'dalton-china-consumer-weekly',
  'dalton-global-consumer-weekly',
  'dalton-mark-weekly-newenergy',
  'dalton-bdc-analyst',
  'dalton-humanoid-robot-weekly',
  'dalton-us-weekly-movers',
];

const NON_TICKER_ACRONYMS: ReadonlySet<string> = new Set([
  'AI', 'ARR', 'ACV', 'ADR', 'AMC', 'API', 'ARPU', 'B2B', 'B2C', 'BDC', 'BMO', 'BPS',
  'CEO', 'CFO', 'CN', 'CNY', 'CPU', 'CRPO', 'CTO', 'DAU', 'DST', 'EBIT', 'EBITDA',
  'EPS', 'ET', 'ETF', 'EV', 'FCF', 'FQ', 'FY', 'GAAP', 'GMV', 'GPU', 'HK', 'HKD',
  'HKEX', 'IDC', 'IPO', 'IR', 'KPI', 'LLM', 'LTM', 'MAU', 'MTD', 'NAV', 'NII', 'NM',
  'NTM', 'OTC', 'PE', 'PIK', 'PM', 'PR', 'Q1', 'Q2', 'Q3', 'Q4', 'QOQ', 'RMB', 'ROI',
  'RSI', 'SAAS', 'SAM', 'SEC', 'TAM', 'TMT', 'US', 'USD', 'UTC', 'WTD', 'YOY', 'YTD',
]);

function extractReportProfileName(metadata: Record<string, unknown> | null | undefined): string {
  if (!metadata || typeof metadata !== 'object') return '';
  const rp = metadata.report_profile;
  if (typeof rp === 'string') return rp.trim().toLowerCase();
  if (rp && typeof rp === 'object' && 'profile' in rp) {
    return String((rp as { profile?: unknown }).profile ?? '').trim().toLowerCase();
  }
  return '';
}

/** Return true only for Richard's two company automations that read an owner's personal watchlist.
 *  Matches strictly by `metadata.report_profile` or skill name in `instruction` (never by task `name`).
 */
export function isOwnerWatchlistCompanyTask(
  automation:
    | (Pick<Automation, 'name' | 'instruction' | 'metadata'> & { scope?: string | null })
    | ManageTask
    | null
    | undefined,
): boolean {
  if (!automation) return false;
  const scope = 'scope' in automation ? automation.scope : undefined;
  if (scope !== 'company') return false;
  const meta = 'metadata' in automation ? automation.metadata : undefined;
  const profile = extractReportProfileName(meta);
  if (profile && OWNER_WATCHLIST_PROFILES.has(profile)) return true;
  const instruction = 'instruction' in automation ? String(automation.instruction ?? '').toLowerCase() : '';
  return OWNER_WATCHLIST_SKILLS.some((skill) => instruction.includes(skill));
}

/** Return true when `automation` belongs to a vertical industry weekly report skill. */
export function isIndustryWeeklyAutomation(
  automation: Pick<Automation, 'name' | 'instruction' | 'metadata'> | null | undefined,
): boolean {
  if (!automation) return false;
  const profile = extractReportProfileName(automation.metadata);
  if (profile && INDUSTRY_WEEKLY_PROFILES.has(profile)) return true;
  const hay = `${automation.name ?? ''} ${automation.instruction ?? ''}`.toLowerCase();
  return INDUSTRY_WEEKLY_SKILLS.some((skill) => hay.includes(skill));
}

/** Normalize an extracted ticker using the app's canonical exchange/class-share spelling. */
export function normalizeIndustryRadarTicker(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return '';
  return displaySpelling(trimmed);
}

/**
 * Extract unique highlighted stock tickers from an industry weekly report excerpt,
 * normalized via `displaySpelling` (e.g. `BRK.B` -> `BRK-B`, `700.HK` -> `0700.HK`, `601100.SS` -> `601100.SH`).
 *
 * Recognizes:
 * - HK / CN exchange-suffixed codes (`0700.HK`, `3690.HK`, `601100.SH`, `601100.SS`, `300413.SZ`)
 * - Cashtags (`$NVDA`, `$PLTR`, `$BRK.B`)
 * - Parenthesized / bracketed US/ADR symbols (`(NVDA)`, `（PLTR）`, `[APP]`, `(BRK-B)`)
 */
export function extractIndustryReportTickers(
  text: string | null | undefined,
  maxTickers = 12,
): string[] {
  if (!text || !text.trim()) return [];
  const out: string[] = [];
  const seen = new Set<string>();

  const push = (raw: string) => {
    const cleaned = normalizeIndustryRadarTicker(raw);
    if (!cleaned || seen.has(cleaned)) return;
    if (NON_TICKER_ACRONYMS.has(cleaned)) return;
    seen.add(cleaned);
    out.push(cleaned);
  };

  // 1. Exchange-suffixed HK/CN tickers
  const hkCnRe = /\b(\d{3,5}\.HK|\d{6}\.(?:SS|SZ|SH))\b/gi;
  for (const m of text.matchAll(hkCnRe)) {
    if (m[1]) push(m[1]);
    if (out.length >= maxTickers) return out;
  }

  // 2. Cashtags: $NVDA, $BRK.B
  const cashRe = /\$([A-Z]{1,5}(?:[.-][A-Z])?)\b/g;
  for (const m of text.matchAll(cashRe)) {
    if (m[1]) push(m[1]);
    if (out.length >= maxTickers) return out;
  }

  // 3. Parenthesized or bracketed US/ADR tickers: (NVDA), （PLTR）, [APP]
  const parenRe = /[([（【]\s*([A-Z]{2,5}(?:[.-][A-Z])?)\s*[)\]）】]/g;
  for (const m of text.matchAll(parenRe)) {
    if (m[1]) push(m[1]);
    if (out.length >= maxTickers) return out;
  }

  return out;
}
