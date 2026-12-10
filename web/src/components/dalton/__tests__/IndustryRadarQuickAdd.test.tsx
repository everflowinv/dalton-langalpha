import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import {
  extractIndustryReportTickers,
  isIndustryWeeklyAutomation,
  isOwnerWatchlistCompanyTask,
} from '@/lib/dalton/industryReportRadar';
import { IndustryRadarQuickAdd } from '../IndustryRadarQuickAdd';
import {
  automationToFormState,
  formStateToUpdatePayload,
  isFormChanged,
} from '@/pages/Automations/utils/form';
import type { Automation } from '@/types/automation';
import { resetReportProfileCatalog, setReportProfileCatalog } from '@/lib/dalton/reportProfileCatalog';
import { EVERFLOW_REPORT_PROFILE_CATALOG } from '@/lib/dalton/__tests__/reportProfileCatalogFixture';

const mocks = vi.hoisted(() => ({
  previewMock: vi.fn(),
  mutateMock: vi.fn(),
  toastMock: vi.fn(),
}));

vi.mock('@/lib/dalton/watchlist', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/dalton/watchlist')>();
  return {
    ...actual,
    previewWatchlistMutation: (...args: unknown[]) => mocks.previewMock(...args),
    mutateWatchlist: (...args: unknown[]) => mocks.mutateMock(...args),
  };
});

vi.mock('@/components/ui/use-toast', () => ({
  toast: (...args: unknown[]) => mocks.toastMock(...args),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (_key: string, opts?: { defaultValue?: string } | string) =>
      typeof opts === 'string' ? opts : opts?.defaultValue ?? _key,
  }),
}));

function renderWithClient(ui: React.ReactElement) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

beforeEach(() => {
  setReportProfileCatalog(EVERFLOW_REPORT_PROFILE_CATALOG);
});

describe('industryReportRadar helpers', () => {
  it('detects vertical industry weekly automations by report_profile or skill name', () => {
    expect(
      isIndustryWeeklyAutomation({
        name: 'AI 应用周报',
        instruction: 'run weekly',
        metadata: { report_profile: { profile: 'ai-app-weekly' } },
      }),
    ).toBe(true);
    expect(
      isIndustryWeeklyAutomation({
        name: 'BDC 跟踪',
        instruction: '按 dalton-bdc-analyst 执行',
        metadata: {},
      }),
    ).toBe(true);
    expect(
      isIndustryWeeklyAutomation({
        name: '覆盖池公告日报',
        instruction: '按 dalton-daily-filing-alert 执行',
        metadata: { report_profile: { profile: 'daily-filing-alert' } },
      }),
    ).toBe(false);
  });

  it('narrows owner-watchlist company task detection strictly to Richard tasks', () => {
    expect(
      isOwnerWatchlistCompanyTask({
        scope: 'company',
        name: 'Richard 覆盖周报',
        instruction: 'run weekly',
        metadata: { report_profile: { profile: 'richard-coverage-weekly' } },
      }),
    ).toBe(true);
    expect(
      isOwnerWatchlistCompanyTask({
        scope: 'company',
        name: 'Richard 财报扫描',
        instruction: 'run dalton-richard-earnings',
        metadata: {},
      }),
    ).toBe(true);
    // Unrelated company task with metadata.watchlist_owner_user_id must NOT match
    expect(
      isOwnerWatchlistCompanyTask({
        scope: 'company',
        name: '覆盖池公告日报',
        instruction: 'run dalton-daily-filing-alert',
        metadata: {
          report_profile: { profile: 'daily-filing-alert' },
          watchlist_owner_user_id: 'user-1',
        },
      }),
    ).toBe(false);
    // Task display name alone (without report_profile or skill in instruction) must NOT match
    expect(
      isOwnerWatchlistCompanyTask({
        scope: 'company',
        name: 'dalton-richard-earnings 备注测试',
        instruction: 'run some-other-skill',
        metadata: { report_profile: { profile: 'daily-filing-alert' } },
      }),
    ).toBe(false);
  });

  it('extracts and normalizes US/HK/CN/class-share tickers (BRK.B -> BRK-B, 700.HK -> 0700.HK, .SS -> .SH)', () => {
    const excerpt =
      '本周 AI (AI) ARR (ARR) 重点关注 AppLovin (APP)、Palantir ($PLTR)、腾讯 (700.HK) 与恒立液压 601100.SS，以及 (BRK.B)。';
    expect(extractIndustryReportTickers(excerpt)).toEqual([
      '0700.HK',
      '601100.SH',
      'PLTR',
      'APP',
      'BRK-B',
    ]);
  });
});

describe('IndustryRadarQuickAdd', () => {
  beforeEach(() => {
    mocks.previewMock.mockReset();
    mocks.mutateMock.mockReset();
    mocks.toastMock.mockReset();
  });

  it('reports the confirmed count, and 0 when the preview fails', async () => {
    const onVerified = vi.fn();
    mocks.previewMock.mockResolvedValueOnce({
      ok: true,
      requires_confirmation: false,
      snapshot_id: null,
      target_tickers: ['PLTR'],
      not_found: ['FAKE'],
    });
    const first = renderWithClient(<IndustryRadarQuickAdd tickers={['PLTR', 'FAKE']} onVerified={onVerified} />);
    await waitFor(() => expect(onVerified).toHaveBeenCalledWith(1));
    first.unmount();

    mocks.previewMock.mockRejectedValueOnce(new Error('Request failed with status code 404'));
    const { container } = renderWithClient(<IndustryRadarQuickAdd tickers={['PLTR']} onVerified={onVerified} />);
    await waitFor(() => expect(onVerified).toHaveBeenLastCalledWith(0));
    expect(container.innerHTML).toBe('');
  });

  it('renders buttons only for preview-confirmed tickers and uses added_tickers/not_found outcome', async () => {
    // Initial verification preview confirms PLTR and BRK-B, rejects FAKE
    mocks.previewMock.mockResolvedValueOnce({
      ok: true,
      requires_confirmation: false,
      snapshot_id: null,
      target_tickers: ['PLTR', 'BRK-B'],
      not_found: ['FAKE'],
    });
    // Click preview for batch add
    mocks.previewMock.mockResolvedValueOnce({
      ok: true,
      requires_confirmation: false,
      snapshot_id: null,
      target_tickers: ['PLTR', 'BRK-B'],
      not_found: [],
    });
    // Server adds only PLTR and reports BRK-B as not_found
    mocks.mutateMock.mockResolvedValueOnce({
      ok: true,
      added_tickers: ['PLTR'],
      not_found: ['BRK-B'],
    });

    renderWithClient(<IndustryRadarQuickAdd tickers={['PLTR', 'BRK.B', 'FAKE']} />);

    await waitFor(() => expect(screen.getByRole('button', { name: /PLTR/i })).toBeTruthy());
    expect(screen.getByRole('button', { name: /BRK-B/i })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /FAKE/i })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: /全部加入雷达/i }));

    await waitFor(() => expect(mocks.mutateMock).toHaveBeenCalledTimes(1));
    // Only PLTR is marked disabled/added; BRK-B remains clickable because server returned it in not_found
    expect((screen.getByRole('button', { name: /PLTR/i }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('button', { name: /BRK-B/i }) as HTMLButtonElement).disabled).toBe(false);
    expect(mocks.toastMock).toHaveBeenCalledWith(
      expect.objectContaining({
        description: expect.stringContaining('未找到：BRK-B'),
      }),
    );
  });

  it('shows inline confirmation when batch add requires confirmation and submits snapshot_id', async () => {
    const sixTickers = ['PLTR', 'APP', 'NET', 'DDOG', 'SNOW', '0700.HK'];
    // Initial verification preview
    mocks.previewMock.mockResolvedValueOnce({
      ok: true,
      requires_confirmation: true,
      snapshot_id: 'snap-init',
      target_tickers: sixTickers,
      not_found: [],
    });
    // Click preview
    mocks.previewMock.mockResolvedValueOnce({
      ok: true,
      requires_confirmation: true,
      snapshot_id: 'snap-radar-batch-6',
      target_tickers: sixTickers,
      not_found: [],
      expected_roster_hash: 'hash-1',
      expected_policy_versions: { radar: 2 },
      card_description: '将新增 6 只股票到雷达档',
    });
    mocks.mutateMock.mockResolvedValueOnce({ ok: true, added_tickers: sixTickers, not_found: [] });

    renderWithClient(<IndustryRadarQuickAdd tickers={sixTickers} />);

    await waitFor(() => expect(screen.getByRole('button', { name: /全部加入雷达/i })).toBeTruthy());
    fireEvent.click(screen.getByRole('button', { name: /全部加入雷达/i }));
    await waitFor(() => expect(screen.getByTestId('industry-radar-confirm')).toBeTruthy());
    expect(mocks.mutateMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: /确认加入雷达/i }));
    await waitFor(() => expect(mocks.mutateMock).toHaveBeenCalledTimes(1));
    expect(mocks.mutateMock).toHaveBeenCalledWith({
      action: 'add',
      snapshot_id: 'snap-radar-batch-6',
    });
  });
});

describe('company automation watchlist_owner_user_id form handling', () => {
  it('backfills, detects dirty state, and serializes metadata.watchlist_owner_user_id only on Richard company tasks', () => {
    const richardAuto = {
      automation_id: 'auto-1',
      user_id: 'system:dalton-company',
      scope: 'company',
      name: 'Richard 覆盖周报',
      description: '',
      trigger_type: 'cron',
      cron_expression: '0 9 * * 0',
      timezone: 'Asia/Shanghai',
      instruction: 'run weekly',
      workspace_id: 'ws-1',
      thread_strategy: 'new',
      max_failures: 3,
      status: 'active',
      delivery_config: { methods: [] },
      metadata: { report_profile: { profile: 'richard-coverage-weekly' } },
    } as unknown as Automation;

    const initial = automationToFormState(richardAuto, 'Asia/Shanghai');
    expect(initial.watchlist_owner_user_id).toBeUndefined();

    const edited = { ...initial, watchlist_owner_user_id: 'user-internal-1' };
    expect(isFormChanged(initial, edited)).toBe(true);

    const payload = formStateToUpdatePayload(edited, initial, richardAuto, 'ws-1');
    expect(payload.metadata).toEqual({
      report_profile: { profile: 'richard-coverage-weekly' },
      watchlist_owner_user_id: 'user-internal-1',
    });

    const unrelatedCompanyAuto = {
      ...richardAuto,
      name: '覆盖池公告日报',
      instruction: 'run dalton-daily-filing-alert',
      metadata: { report_profile: { profile: 'daily-filing-alert' } },
    } as unknown as Automation;
    const unrelatedInitial = automationToFormState(unrelatedCompanyAuto, 'Asia/Shanghai');
    expect(unrelatedInitial.watchlist_owner_user_id).toBeUndefined();
  });

  it('keeps the saved owner in the form state before the catalog arrives', () => {
    resetReportProfileCatalog();
    const saved = {
      automation_id: 'auto-2',
      user_id: 'system:dalton-company',
      scope: 'company',
      name: 'weekly',
      description: '',
      trigger_type: 'cron',
      cron_expression: '0 9 * * 0',
      timezone: 'Asia/Shanghai',
      instruction: 'run weekly',
      workspace_id: 'ws-1',
      thread_strategy: 'new',
      max_failures: 3,
      status: 'active',
      delivery_config: { methods: [] },
      metadata: { report_profile: { profile: 'richard-earnings' }, watchlist_owner_user_id: ' user-9 ' },
    } as unknown as Automation;

    expect(isOwnerWatchlistCompanyTask(saved)).toBe(false);
    const initial = automationToFormState(saved, 'Asia/Shanghai');
    expect(initial.watchlist_owner_user_id).toBe('user-9');
    expect(isFormChanged(initial, { ...initial })).toBe(false);
    expect(formStateToUpdatePayload({ ...initial }, initial, saved, 'ws-1').metadata).toBeUndefined();
  });
});
