import type { ReportProfileCatalog } from '../reportProfileCatalog';

/** A slice of the Everflow catalog (`GET /api/v1/dalton/report-profiles`). */
export const EVERFLOW_REPORT_PROFILE_CATALOG: ReportProfileCatalog = {
  profiles: [
    {
      profile: 'ai-app-weekly',
      skill: 'dalton-ai-app-weekly-monitor',
      label: { 'zh-CN': 'AI 应用周报', 'en-US': 'AI Apps Weekly' },
      radar: 'industry_weekly',
    },
    {
      profile: 'ai-finance-daily',
      skill: 'dalton-ai-finance-daily',
      label: { 'zh-CN': 'AI + 金融日报', 'en-US': 'AI + Finance Daily' },
      radar: null,
    },
    {
      profile: 'daily-filing-alert',
      skill: 'dalton-daily-filing-alert',
      label: { 'zh-CN': '每日公告提醒', 'en-US': 'Daily Filing Alert' },
      radar: null,
    },
    {
      profile: 'richard-coverage-weekly',
      skill: 'dalton-richard-coverage-weekly',
      label: { 'zh-CN': '重点覆盖周报', 'en-US': 'Core Coverage Weekly' },
      radar: 'owner_watchlist',
    },
    {
      profile: 'richard-earnings',
      skill: 'dalton-richard-earnings',
      label: { 'zh-CN': '财报日程周报', 'en-US': 'Earnings Calendar Weekly' },
      radar: 'owner_watchlist',
    },
  ],
  radar_skills: [
    { skill: 'dalton-ai-app-weekly-monitor', radar: 'industry_weekly' },
    { skill: 'dalton-bdc-analyst', radar: 'industry_weekly' },
    { skill: 'dalton-richard-coverage-weekly', radar: 'owner_watchlist' },
    { skill: 'dalton-richard-earnings', radar: 'owner_watchlist' },
  ],
};
