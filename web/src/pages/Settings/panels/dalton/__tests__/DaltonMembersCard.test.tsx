import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import { searchableSettings } from '@/pages/Settings/sections';
import { DaltonMembersCard } from '../DaltonMembersCard';
import type {
  DaltonMemberItem,
  DaltonMemberRemovalMode,
  DaltonMemberRemoveResponse,
  DaltonMemberRestoreResponse,
  DaltonMembersListResponse,
  DaltonMemberTier,
  DaltonMemberUpdateResponse,
  DaltonRemovedMemberItem,
} from '@/pages/Settings/utils/daltonApi';

const h = vi.hoisted(() => ({
  callerTier: 'admin' as string | null,
  currentUserId: 'u-admin-1' as string | null,
  isConfirming: false,
  revalidate: vi.fn(async () => undefined),
  fetchMembers: vi.fn<() => Promise<DaltonMembersListResponse>>(),
  updateMemberTier: vi.fn<
    (userId: string, tier: DaltonMemberTier) => Promise<DaltonMemberUpdateResponse>
  >(),
  removeMember: vi.fn<
    (
      userId: string,
      keepData: boolean,
      expectedMode: DaltonMemberRemovalMode,
    ) => Promise<DaltonMemberRemoveResponse>
  >(),
  restoreMember: vi.fn<
    (userId: string, removalId: string) => Promise<DaltonMemberRestoreResponse>
  >(),
}));

vi.mock('@/config/daltonAuth', () => ({
  isDaltonAuth: true,
  isDaltonLocalAuth: false,
  isDaltonSupabaseAuth: true,
}));

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({
    userId: h.currentUserId,
  }),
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
  removeDaltonMember: (
    userId: string,
    keepData: boolean,
    expectedMode: DaltonMemberRemovalMode,
  ) => h.removeMember(userId, keepData, expectedMode),
  restoreDaltonMember: (userId: string, removalId: string) =>
    h.restoreMember(userId, removalId),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => {
      if (!opts) return key;
      if ('name' in opts) {
        return `${key}:${String(opts.name)}${'tier' in opts ? `:${String(opts.tier)}` : ''}`;
      }
      if ('days' in opts) {
        return `${key}:${String(opts.days)}`;
      }
      if ('count' in opts) {
        return `${key}:${String(opts.count)}`;
      }
      return key;
    },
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
    h.currentUserId = 'u-admin-1';
    h.isConfirming = false;
    h.revalidate.mockReset().mockResolvedValue(undefined);
    h.fetchMembers.mockReset().mockResolvedValue({
      members: SAMPLE_MEMBERS,
      removed_members: [],
      internal_transfer_enabled: false,
    });
    h.updateMemberTier.mockReset();
    h.removeMember.mockReset();
    h.restoreMember.mockReset();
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
    expect(bobSelect).toHaveAttribute('data-slot', 'input');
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

  it('displays localized bilingual message for coded PATCH 409 and generic fallback for uncoded 409 while refreshing list', async () => {
    h.updateMemberTier
      .mockRejectedValueOnce(
        new ApiError('Request failed with status code 409', 'ERR_BAD_REQUEST', {
          status: 409,
          statusText: 'Conflict',
          headers: {},
          data: {
            detail: {
              code: 'credential_holder',
              message: '当前成员是团队凭据持有人，请先转移凭据持有人身份后再调整档位。',
            },
          },
        }),
      )
      .mockRejectedValueOnce(
        new ApiError('Request failed with status code 409', 'ERR_BAD_REQUEST', {
          status: 409,
          statusText: 'Conflict',
          headers: {},
          data: { detail: 'uncoded conflict' },
        }),
      );

    renderCard();
    const adminSelect = (await screen.findByTestId(
      'dalton-member-tier-u-admin-1',
    )) as HTMLSelectElement;
    const callsBeforeCoded = h.fetchMembers.mock.calls.length;

    fireEvent.change(adminSelect, { target: { value: 'internal' } });
    fireEvent.click(
      await screen.findByRole('button', { name: 'settings:dalton.members.confirmAction' }),
    );

    expect(await screen.findByTestId('dalton-members-error')).toHaveTextContent(
      'settings:dalton.members.errCredentialHolder',
    );
    await waitFor(() => {
      expect(h.fetchMembers.mock.calls.length).toBeGreaterThan(callsBeforeCoded);
    });

    const callsBeforeUncoded = h.fetchMembers.mock.calls.length;
    fireEvent.change(adminSelect, { target: { value: 'external' } });
    fireEvent.click(
      await screen.findByRole('button', { name: 'settings:dalton.members.confirmAction' }),
    );

    expect(await screen.findByTestId('dalton-members-error')).toHaveTextContent(
      'settings:dalton.members.saveFailed',
    );
    await waitFor(() => {
      expect(h.fetchMembers.mock.calls.length).toBeGreaterThan(callsBeforeUncoded);
    });
  });

  it('revalidates identity and uses localized message for coded 403 error', async () => {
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
      'settings:dalton.members.errAdminRequired',
    );
    expect(h.revalidate).toHaveBeenCalledTimes(1);
  });

  it('disables remove button with tooltips for self, credential holder, and sole admin', async () => {
    // Case 1: two admins — u-admin-1 is self, u-admin-2 is credential holder, u-admin-3 is removable
    h.currentUserId = 'u-admin-1';
    h.fetchMembers.mockResolvedValueOnce({
      members: [
        {
          ...SAMPLE_MEMBERS[0],
          user_id: 'u-admin-1',
          is_credential_holder: false,
        },
        {
          ...SAMPLE_MEMBERS[0],
          user_id: 'u-admin-2',
          name: 'Holder Admin',
          display_name: 'Holder Admin',
          email: 'holder@example.test',
          is_credential_holder: true,
        },
        {
          ...SAMPLE_MEMBERS[0],
          user_id: 'u-admin-3',
          name: 'Other Admin',
          display_name: 'Other Admin',
          email: 'other@example.test',
          is_credential_holder: false,
        },
        SAMPLE_MEMBERS[1],
      ],
      removed_members: [],
      internal_transfer_enabled: false,
    });

    const { unmount } = renderCard();

    const selfBtn = await screen.findByTestId('dalton-member-remove-u-admin-1');
    expect(selfBtn).toBeDisabled();
    expect(selfBtn).toHaveAttribute('title', 'settings:dalton.members.removeDisabledSelf');

    const holderBtn = screen.getByTestId('dalton-member-remove-u-admin-2');
    expect(holderBtn).toBeDisabled();
    expect(holderBtn).toHaveAttribute('title', 'settings:dalton.members.removeDisabledHolder');

    const otherAdminBtn = screen.getByTestId('dalton-member-remove-u-admin-3');
    expect(otherAdminBtn).not.toBeDisabled();

    const internalBtn = screen.getByTestId('dalton-member-remove-u-int-1');
    expect(internalBtn).not.toBeDisabled();

    unmount();

    // Case 2: sole admin (not self, not holder) -> disabled with last-admin reason
    h.currentUserId = 'u-other-session';
    h.fetchMembers.mockResolvedValueOnce({
      members: [
        {
          ...SAMPLE_MEMBERS[0],
          user_id: 'u-sole-admin',
          is_credential_holder: false,
        },
        SAMPLE_MEMBERS[1],
      ],
      removed_members: [],
      internal_transfer_enabled: false,
    });

    renderCard();
    const soleAdminBtn = await screen.findByTestId('dalton-member-remove-u-sole-admin');
    expect(soleAdminBtn).toBeDisabled();
    expect(soleAdminBtn).toHaveAttribute('title', 'settings:dalton.members.removeDisabledLastAdmin');
  });

  it('offers keep-data and 30-day trash for external members and only 30-day trash for internal members', async () => {
    const extMember: DaltonMemberItem = {
      user_id: 'u-ext-1',
      name: 'Guest External',
      email: 'guest@example.test',
      display_name: 'Guest External',
      tier: 'external',
      granted_by: 'u-admin-1',
      updated_at: '2026-12-03T10:00:00Z',
      is_credential_holder: false,
    };
    h.fetchMembers.mockResolvedValue({
      members: [SAMPLE_MEMBERS[0], SAMPLE_MEMBERS[1], extMember],
      removed_members: [],
      internal_transfer_enabled: false,
    });
    h.removeMember.mockResolvedValueOnce({
      removed_member: {
        removal_id: 'rem-ext-1',
        user_id: 'u-ext-1',
        name: 'Guest External',
        email: 'guest@example.test',
        display_name: 'Guest External',
        previous_tier: 'external',
        mode: 'seal_external',
        phase: 'sealed',
        removed_at: '2026-12-07T10:00:00Z',
        purge_after: null,
        days_remaining: null,
      },
    });
    h.removeMember.mockResolvedValueOnce({
      removed_member: {
        removal_id: 'rem-int-1',
        user_id: 'u-int-1',
        name: 'Bob Analyst',
        email: 'bob@example.test',
        display_name: 'Bob Analyst',
        previous_tier: 'internal',
        mode: 'trash_30d',
        phase: 'trashed',
        removed_at: '2026-12-07T10:05:00Z',
        purge_after: '2027-01-06T10:05:00Z',
        days_remaining: 30,
      },
    });

    renderCard();

    // 1. External member dialog shows both keep-data (seal) and trash radio options,
    //    and resets back to default (keep_data=true) whenever reopened after cancel
    fireEvent.click(await screen.findByTestId('dalton-member-remove-u-ext-1'));
    expect(await screen.findByTestId('dalton-member-remove-dialog')).toBeInTheDocument();
    const keepRadio = screen
      .getByTestId('dalton-member-remove-option-keep')
      .querySelector('input[type="radio"]') as HTMLInputElement;
    const trashRadio = screen
      .getByTestId('dalton-member-remove-option-trash')
      .querySelector('input[type="radio"]') as HTMLInputElement;
    expect(keepRadio.checked).toBe(true);
    expect(trashRadio.checked).toBe(false);

    // Switch to trash, cancel, then reopen for the same external member -> resets to keep_data=true
    fireEvent.click(trashRadio);
    expect(trashRadio.checked).toBe(true);
    fireEvent.click(screen.getByTestId('dalton-member-remove-cancel'));

    fireEvent.click(screen.getByTestId('dalton-member-remove-u-ext-1'));
    expect(await screen.findByTestId('dalton-member-remove-dialog')).toBeInTheDocument();
    const reopenedKeepRadio = screen
      .getByTestId('dalton-member-remove-option-keep')
      .querySelector('input[type="radio"]') as HTMLInputElement;
    expect(reopenedKeepRadio.checked).toBe(true);

    // Confirm default keep_data=true (seal)
    fireEvent.click(screen.getByTestId('dalton-member-remove-confirm'));
    await waitFor(() => {
      expect(h.removeMember).toHaveBeenCalledWith('u-ext-1', true, 'seal_external');
    });
    expect(await screen.findByTestId('dalton-members-saved')).toHaveTextContent(
      'settings:dalton.members.removeSuccessSealed:Guest External',
    );

    // 2. Internal member dialog has a single outcome: no radio inputs and no "coming soon" notice
    fireEvent.click(screen.getByTestId('dalton-member-remove-u-int-1'));
    const intDialog = await screen.findByTestId('dalton-member-remove-dialog');
    expect(screen.queryByTestId('dalton-member-remove-option-keep')).not.toBeInTheDocument();
    expect(screen.getByTestId('dalton-member-remove-option-trash')).toBeInTheDocument();
    expect(intDialog.querySelectorAll('input[type="radio"]').length).toBe(0);
    expect(screen.queryByTestId('dalton-member-remove-transfer-soon')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('dalton-member-remove-confirm'));
    await waitFor(() => {
      expect(h.removeMember).toHaveBeenCalledWith('u-int-1', false, 'trash_30d');
    });
    expect(await screen.findByTestId('dalton-members-saved')).toHaveTextContent(
      'settings:dalton.members.removeSuccessTrashed:Bob Analyst',
    );
  });

  it('offers keep-data transfer to the acting admin for internal members when transfer is enabled', async () => {
    h.fetchMembers.mockResolvedValue({
      members: SAMPLE_MEMBERS,
      removed_members: [],
      internal_transfer_enabled: true,
    });
    h.removeMember.mockResolvedValueOnce({
      removed_member: {
        removal_id: 'rem-int-2',
        user_id: 'u-int-1',
        name: 'Bob Analyst',
        email: 'bob@example.test',
        display_name: 'Bob Analyst',
        previous_tier: 'internal',
        mode: 'transfer_to_admin',
        phase: 'transferring',
        removed_at: '2026-12-09T10:00:00Z',
        purge_after: null,
        days_remaining: null,
      },
    });

    renderCard();

    fireEvent.click(await screen.findByTestId('dalton-member-remove-u-int-1'));
    expect(await screen.findByTestId('dalton-member-remove-dialog')).toBeInTheDocument();
    const keepOption = screen.getByTestId('dalton-member-remove-option-keep');
    const trashOption = screen.getByTestId('dalton-member-remove-option-trash');
    const keepRadio = keepOption.querySelector('input[type="radio"]') as HTMLInputElement;
    const trashRadio = trashOption.querySelector('input[type="radio"]') as HTMLInputElement;
    // Internal members default to the 30-day trash; keep-data is an explicit choice.
    expect(keepRadio.checked).toBe(false);
    expect(trashRadio.checked).toBe(true);

    expect(keepOption).toHaveTextContent('settings:dalton.members.removeOptionKeepInternalTitle');
    expect(keepOption).toHaveTextContent('settings:dalton.members.removeOptionKeepInternalDesc');
    expect(keepOption).not.toHaveTextContent('removeOptionKeepExternal');
    const details = screen.getByTestId('dalton-member-remove-transfer-details');
    expect(details).toHaveTextContent('settings:dalton.members.removeOptionKeepInternalTransferred');
    expect(details).toHaveTextContent('settings:dalton.members.removeOptionKeepInternalDeleted');
    expect(details).toHaveTextContent('settings:dalton.members.removeOptionKeepInternalConditions');
    expect(trashOption).toHaveTextContent('settings:dalton.members.removeOptionTrashDescInternal');
    expect(trashOption).not.toHaveTextContent('removeOptionTrashDescExternal');

    fireEvent.click(keepRadio);
    expect(keepRadio.checked).toBe(true);
    fireEvent.click(screen.getByTestId('dalton-member-remove-confirm'));
    await waitFor(() => {
      expect(h.removeMember).toHaveBeenCalledWith('u-int-1', true, 'transfer_to_admin');
    });
    expect(await screen.findByTestId('dalton-members-saved')).toHaveTextContent(
      'settings:dalton.members.removeSuccessTransferring:Bob Analyst',
    );
  });

  it('shows the home hand-back message when keep-data is refused with home_handback_pending', async () => {
    h.fetchMembers.mockResolvedValue({
      members: SAMPLE_MEMBERS,
      removed_members: [],
      internal_transfer_enabled: true,
    });
    h.removeMember.mockRejectedValueOnce(
      new ApiError('Request failed with status code 409', 'ERR_BAD_REQUEST', {
        status: 409,
        statusText: 'Conflict',
        headers: {},
        data: { detail: { code: 'home_handback_pending', message: 'pending' } },
      }),
    );

    renderCard();

    fireEvent.click(await screen.findByTestId('dalton-member-remove-u-int-1'));
    const keepRadio = (await screen.findByTestId('dalton-member-remove-option-keep')).querySelector(
      'input[type="radio"]',
    ) as HTMLInputElement;
    fireEvent.click(keepRadio);
    fireEvent.click(screen.getByTestId('dalton-member-remove-confirm'));
    expect(await screen.findByTestId('dalton-members-error')).toHaveTextContent(
      'settings:dalton.members.errHomeHandbackPending',
    );
  });

  it('renders collapsible trash and sealed section with remaining days, expiring-soon lock, removal_id restore, and 409 refresh', async () => {
    const removedList: DaltonRemovedMemberItem[] = [
      {
        removal_id: 'rem-trash-1',
        user_id: 'u-int-trashed',
        name: 'Trashed Analyst',
        email: 'trashed@example.test',
        display_name: 'Trashed Analyst',
        previous_tier: 'internal',
        mode: 'trash_30d',
        phase: 'trashed',
        removed_at: '2026-12-01T08:00:00Z',
        purge_after: '2026-12-31T08:00:00Z',
        days_remaining: 24,
      },
      {
        removal_id: 'rem-trash-expiring',
        user_id: 'u-int-expiring',
        name: 'Expiring Analyst',
        email: 'expiring@example.test',
        display_name: 'Expiring Analyst',
        previous_tier: 'internal',
        mode: 'trash_30d',
        phase: 'trashed',
        removed_at: '2026-11-01T08:00:00Z',
        purge_after: '2026-12-01T08:00:00Z',
        days_remaining: 0,
      },
      {
        removal_id: 'rem-sealed-1',
        user_id: 'u-ext-sealed',
        name: 'Sealed Guest',
        email: 'sealed@example.test',
        display_name: 'Sealed Guest',
        previous_tier: 'external',
        mode: 'seal_external',
        phase: 'sealed',
        removed_at: '2026-12-02T08:00:00Z',
        purge_after: null,
        days_remaining: null,
      },
    ];
    h.fetchMembers.mockResolvedValue({
      members: SAMPLE_MEMBERS,
      removed_members: removedList,
      internal_transfer_enabled: false,
    });
    h.restoreMember
      .mockResolvedValueOnce({
        member: {
          user_id: 'u-int-trashed',
          name: 'Trashed Analyst',
          email: 'trashed@example.test',
          display_name: 'Trashed Analyst',
          tier: 'internal',
          granted_by: 'u-admin-1',
          updated_at: '2026-12-07T12:00:00Z',
          is_credential_holder: false,
        },
      })
      .mockRejectedValueOnce(
        new ApiError('Request failed with status code 409', 'ERR_BAD_REQUEST', {
          status: 409,
          statusText: 'Conflict',
          headers: {},
          data: { detail: { code: 'record_changed', message: 'Record changed' } },
        }),
      );

    renderCard();

    // Collapsible toggle starts collapsed and keeps mobile tap target
    const toggle = await screen.findByTestId('dalton-removed-members-toggle');
    expect(toggle).toHaveClass('tap-target');
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByTestId('dalton-removed-members-section')).not.toBeInTheDocument();

    // Expand section
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByTestId('dalton-removed-trash-group')).toBeInTheDocument();
    expect(screen.getByTestId('dalton-removed-sealed-group')).toBeInTheDocument();

    // Active trash row displays remaining days and undo button
    const trashRow = screen.getByTestId('dalton-removed-member-row-u-int-trashed');
    expect(trashRow).toHaveTextContent('settings:dalton.members.daysRemaining:24');
    const undoBtn = screen.getByTestId('dalton-member-restore-u-int-trashed');
    expect(undoBtn).toHaveTextContent('settings:dalton.members.undoRemoveAction');

    // Expiring-soon trash row (days_remaining <= 0) shows phaseExpiringSoon and NO undo button
    const expiringRow = screen.getByTestId('dalton-removed-member-row-u-int-expiring');
    expect(expiringRow).toHaveTextContent('settings:dalton.members.phaseExpiringSoon');
    expect(screen.queryByTestId('dalton-member-restore-u-int-expiring')).not.toBeInTheDocument();

    // Sealed row displays sealed badge and restore button
    const sealedRow = screen.getByTestId('dalton-removed-member-row-u-ext-sealed');
    expect(sealedRow).toHaveTextContent('settings:dalton.members.phaseSealed');
    const restoreBtn = screen.getByTestId('dalton-member-restore-u-ext-sealed');
    expect(restoreBtn).toHaveTextContent('settings:dalton.members.restoreMemberAction');

    // Click undo removal -> passes both userId and removal_id
    fireEvent.click(undoBtn);
    await waitFor(() => {
      expect(h.restoreMember).toHaveBeenCalledWith('u-int-trashed', 'rem-trash-1');
    });
    expect(await screen.findByTestId('dalton-members-saved')).toHaveTextContent(
      'settings:dalton.members.restoreSuccess:Trashed Analyst',
    );

    // Click restore on sealed member -> 409 record_changed shows localized error and refreshes list
    const callsBeforeConflict = h.fetchMembers.mock.calls.length;
    fireEvent.click(restoreBtn);
    await waitFor(() => {
      expect(h.restoreMember).toHaveBeenCalledWith('u-ext-sealed', 'rem-sealed-1');
    });
    expect(await screen.findByTestId('dalton-members-error')).toHaveTextContent(
      'settings:dalton.members.errRecordChanged',
    );
    await waitFor(() => {
      expect(h.fetchMembers.mock.calls.length).toBeGreaterThan(callsBeforeConflict);
    });
  });
});
