import { afterEach, describe, expect, it, vi } from 'vitest';
import { screen, within } from '@testing-library/react';
import i18n from '@/i18n';
import { renderWithProviders } from '@/test/utils';
import type {
  Automation,
  AutomationExecution,
  AutomationRun,
  ExecutionDeliverySummary,
  ScriptAutomationRead,
  ScriptAutomationRunRead,
} from '@/types/automation';
import {
  COMPLETED_DATA_INCOMPLETE_UI,
  isCompletedWithDataGaps,
  type ExecutionDataGap,
} from '@/lib/dalton/executionDataGaps';
import * as api from '@/pages/Automations/utils/api';
import { automationGroup, describeRun, needsAttention } from '@/pages/Automations/utils/status';
import { scriptNeedsAttention, taskGroup } from '@/pages/Automations/utils/taskKind';
import Automations from '@/pages/Automations/Automations';
import ScriptInspector from '@/pages/Automations/components/ScriptInspector';

const prefMocks = vi.hoisted(() => ({
  preferences: {
    model_preference: {} as Record<string, unknown>,
    other_preference: {} as Record<string, unknown>,
  },
  mutateAsync: vi.fn(),
}));

vi.mock('@/hooks/usePreferences', () => ({
  usePreferences: () => ({
    preferences: prefMocks.preferences,
    isLoading: false,
    isLoaded: true,
  }),
}));

vi.mock('@/hooks/useUpdatePreferences', () => ({
  PREFERENCE_MUTATION_KEY: ['user-preferences'],
  useUpdatePreferences: () => ({
    mutate: vi.fn(),
    mutateAsync: prefMocks.mutateAsync,
  }),
}));

vi.mock('@/hooks/useHomeTimezone', () => ({ useHomeTimezone: () => 'Asia/Shanghai' }));
vi.mock('@/hooks/useWorkspaces', () => ({
  useWorkspaces: () => ({ data: { workspaces: [{ workspace_id: 'ws-1', name: 'Research' }] } }),
}));

vi.mock('@/contexts/AuthContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/contexts/AuthContext')>();
  return { ...actual, useAuth: () => ({ userId: 'user-1', isLoggedIn: true, isInitialized: true }) };
});

vi.mock('@/pages/Automations/utils/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/pages/Automations/utils/api')>();
  const { personalReadMocks } = await import('@/pages/Automations/__tests__/readBridge');
  const listAutomations = vi.fn(async (_params: { limit?: number; offset?: number }) => ({
    data: { automations: new Array<Automation>(), total: 0 },
  }));
  return {
    ...actual,
    listAutomations,
    listExecutions: vi.fn(),
    listRecentRuns: vi.fn(),
    getDeliveryOptions: vi.fn(),
    ...personalReadMocks(listAutomations),
    listAutomationExecutionReads: vi.fn(),
    listAutomationHistory: vi.fn(),
  };
});

afterEach(async () => {
  vi.clearAllMocks();
  localStorage.clear();
  await i18n.changeLanguage('en-US');
});

const SAMPLE_GAPS: ExecutionDataGap[] = [
  { source: 'kr-leverage', item: '韩国信用余额', reason: '接口超时' },
  { item: '港股南向资金', reason: '未返回当日数据' },
];

function makeExecution(
  id: string,
  day: number,
  overrides: Partial<AutomationExecution> = {},
): AutomationExecution {
  const at = `2026-11-${day}T13:10:00Z`;
  return {
    automation_execution_id: id,
    automation_id: 'auto-weekly',
    status: 'completed',
    conversation_thread_id: null,
    scheduled_at: at,
    started_at: at,
    completed_at: `2026-11-${day}T13:13:00Z`,
    error_message: null,
    skip_reason: null,
    failure_reason: null,
    delivery_result: null,
    delivery_summary: null,
    data_gaps: null,
    created_at: at,
    excerpt: `Excerpt ${id}`,
    dismissed_at: null,
    ...overrides,
  };
}

const DELIVERY_FAILED: ExecutionDeliverySummary = {
  status: 'failed',
  total_targets: 1,
  sent_count: 0,
  failed_count: 1,
  retrying_count: 0,
  failure_code: 'target_failed',
  failure_reason: '目标通道投递失败',
};

const DELIVERY_PARTIAL_FAILED: ExecutionDeliverySummary = {
  status: 'partial_failed',
  total_targets: 2,
  sent_count: 1,
  failed_count: 1,
  retrying_count: 0,
  failure_code: 'target_failed',
  failure_reason: '目标通道投递失败',
};

const DELIVERY_RETRYING: ExecutionDeliverySummary = {
  status: 'retrying',
  total_targets: 1,
  sent_count: 0,
  failed_count: 0,
  retrying_count: 1,
  failure_code: null,
  failure_reason: null,
};

function makeAutomation(
  id: string,
  name: string,
  lastExecution: AutomationExecution | null,
): Automation {
  return {
    automation_id: id,
    user_id: 'user-1',
    name,
    description: null,
    trigger_type: 'cron',
    cron_expression: '0 9 * * 1-5',
    timezone: 'Asia/Shanghai',
    trigger_config: null,
    next_run_at: '2026-11-25T01:00:00Z',
    last_run_at: lastExecution?.completed_at ?? null,
    instruction: 'Summarize weekly data.',
    workspace_id: 'ws-1',
    llm_model: null,
    thread_strategy: 'new',
    conversation_thread_id: null,
    status: 'active',
    max_failures: 3,
    failure_count: 0,
    delivery_config: null,
    created_at: '2026-11-01T00:00:00Z',
    updated_at: '2026-11-01T00:00:00Z',
    last_execution: lastExecution,
  };
}

function makeScriptRun(
  id: string,
  overrides: Partial<ScriptAutomationRunRead> = {},
): ScriptAutomationRunRead {
  return {
    automation_execution_id: id,
    automation_id: 'data:kr-margin',
    automation_name: 'KR Margin Sync',
    engine_kind: 'script',
    status: 'succeeded',
    scheduled_at: '2026-11-20T09:00:00Z',
    created_at: '2026-11-20T09:00:00Z',
    started_at: '2026-11-20T09:00:01Z',
    completed_at: '2026-11-20T09:00:25Z',
    conversation_thread_id: null,
    workspace_id: null,
    excerpt: null,
    exit_code: 0,
    failure_reason: null,
    notify_status: null,
    delivery_summary: null,
    data_gaps: null,
    triggered_by_user_id: null,
    log_tail: null,
    trigger_source: 'schedule',
    ...overrides,
  };
}

function makeScript(lastExecution: ScriptAutomationRunRead | null): ScriptAutomationRead {
  return {
    automation_id: 'data:kr-margin',
    name: 'KR Margin Sync',
    status: 'active',
    enabled: true,
    paused_by_user: false,
    cron_expression: '0 9 * * 1-5',
    timezone: 'Asia/Shanghai',
    config_version: 1,
    active_version: 1,
    updated_at: '2026-11-20T00:00:00Z',
    notify_storage_mode: 'task_row',
    engine_kind: 'script',
    scope: 'company',
    description: null,
    next_run_at: '2026-11-21T01:00:00Z',
    last_run_at: lastExecution?.completed_at ?? null,
    updated_by: null,
    dalton_notify_category: 'data_task',
    dalton_notify_effective: false,
    dalton_notify_source: 'task_row',
    dalton_notify_route_targets: null,
    last_execution: lastExecution,
  };
}

const asFeed = (e: AutomationExecution, name = '市场周报'): AutomationRun => ({
  ...e,
  automation_name: name,
  trigger_type: 'cron',
  workspace_id: 'ws-1',
});

describe('data_gaps status logic and Needs attention exclusion', () => {
  it('overlays completed runs with data gaps using warning styling without altering status or Needs attention', () => {
    const runWithGaps = makeExecution('run-gaps', 20, { data_gaps: SAMPLE_GAPS });
    const view = describeRun(runWithGaps);

    expect(runWithGaps.status).toBe('completed');
    expect(view.ui).toEqual(COMPLETED_DATA_INCOMPLETE_UI);
    expect(view.ui.labelKey).toBe('automation:runCompletedDataIncomplete');
    expect(view.ui.color).toBe('var(--color-warning)');
    expect(view.ui.danger).toBeFalsy();
    expect(isCompletedWithDataGaps(runWithGaps)).toBe(true);

    const auto = makeAutomation('auto-weekly', '市场周报', runWithGaps);
    expect(needsAttention(auto)).toBe(false);
    expect(automationGroup(auto)).toBe('scheduled');

    const script = makeScript(makeScriptRun('script-gaps', { data_gaps: SAMPLE_GAPS }));
    expect(scriptNeedsAttention(script)).toBe(false);
    expect(taskGroup(script)).toBe('scheduled');
  });

  it('prioritizes delivery overlay in describeRun while keeping isCompletedWithDataGaps true', () => {
    for (const [summary, expectedKey] of [
      [DELIVERY_FAILED, 'automation:runCompletedDeliveryFailed'],
      [DELIVERY_PARTIAL_FAILED, 'automation:runCompletedPartialDeliveryFailed'],
      [DELIVERY_RETRYING, 'automation:runCompletedDelivering'],
    ] as const) {
      const run = makeExecution('run-both', 19, {
        delivery_summary: summary,
        data_gaps: SAMPLE_GAPS,
      });
      const view = describeRun(run);
      expect(view.ui.labelKey).toBe(expectedKey);
      expect(isCompletedWithDataGaps(run)).toBe(true);
    }
  });

  it('keeps completed runs without gaps and non-completed runs unchanged', () => {
    for (const gaps of [null, undefined, []] as Array<ExecutionDataGap[] | null | undefined>) {
      const clean = makeExecution('run-clean', 18, { data_gaps: gaps });
      expect(describeRun(clean).ui.labelKey).toBe('automation:runCompleted');
      expect(isCompletedWithDataGaps(clean)).toBe(false);
    }

    const failed = makeExecution('run-failed', 17, { status: 'failed', data_gaps: SAMPLE_GAPS });
    expect(isCompletedWithDataGaps(failed)).toBe(false);
    expect(describeRun(failed).ui.labelKey).toBe('automation:runFailed');
  });
});

describe('Automations list, detail, and feed UI with data_gaps', () => {
  it('shows concise TagBadge on list row, keeps task out of Needs attention, and lists gaps inline in detail (zh-CN)', async () => {
    await i18n.changeLanguage('zh-CN');

    const runWithGaps = makeExecution('run-gaps', 20, { data_gaps: SAMPLE_GAPS });
    const runClean = makeExecution('run-clean', 19, { data_gaps: null });
    const autoWithGaps = makeAutomation('auto-weekly', '市场周报', runWithGaps);
    const autoClean = makeAutomation('auto-clean', '常规巡检', runClean);

    vi.mocked(api.listAutomations).mockResolvedValue({
      data: { automations: [autoWithGaps, autoClean], total: 2 },
    } as never);
    vi.mocked(api.listExecutions).mockResolvedValue({
      data: { executions: [runWithGaps, runClean], has_more: false },
    } as never);
    vi.mocked(api.listRecentRuns).mockResolvedValue({
      data: { executions: [], has_more: false },
    } as never);
    vi.mocked(api.getDeliveryOptions).mockResolvedValue({
      data: { enabled: false, apps: {}, workspace_id: 'ws-1' },
    } as never);

    renderWithProviders(<Automations />, { route: '/automations?id=auto-weekly' });

    const heading = await screen.findByRole('heading', { level: 2, name: '市场周报' });
    const pane = heading.closest('article')!;
    await within(pane).findByRole('table');

    // Task with data gaps stays in Scheduled, NOT Needs attention
    expect(document.querySelector('[data-section="attention"]')).toBeNull();
    const listRowWithGaps = document.querySelector('[data-id="auto-weekly"]') as HTMLElement;
    const badge = within(listRowWithGaps).getByTestId('execution-data-gaps-badge');
    expect(badge).toHaveTextContent('数据不全');
    expect(badge.style.getPropertyValue('--tag-badge-fill')).toBe('var(--color-warning-soft)');

    // Clean task has no badge
    const listRowClean = document.querySelector('[data-id="auto-clean"]') as HTMLElement;
    expect(within(listRowClean).queryByTestId('execution-data-gaps-badge')).toBeNull();

    // Detail RunReport shows status and expands missing data list inline
    const reportCard = pane.querySelector('.automation-report') as HTMLElement;
    expect(reportCard).toHaveTextContent('已完成 · 数据不全');
    const gapsBox = within(reportCard).getByTestId('execution-data-gaps-list');
    expect(gapsBox).toHaveTextContent('缺少的数据');
    expect(gapsBox).toHaveStyle({ backgroundColor: 'var(--color-warning-soft)' });
    const gapsList = within(gapsBox).getByRole('list', { name: '缺少的数据清单' });
    expect(gapsList).toHaveTextContent('数据源：kr-leverage');
    expect(gapsList).toHaveTextContent('韩国信用余额');
    expect(gapsList).toHaveTextContent('接口超时');
    expect(gapsList).toHaveTextContent('港股南向资金');
    expect(gapsList).toHaveTextContent('未返回当日数据');

    // History table shows data-incomplete on the gapped row and plain Completed on the clean row
    const table = within(pane).getByRole('table');
    const gappedRow = within(table).getByRole('button', { name: /20/ }).closest('tr')!;
    const cleanRow = within(table).getByRole('button', { name: /19/ }).closest('tr')!;
    expect(gappedRow).toHaveTextContent('已完成 · 数据不全');
    expect(cleanRow).toHaveTextContent('已完成');
    expect(cleanRow).not.toHaveTextContent('数据不全');
  });

  it('prioritizes delivery failure in RunReport status while still listing data gaps inline (zh-CN & en-US)', async () => {
    const runBoth = makeExecution('run-both', 20, {
      delivery_summary: DELIVERY_FAILED,
      data_gaps: SAMPLE_GAPS,
    });
    const autoBoth = makeAutomation('auto-weekly', '市场周报', runBoth);

    vi.mocked(api.listAutomations).mockResolvedValue({
      data: { automations: [autoBoth], total: 1 },
    } as never);
    vi.mocked(api.listExecutions).mockResolvedValue({
      data: { executions: [runBoth], has_more: false },
    } as never);
    vi.mocked(api.listRecentRuns).mockResolvedValue({
      data: { executions: [], has_more: false },
    } as never);
    vi.mocked(api.getDeliveryOptions).mockResolvedValue({
      data: { enabled: false, apps: {}, workspace_id: 'ws-1' },
    } as never);

    await i18n.changeLanguage('zh-CN');
    const { unmount } = renderWithProviders(<Automations />, { route: '/automations?id=auto-weekly' });

    const headingZh = await screen.findByRole('heading', { level: 2, name: '市场周报' });
    const paneZh = headingZh.closest('article')!;
    await within(paneZh).findByRole('table');

    const reportZh = paneZh.querySelector('.automation-report') as HTMLElement;
    expect(reportZh).toHaveTextContent('已完成 · 投递失败');
    expect(reportZh).not.toHaveTextContent('已完成 · 数据不全');
    expect(within(reportZh).getByTestId('execution-data-gaps-list')).toHaveTextContent('韩国信用余额');
    expect(within(reportZh).getByTestId('execution-data-gaps-list')).toHaveTextContent('kr-leverage');
    unmount();

    await i18n.changeLanguage('en-US');
    renderWithProviders(<Automations />, { route: '/automations?id=auto-weekly' });

    const headingEn = await screen.findByRole('heading', { level: 2, name: '市场周报' });
    const paneEn = headingEn.closest('article')!;
    await within(paneEn).findByRole('table');

    const reportEn = paneEn.querySelector('.automation-report') as HTMLElement;
    expect(reportEn).toHaveTextContent('Completed · Delivery failed');
    expect(reportEn).not.toHaveTextContent('Completed · data incomplete');
    const gapsBoxEn = within(reportEn).getByTestId('execution-data-gaps-list');
    expect(gapsBoxEn).toHaveTextContent('Missing data');
    expect(within(gapsBoxEn).getByRole('list', { name: 'Missing data list' })).toHaveTextContent('Source: kr-leverage');
  });

  it('shows Data incomplete badge in FeedView alongside delivery status and omits it when clean (en-US)', async () => {
    await i18n.changeLanguage('en-US');

    const runGaps = makeExecution('run-gaps', 20, {
      data_gaps: [{ source: 'kr-leverage', item: 'KR margin balance', reason: 'API timeout' }],
    });
    const runClean = makeExecution('run-clean', 19, { data_gaps: null });
    const runBoth = makeExecution('run-both', 18, {
      delivery_summary: DELIVERY_FAILED,
      data_gaps: SAMPLE_GAPS,
    });
    const auto = makeAutomation('auto-weekly', 'Weekly Digest', runGaps);

    vi.mocked(api.listAutomations).mockResolvedValue({
      data: { automations: [auto], total: 1 },
    } as never);
    vi.mocked(api.listExecutions).mockResolvedValue({
      data: { executions: [runGaps, runClean, runBoth], has_more: false },
    } as never);
    vi.mocked(api.listRecentRuns).mockResolvedValue({
      data: {
        executions: [
          asFeed(runGaps, 'Weekly Digest'),
          asFeed(runClean, 'Weekly Digest'),
          asFeed(runBoth, 'Weekly Digest'),
        ],
        has_more: false,
      },
    } as never);
    vi.mocked(api.getDeliveryOptions).mockResolvedValue({
      data: { enabled: false, apps: {}, workspace_id: 'ws-1' },
    } as never);

    renderWithProviders(<Automations />, { route: '/automations?view=feed' });

    const gappedEntry = (await screen.findByText('Excerpt run-gaps')).closest('article')!;
    expect(within(gappedEntry).getByTestId('execution-data-gaps-badge')).toHaveTextContent('Data incomplete');

    const cleanEntry = screen.getByText('Excerpt run-clean').closest('article')!;
    expect(within(cleanEntry).queryByTestId('execution-data-gaps-badge')).toBeNull();
    expect(cleanEntry).not.toHaveTextContent('Data incomplete');

    // Both delivery failure status and Data incomplete badge can sit side by side
    const bothEntry = screen.getByText('Excerpt run-both').closest('article')!;
    expect(bothEntry).toHaveTextContent('Completed · Delivery failed');
    expect(within(bothEntry).getByTestId('execution-data-gaps-badge')).toHaveTextContent('Data incomplete');
  });
});

describe('ScriptInspector data_gaps display', () => {
  it('appends badge and gap list when gaps exist and preserves exact li class and structure when clean', async () => {
    await i18n.changeLanguage('zh-CN');

    const gappedRun = makeScriptRun('script-gaps', { data_gaps: SAMPLE_GAPS });
    const bothRun = makeScriptRun('script-both', {
      delivery_summary: DELIVERY_FAILED,
      data_gaps: [{ source: 'sec-edgar', item: '10-Q 附注', reason: '解析失败' }],
      started_at: '2026-11-19T09:00:01Z',
      completed_at: '2026-11-19T09:00:20Z',
    });
    const cleanRun = makeScriptRun('script-clean', {
      data_gaps: null,
      started_at: '2026-11-18T09:00:01Z',
      completed_at: '2026-11-18T09:00:10Z',
    });
    const script = makeScript(gappedRun);

    vi.mocked(api.listAutomationExecutionReads).mockResolvedValue({
      data: { executions: [gappedRun, bothRun, cleanRun], has_more: false },
    } as never);
    vi.mocked(api.listAutomationHistory).mockResolvedValue({
      data: {
        automation_id: script.automation_id,
        scope: 'company',
        engine_kind: 'script',
        config_version: 1,
        active_version: 1,
        entries: [],
        total: 0,
        limit: 50,
        offset: 0,
      },
    } as never);

    renderWithProviders(
      <ScriptInspector
        script={script}
        runId={null}
        configVersion={1}
        onEdit={vi.fn()}
        onDelete={vi.fn()}
        onRunsForbidden={vi.fn()}
      />,
    );

    const badges = await screen.findAllByTestId('execution-data-gaps-badge');
    expect(badges).toHaveLength(2);
    expect(badges[0]).toHaveTextContent('数据不全');
    expect(badges[1]).toHaveTextContent('数据不全');

    const gapLists = screen.getAllByTestId('execution-data-gaps-list');
    expect(gapLists).toHaveLength(2);
    expect(gapLists[0]).toHaveTextContent('kr-leverage');
    expect(gapLists[0]).toHaveTextContent('韩国信用余额');
    expect(gapLists[0]).toHaveTextContent('接口超时');

    // Run with delivery failure + gaps: delivery failure text, Data incomplete badge, and gap list all present
    const bothItem = gapLists[1].closest('li')!;
    expect(bothItem).toHaveTextContent('投递失败');
    expect(within(bothItem).getByTestId('execution-data-gaps-badge')).toHaveTextContent('数据不全');
    expect(gapLists[1]).toHaveTextContent('sec-edgar');
    expect(gapLists[1]).toHaveTextContent('10-Q 附注');

    // Clean run keeps exact original <li class="automation-mono"> structure with no wrapper elements
    const cleanItem = screen.getByText(/18/).closest('li')!;
    expect(cleanItem.className).toBe('automation-mono');
    expect(cleanItem.children).toHaveLength(0);
    expect(within(cleanItem).queryByTestId('execution-data-gaps-badge')).toBeNull();
    expect(within(cleanItem).queryByTestId('execution-data-gaps-list')).toBeNull();
  });
});
