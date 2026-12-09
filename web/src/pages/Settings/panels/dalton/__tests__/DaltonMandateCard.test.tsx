import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import { queryKeys } from '@/lib/queryKeys';
import { DaltonMandateCard, mandateFromInput, mandateToInput } from '../DaltonMandateCard';
import type {
  DaltonMandateResponse,
  DaltonMandateUpdatePayload,
  DaltonMandateUpdateResponse,
  DaltonMandateValues,
} from '@/pages/Settings/utils/daltonApi';

const DEFAULTS: DaltonMandateValues = {
  long_hurdle_annual: 0.15,
  short_hurdle_annual: 0.2,
  min_total_return: 0.1,
  max_adverse_move_act_now: 0.25,
  max_entry_distance: 0.25,
  call_hurdle_annual: 0.15,
  anchor_stale_days: 14,
  anchor_stale_move: 0.15,
};

const h = vi.hoisted(() => ({
  fetchMandate: vi.fn<() => Promise<DaltonMandateResponse>>(),
  updateTeam: vi.fn<(payload: DaltonMandateUpdatePayload) => Promise<DaltonMandateUpdateResponse>>(),
  updateMember: vi.fn<
    (memberId: string, payload: DaltonMandateUpdatePayload) => Promise<DaltonMandateUpdateResponse>
  >(),
}));

vi.mock('@/pages/Settings/utils/daltonApi', () => ({
  fetchDaltonMandate: () => h.fetchMandate(),
  updateDaltonTeamMandate: (payload: DaltonMandateUpdatePayload) => h.updateTeam(payload),
  updateDaltonMemberMandate: (memberId: string, payload: DaltonMandateUpdatePayload) =>
    h.updateMember(memberId, payload),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

function response(overrides: Partial<DaltonMandateResponse> = {}): DaltonMandateResponse {
  return {
    revision: 4,
    defaults: DEFAULTS,
    overrides: {},
    effective: DEFAULTS,
    updated_at: null,
    encryption_configured: true,
    viewer_user_id: 'u-1',
    viewer_tier: 'admin',
    own: null,
    ...overrides,
  };
}

function renderCard() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <QueryClientProvider client={client}>
      <DaltonMandateCard />
    </QueryClientProvider>,
  );
  return { ...view, client };
}

describe('DaltonMandateCard', () => {
  beforeEach(() => {
    h.fetchMandate.mockReset();
    h.updateTeam.mockReset();
    h.updateMember.mockReset();
  });

  it('converts between stored values and percent / days', () => {
    expect(mandateToInput('long_hurdle_annual', 0.15)).toBe('15');
    expect(mandateFromInput('long_hurdle_annual', '18.5')).toBe(0.185);
    expect(mandateFromInput('long_hurdle_annual', '150')).toBeNull();
    expect(mandateToInput('anchor_stale_days', 14)).toBe('14');
    expect(mandateFromInput('anchor_stale_days', '2.5')).toBeNull();
  });

  it('lets an admin edit the team set and shows the new value after saving', async () => {
    const saved = { ...DEFAULTS, long_hurdle_annual: 0.18 };
    h.fetchMandate
      .mockResolvedValueOnce(response())
      .mockResolvedValue(response({ revision: 5, overrides: { long_hurdle_annual: 0.18 }, effective: saved }));
    h.updateTeam.mockResolvedValue({ revision: 5, changed: true, overrides: { long_hurdle_annual: 0.18 } });
    renderCard();

    const input = await screen.findByTestId('dalton-mandate-input-long_hurdle_annual');
    expect(input).toHaveValue('15');
    expect(screen.getByTestId('dalton-mandate-scope')).toHaveTextContent('settings:dalton.mandate.scopeTeam');
    fireEvent.change(input, { target: { value: '18' } });
    fireEvent.click(screen.getByTestId('dalton-mandate-save'));

    await waitFor(() => expect(h.updateTeam).toHaveBeenCalledTimes(1));
    const payload = h.updateTeam.mock.calls[0][0];
    expect(payload.expected_revision).toBe(4);
    expect(payload.long_hurdle_annual).toBe(0.18);
    expect(payload.short_hurdle_annual).toBeNull();
    expect(h.updateMember).not.toHaveBeenCalled();
    expect(await screen.findByTestId('dalton-mandate-saved')).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByTestId('dalton-mandate-input-long_hurdle_annual')).toHaveValue('18'),
    );
    expect(h.fetchMandate).toHaveBeenCalledTimes(2);
  });

  it('shows the team set read-only to an internal member', async () => {
    h.fetchMandate.mockResolvedValue(
      response({ viewer_tier: 'internal', effective: { ...DEFAULTS, long_hurdle_annual: 0.18 } }),
    );
    renderCard();

    expect(await screen.findByTestId('dalton-mandate-value-long_hurdle_annual')).toHaveTextContent('18%');
    expect(screen.getByTestId('dalton-mandate-value-anchor_stale_days')).toHaveTextContent('14');
    expect(screen.queryByTestId('dalton-mandate-input-long_hurdle_annual')).toBeNull();
    expect(screen.queryByTestId('dalton-mandate-save')).toBeNull();
    expect(screen.getByTestId('dalton-mandate-scope')).toHaveTextContent('settings:dalton.mandate.scopeReadOnly');
  });

  it('lets an external member edit their own set, following the team when unset', async () => {
    const team = { ...DEFAULTS, long_hurdle_annual: 0.18 };
    h.fetchMandate.mockResolvedValue(
      response({
        viewer_tier: 'external',
        viewer_user_id: 'ext-1',
        overrides: { long_hurdle_annual: 0.18 },
        effective: team,
        own: { overrides: {}, effective: team, updated_at: null },
      }),
    );
    h.updateMember.mockResolvedValue({ revision: 5, changed: true, overrides: { anchor_stale_days: 30 } });
    renderCard();

    const scope = await screen.findByTestId('dalton-mandate-scope');
    expect(scope).toHaveTextContent('settings:dalton.mandate.scopeOwnFollowing');
    expect(screen.queryByTestId('dalton-mandate-follow-team')).toBeNull();
    expect(screen.getByTestId('dalton-mandate-input-long_hurdle_annual')).toHaveValue('18');

    fireEvent.change(screen.getByTestId('dalton-mandate-input-anchor_stale_days'), { target: { value: '30' } });
    fireEvent.click(screen.getByTestId('dalton-mandate-save'));

    await waitFor(() => expect(h.updateMember).toHaveBeenCalledTimes(1));
    const [memberId, payload] = h.updateMember.mock.calls[0];
    expect(memberId).toBe('ext-1');
    expect(payload.anchor_stale_days).toBe(30);
    // Equal to the team value -> saved as "follow the team".
    expect(payload.long_hurdle_annual).toBeNull();
    expect(h.updateTeam).not.toHaveBeenCalled();
  });

  it('keeps an untouched own value even when it equals the team value', async () => {
    const team = { ...DEFAULTS, long_hurdle_annual: 0.18 };
    h.fetchMandate.mockResolvedValue(
      response({
        viewer_tier: 'external',
        viewer_user_id: 'ext-1',
        overrides: { long_hurdle_annual: 0.18 },
        effective: team,
        own: { overrides: { long_hurdle_annual: 0.18 }, effective: team, updated_at: null },
      }),
    );
    h.updateMember.mockResolvedValue({ revision: 5, changed: true, overrides: {} });
    renderCard();

    fireEvent.change(await screen.findByTestId('dalton-mandate-input-anchor_stale_days'), {
      target: { value: '30' },
    });
    fireEvent.click(screen.getByTestId('dalton-mandate-save'));
    await waitFor(() => expect(h.updateMember).toHaveBeenCalledTimes(1));
    const payload = h.updateMember.mock.calls[0][1];
    expect(payload.long_hurdle_annual).toBe(0.18);
    expect(payload.anchor_stale_days).toBe(30);
    expect(payload.short_hurdle_annual).toBeNull();
  });

  it('saves a draft under the revision it started from, even after a background refresh', async () => {
    h.fetchMandate
      .mockResolvedValueOnce(response({ revision: 4 }))
      .mockResolvedValue(
        response({ revision: 5, overrides: { short_hurdle_annual: 0.3 }, effective: { ...DEFAULTS, short_hurdle_annual: 0.3 } }),
      );
    h.updateTeam.mockRejectedValue(
      new ApiError('Request failed with status code 409', 'ERR_BAD_REQUEST', {
        status: 409,
        statusText: 'Conflict',
        headers: {},
        data: { code: 'revision_conflict', current_revision: 5 },
      }),
    );
    const { client } = renderCard();

    fireEvent.change(await screen.findByTestId('dalton-mandate-input-long_hurdle_annual'), {
      target: { value: '18' },
    });
    await client.invalidateQueries({ queryKey: queryKeys.dalton.mandate() });
    await waitFor(() => expect(h.fetchMandate).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByTestId('dalton-mandate-save'));
    await waitFor(() => expect(h.updateTeam).toHaveBeenCalledTimes(1));
    expect(h.updateTeam.mock.calls[0][0].expected_revision).toBe(4);
    expect(await screen.findByTestId('dalton-mandate-conflict')).toBeInTheDocument();
  });

  it('offers to follow the team again once an external member has their own set', async () => {
    const team = DEFAULTS;
    h.fetchMandate.mockResolvedValue(
      response({
        viewer_tier: 'external',
        viewer_user_id: 'ext-1',
        own: { overrides: { anchor_stale_days: 30 }, effective: { ...team, anchor_stale_days: 30 }, updated_at: null },
      }),
    );
    h.updateMember.mockResolvedValue({ revision: 5, changed: true, overrides: {} });
    renderCard();

    fireEvent.click(await screen.findByTestId('dalton-mandate-follow-team'));
    await waitFor(() => expect(h.updateMember).toHaveBeenCalledTimes(1));
    const payload = h.updateMember.mock.calls[0][1];
    expect(payload.anchor_stale_days).toBeNull();
    expect(payload.long_hurdle_annual).toBeNull();
  });

  it('asks to refresh on a revision conflict', async () => {
    h.fetchMandate.mockResolvedValue(response());
    h.updateTeam.mockRejectedValue(
      new ApiError('Request failed with status code 409', 'ERR_BAD_REQUEST', {
        status: 409,
        statusText: 'Conflict',
        headers: {},
        data: { code: 'revision_conflict', current_revision: 6 },
      }),
    );
    renderCard();

    fireEvent.change(await screen.findByTestId('dalton-mandate-input-long_hurdle_annual'), {
      target: { value: '18' },
    });
    fireEvent.click(screen.getByTestId('dalton-mandate-save'));
    expect(await screen.findByTestId('dalton-mandate-conflict')).toBeInTheDocument();
  });
});
