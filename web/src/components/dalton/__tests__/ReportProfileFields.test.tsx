import { useState } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { ReportProfileConfig } from '@/types/automation';
import type { ReportProfileCatalog } from '@/lib/dalton/reportProfileCatalog';
import ReportProfileFields from '../ReportProfileFields';

const h = vi.hoisted(() => ({
  notifyTargets: [] as string[],
  prefsLoaded: true,
  boundFeishuId: 'ou_me' as string | null,
  catalog: {
    profiles: [
      {
        profile: 'daily-filing-alert',
        skill: 'daily-filing-alert-skill',
        label: { 'zh-CN': 'Daily Filing', 'en-US': 'Daily Filing' },
        radar: null,
      },
    ],
    radar_skills: [],
  } as ReportProfileCatalog,
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => ({ isAdmin: false }),
}));

vi.mock('@/hooks/useCapabilities', () => ({
  useCapabilities: () => ({ hasCapability: (cap: string) => cap === 'channel_feishu' }),
}));

vi.mock('@/hooks/usePreferences', () => ({
  usePreferences: () => ({
    preferences: {
      model_preference: { dalton_notify_targets: h.notifyTargets },
      other_preference: {},
    },
    isLoading: !h.prefsLoaded,
    isLoaded: h.prefsLoaded,
  }),
}));

vi.mock('@/pages/Settings/utils/daltonApi', () => ({
  fetchDaltonChannelBindings: async () => ({
    bindings: {
      feishu: h.boundFeishuId
        ? { linked: true, platform: 'feishu', platform_user_id: h.boundFeishuId }
        : { linked: false, platform: 'feishu', platform_user_id: null },
    },
  }),
}));

vi.mock('@/lib/dalton/useReportProfileCatalog', () => ({
  useReportProfileCatalog: () => h.catalog,
}));

vi.mock('../ChannelTargetPicker', () => ({
  default: ({ id, value }: { id?: string; value: string[] }) => (
    <output data-testid={`picker-${id ?? ''}`}>{value.join(',')}</output>
  ),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => key,
  }),
}));

function Harness({ initial }: { initial: ReportProfileConfig | null }) {
  const [value, setValue] = useState<ReportProfileConfig | null>(initial);
  const [client] = useState(() => new QueryClient({ defaultOptions: { queries: { retry: false } } }));
  return (
    <QueryClientProvider client={client}>
      <ReportProfileFields value={value} onChange={setValue} />
      <pre data-testid="value">{JSON.stringify(value)}</pre>
    </QueryClientProvider>
  );
}

describe('ReportProfileFields', () => {
  beforeEach(() => {
    h.notifyTargets = [];
    h.prefsLoaded = true;
    h.boundFeishuId = 'ou_me';
  });

  it('starts new delivery with the caller\'s own bound Feishu push target and keeps advanced options folded', async () => {
    // ou_other is a manually added personal target, not the caller's bound account.
    h.notifyTargets = ['feishu:user:ou_other', 'feishu:user:ou_me', 'discord:user:123'];
    render(<Harness initial={null} />);

    const configure = screen.getByRole('button', { name: 'automation:reportDeliveryConfigure' });
    await waitFor(() => expect(configure).toBeEnabled());
    fireEvent.click(configure);

    expect(JSON.parse(screen.getByTestId('value').textContent ?? 'null')).toEqual({
      profile: '',
      report_targets: ['feishu:user:ou_me'],
    });
    expect(screen.queryByLabelText('automation:reportDeliveryTextMode')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('automation:reportDeliveryFailureMode')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('report-delivery-advanced-toggle'));
    expect(screen.getByLabelText('automation:reportDeliveryTextMode')).toBeInTheDocument();
    expect(screen.getByLabelText('automation:reportDeliveryFailureMode')).toBeInTheDocument();
  });

  it('waits for preferences before offering to set up report delivery', () => {
    h.prefsLoaded = false;
    render(<Harness initial={null} />);
    expect(screen.getByRole('button', { name: 'automation:reportDeliveryConfigure' })).toBeDisabled();
  });

  it('offers only catalog profiles and keeps a saved profile outside the catalog as the current value', () => {
    render(
      <Harness initial={{ profile: 'nvda-tracker', report_targets: ['feishu:user:ou_me'] }} />,
    );

    const select = screen.getByLabelText('automation:reportDeliveryConfirmProfile') as HTMLSelectElement;
    expect(select.value).toBe('nvda-tracker');
    const values = Array.from(select.options).map((opt) => opt.value);
    // general-card-report needs fund_automations, which this deployment lacks.
    expect(values).toEqual(['', 'nvda-tracker', 'daily-filing-alert']);
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();

    fireEvent.change(select, { target: { value: 'daily-filing-alert' } });
    expect(JSON.parse(screen.getByTestId('value').textContent ?? 'null')).toEqual({
      profile: 'daily-filing-alert',
      report_targets: ['feishu:user:ou_me'],
    });
  });

  it('opens the advanced fold when the saved value overrides plain-text or failure targets', () => {
    render(
      <Harness
        initial={{ profile: 'daily-filing-alert', report_targets: ['feishu:user:ou_me'], failure_targets: [] }}
      />,
    );
    expect(screen.getByLabelText('automation:reportDeliveryFailureMode')).toHaveValue('none');
  });
});
