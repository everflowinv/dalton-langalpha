import type { ChartView } from '@/pages/MarketView/types/chartView';

const MARKET_WATCH_SKILL = {
  type: 'skills',
  name: 'market-watch',
  instruction: 'Market watch mode is on for this message. If the central tickers are not yet registered, register them with watch_market.',
};

// DALTON-HOOK(skills-registry): deduplicate strictly against the active watchSkillName
// so a stale hidden `market-watch` entry in `present` never suppresses `dalton-market-watch`.
export function hostSendParts(
  watching: boolean,
  present: readonly Record<string, unknown>[],
  chartViews: ChartView[],
  watchSkillName: string = MARKET_WATCH_SKILL.name,
): { contexts: Record<string, unknown>[]; options: { chartViews?: ChartView[] } } {
  const watch =
    watching && !present.some((c) => c.type === 'skills' && c.name === watchSkillName);
  return {
    contexts: watch ? [{ ...MARKET_WATCH_SKILL, name: watchSkillName }] : [],
    options: chartViews.length > 0 ? { chartViews } : {},
  };
}
