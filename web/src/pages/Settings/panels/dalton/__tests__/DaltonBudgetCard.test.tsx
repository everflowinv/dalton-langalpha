import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { DaltonBudgetSettings } from '../../../utils/daltonApi';
import { DaltonBudgetCard } from '../DaltonBudgetCard';

const h = vi.hoisted(() => ({
  isAdmin: true,
  mutateAsync: vi.fn(async (_payload: unknown): Promise<unknown> => ({})),
  budgetData: {
    daily_cap_usd: 100,
    default_task_cap_usd: null,
    unattended_cash_daily_cap_usd: 2,
    company_unattended_cash_daily_cap_usd: 10,
    unattended_cash_fallback_enabled: true,
    timezone: 'Asia/Shanghai',
    configured: true,
    task_caps: [],
  } as DaltonBudgetSettings,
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
    // Echo the saved fields back as the server's PUT response does.
    mutateAsync: async (payload: unknown) => {
      await h.mutateAsync(payload);
      return { ...h.budgetData, ...(payload as object) };
    },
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

    fireEvent.click(screen.getByTestId('dalton-budget-save'));

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({});
    });
  });

  it('does not submit untouched cash fallback caps when switch is enabled and saving without edits', async () => {
    renderCard();

    expect(screen.getByTestId('dalton-budget-unattended-cash-cap-input')).toHaveValue(2);
    expect(screen.getByTestId('dalton-budget-company-unattended-cash-cap-input')).toHaveValue(10);

    fireEvent.click(screen.getByTestId('dalton-budget-save'));

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({});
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
        unattended_cash_daily_cap_usd: 0,
      });
    });
  });
});

describe('DaltonBudgetCard new member default daily budget', () => {
  beforeEach(() => {
    h.mutateAsync.mockClear();
    h.budgetData = {
      daily_cap_usd: 100,
      default_task_cap_usd: null,
      unattended_cash_daily_cap_usd: 2,
      unattended_cash_fallback_enabled: false,
      new_member_daily_cap_usd: 100,
      timezone: 'Asia/Shanghai',
      configured: true,
      task_caps: [],
    };
  });

  it('shows the team value when the backend returns it and saves only after an edit', async () => {
    renderCard();

    const input = screen.getByTestId('dalton-budget-new-member-cap-input');
    expect(input).toHaveValue(100);

    fireEvent.change(input, { target: { value: '50' } });
    fireEvent.click(screen.getByTestId('dalton-budget-save'));

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({
        new_member_daily_cap_usd: 50,
      });
    });
  });

  it('does not send the value when the admin edits it back to where it started', async () => {
    renderCard();

    const input = screen.getByTestId('dalton-budget-new-member-cap-input');
    fireEvent.change(input, { target: { value: '50' } });
    fireEvent.change(input, { target: { value: '100' } });
    fireEvent.click(screen.getByTestId('dalton-budget-save'));

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({});
    });
  });

  it('sends only the personal daily cap when only that changed', async () => {
    renderCard();

    fireEvent.change(document.getElementById('dalton-budget-daily-cap-input') as HTMLInputElement, {
      target: { value: '80' },
    });
    fireEvent.click(screen.getByTestId('dalton-budget-save'));

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({ daily_cap_usd: 80 });
    });
  });

  it('compares a second save against the first save\'s response, not the stale load', async () => {
    renderCard();

    fireEvent.change(screen.getByTestId('dalton-budget-new-member-cap-input'), {
      target: { value: '50' },
    });
    fireEvent.click(screen.getByTestId('dalton-budget-save'));
    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({ new_member_daily_cap_usd: 50 });
    });

    fireEvent.click(screen.getByTestId('dalton-budget-save'));
    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledTimes(2);
    });
    expect(h.mutateAsync).toHaveBeenLastCalledWith({});
  });

  it('shows the server\'s message when a save is refused', async () => {
    h.mutateAsync.mockRejectedValueOnce({
      response: { status: 400, data: { detail: '服务器未配置加密密钥，无法保存「新成员默认日预算」' } },
    });
    renderCard();

    fireEvent.change(screen.getByTestId('dalton-budget-new-member-cap-input'), {
      target: { value: '50' },
    });
    fireEvent.click(screen.getByTestId('dalton-budget-save'));

    expect(await screen.findByText('服务器未配置加密密钥，无法保存「新成员默认日预算」')).toBeInTheDocument();
  });

  it('sends null when the admin clears the field, so the deployment default applies', async () => {
    renderCard();

    fireEvent.change(screen.getByTestId('dalton-budget-new-member-cap-input'), {
      target: { value: '' },
    });
    fireEvent.click(screen.getByTestId('dalton-budget-save'));

    await waitFor(() => {
      expect(h.mutateAsync).toHaveBeenCalledWith({
        new_member_daily_cap_usd: null,
      });
    });
  });

  it('hides the field when the backend leaves it out (non-admin)', () => {
    delete h.budgetData.new_member_daily_cap_usd;
    renderCard();

    expect(screen.queryByTestId('dalton-budget-new-member-cap-input')).not.toBeInTheDocument();
  });
});
