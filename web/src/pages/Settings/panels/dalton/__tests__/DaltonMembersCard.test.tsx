import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import { searchableSettings } from '@/pages/Settings/sections';
import { DaltonMembersCard } from '../DaltonMembersCard';
import type {
  DaltonMemberItem,
  DaltonMembersListResponse,
  DaltonMemberTier,
  DaltonMemberUpdateResponse,
} from '@/pages/Settings/utils/daltonApi';

const h = vi.hoisted(() => ({
  callerTier: 'admin' as string | null,
  isConfirming: false,
  revalidate: vi.fn(async () => undefined),
  fetchMembers: vi.fn<() => Promise<DaltonMembersListResponse>>(),
  updateMemberTier: vi.fn<
    (userId: string, tier: DaltonMemberTier) => Promise<DaltonMemberUpdateResponse>
  >(),
}));

vi.mock('@/config/daltonAuth', () => ({
  isDaltonAuth: true,
  isDaltonLocalAuth: false,
  isDaltonSupabaseAuth: true,
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => {
    const buildSnapshot = () => {
      const tier = h.callerTier ?? 'unknown';
      const ready = tier === 'admin' || tier === 'internal' || tier === 'external';
      return {
        tier: ready ? tier : 'unknown',
        status: ready ? 'ready' : 'error',
        authMode: ready ? 'supabase' : null,
        isPlatform: false,
        isKnown: ready,
        isConfirming: h.isConfirming,
        isMultiUserAuth: ready,
        isSingleUserOss: false,
        isAdmin: ready && tier === 'admin',
        isInternal: ready && (tier === 'admin' || tier === 'internal'),
        isExternal: ready && tier === 'external',
        canActAsOwner: ready && (tier === 'admin' || tier === 'internal'),
        canPublishPublic: ready && tier === 'admin',
        canInvite: ready && (tier === 'admin' || tier === 'internal'),
        isTeamCredentialsShared: true,
        canManageCredentials: ready && tier === 'admin',
        isPm: ready && tier === 'admin',
        colleagueSharingEnabled: false,
      };
    };
    return {
      ...buildSnapshot(),
      getLatestIdentity: () => buildSnapshot(),
      isConfirmingNow: () => h.isConfirming,
      revalidate: h.revalidate,
    };
  },
}));

vi.mock('@/hooks/useLocale', () => ({
  useLocale: () => 'zh-CN',
}));

vi.mock('@/pages/Settings/utils/daltonApi', () => ({
  fetchDaltonMembers: () => h.fetchMembers(),
  updateDaltonMemberTier: (userId: string, tier: DaltonMemberTier) =>
    h.updateMemberTier(userId, tier),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) =>
      opts && 'name' in opts
        ? `${key}:${String(opts.name)}${'tier' in opts ? `:${String(opts.tier)}` : ''}`
        : key,
  }),
}));

const SAMPLE_MEMBERS: DaltonMemberItem[] = [
  {
    user_id: 'u-admin-1',
    name: 'Alice Admin',
    email: 'alice@example.test',
    display_name: 'Alice Admin',
    tier: 'admin',
    granted_by: 'env_import',
    updated_at: '2026-12-01T08:00:00Z',
    is_credential_holder: true,
  },
  {
    user_id: 'u-int-1',
    name: 'Bob Analyst',
    email: 'bob@example.test',
    display_name: 'Bob Analyst',
    tier: 'internal',
    granted_by: 'u-admin-1',
    updated_at: '2026-12-02T09:00:00Z',
    is_credential_holder: false,
  },
];

function renderCard() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <DaltonMembersCard />
    </QueryClientProvider>,
  );
}

describe('DaltonMembersCard', () => {
  beforeEach(() => {
    h.callerTier = 'admin';
    h.isConfirming = false;
    h.revalidate.mockReset().mockResolvedValue(undefined);
    h.fetchMembers.mockReset().mockResolvedValue({ members: SAMPLE_MEMBERS });
    h.updateMemberTier.mockReset();
  });

  it('does not render for non-admin callers and only appears in searchableSettings for admins', () => {
    h.callerTier = 'internal';
    renderCard();
    expect(screen.queryByTestId('dalton-members-card')).not.toBeInTheDocument();
    expect(h.fetchMembers).not.toHaveBeenCalled();

    const adminAnchors = searchableSettings(false, { callerTier: 'admin' }).map((s) => s.anchor);
    const internalAnchors = searchableSettings(false, { callerTier: 'internal' }).map(
      (s) => s.anchor,
    );
    expect(adminAnchors).toContain('dalton-members');
    expect(internalAnchors).not.toContain('dalton-members');
  });

  it('lists members, confirms before updating tier, and submits after confirmation', async () => {
    h.updateMemberTier.mockResolvedValueOnce({
      member: {
        ...SAMPLE_MEMBERS[1],
        tier: 'external',
        granted_by: 'u-admin-1',
      },
    });

    renderCard();

    expect(await screen.findByTestId('dalton-member-row-u-admin-1')).toBeInTheDocument();
    expect(screen.getByText('settings:dalton.members.credentialHolderBadge')).toBeInTheDocument();
    expect(screen.getByTestId('dalton-member-row-u-int-1')).toBeInTheDocument();

    const bobSelect = screen.getByTestId('dalton-member-tier-u-int-1') as HTMLSelectElement;
    expect(bobSelect.value).toBe('internal');

    // Selecting a new tier opens confirmation dialog without calling the API immediately
    fireEvent.change(bobSelect, { target: { value: 'external' } });
    expect(h.updateMemberTier).not.toHaveBeenCalled();
    expect(
      await screen.findByText('settings:dalton.members.confirmToExternal:Bob Analyst'),
    ).toBeInTheDocument();

    // Cancel closes the dialog without calling the API
    fireEvent.click(screen.getByRole('button', { name: 'settings:dalton.members.cancelAction' }));
    expect(h.updateMemberTier).not.toHaveBeenCalled();

    // Re-select and confirm
    fireEvent.change(bobSelect, { target: { value: 'external' } });
    const confirmBtn = await screen.findByRole('button', {
      name: 'settings:dalton.members.confirmAction',
    });
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      expect(h.updateMemberTier).toHaveBeenCalledWith('u-int-1', 'external');
    });
    expect(await screen.findByTestId('dalton-members-saved')).toBeInTheDocument();
  });

  it('displays backend 409 explanation when last-admin or credential-holder protection blocks demotion', async () => {
    h.updateMemberTier.mockRejectedValueOnce(
      new ApiError('Request failed with status code 409', 'ERR_BAD_REQUEST', {
        status: 409,
        statusText: 'Conflict',
        headers: {},
        data: { detail: '当前成员是团队凭据持有人，请先转移凭据持有人身份后再调整档位。' },
      }),
    );

    renderCard();
    const adminSelect = (await screen.findByTestId(
      'dalton-member-tier-u-admin-1',
    )) as HTMLSelectElement;

    fireEvent.change(adminSelect, { target: { value: 'internal' } });
    const confirmBtn = await screen.findByRole('button', {
      name: 'settings:dalton.members.confirmAction',
    });
    fireEvent.click(confirmBtn);

    expect(await screen.findByTestId('dalton-members-error')).toHaveTextContent(
      '当前成员是团队凭据持有人，请先转移凭据持有人身份后再调整档位。',
    );
  });

  it('revalidates identity on 403 error', async () => {
    h.updateMemberTier.mockRejectedValueOnce(
      new ApiError('Request failed with status code 403', 'ERR_BAD_REQUEST', {
        status: 403,
        statusText: 'Forbidden',
        headers: {},
        data: { detail: { code: 'admin_required', message: 'Administrator privileges are required.' } },
      }),
    );

    renderCard();
    const bobSelect = (await screen.findByTestId(
      'dalton-member-tier-u-int-1',
    )) as HTMLSelectElement;

    fireEvent.change(bobSelect, { target: { value: 'admin' } });
    fireEvent.click(
      await screen.findByRole('button', { name: 'settings:dalton.members.confirmAction' }),
    );

    expect(await screen.findByTestId('dalton-members-error')).toHaveTextContent(
      'Administrator privileges are required.',
    );
    expect(h.revalidate).toHaveBeenCalledTimes(1);
  });
});
