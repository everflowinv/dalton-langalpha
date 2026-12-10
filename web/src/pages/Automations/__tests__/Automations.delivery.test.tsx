import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react';
import i18n from '@/i18n';
import { renderWithProviders } from '@/test/utils';
import type { Automation, AutomationExecution, AutomationRun, DeliveryAttempt, DeliveryOptions } from '@/types/automation';
import * as api from '../utils/api';
import { LIVE_POLL_MS } from '../utils/polling';
import Automations from '../Automations';

// DALTON-HOOK(dalton-notify): mock user preferences for per-task notify toggle tests
const prefMocks = vi.hoisted(() => ({
  preferences: {
    model_preference: {} as Record<string, unknown>,
    other_preference: {} as Record<string, unknown>,
  },
  mutateAsync: vi.fn(async (patch: Record<string, unknown>) => {
    const mp = (patch.model_preference ?? {}) as Record<string, unknown>;
    const existingOverrides =
      (prefMocks.preferences.model_preference.dalton_notify_overrides as Record<string, unknown> | undefined) ?? {};
    const patchOverrides = mp.dalton_notify_overrides as Record<string, unknown> | undefined;
    prefMocks.preferences = {
      ...prefMocks.preferences,
      model_preference: {
        ...prefMocks.preferences.model_preference,
        ...mp,
        ...(patchOverrides
          ? { dalton_notify_overrides: { ...existingOverrides, ...patchOverrides } }
          : {}),
      },
    };
    return prefMocks.preferences;
  }),
}));

// DALTON-HOOK(standalone-core): Everflow capability fallback
// With no capability answer seeded in the query cache, read the capabilities an
// Everflow deployment reports (every capability except the opt-in ones): the
// test build is an upstream one, which turns Dalton-only capabilities off.
vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  const capabilities = new Set<import('@/hooks/useCapabilities').CapabilityId>(
    actual.CAPABILITY_IDS.filter(
      (id) => !['transcription', 'problem_reports', 'upstream_research_skills', 'mcp_gateway'].includes(id),
    ),
  );
  const everflow = {
    capabilities,
    hasCapability: (req: import('@/hooks/useCapabilities').CapabilityRequirement) =>
      actual.hasRequiredCapability(capabilities, req),
    capabilityState: (id: import('@/hooks/useCapabilities').CapabilityId) =>
      (capabilities.has(id) ? 'on' as const : 'off' as const),
    status: 'ready' as const,
  };
  return {
    ...actual,
    useCapabilities: (options?: { enabled?: boolean }) => {
      const result = actual.useCapabilities(options);
      return result.isLoaded ? result : { ...result, ...everflow };
    },
  };
});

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

vi.mock('@/hooks/useHomeTimezone', () => ({ useHomeTimezone: () => 'America/New_York' }));
vi.mock('@/hooks/useWorkspaces', () => ({
  useWorkspaces: () => ({ data: { workspaces: [{ workspace_id: 'ws-1', name: 'Research' }] } }),
}));

vi.mock('@/contexts/AuthContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/contexts/AuthContext')>();
  return { ...actual, useAuth: () => ({ userId: 'user-1', isLoggedIn: true, isInitialized: true }) };
});

vi.mock('../utils/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../utils/api')>();
  const { personalReadMocks } = await import('./readBridge');
  const listAutomations = vi.fn(async (_params: { limit?: number; offset?: number }) => ({
    data: { automations: new Array<Automation>() },
  }));
  return {
    ...actual,
    listAutomations,
    listExecutions: vi.fn(),
    listRecentRuns: vi.fn(),
    getDeliveryOptions: vi.fn(),
    ...personalReadMocks(listAutomations),
  };
});

afterEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  // DALTON-HOOK(dalton-notify): reset preference mock bag between tests
  prefMocks.preferences = { model_preference: {}, other_preference: {} };
});

const label = (key: string, opts?: Record<string, unknown>) => i18n.t(key, opts);

const OPTIONS: DeliveryOptions = {
  enabled: true,
  workspace_id: 'ws-1',
  apps: {
    slack: {
      chats: [{ address: 'slack:T1/C1', name: '#demo', kind: 'channel' }],
      default: { address: 'slack:T1/C1', name: '#demo', via: 'workspace' },
      error: null,
    },
    discord: {
      chats: [{ address: 'discord:@me', name: 'Your Discord DM', kind: 'dm' }],
      default: { address: 'discord:@me', name: 'Your Discord DM', via: 'dm' },
      error: null,
    },
  },
};

function execution(id: string, day: number, delivery: DeliveryAttempt[] | null): AutomationExecution {
  const at = `2026-09-${day}T13:00:00Z`;
  return {
    automation_execution_id: id,
    automation_id: 'auto-1',
    status: 'completed',
    conversation_thread_id: null,
    scheduled_at: at,
    started_at: at,
    completed_at: `2026-09-${day}T13:02:00Z`,
    error_message: null,
    skip_reason: null,
    failure_reason: null,
    delivery_result: delivery,
    created_at: at,
    excerpt: `Report ${id}`,
    dismissed_at: null,
  };
}

const SENT: DeliveryAttempt = { method: 'slack', success: true, address: 'slack:T1/C1', name: '#demo', via: 'agent' };
const FALLBACK: DeliveryAttempt = { method: 'discord:@me', success: true, address: 'discord:@me', name: 'Your Discord DM', via: 'fallback' };
const NOTICE: DeliveryAttempt = { method: 'slack', success: true, address: 'slack:T1/C1', name: '#demo', via: 'notice' };
const FAILED: DeliveryAttempt = {
  method: 'slack:T1/C9',
  success: false,
  address: 'slack:T1/C9',
  name: '#ops',
  via: null,
  error: 'The bot was removed from the channel.',
};
// A run from before deliveries named where they landed.
const LEGACY: DeliveryAttempt = { method: 'slack', success: true };

const RUNS = [
  execution('run-agent', 25, [SENT, FALLBACK]),
  execution('run-notice', 24, [NOTICE]),
  execution('run-failed', 23, [FAILED]),
  execution('run-legacy', 22, [LEGACY]),
];

const AUTOMATION: Automation = {
  automation_id: 'auto-1',
  user_id: 'user-1',
  name: 'Morning briefing',
  description: null,
  trigger_type: 'cron',
  cron_expression: '0 9 * * 1-5',
  timezone: 'America/New_York',
  trigger_config: null,
  next_run_at: '2026-09-26T13:00:00Z',
  last_run_at: RUNS[0].completed_at,
  instruction: 'Summarize the market.',
  workspace_id: 'ws-1',
  llm_model: null,
  thread_strategy: 'new',
  conversation_thread_id: null,
  status: 'active',
  max_failures: 3,
  failure_count: 0,
  delivery_config: { methods: ['slack', 'discord:@me', 'slack:T1/C9'] },
  created_at: '2026-09-01T00:00:00Z',
  updated_at: '2026-09-01T00:00:00Z',
  last_execution: RUNS[0],
};

const asFeed = (e: AutomationExecution): AutomationRun => ({
  ...e,
  automation_name: AUTOMATION.name,
  trigger_type: 'cron',
  workspace_id: 'ws-1',
});

function renderAt(route: string) {
  vi.mocked(api.listAutomations).mockResolvedValue({ data: { automations: [AUTOMATION], total: 1 } } as never);
  vi.mocked(api.listExecutions).mockResolvedValue({ data: { executions: RUNS, has_more: false } } as never);
  vi.mocked(api.listRecentRuns).mockResolvedValue({ data: { executions: RUNS.map(asFeed), has_more: false } } as never);
  vi.mocked(api.getDeliveryOptions).mockResolvedValue({ data: OPTIONS } as never);
  renderWithProviders(<Automations />, { route });
}

async function inspector() {
  return (await screen.findByRole('heading', { level: 2, name: AUTOMATION.name })).closest('article')!;
}

/** The history row whose run started on the given day, and the error row under it. */
async function historyRow(day: string) {
  const table = await within(await inspector()).findByRole('table');
  const row = within(table).getByRole('button', { name: new RegExp(day) }).closest('tr')!;
  return { row, next: row.nextElementSibling as HTMLElement | null };
}

describe('delivery names in the inspector', () => {
  it('names each entry: an app by where it lands, a chat by its name, else as a run named it', async () => {
    renderAt('/automations?id=auto-1');
    const pane = await inspector();

    const term = await within(pane).findByText(label('automation:delivery'), { selector: 'dt' });
    // #ops is no longer listed; the failed run named it.
    expect(await within(pane).findByText('Slack (#demo), Your Discord DM, #ops')).toBeInTheDocument();
    expect(term.nextElementSibling).toHaveTextContent('Slack (#demo), Your Discord DM, #ops');
    expect(api.getDeliveryOptions).toHaveBeenCalledWith('ws-1');
  });
});

describe('where each run’s delivery landed', () => {
  it('says the agent sent it, and where a final answer was posted for it', async () => {
    renderAt('/automations?id=auto-1');
    const { row } = await historyRow('25');

    expect(within(row).getByText(label('automation:deliveredVia', { method: '#demo' }))).toBeInTheDocument();
    expect(within(row).getByText(label('automation:deliveredFallbackVia', { method: 'Your Discord DM' }))).toBeInTheDocument();
  });

  it('says a notice went', async () => {
    renderAt('/automations?id=auto-1');
    const { row } = await historyRow('24');

    expect(within(row).getByText(label('automation:deliveredNoticeVia', { method: '#demo' }))).toBeInTheDocument();
  });

  it('says a delivery failed, and why, under the run', async () => {
    renderAt('/automations?id=auto-1');
    const { row, next } = await historyRow('23');

    expect(within(row).getByText(label('automation:deliveryFailedVia', { method: '#ops' }))).toBeInTheDocument();
    expect(within(row).getByLabelText(label('automation:runFailed'))).toBeInTheDocument();
    expect(row).toHaveClass('has-error');
    expect(next).toHaveTextContent('#ops: The bot was removed from the channel.');
  });

  it('names only the app for a run from before', async () => {
    renderAt('/automations?id=auto-1');
    const { row, next } = await historyRow('22');

    const cell = row.querySelector('.automation-history-delivery')!;
    expect(cell.textContent).toBe('Slack');
    expect(next?.classList.contains('automation-history-error') ?? false).toBe(false);
  });
});

describe('delivery in the feed', () => {
  it('reads each delivery by the name the run recorded and how it went', async () => {
    renderAt('/automations?view=feed');

    const agent = (await screen.findByText('Report run-agent')).closest('article')!;
    expect(agent).toHaveTextContent(
      `${label('automation:deliveredVia', { method: '#demo' })} · ${label('automation:deliveredFallbackVia', { method: 'Your Discord DM' })}`,
    );
    const notice = screen.getByText('Report run-notice').closest('article')!;
    expect(notice).toHaveTextContent(label('automation:deliveredNoticeVia', { method: '#demo' }));
    const failed = screen.getByText('Report run-failed').closest('article')!;
    expect(failed).toHaveTextContent(label('automation:deliveryFailedVia', { method: '#ops' }));
    const legacy = screen.getByText('Report run-legacy').closest('article')!;
    expect(legacy).toHaveTextContent(label('automation:deliveredVia', { method: 'Slack' }));
    // The feed reads names from the runs alone, never the apps' chats.
    expect(api.getDeliveryOptions).not.toHaveBeenCalled();
  });
});

describe('a delivery record that lands after the run ends', () => {
  afterEach(() => vi.useRealTimers());

  /** A run that ended moments ago with no record yet, served to the history
   *  and the feed alike until `land` gives it the record its finish answered. */
  function renderLanding(route: string) {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const ended = { ...execution('run-new', 25, null), completed_at: new Date(Date.now() - 10_000).toISOString() };
    let served = ended;
    vi.mocked(api.listAutomations).mockResolvedValue({
      data: { automations: [{ ...AUTOMATION, last_execution: ended }], total: 1 },
    } as never);
    vi.mocked(api.listExecutions).mockImplementation(
      async () => ({ data: { executions: [served], has_more: false } }) as never,
    );
    vi.mocked(api.listRecentRuns).mockImplementation(
      async () => ({ data: { executions: [asFeed(served)], has_more: false } }) as never,
    );
    vi.mocked(api.getDeliveryOptions).mockResolvedValue({ data: OPTIONS } as never);
    renderWithProviders(<Automations />, { route });
    return {
      land: () => {
        served = { ...ended, delivery_result: [SENT] };
      },
    };
  }

  async function nextLivePoll() {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(LIVE_POLL_MS);
    });
  }

  const sent = label('automation:deliveredVia', { method: '#demo' });

  it('shows in the history at the live pace, without a reload', async () => {
    const { land } = renderLanding('/automations?id=auto-1');
    const { row } = await historyRow('25');
    expect(within(row).queryByText(sent)).not.toBeInTheDocument();

    land();
    await nextLivePoll();
    expect(await within(row).findByText(sent)).toBeInTheDocument();
  });

  it('shows in the feed at the live pace, without a reload', async () => {
    const { land } = renderLanding('/automations?view=feed');
    const entry = (await screen.findByText('Report run-new')).closest('article')!;
    expect(entry).not.toHaveTextContent(sent);

    land();
    await nextLivePoll();
    await waitFor(() => expect(screen.getByText('Report run-new').closest('article')).toHaveTextContent(sent));
  });
});

// DALTON-HOOK(dalton-notify): per-task notification controls live in the detail inspector (list rows stay read-only)
describe('per-task Feishu/Discord notify switches on Automations page', () => {
  const PUSHABLE_EARN: Automation = {
    ...AUTOMATION,
    automation_id: 'auto-earn-t0',
    name: 'dalton-googl-earn-2026q1-t0',
    dalton_notify_category: 'earnings_t0',
    dalton_notify_effective: true,
    dalton_notify_source: 'default',
  };
  const NON_PUSHABLE_WATCH: Automation = {
    ...AUTOMATION,
    automation_id: 'auto-watch',
    name: 'dalton-googl-watch',
    dalton_notify_category: null,
    dalton_notify_effective: null,
    dalton_notify_source: null,
  };

  function renderManageWithNotifyTasks() {
    vi.mocked(api.listAutomations).mockResolvedValue({
      data: { automations: [PUSHABLE_EARN, NON_PUSHABLE_WATCH], total: 2 },
    } as never);
    vi.mocked(api.listExecutions).mockResolvedValue({ data: { executions: [], has_more: false } } as never);
    vi.mocked(api.listRecentRuns).mockResolvedValue({ data: { executions: [], has_more: false } } as never);
    vi.mocked(api.getDeliveryOptions).mockResolvedValue({ data: OPTIONS } as never);
    return renderWithProviders(<Automations />, { route: '/automations?view=manage' });
  }

  it('keeps list rows read-only and shows disabled switch with master-off hint in inspector', async () => {
    renderManageWithNotifyTasks();

    const earnSwitch = await screen.findByRole('switch', {
      name: /dalton-googl-earn-2026q1-t0/,
    });
    // Switch lives inside the inspector article, never inside the left list nav
    expect(earnSwitch.closest('article')).toBeInTheDocument();
    expect(earnSwitch.closest('nav')).toBeNull();
    expect(earnSwitch).toHaveAttribute('aria-checked', 'true');
    expect(earnSwitch).toBeDisabled();
    expect(screen.getByTestId('automation-notify-master-off-reason')).toBeInTheDocument();

    fireEvent.click(earnSwitch);
    expect(prefMocks.mutateAsync).not.toHaveBeenCalled();

    // Selecting the excluded watch task shows patrol reason and no switch
    fireEvent.click(screen.getByRole('button', { name: /dalton-googl-watch/ }));
    await waitFor(() => {
      expect(screen.queryByRole('switch')).not.toBeInTheDocument();
      expect(screen.getByTestId('automation-notify-section')).toBeInTheDocument();
    });
  });

  // DALTON-HOOK(dalton-notify): verify toggling per-task switch in inspector submits only changed key and reads back override
  it('saves only the single changed task key and reads back per-task override when master switch is enabled', async () => {
    prefMocks.preferences = {
      model_preference: {
        dalton_notify_enabled: true,
        dalton_notify_targets: ['feishu:user:ou_me_1'],
        dalton_notify_overrides: {
          'dalton-nvda-earn-2026q1-tp1': false,
        },
      },
      other_preference: {},
    };
    const { unmount } = renderManageWithNotifyTasks();

    const earnSwitch = await screen.findByRole('switch', {
      name: /dalton-googl-earn-2026q1-t0/,
    });
    expect(earnSwitch).not.toBeDisabled();
    expect(earnSwitch).toHaveAttribute('aria-checked', 'true');
    expect(screen.queryByTestId('automation-notify-master-off-reason')).not.toBeInTheDocument();

    fireEvent.click(earnSwitch);
    await waitFor(() => {
      // Only the changed key is submitted in the patch (automation:<id> when automation_id is present)
      expect(prefMocks.mutateAsync).toHaveBeenCalledWith({
        model_preference: {
          dalton_notify_overrides: {
            'automation:auto-earn-t0': false,
          },
        },
      });
    });

    unmount();
    renderManageWithNotifyTasks();
    // DALTON-HOOK(dalton-notify): verify inspector notify switch persists override after remount
    const remountedSwitch = await screen.findByRole('switch', {
      name: /dalton-googl-earn-2026q1-t0/,
    });
    expect(remountedSwitch).toHaveAttribute('aria-checked', 'false');
    // Sibling override remains intact after deep merge
    expect(prefMocks.preferences.model_preference.dalton_notify_overrides).toEqual({
      'dalton-nvda-earn-2026q1-tp1': false,
      'automation:auto-earn-t0': false,
    });
  });
});
