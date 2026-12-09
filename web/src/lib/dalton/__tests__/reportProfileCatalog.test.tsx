import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import i18n from '@/i18n';
import { formatReportProfileLabel } from '@/components/dalton/AutomationNotifySection';
import { isIndustryWeeklyAutomation, isOwnerWatchlistCompanyTask } from '../industryReportRadar';
import { getReportProfileCatalog, resetReportProfileCatalog } from '../reportProfileCatalog';
import { useReportProfileCatalog } from '../useReportProfileCatalog';
import { selectableReportProfileIds } from '../reportProfileUtils';
import { EVERFLOW_REPORT_PROFILE_CATALOG } from './reportProfileCatalogFixture';

const h = vi.hoisted(() => ({ get: vi.fn(), dalton: true }));

vi.mock('@/config/brand', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/config/brand')>();
  return {
    ...actual,
    get isDaltonBuild() {
      return h.dalton;
    },
  };
});

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>();
  return { ...actual, api: { ...actual.api, get: (...args: unknown[]) => h.get(...args) } };
});

beforeEach(async () => {
  resetReportProfileCatalog();
  h.get.mockReset();
  h.dalton = true;
  await i18n.changeLanguage('zh-CN');
});

afterEach(() => {
  resetReportProfileCatalog();
});

describe('report profile catalog', () => {
  it('loads once and feeds the picker, labels and Radar helpers', async () => {
    h.get.mockResolvedValue({ data: EVERFLOW_REPORT_PROFILE_CATALOG });
    const first = renderHook(() => useReportProfileCatalog());
    const second = renderHook(() => useReportProfileCatalog());
    await waitFor(() => expect(first.result.current.profiles).toHaveLength(5));
    expect(second.result.current).toBe(first.result.current);
    expect(h.get).toHaveBeenCalledTimes(1);
    expect(h.get).toHaveBeenCalledWith('/api/v1/dalton/report-profiles');

    const catalog = getReportProfileCatalog();
    expect(selectableReportProfileIds(catalog)).toEqual([
      'general-card-report',
      'ai-app-weekly',
      'ai-finance-daily',
      'daily-filing-alert',
      'richard-coverage-weekly',
      'richard-earnings',
    ]);
    expect(formatReportProfileLabel('ai-finance-daily')).toBe('AI + 金融日报');
    expect(formatReportProfileLabel('general-card-report')).toBe('通用卡片报告');
    await act(async () => {
      await i18n.changeLanguage('en-US');
    });
    expect(formatReportProfileLabel('ai-finance-daily')).toBe('AI + Finance Daily');

    expect(
      isIndustryWeeklyAutomation({ name: 'x', instruction: '按 dalton-bdc-analyst 执行', metadata: {} }),
    ).toBe(true);
    expect(
      isIndustryWeeklyAutomation({
        name: 'x',
        instruction: 'run',
        metadata: { report_profile: { profile: 'ai-finance-daily' } },
      }),
    ).toBe(false);
    expect(
      isOwnerWatchlistCompanyTask({
        scope: 'company',
        name: 'x',
        instruction: 'run',
        metadata: { report_profile: { profile: 'richard-earnings' } },
      }),
    ).toBe(true);
  });

  it('keeps only the static profiles when the request fails, and tries again on a later mount', async () => {
    h.get.mockRejectedValueOnce(new Error('Network Error'));
    const failed = renderHook(() => useReportProfileCatalog());
    await waitFor(() => expect(h.get).toHaveBeenCalledTimes(1));
    expect(failed.result.current.profiles).toEqual([]);
    expect(selectableReportProfileIds(failed.result.current)).toEqual(['general-card-report']);
    expect(formatReportProfileLabel('ai-finance-daily')).toBe('ai-finance-daily');
    expect(
      isIndustryWeeklyAutomation({
        name: 'x',
        instruction: 'run',
        metadata: { report_profile: { profile: 'ai-app-weekly' } },
      }),
    ).toBe(false);
    failed.unmount();

    h.get.mockResolvedValue({ data: EVERFLOW_REPORT_PROFILE_CATALOG });
    const retried = renderHook(() => useReportProfileCatalog());
    await waitFor(() => expect(retried.result.current.profiles).toHaveLength(5));
    expect(h.get).toHaveBeenCalledTimes(2);
  });

  it('requests nothing in an upstream build and keeps the static profiles', async () => {
    h.dalton = false;
    h.get.mockResolvedValue({ data: EVERFLOW_REPORT_PROFILE_CATALOG });
    const { result } = renderHook(() => useReportProfileCatalog());
    await act(async () => {
      await Promise.resolve();
    });
    expect(h.get).not.toHaveBeenCalled();
    expect(selectableReportProfileIds(result.current)).toEqual(['general-card-report']);
  });
});
