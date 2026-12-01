import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { DaltonBudgetCard } from '../DaltonBudgetCard';

const h = vi.hoisted(() => ({
  isAdmin: true,
  mutateAsync: vi.fn(async () => ({})),
  budgetData: {
    daily_cap_usd: 100,
    default_task_cap_usd: null as number | null,
    unattended_cash_daily_cap_usd: 2,
    company_unattended_cash_daily_cap_usd: 10 as number | undefined,
    unattended_cash_fallback_enabled: true as boolean | undefined,
    timezone: 'Asia/Shanghai',
    configured: true,
    task_caps: [],
  },
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

vi.mock('@/hooks/useLocale', () => ({
  useLocale: () => 'zh-CN',
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => ({
    isAdmin: h.isAdmin,
  }),
}));

vi.mock('@/hooks/useAllWorkspaces', () => ({
  useAllWorkspaces: () => ({
    data: { workspaces: [] },
  }),
}));

vi.mock('@/components/TimezonePicker', () => ({
  default: ({ value, onChange }: { value: string; onChange: (tz: string) => void }) => (
    <input
      aria-label="timezone"
      value={value}
      onChange={(e) => onChange(e.target.value)}
    />
  ),
}));

vi.mock('../../../hooks/useOpenClaw', () => ({
  useDaltonBudget: () => ({
    data: h.budgetData,
    isLoading: false,
    isError: false,
    isFetching: false,
    refetch: vi.fn(),
  }),
  useDaltonBudgetToday: () => ({
    data: {
      day: '2026-12-01',
      cap_usd: 100,
      spent_usd: 0.06,
      subscription_notional_usd: 1.5,
      budget_gate_enabled: true,
      runs: [],
    },
    isLoading: false,
    isError: false,
    isFetching: false,
    refetch: vi.fn(),
  }),
  useUpdateDaltonBudget: () => ({
    mutateAsync: h.mutateAsync,
    isPending: false,
  }),
  useUpsertDaltonTaskCap: () => ({
    mutateAsync: vi.fn(async () => ({})),
    isPending: false,
  }),
  useDeleteDaltonTaskCap: () => ({
    mutateAsync: vi.fn(async () => ({ deleted: true })),
    isPending: false,
  }),
}));

function renderCard() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <DaltonBudgetCard />
    </QueryClientProvider>,
  );
}

describe('DaltonBudgetCard unattended cash fallback daily cap', () => {
  beforeEach(() => {
    h.isAdmin = true;
    h.mutateAsync.mockClear();
    h.budgetData = {
      daily_cap_usd: 100,
      default_task_cap_usd: null,
      unattended_cash_daily_cap_usd: 2,
      company_unattended_cash_daily_cap_usd: 10,
      unattended_cash_fallback_enabled: true,
      timezone: 'Asia/Shanghai',
      configured: true,
      task_caps: [],
    };
  });

  it('hides and does not submit cash fallback caps when the switch is disabled (matches main)', async () => {
    h.budgetData = {
      daily_cap_usd: 100,
      default_task_cap_usd: null,
      unattended_cash_daily_cap_usd: 2,
      company_unattended_cash_daily_cap_usd: 10,
      unattended_cash_fallback_enabled: false,
      timezone: 'Asia/Shanghai',
      configured: true,
      task_caps: [],
    };
    renderCard();

    expect(
      screen.queryByTestId('dalton-budget-unattended-cash-cap-input'),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByTestId('dalton-budget-company-unattended-cash-cap-input'),
    ).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('timezone'), {
      target: { value: 'America/New_York' },
    });
    fireEvent.click(screen.getByTestId('dalton-budget-save'));

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({
        daily_cap_usd: 100,
        default_task_cap_usd: null,
        timezone: 'America/New_York',
      });
    });
  });

  it('does not submit untouched cash fallback caps when switch is enabled and only timezone changes', async () => {
    renderCard();

    expect(screen.getByTestId('dalton-budget-unattended-cash-cap-input')).toHaveValue(2);
    expect(screen.getByTestId('dalton-budget-company-unattended-cash-cap-input')).toHaveValue(10);

    fireEvent.change(screen.getByLabelText('timezone'), {
      target: { value: 'America/New_York' },
    });
    fireEvent.click(screen.getByTestId('dalton-budget-save'));

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({
        daily_cap_usd: 100,
        default_task_cap_usd: null,
        timezone: 'America/New_York',
      });
    });
  });

  it('submits only the modified personal cash cap without overwriting company cap', async () => {
    renderCard();

    fireEvent.change(screen.getByTestId('dalton-budget-unattended-cash-cap-input'), {
      target: { value: '3.5' },
    });
    fireEvent.click(screen.getByTestId('dalton-budget-save'));

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({
        daily_cap_usd: 100,
        default_task_cap_usd: null,
        timezone: 'Asia/Shanghai',
        unattended_cash_daily_cap_usd: 3.5,
      });
    });
  });

  it('submits only the modified company cash cap without overwriting personal cap', async () => {
    renderCard();

    fireEvent.change(screen.getByTestId('dalton-budget-company-unattended-cash-cap-input'), {
      target: { value: '15' },
    });
    fireEvent.click(screen.getByTestId('dalton-budget-save'));

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({
        daily_cap_usd: 100,
        default_task_cap_usd: null,
        timezone: 'Asia/Shanghai',
        company_unattended_cash_daily_cap_usd: 15,
      });
    });
  });

  it('renders personal and company cash fallback caps for admins and saves them together when both change', async () => {
    renderCard();

    const personalInput = screen.getByTestId('dalton-budget-unattended-cash-cap-input');
    const companyInput = screen.getByTestId('dalton-budget-company-unattended-cash-cap-input');

    expect(personalInput).toHaveValue(2);
    expect(companyInput).toHaveValue(10);

    fireEvent.change(personalInput, { target: { value: '3.5' } });
    fireEvent.change(companyInput, { target: { value: '15' } });
    fireEvent.click(screen.getByTestId('dalton-budget-save'));

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({
        daily_cap_usd: 100,
        default_task_cap_usd: null,
        timezone: 'Asia/Shanghai',
        unattended_cash_daily_cap_usd: 3.5,
        company_unattended_cash_daily_cap_usd: 15,
      });
    });
  });

  it('hides company cash fallback cap input for non-admin members', async () => {
    h.isAdmin = false;
    h.budgetData = {
      daily_cap_usd: 100,
      default_task_cap_usd: null,
      unattended_cash_daily_cap_usd: 2,
      company_unattended_cash_daily_cap_usd: undefined,
      unattended_cash_fallback_enabled: true,
      timezone: 'Asia/Shanghai',
      configured: true,
      task_caps: [],
    };
    renderCard();

    expect(screen.getByTestId('dalton-budget-unattended-cash-cap-input')).toHaveValue(2);
    expect(
      screen.queryByTestId('dalton-budget-company-unattended-cash-cap-input'),
    ).not.toBeInTheDocument();

    fireEvent.change(screen.getByTestId('dalton-budget-unattended-cash-cap-input'), {
      target: { value: '0' },
    });
    fireEvent.click(screen.getByTestId('dalton-budget-save'));

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({
        daily_cap_usd: 100,
        default_task_cap_usd: null,
        timezone: 'Asia/Shanghai',
        unattended_cash_daily_cap_usd: 0,
      });
    });
  });
});
