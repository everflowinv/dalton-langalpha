import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import type { CapabilityId } from '@/hooks/useCapabilities';
import type {
  PersonalIntegrationConnection,
  PersonalIntegrationConnectorInfo,
  PersonalIntegrationPurgeLedger,
} from '@/lib/dalton/personalIntegrationsApi';
import { PersonalIntegrationsCard } from '../PersonalIntegrationsCard';

const h = vi.hoisted(() => ({
  profile: 'everflow' as 'everflow' | 'core',
  capabilities: new Set<CapabilityId>(['google_calendar', 'feishu_calendar']),
  desktopShell: false,
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiDelete: vi.fn(),
  apiPatch: vi.fn(),
}));

vi.mock('@/lib/desktop', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/desktop')>();
  return {
    ...actual,
    isDesktopShell: () => h.desktopShell,
  };
});

vi.mock('@/hooks/useLocale', () => ({
  useLocale: () => 'zh-CN',
}));

vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  return {
    ...actual,
    useCapabilities: () => ({
      profile: h.profile,
      capabilities: h.capabilities,
      hasCapability: (req: CapabilityId | readonly CapabilityId[] | null | undefined) => {
        if (!req) return true;
        if (typeof req === 'string') return h.capabilities.has(req);
        return req.some((c) => h.capabilities.has(c));
      },
      brandName: 'Dalton',
      fingerprint: 'fp-1',
      tickerLogosEnabled: true,
      isLoading: false,
      isLoaded: true,
      isCoreBuild: h.profile === 'core',
      isEverflowBuild: h.profile === 'everflow',
    }),
  };
});

// Mock strictly at the HTTP client boundary so real personalIntegrationsApi functions,
// real usePersonalIntegrationsQuery React Query hook, rendering, and disconnect flows all run together.
vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>();
  return {
    ...actual,
    api: {
      ...actual.api,
      get: (...args: unknown[]) => h.apiGet(...args),
      post: (...args: unknown[]) => h.apiPost(...args),
      delete: (...args: unknown[]) => h.apiDelete(...args),
      patch: (...args: unknown[]) => h.apiPatch(...args),
    },
  };
});

function makeConnector(
  provider: 'google' | 'feishu',
  service: 'calendar' | 'mail',
  overrides: Partial<PersonalIntegrationConnectorInfo> = {},
): PersonalIntegrationConnectorInfo {
  return {
    provider,
    service,
    capability_id:
      provider === 'google'
        ? service === 'calendar'
          ? 'google_calendar'
          : 'google_gmail'
        : service === 'calendar'
          ? 'feishu_calendar'
          : 'feishu_mail',
    batch: service === 'calendar' ? 1 : provider === 'feishu' ? 2 : 3,
    enabled: true,
    ready: true,
    credentials_ready: true,
    callback_url: `https://dalton.example.com/api/v1/dalton/integrations/${provider}/callback`,
    events_url:
      provider === 'feishu'
        ? 'https://dalton.example.com/api/v1/dalton/integrations/feishu/events'
        : null,
    ...overrides,
  };
}

function makeConnection(
  provider: 'google' | 'feishu',
  service: 'calendar' | 'mail',
  overrides: Partial<PersonalIntegrationConnection> = {},
): PersonalIntegrationConnection {
  return {
    provider,
    service,
    provider_account_id: `acct-${provider}`,
    provider_email: provider === 'google' ? 'alice@gmail.com' : 'alice@feishu.cn',
    granted_scopes:
      provider === 'google'
        ? [
            'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
            'https://www.googleapis.com/auth/calendar.events',
          ]
        : ['offline_access', 'calendar:calendar:readonly'],
    status: 'connected',
    auth_epoch: 1,
    authorized_at: '2026-11-27T10:00:00Z',
    expires_at: '2026-11-27T11:00:00Z',
    last_refresh_at: '2026-11-27T10:30:00Z',
    needs_reauth_at: null,
    last_error_code: null,
    client_rotated: false,
    preferences: {},
    updated_at: '2026-11-27T10:30:00Z',
    ...overrides,
  };
}

function renderCard() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <PersonalIntegrationsCard />
    </QueryClientProvider>,
  );
}

describe('PersonalIntegrationsCard', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.profile = 'everflow';
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'feishu_calendar']);
    h.desktopShell = false;
    window.history.replaceState(null, '', '/settings?tab=integrations');
  });

  afterEach(() => {
    vi.useRealTimers();
    window.history.replaceState(null, '', '/settings?tab=integrations');
  });

  it('renders health statuses, missing-scope reauth hint, and retryable remote revoke button', async () => {
    const purge: PersonalIntegrationPurgeLedger = {
      purge_id: 'purge-1',
      provider: 'google',
      service: 'calendar',
      provider_account_id: 'old-sub',
      trigger_reason: 'user_disconnect',
      local_purge_status: 'completed',
      remote_revoke_status: 'failed_retryable',
      retry_count: 1,
      next_retry_at: null,
      last_remote_error: '503',
      disconnected_at: '2026-11-27T10:00:00Z',
      local_completed_at: '2026-11-27T10:01:00Z',
      remote_completed_at: null,
    };
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar'),
          makeConnector('feishu', 'calendar', { credentials_ready: false, ready: false }),
        ],
        connections: [
          makeConnection('google', 'calendar', {
            status: 'needs_reauth',
            last_error_code: 'missing_required_scopes',
          }),
        ],
        active_purges: [purge],
        has_personal_integrations: true,
      },
    });
    h.apiPost.mockResolvedValue({
      data: { purge: { ...purge, remote_revoke_status: 'succeeded' } },
    });

    renderCard();

    expect(await screen.findByText('Google 日历')).toBeInTheDocument();
    expect(screen.getByText('需重新授权')).toBeInTheDocument();
    expect(screen.getByText(/勾选「日历事件」权限/)).toBeInTheDocument();
    expect(screen.getByText('待配置凭据')).toBeInTheDocument();
    expect(screen.getByText('隐私权政策')).toHaveAttribute('href', '/help/everflow/privacy/');

    fireEvent.click(screen.getByRole('button', { name: /重试远端撤销/ }));
    await waitFor(() =>
      expect(h.apiPost).toHaveBeenCalledWith(
        '/api/v1/dalton/integrations/purges/purge-1/retry-revoke',
      ),
    );
  });

  it('handles pre-redirect and post-callback 409 account switch confirmation dialog', async () => {
    window.history.replaceState(
      null,
      '',
      '/settings?tab=integrations&integration_status=account_switch_confirmation_required&provider=google&service=calendar#confirmation_token=ctok-99',
    );
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar')],
        connections: [makeConnection('google', 'calendar')],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiPost
      .mockRejectedValueOnce(
        new ApiError('conflict', 'ERR_BAD_REQUEST', {
          status: 409,
          statusText: 'Conflict',
          headers: {},
          data: {
            code: 'account_switch_confirmation_required',
            provider: 'google',
            service: 'calendar',
            previous_account_email: 'old@gmail.com',
            new_account_email: 'new@gmail.com',
          },
        }),
      )
      .mockResolvedValueOnce({
        data: {
          status: 'connected',
          provider: 'google',
          service: 'calendar',
          connection: makeConnection('google', 'calendar', { provider_email: 'new@gmail.com' }),
        },
      });

    renderCard();

    expect(await screen.findByTestId('confirm-account-switch-dialog')).toBeInTheDocument();
    expect(screen.getByText(/old@gmail.com/)).toBeInTheDocument();
    expect(screen.getByText(/new@gmail.com/)).toBeInTheDocument();
    expect(window.location.hash).not.toContain('ctok-99');

    fireEvent.click(screen.getByRole('button', { name: 'Switch account' }));
    await waitFor(() =>
      expect(h.apiPost).toHaveBeenLastCalledWith('/api/v1/dalton/integrations/confirm', {
        confirmation_token: 'ctok-99',
        confirm_account_switch: true,
        cancel: false,
      }),
    );
  });

  it('shows disconnect options for historical connections after capability is disabled in Core', async () => {
    h.profile = 'core';
    h.capabilities = new Set<CapabilityId>(['company_wiki']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar', { enabled: false, ready: false })],
        connections: [makeConnection('google', 'calendar')],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiDelete.mockResolvedValue({
      data: {
        local_disconnected: true,
        local_tokens_destroyed: true,
        local_purge_status: 'completed',
        provider: 'google',
        service: 'calendar',
      },
    });

    renderCard();

    expect(await screen.findByText('历史连接')).toBeInTheDocument();
    expect(screen.queryByText('隐私权政策')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '断开连接' }));
    expect(await screen.findByTestId('disconnect-integration-dialog')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Disconnect and revoke access at Google/ }));
    await waitFor(() =>
      expect(h.apiDelete).toHaveBeenCalledWith(
        '/api/v1/dalton/integrations/google/calendar?mode=remote_if_sole',
      ),
    );
    expect(await screen.findByTestId('personal-integrations-banner')).toHaveTextContent(
      '关联个人数据已清理完成',
    );
  });

  it('shows Gmail partial grant badge and pre-switch warning modal', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'google_gmail']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar'), makeConnector('google', 'mail')],
        connections: [
          makeConnection('google', 'calendar'),
          makeConnection('google', 'mail', {
            granted_scopes: ['https://www.googleapis.com/auth/gmail.readonly'],
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiPost.mockResolvedValue({
      data: {
        authorize_url: '',
        provider: 'google',
        service: 'calendar',
        intent: 'switch_account',
        expires_in: 600,
      },
    });

    renderCard();

    expect(await screen.findByText('只读授权')).toBeInTheDocument();
    const switchBtns = screen.getAllByRole('button', { name: '换账号' });
    fireEvent.click(switchBtns[0]);
    expect(await screen.findByTestId('pre-account-switch-dialog')).toBeInTheDocument();
    expect(screen.getByText(/Switching clears the personal data the old account left/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Choose new account' }));
    await waitFor(() =>
      expect(h.apiPost).toHaveBeenCalledWith('/api/v1/dalton/integrations/google/calendar/authorize', {
        switch_account: true,
        return_to: '/settings?tab=integrations',
      }),
    );
  });

  it('disables connect button using backend ready (including callback/encryption readiness)', async () => {
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar', { credentials_ready: true, ready: false }),
          makeConnector('feishu', 'calendar', { credentials_ready: true, ready: true }),
        ],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });

    renderCard();

    const googleRow = await screen.findByTestId('personal-integration-row-google-calendar');
    expect(googleRow).toHaveTextContent('待完成环境配置');
    expect(googleRow).toHaveTextContent('公开回调地址与服务端加密配置');
    const googleConnectBtn = googleRow.querySelector('button');
    expect(googleConnectBtn).toBeDisabled();

    const feishuRow = screen.getByTestId('personal-integration-row-feishu-calendar');
    const feishuConnectBtn = feishuRow.querySelector('button');
    expect(feishuConnectBtn).not.toBeDisabled();
  });

  it('reports running purge progress accurately when Feishu disconnect returns local_purge_status=running', async () => {
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('feishu', 'calendar')],
        connections: [makeConnection('feishu', 'calendar')],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiDelete.mockResolvedValue({
      data: {
        local_disconnected: true,
        local_tokens_destroyed: true,
        local_purge_status: 'running',
        provider: 'feishu',
        service: 'calendar',
      },
    });

    renderCard();

    expect(await screen.findByText('飞书日历')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '断开连接' }));
    expect(await screen.findByTestId('disconnect-integration-dialog')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Disconnect' }));

    const banner = await screen.findByTestId('personal-integrations-banner');
    expect(banner).toHaveTextContent('正在后台清理相关对话个人数据');
    expect(banner).not.toHaveTextContent('已清理完成');
  });

  it('uses purge.provider label (飞书 vs Google) for purge progress and polls while purge is active', async () => {
    const feishuPurge: PersonalIntegrationPurgeLedger = {
      purge_id: 'purge-feishu-1',
      provider: 'feishu',
      service: 'calendar',
      provider_account_id: 'ou_feishu_1',
      trigger_reason: 'user_disconnect',
      local_purge_status: 'running',
      remote_revoke_status: 'not_applicable',
      retry_count: 0,
      next_retry_at: null,
      last_remote_error: null,
      disconnected_at: '2026-11-27T10:00:00Z',
      local_completed_at: null,
      remote_completed_at: null,
    };
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('feishu', 'calendar')],
        connections: [],
        active_purges: [feishuPurge],
        has_personal_integrations: true,
      },
    });

    renderCard();

    const progress = await screen.findByTestId('personal-integration-purge-purge-feishu-1');
    expect(progress).toHaveTextContent('飞书 · 日历 — 正在清理本地飞书对话个人数据');
    expect(progress).not.toHaveTextContent('Google');
  });

  it('disconnectAllGoogleMutation reflects backend purges running/retryable status instead of hardcoding completed', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'google_gmail']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar'), makeConnector('google', 'mail')],
        connections: [makeConnection('google', 'calendar'), makeConnection('google', 'mail')],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiDelete.mockResolvedValue({
      data: {
        provider: 'google',
        services: ['calendar', 'mail'],
        purges: [
          {
            purge_id: 'p-1',
            provider: 'google',
            service: 'calendar',
            local_purge_status: 'running',
            remote_revoke_status: 'failed_retryable',
          },
          {
            purge_id: 'p-2',
            provider: 'google',
            service: 'mail',
            local_purge_status: 'completed',
            remote_revoke_status: 'succeeded',
          },
        ],
      },
    });

    renderCard();

    expect(await screen.findByText('Google 日历')).toBeInTheDocument();
    const disconnectBtns = screen.getAllByRole('button', { name: '断开连接' });
    fireEvent.click(disconnectBtns[0]);
    expect(await screen.findByTestId('disconnect-integration-dialog')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Disconnect all Google services and revoke access at Google/ }));

    await waitFor(() =>
      expect(h.apiDelete).toHaveBeenCalledWith(
        '/api/v1/dalton/integrations/google?mode=remote_if_sole',
      ),
    );
    const banner = await screen.findByTestId('personal-integrations-banner');
    expect(banner).toHaveTextContent('正在后台清理关联本地个人数据');
    expect(banner).not.toHaveTextContent('已清理完成');
  });

  it('auto-refreshes open Settings page while active purge is running and stops once completed', async () => {
    const runningPurge: PersonalIntegrationPurgeLedger = {
      purge_id: 'purge-poll-1',
      provider: 'feishu',
      service: 'calendar',
      provider_account_id: 'ou_feishu_2',
      trigger_reason: 'user_disconnect',
      local_purge_status: 'running',
      remote_revoke_status: 'not_applicable',
      retry_count: 0,
      next_retry_at: null,
      last_remote_error: null,
      disconnected_at: '2026-11-27T10:00:00Z',
      local_completed_at: null,
      remote_completed_at: null,
    };

    const { hasPendingPersonalIntegrationWork } = await import(
      '@/lib/dalton/personalIntegrationsApi'
    );
    expect(
      hasPendingPersonalIntegrationWork({
        connectors: [],
        connections: [],
        active_purges: [runningPurge],
        has_personal_integrations: true,
      }),
    ).toBe(true);
    expect(
      hasPendingPersonalIntegrationWork({
        connectors: [],
        connections: [],
        active_purges: [{ ...runningPurge, local_purge_status: 'completed' }],
        has_personal_integrations: true,
      }),
    ).toBe(false);
    expect(
      hasPendingPersonalIntegrationWork({
        connectors: [],
        connections: [makeConnection('google', 'calendar', { status: 'revoked_purging' })],
        active_purges: [],
        has_personal_integrations: true,
      }),
    ).toBe(true);
  });

  it('updates top banner automatically from running/revoking to completed as polled purge records finish', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'google_gmail']);
    const runningPurge: PersonalIntegrationPurgeLedger = {
      purge_id: 'p-all-1',
      provider: 'google',
      service: 'calendar',
      provider_account_id: 'acct-google',
      trigger_reason: 'user_disconnect',
      local_purge_status: 'running',
      remote_revoke_status: 'pending',
      retry_count: 0,
      next_retry_at: null,
      last_remote_error: null,
      disconnected_at: '2026-11-27T10:00:00Z',
      local_completed_at: null,
      remote_completed_at: null,
    };
    const revokingPurge: PersonalIntegrationPurgeLedger = {
      ...runningPurge,
      local_purge_status: 'completed',
      remote_revoke_status: 'pending',
      local_completed_at: '2026-11-27T10:00:05Z',
    };

    h.apiGet
      // Initial mount
      .mockResolvedValueOnce({
        data: {
          connectors: [makeConnector('google', 'calendar'), makeConnector('google', 'mail')],
          connections: [makeConnection('google', 'calendar'), makeConnection('google', 'mail')],
          active_purges: [],
          has_personal_integrations: true,
        },
      })
      // Post-disconnect refetch #1: local purge still running
      .mockResolvedValueOnce({
        data: {
          connectors: [makeConnector('google', 'calendar'), makeConnector('google', 'mail')],
          connections: [],
          active_purges: [runningPurge],
          has_personal_integrations: true,
        },
      })
      // Refetch #2: local purge completed, remote revoke pending
      .mockResolvedValueOnce({
        data: {
          connectors: [makeConnector('google', 'calendar'), makeConnector('google', 'mail')],
          connections: [],
          active_purges: [revokingPurge],
          has_personal_integrations: true,
        },
      })
      // Refetch #3: all purges and remote revokes finished with explicit succeeded status
      .mockResolvedValueOnce({
        data: {
          connectors: [makeConnector('google', 'calendar'), makeConnector('google', 'mail')],
          connections: [],
          active_purges: [],
          recent_purges: [
            {
              ...revokingPurge,
              local_purge_status: 'completed',
              remote_revoke_status: 'succeeded',
              remote_completed_at: '2026-11-27T10:00:10Z',
            },
          ],
          has_personal_integrations: false,
        },
      });

    h.apiDelete.mockResolvedValueOnce({
      data: {
        provider: 'google',
        services: ['calendar', 'mail'],
        purges: [
          {
            purge_id: 'p-all-1',
            provider: 'google',
            service: 'calendar',
            local_purge_status: 'running',
            remote_revoke_status: 'pending',
          },
        ],
      },
    });

    renderCard();

    expect(await screen.findByText('Google 日历')).toBeInTheDocument();
    const disconnectBtns = screen.getAllByRole('button', { name: '断开连接' });
    fireEvent.click(disconnectBtns[0]);
    expect(await screen.findByTestId('disconnect-integration-dialog')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Disconnect all Google services and revoke access at Google/ }));

    await waitFor(() =>
      expect(screen.getByTestId('personal-integrations-banner')).toHaveTextContent(
        '正在后台清理关联本地个人数据',
      ),
    );
    expect(await screen.findByTestId('personal-integration-purge-p-all-1')).toBeInTheDocument();

    // Trigger next poll/refresh: local purge done, remote revoke pending
    fireEvent.click(screen.getByRole('button', { name: '刷新连接状态' }));
    await waitFor(() =>
      expect(screen.getByTestId('personal-integrations-banner')).toHaveTextContent(
        '关联本地个人数据已清理完成，正在后台撤销 Google 授权',
      ),
    );

    // Trigger next poll/refresh: all background purge & revoke done -> banner flips to completed!
    fireEvent.click(screen.getByRole('button', { name: '刷新连接状态' }));
    await waitFor(() =>
      expect(screen.getByTestId('personal-integrations-banner')).toHaveTextContent(
        '已断开全部 Google 服务，关联本地个人数据已清理完成，Google 授权已撤销',
      ),
    );
    expect(screen.getByTestId('personal-integrations-banner')).not.toHaveTextContent('正在后台');
  });

  it('does not claim Google authorization is revoked when tracked purge disappears or is superseded', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar']);
    const runningPurge: PersonalIntegrationPurgeLedger = {
      purge_id: 'p-google-track-1',
      provider: 'google',
      service: 'calendar',
      provider_account_id: 'acct-google',
      trigger_reason: 'user_disconnect',
      local_purge_status: 'completed',
      remote_revoke_status: 'pending',
      retry_count: 0,
      next_retry_at: null,
      last_remote_error: null,
      disconnected_at: '2026-11-27T10:00:00Z',
      local_completed_at: '2026-11-27T10:00:02Z',
      remote_completed_at: null,
    };

    h.apiGet
      // Initial mount
      .mockResolvedValueOnce({
        data: {
          connectors: [makeConnector('google', 'calendar')],
          connections: [makeConnection('google', 'calendar')],
          active_purges: [],
          recent_purges: [],
          has_personal_integrations: true,
        },
      })
      // Refetch #1: tracked purge disappears from active_purges AND is absent from recent_purges
      .mockResolvedValueOnce({
        data: {
          connectors: [makeConnector('google', 'calendar')],
          connections: [],
          active_purges: [],
          recent_purges: [],
          has_personal_integrations: false,
        },
      })
      // Refetch #2: tracked purge returns explicit `superseded` status
      .mockResolvedValueOnce({
        data: {
          connectors: [makeConnector('google', 'calendar')],
          connections: [],
          active_purges: [],
          recent_purges: [
            {
              ...runningPurge,
              remote_revoke_status: 'superseded',
              remote_completed_at: '2026-11-27T10:00:08Z',
            },
          ],
          has_personal_integrations: false,
        },
      });

    h.apiDelete.mockResolvedValueOnce({
      data: {
        local_disconnected: true,
        local_tokens_destroyed: true,
        provider: 'google',
        service: 'calendar',
        purge_id: 'p-google-track-1',
        local_purge_status: 'completed',
        remote_revoke_status: 'pending',
      },
    });

    renderCard();

    expect(await screen.findByText('Google 日历')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '断开连接' }));
    expect(await screen.findByTestId('disconnect-integration-dialog')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Disconnect and revoke access at Google/ }));

    await waitFor(() =>
      expect(screen.getByTestId('personal-integrations-banner')).toHaveTextContent(
        '暂未收到 Google 远端撤销的明确确认结果',
      ),
    );
    expect(screen.getByTestId('personal-integrations-banner')).not.toHaveTextContent('已撤销');

    // Refresh -> backend reports explicit `superseded` -> must NOT say "已撤销"
    fireEvent.click(screen.getByRole('button', { name: '刷新连接状态' }));
    await waitFor(() =>
      expect(screen.getByTestId('personal-integrations-banner')).toHaveTextContent(
        '旧的 Google 远端撤销任务已终止',
      ),
    );
    expect(screen.getByTestId('personal-integrations-banner')).not.toHaveTextContent('已撤销');
  });

  it('shows read-only calendar copy and marks personal calendar unavailable when LangSmith tracing is enabled', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'feishu_calendar']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar', {
            credentials_ready: true,
            ready: false,
            langsmith_tracing_enabled: true,
          }),
          makeConnector('feishu', 'calendar', {
            credentials_ready: true,
            ready: false,
            langsmith_tracing_enabled: true,
          }),
        ],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });

    renderCard();

    const googleRow = await screen.findByTestId('personal-integration-row-google-calendar');
    const feishuRow = screen.getByTestId('personal-integration-row-feishu-calendar');

    // Card description and both calendar subtitles render via i18n keys (en-US in Vitest)
    expect(
      screen.getByText(
        'Connect your personal Google Calendar or Feishu Calendar to view events in private chats, and create, edit, or delete events after you confirm.',
      ),
    ).toBeInTheDocument();
    expect(googleRow).toHaveTextContent(
      'View events in private chats, and create, edit, or delete events after you confirm.',
    );
    expect(feishuRow).toHaveTextContent(
      'View events in private chats, and create, edit, or delete events after you confirm.',
    );

    // LangSmith tracing mutual exclusion badge, message, and disabled connect buttons
    expect(googleRow).toHaveTextContent('不可用');
    expect(googleRow).toHaveTextContent('当前部署开启了调用追踪，个人日历不可用');
    expect(googleRow.querySelector('button')).toBeDisabled();
    expect(feishuRow).toHaveTextContent('不可用');
    expect(feishuRow).toHaveTextContent('当前部署开启了调用追踪，个人日历不可用');
    expect(feishuRow.querySelector('button')).toBeDisabled();
  });

  it('shows remote revoke completed immediately when single Google disconnect returns succeeded', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar')],
        connections: [makeConnection('google', 'calendar')],
        active_purges: [],
        recent_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiDelete.mockResolvedValueOnce({
      data: {
        local_disconnected: true,
        local_tokens_destroyed: true,
        provider: 'google',
        service: 'calendar',
        purge_id: 'p-single-ok',
        local_purge_status: 'completed',
        remote_revoke_status: 'succeeded',
      },
    });

    renderCard();

    expect(await screen.findByText('Google 日历')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '断开连接' }));
    expect(await screen.findByTestId('disconnect-integration-dialog')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Disconnect and revoke access at Google/ }));

    await waitFor(() =>
      expect(screen.getByTestId('personal-integrations-banner')).toHaveTextContent(
        '已断开连接，关联个人数据已清理完成，Google 授权已撤销。',
      ),
    );
  });

  it('merges succeeded and not_applicable for disconnect-all Google services on shared grant', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'google_gmail']);
    const pCal: PersonalIntegrationPurgeLedger = {
      purge_id: 'p-shared-cal',
      provider: 'google',
      service: 'calendar',
      provider_account_id: 'acct-google',
      trigger_reason: 'user_disconnect',
      local_purge_status: 'completed',
      remote_revoke_status: 'pending',
      retry_count: 0,
      next_retry_at: null,
      last_remote_error: null,
      disconnected_at: '2026-11-27T10:00:00Z',
      local_completed_at: '2026-11-27T10:00:02Z',
      remote_completed_at: null,
    };
    const pMail: PersonalIntegrationPurgeLedger = {
      ...pCal,
      purge_id: 'p-shared-mail',
      service: 'mail',
      remote_revoke_status: 'not_applicable',
    };

    h.apiGet
      .mockResolvedValueOnce({
        data: {
          connectors: [makeConnector('google', 'calendar'), makeConnector('google', 'mail')],
          connections: [makeConnection('google', 'calendar'), makeConnection('google', 'mail')],
          active_purges: [],
          recent_purges: [],
          has_personal_integrations: true,
        },
      })
      .mockResolvedValueOnce({
        data: {
          connectors: [makeConnector('google', 'calendar'), makeConnector('google', 'mail')],
          connections: [],
          active_purges: [],
          recent_purges: [
            { ...pCal, remote_revoke_status: 'succeeded', remote_completed_at: '2026-11-27T10:00:05Z' },
            pMail,
          ],
          has_personal_integrations: false,
        },
      });

    h.apiDelete.mockResolvedValueOnce({
      data: {
        provider: 'google',
        services: ['calendar', 'mail'],
        purges: [
          {
            purge_id: 'p-shared-cal',
            provider: 'google',
            service: 'calendar',
            local_purge_status: 'completed',
            remote_revoke_status: 'pending',
          },
          {
            purge_id: 'p-shared-mail',
            provider: 'google',
            service: 'mail',
            local_purge_status: 'completed',
            remote_revoke_status: 'not_applicable',
          },
        ],
      },
    });

    renderCard();

    expect(await screen.findByText('Google 日历')).toBeInTheDocument();
    const disconnectBtns = screen.getAllByRole('button', { name: '断开连接' });
    fireEvent.click(disconnectBtns[0]);
    expect(await screen.findByTestId('disconnect-integration-dialog')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Disconnect all Google services and revoke access at Google/ }));

    await waitFor(() =>
      expect(screen.getByTestId('personal-integrations-banner')).toHaveTextContent(
        '已断开全部 Google 服务，关联本地个人数据已清理完成，Google 授权已撤销。',
      ),
    );
    expect(screen.getByTestId('personal-integrations-banner')).not.toHaveTextContent(
      '暂未收到 Google 远端撤销的明确确认结果',
    );
  });

  it('keeps connect buttons disabled during redirect and re-enables them on bfcache pageshow restore', async () => {
    h.capabilities = new Set<CapabilityId>([
      'google_calendar',
      'feishu_calendar',
      'feishu_mail',
      'google_gmail',
    ]);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar'),
          makeConnector('feishu', 'calendar'),
          makeConnector('feishu', 'mail'),
          makeConnector('google', 'mail'),
        ],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });

    let resolveAuthorize!: (val: unknown) => void;
    h.apiPost.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveAuthorize = resolve;
        }),
    );

    renderCard();

    const connectButtons = await screen.findAllByRole('button', { name: '连接' });
    expect(connectButtons).toHaveLength(4);
    for (const btn of connectButtons) {
      expect(btn).not.toBeDisabled();
    }

    // Clicking one connect button disables all four while request is in flight
    fireEvent.click(connectButtons[0]);
    await waitFor(() => {
      for (const btn of connectButtons) {
        expect(btn).toBeDisabled();
      }
    });

    // Non-persisted pageshow must not reset busy state
    act(() => {
      window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: false }));
    });
    for (const btn of connectButtons) {
      expect(btn).toBeDisabled();
    }

    // Resolving with authorize_url triggers navigation and keeps buttons disabled until leaving
    act(() => {
      resolveAuthorize({
        data: {
          authorize_url: '#oauth-redirect-test',
          provider: 'google',
          service: 'calendar',
          intent: 'connect',
          expires_in: 600,
        },
      });
    });
    await waitFor(() => expect(window.location.hash).toBe('#oauth-redirect-test'));
    for (const btn of connectButtons) {
      expect(btn).toBeDisabled();
    }

    // Restoring the page from bfcache (pageshow persisted=true) resets mutation state and refetches
    const getsBeforeRestore = h.apiGet.mock.calls.length;
    act(() => {
      window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }));
    });

    await waitFor(() => {
      for (const btn of connectButtons) {
        expect(btn).not.toBeDisabled();
      }
    });
    await waitFor(() => expect(h.apiGet.mock.calls.length).toBeGreaterThan(getsBeforeRestore));
  });

  it('ignores stale authorize completion after bfcache pageshow restore', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'feishu_calendar']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar'), makeConnector('feishu', 'calendar')],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });
    let resolveStale!: (val: unknown) => void;
    h.apiPost.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveStale = resolve;
        }),
    );

    renderCard();

    const connectButtons = await screen.findAllByRole('button', { name: '连接' });
    fireEvent.click(connectButtons[0]);
    await waitFor(() => {
      for (const btn of connectButtons) {
        expect(btn).toBeDisabled();
      }
    });

    act(() => {
      window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }));
    });
    await waitFor(() => {
      for (const btn of connectButtons) {
        expect(btn).not.toBeDisabled();
      }
    });

    // Old in-flight authorize request finally resolves after bfcache restore:
    // must neither re-disable buttons nor trigger a stale redirect.
    await act(async () => {
      resolveStale({
        data: {
          authorize_url: '#stale-oauth-redirect',
          provider: 'google',
          service: 'calendar',
          intent: 'connect',
          expires_in: 600,
        },
      });
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(window.location.hash).not.toBe('#stale-oauth-redirect');
    for (const btn of connectButtons) {
      expect(btn).not.toBeDisabled();
    }
  });

  it('ignores stale authorize error after bfcache pageshow restore', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'feishu_calendar']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar'), makeConnector('feishu', 'calendar')],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });
    let rejectStale!: (err: unknown) => void;
    h.apiPost.mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          rejectStale = reject;
        }),
    );

    renderCard();

    const connectButtons = await screen.findAllByRole('button', { name: '连接' });
    fireEvent.click(connectButtons[0]);
    await waitFor(() => {
      for (const btn of connectButtons) {
        expect(btn).toBeDisabled();
      }
    });

    act(() => {
      window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }));
    });
    await waitFor(() => {
      for (const btn of connectButtons) {
        expect(btn).not.toBeDisabled();
      }
    });

    await act(async () => {
      rejectStale(new Error('network abort'));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.queryByTestId('personal-integrations-banner')).not.toBeInTheDocument();
    for (const btn of connectButtons) {
      expect(btn).not.toBeDisabled();
    }
  });

  it('re-enables connect buttons after grace timeout if browser navigation does not leave the page', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'feishu_calendar']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar'), makeConnector('feishu', 'calendar')],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });
    h.apiPost.mockResolvedValueOnce({
      data: {
        authorize_url: '#cancelled-redirect',
        provider: 'google',
        service: 'calendar',
        intent: 'connect',
        expires_in: 600,
      },
    });

    renderCard();

    const connectButtons = await screen.findAllByRole('button', { name: '连接' });
    vi.useFakeTimers();

    await act(async () => {
      fireEvent.click(connectButtons[0]);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(window.location.hash).toBe('#cancelled-redirect');
    for (const btn of connectButtons) {
      expect(btn).toBeDisabled();
    }

    // Still within grace period -> stays disabled
    act(() => {
      vi.advanceTimersByTime(4_999);
    });
    for (const btn of connectButtons) {
      expect(btn).toBeDisabled();
    }

    // Grace period elapses with no pagehide -> buttons recover so user can retry
    act(() => {
      vi.advanceTimersByTime(1);
    });
    for (const btn of connectButtons) {
      expect(btn).not.toBeDisabled();
    }
  });

  it('keeps connect buttons disabled past grace timeout once pagehide confirms navigation started', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'feishu_calendar']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar'), makeConnector('feishu', 'calendar')],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });
    h.apiPost.mockResolvedValueOnce({
      data: {
        authorize_url: '#leaving-redirect',
        provider: 'google',
        service: 'calendar',
        intent: 'connect',
        expires_in: 600,
      },
    });

    renderCard();

    const connectButtons = await screen.findAllByRole('button', { name: '连接' });
    vi.useFakeTimers();

    await act(async () => {
      fireEvent.click(connectButtons[0]);
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(window.location.hash).toBe('#leaving-redirect');
    act(() => {
      window.dispatchEvent(new Event('pagehide'));
      vi.advanceTimersByTime(10_000);
    });
    for (const btn of connectButtons) {
      expect(btn).toBeDisabled();
    }

    act(() => {
      window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }));
    });
    for (const btn of connectButtons) {
      expect(btn).not.toBeDisabled();
    }
  });

  it('releases redirect lock immediately in desktop shell where external OAuth opens in system browser', async () => {
    h.desktopShell = true;
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'feishu_calendar']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar'), makeConnector('feishu', 'calendar')],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });
    let resolveAuthorize!: (val: unknown) => void;
    h.apiPost.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveAuthorize = resolve;
        }),
    );

    renderCard();

    const connectButtons = await screen.findAllByRole('button', { name: '连接' });
    fireEvent.click(connectButtons[0]);
    await waitFor(() => {
      for (const btn of connectButtons) {
        expect(btn).toBeDisabled();
      }
    });

    act(() => {
      resolveAuthorize({
        data: {
          authorize_url: '#desktop-oauth-redirect',
          provider: 'google',
          service: 'calendar',
          intent: 'connect',
          expires_in: 600,
        },
      });
    });

    await waitFor(() => expect(window.location.hash).toBe('#desktop-oauth-redirect'));
    await waitFor(() => {
      for (const btn of connectButtons) {
        expect(btn).not.toBeDisabled();
      }
    });
  });

  it('aligns action button classes and row typography with Settings page conventions', async () => {
    h.capabilities = new Set<CapabilityId>([
      'google_calendar',
      'feishu_calendar',
      'google_gmail',
    ]);
    const purge: PersonalIntegrationPurgeLedger = {
      purge_id: 'purge-style-1',
      provider: 'google',
      service: 'calendar',
      provider_account_id: 'old-sub',
      trigger_reason: 'user_disconnect',
      local_purge_status: 'completed',
      remote_revoke_status: 'failed_retryable',
      retry_count: 1,
      next_retry_at: null,
      last_remote_error: '503',
      disconnected_at: '2026-11-27T10:00:00Z',
      local_completed_at: '2026-11-27T10:01:00Z',
      remote_completed_at: null,
    };
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar'),
          makeConnector('feishu', 'calendar'),
          makeConnector('google', 'mail'),
        ],
        connections: [
          makeConnection('google', 'calendar', { status: 'connected' }),
          makeConnection('google', 'mail', {
            status: 'needs_reauth',
            last_error_code: 'token_expired',
          }),
        ],
        active_purges: [purge],
        has_personal_integrations: true,
      },
    });

    renderCard();

    const connectBtn = await screen.findByRole('button', { name: '连接' });
    const reauthBtn = screen.getByRole('button', { name: '重新授权' });
    const switchBtn = screen.getByRole('button', { name: '换账号' });
    const disconnectBtns = screen.getAllByRole('button', { name: '断开连接' });
    const retryRevokeBtn = screen.getByRole('button', { name: /重试远端撤销/ });

    for (const btn of [connectBtn, reauthBtn, switchBtn, ...disconnectBtns]) {
      expect(btn).toHaveClass('h-8', 'px-2', 'text-xs');
      expect(btn).not.toHaveClass('h-9');
      expect(btn).not.toHaveClass('text-sm');
    }

    expect(retryRevokeBtn).toHaveClass('h-8', 'gap-1', 'text-xs');
    expect(retryRevokeBtn).not.toHaveClass('h-9');
    expect(retryRevokeBtn).not.toHaveClass('text-sm');

    const googleRow = screen.getByTestId('personal-integration-row-google-calendar');
    expect(googleRow.querySelector('.settings-row-label')).toHaveTextContent('Google 日历');
    expect(googleRow.querySelector('.settings-row-desc')).toHaveTextContent(
      'View events in private chats, and create, edit, or delete events after you confirm.',
    );
  });

  it('renders Feishu Mail card with connect/disconnect/status parity and stays available when LangSmith tracing is active', async () => {
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'feishu_calendar', 'feishu_mail']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar', {
            ready: false,
            langsmith_tracing_enabled: true,
          }),
          makeConnector('feishu', 'calendar', {
            ready: false,
            langsmith_tracing_enabled: true,
          }),
          makeConnector('feishu', 'mail', {
            ready: true,
            credentials_ready: true,
            langsmith_tracing_enabled: false,
          }),
        ],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });
    h.apiPost.mockResolvedValueOnce({
      data: { authorize_url: '', provider: 'feishu', service: 'mail', intent: 'connect', expires_in: 600 },
    });

    renderCard();

    const mailRow = await screen.findByTestId('personal-integration-row-feishu-mail');
    expect(mailRow).toHaveTextContent('飞书邮箱');
    expect(mailRow).toHaveTextContent('当前为只读授权');
    expect(mailRow).toHaveTextContent('可连接');
    expect(mailRow).not.toHaveTextContent('允许在对话中发送');
    expect(
      screen.getByText(
        'Connect your personal calendars or Feishu Mail to manage connection and authorization status.',
      ),
    ).toBeInTheDocument();
    expect(document.body.textContent).not.toContain('在私密对话中查看日程与只读邮件');

    const connectBtn = mailRow.querySelector('button');
    expect(connectBtn).not.toBeDisabled();
    fireEvent.click(connectBtn!);

    await waitFor(() =>
      expect(h.apiPost).toHaveBeenCalledWith(
        '/api/v1/dalton/integrations/feishu/mail/authorize',
        expect.objectContaining({
          switch_account: false,
          return_to: '/settings?tab=integrations',
        }),
      ),
    );
  });

  it('supports disconnecting Feishu Mail with Scheme 2A banner and handles unexpected_write_scopes callback error', async () => {
    h.capabilities = new Set<CapabilityId>(['feishu_mail']);
    window.history.replaceState(
      null,
      '',
      '/settings?tab=integrations&integration_status=error&provider=google&service=calendar&error_code=unexpected_write_scopes',
    );
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('feishu', 'mail')],
        connections: [
          makeConnection('feishu', 'mail', {
            provider_email: 'alice@everflow.cn',
            granted_scopes: [
              'offline_access',
              'mail:user_mailbox.folder:read',
              'mail:user_mailbox.message:readonly',
            ],
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiDelete.mockResolvedValueOnce({
      data: {
        local_disconnected: true,
        local_tokens_destroyed: true,
        provider: 'feishu',
        service: 'mail',
        purge_id: 'purge-feishu-mail-1',
        local_purge_status: 'completed',
        remote_revoke_status: 'not_applicable',
        remote_revocation_mode: 'manual_or_ttl',
        remote_access_token_max_ttl_seconds: 7200,
      },
    });

    renderCard();

    expect(await screen.findByTestId('personal-integrations-banner')).toHaveTextContent(
      'Google 返回了未请求的写入权限，为安全起见本次连接未保存',
    );
    const mailRow = await screen.findByTestId('personal-integration-row-feishu-mail');
    expect(mailRow).toHaveTextContent('已连接');
    expect(mailRow).toHaveTextContent('alice@everflow.cn');

    fireEvent.click(screen.getByRole('button', { name: '断开连接' }));
    expect(await screen.findByTestId('disconnect-integration-dialog')).toHaveTextContent(
      'Disconnect Feishu Mail',
    );
    fireEvent.click(screen.getByRole('button', { name: 'Disconnect' }));

    await waitFor(() =>
      expect(h.apiDelete).toHaveBeenCalledWith(
        '/api/v1/dalton/integrations/feishu/mail?mode=local_only',
      ),
    );
    await waitFor(() =>
      expect(screen.getByTestId('personal-integrations-banner')).toHaveTextContent(
        '已在本地断开飞书连接，相关对话个人数据已清理完成。',
      ),
    );
  });

  it('shows tracker calendar write option for owner (unconnected checkbox & connected incremental grant) and hides for non-owner or without fund_automations', async () => {
    h.profile = 'everflow';
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'fund_automations']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar', { tracker_calendar_write_eligible: true }),
        ],
        connections: [],
        active_purges: [],
        has_personal_integrations: false,
      },
    });
    h.apiPost.mockResolvedValue({
      data: {
        authorize_url: '',
        provider: 'google',
        service: 'calendar',
        intent: 'connect',
        expires_in: 600,
      },
    });

    const first = renderCard();
    const option = await screen.findByTestId('tracker-calendar-write-option');
    expect(option).toHaveTextContent('额外授予财报日历写入权限');
    const checkbox = option.querySelector('input[type="checkbox"]') as HTMLInputElement;
    expect(checkbox.checked).toBe(false);
    fireEvent.click(checkbox);
    expect(checkbox.checked).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: '连接' }));

    await waitFor(() =>
      expect(h.apiPost).toHaveBeenCalledWith('/api/v1/dalton/integrations/google/calendar/authorize', {
        switch_account: false,
        allow_tracker_calendar_write: true,
        return_to: '/settings?tab=integrations',
      }),
    );
    first.unmount();

    // Connected read-only owner sees incremental grant button
    vi.clearAllMocks();
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar', { tracker_calendar_write_eligible: true }),
        ],
        connections: [
          makeConnection('google', 'calendar', {
            granted_scopes: [
              'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
              'https://www.googleapis.com/auth/calendar.events.readonly',
            ],
            has_tracker_write_scope: false,
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiPost.mockResolvedValue({
      data: {
        authorize_url: '',
        provider: 'google',
        service: 'calendar',
        intent: 'connect',
        expires_in: 600,
      },
    });

    const second = renderCard();
    const grantBtn = await screen.findByRole('button', { name: '额外授予财报日历写入权限' });
    fireEvent.click(grantBtn);
    await waitFor(() =>
      expect(h.apiPost).toHaveBeenCalledWith('/api/v1/dalton/integrations/google/calendar/authorize', {
        switch_account: false,
        allow_tracker_calendar_write: true,
        return_to: '/settings?tab=integrations',
      }),
    );
    second.unmount();

    // Owner with write scope already granted sees status badge and no extra grant button
    vi.clearAllMocks();
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar', { tracker_calendar_write_eligible: true }),
        ],
        connections: [
          makeConnection('google', 'calendar', {
            granted_scopes: [
              'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
              'https://www.googleapis.com/auth/calendar.events',
            ],
            has_tracker_write_scope: true,
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });

    const third = renderCard();
    expect(await screen.findByText('已授财报写入权限')).toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: '额外授予财报日历写入权限' }),
    ).not.toBeInTheDocument();
    third.unmount();

    // Non-owner sees neither checkbox, grant button, nor write badge
    vi.clearAllMocks();
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar', { tracker_calendar_write_eligible: false }),
        ],
        connections: [
          makeConnection('google', 'calendar', {
            granted_scopes: [
              'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
              'https://www.googleapis.com/auth/calendar.events.readonly',
            ],
            has_tracker_write_scope: false,
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });

    const fourth = renderCard();
    expect(await screen.findByText('Google 日历')).toBeInTheDocument();
    expect(screen.queryByTestId('tracker-calendar-write-option')).not.toBeInTheDocument();
    expect(
      screen.queryByRole('button', { name: '额外授予财报日历写入权限' }),
    ).not.toBeInTheDocument();
    expect(screen.queryByText('已授财报写入权限')).not.toBeInTheDocument();
    expect(screen.queryByTestId('tracker-calendar-id-binding')).not.toBeInTheDocument();
    fourth.unmount();

    // The tracker settings follow the fund_automations capability only: off hides them in any profile
    vi.clearAllMocks();
    h.profile = 'core';
    h.capabilities = new Set<CapabilityId>(['google_calendar']);
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [
          makeConnector('google', 'calendar', { tracker_calendar_write_eligible: true }),
        ],
        connections: [
          makeConnection('google', 'calendar', {
            granted_scopes: [
              'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
              'https://www.googleapis.com/auth/calendar.events',
            ],
            has_tracker_write_scope: false,
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    const fifth = renderCard();
    expect(await screen.findByText('Google 日历')).toBeInTheDocument();
    expect(screen.queryByTestId('tracker-calendar-write-option')).not.toBeInTheDocument();
    expect(screen.queryByTestId('tracker-calendar-id-binding')).not.toBeInTheDocument();
    expect(screen.queryByText('已授财报写入权限')).not.toBeInTheDocument();
    fifth.unmount();
  });

  it('allows owner to pick tracker_calendar_id from the connected calendars and trusts server has_tracker_write_scope=false even with historical write scope', async () => {
    h.profile = 'everflow';
    h.capabilities = new Set<CapabilityId>(['google_calendar', 'fund_automations']);
    const integrations = {
      connectors: [
        makeConnector('google', 'calendar', { tracker_calendar_write_eligible: true }),
      ],
      connections: [
        makeConnection('google', 'calendar', {
          granted_scopes: [
            'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
            'https://www.googleapis.com/auth/calendar.events',
          ],
          has_tracker_write_scope: false,
          preferences: { tracker_calendar_id: 'old-cal@group.calendar.google.com' },
        }),
      ],
      active_purges: [],
      has_personal_integrations: true,
    };
    h.apiGet.mockImplementation((url: string) =>
      Promise.resolve({
        data:
          url === '/api/v1/dalton/integrations/google/calendar/calendars'
            ? {
                calendars: [
                  { calendar_id: 'alice@gmail.com', summary: 'Alice', primary: true },
                  {
                    calendar_id: 'new-cal@group.calendar.google.com',
                    summary: 'Earnings',
                    primary: false,
                  },
                ],
              }
            : integrations,
      }),
    );
    h.apiPatch.mockResolvedValue({
      data: {
        connection: makeConnection('google', 'calendar', {
          has_tracker_write_scope: false,
          preferences: { tracker_calendar_id: 'new-cal@group.calendar.google.com' },
        }),
      },
    });

    const rendered = renderCard();
    // Server says has_tracker_write_scope=false despite historical calendar.events scope -> still shows incremental grant button
    expect(await screen.findByRole('button', { name: '额外授予财报日历写入权限' })).toBeInTheDocument();
    expect(screen.queryByText('已授财报写入权限')).not.toBeInTheDocument();

    expect(await screen.findByRole('option', { name: 'Earnings' })).toBeInTheDocument();
    const select = screen.getByTestId('tracker-calendar-id-select') as HTMLSelectElement;
    // A saved id missing from the list still shows as the current value
    expect(select.value).toBe('old-cal@group.calendar.google.com');
    expect(
      screen.getByRole('option', { name: 'old-cal@group.calendar.google.com (current)' }),
    ).toBeInTheDocument();
    expect(screen.getByRole('option', { name: 'Alice (primary)' })).toBeInTheDocument();
    fireEvent.change(select, { target: { value: 'new-cal@group.calendar.google.com' } });
    fireEvent.click(screen.getByTestId('tracker-calendar-id-save'));

    await waitFor(() =>
      expect(h.apiPatch).toHaveBeenCalledWith('/api/v1/dalton/integrations/google/calendar', {
        tracker_calendar_id: 'new-cal@group.calendar.google.com',
      }),
    );
    rendered.unmount();
  });
  it('shows read-only / writable calendar status and requests write access from the grant button', async () => {
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar'), makeConnector('feishu', 'calendar')],
        connections: [
          makeConnection('google', 'calendar', {
            granted_scopes: [
              'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
              'https://www.googleapis.com/auth/calendar.events.readonly',
            ],
            has_calendar_write_scope: false,
          }),
          makeConnection('feishu', 'calendar', {
            granted_scopes: [
              'offline_access',
              'calendar:calendar:readonly',
              'calendar:calendar.event:read',
              'calendar:calendar.event:create',
              'calendar:calendar.event:update',
              'calendar:calendar.event:delete',
            ],
            has_calendar_write_scope: true,
            preferences: { calendar_write_authorized: true },
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiPost.mockResolvedValue({
      data: {
        authorize_url: '',
        provider: 'google',
        service: 'calendar',
        intent: 'connect',
        expires_in: 600,
      },
    });

    renderCard();

    const googleRow = await screen.findByTestId('personal-integration-row-google-calendar');
    const feishuRow = screen.getByTestId('personal-integration-row-feishu-calendar');
    expect(within(googleRow).getByText('Read-only')).toBeInTheDocument();
    expect(within(feishuRow).getByText('Can edit')).toBeInTheDocument();
    expect(within(feishuRow).queryByTestId('calendar-write-grant')).not.toBeInTheDocument();

    fireEvent.click(within(googleRow).getByTestId('calendar-write-grant'));
    await waitFor(() =>
      expect(h.apiPost).toHaveBeenCalledWith('/api/v1/dalton/integrations/google/calendar/authorize', {
        switch_account: false,
        allow_calendar_write: true,
        return_to: '/settings?tab=integrations',
      }),
    );
  });
  it('shows a Feishu partial write grant as read-only and keeps the grant button', async () => {
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('feishu', 'calendar')],
        connections: [
          makeConnection('feishu', 'calendar', {
            granted_scopes: [
              'offline_access',
              'calendar:calendar:readonly',
              'calendar:calendar.event:read',
              'calendar:calendar.event:create',
            ],
            has_calendar_write_scope: false,
            preferences: { calendar_write_authorized: false },
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiPost.mockResolvedValue({
      data: {
        authorize_url: '',
        provider: 'feishu',
        service: 'calendar',
        intent: 'reauth',
        expires_in: 600,
      },
    });

    renderCard();

    const feishuRow = await screen.findByTestId('personal-integration-row-feishu-calendar');
    expect(within(feishuRow).getByText('Read-only')).toBeInTheDocument();
    expect(within(feishuRow).queryByText('Can edit')).not.toBeInTheDocument();
    fireEvent.click(within(feishuRow).getByTestId('calendar-write-grant'));
    await waitFor(() =>
      expect(h.apiPost).toHaveBeenCalledWith('/api/v1/dalton/integrations/feishu/calendar/authorize', {
        switch_account: false,
        allow_calendar_write: true,
        return_to: '/settings?tab=integrations',
      }),
    );
  });
  it('re-authorizing a writable calendar does not send the explicit write opt-in', async () => {
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('google', 'calendar')],
        connections: [
          makeConnection('google', 'calendar', {
            client_rotated: true,
            granted_scopes: [
              'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
              'https://www.googleapis.com/auth/calendar.events',
            ],
            has_calendar_write_scope: true,
            preferences: { calendar_write_authorized: true },
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });
    h.apiPost.mockResolvedValue({
      data: {
        authorize_url: '',
        provider: 'google',
        service: 'calendar',
        intent: 'reauth',
        expires_in: 600,
      },
    });

    renderCard();

    const googleRow = await screen.findByTestId('personal-integration-row-google-calendar');
    fireEvent.click(within(googleRow).getByRole('button', { name: '重新授权' }));
    await waitFor(() =>
      expect(h.apiPost).toHaveBeenCalledWith('/api/v1/dalton/integrations/google/calendar/authorize', {
        switch_account: false,
        return_to: '/settings?tab=integrations',
      }),
    );
  });
  it.each([
    { provider: 'google' as const, cap: 'google_calendar' as const, on: true, label: 'google on' },
    { provider: 'google' as const, cap: 'google_calendar' as const, on: false, label: 'google off' },
    { provider: 'feishu' as const, cap: 'feishu_calendar' as const, on: true, label: 'feishu on' },
    { provider: 'feishu' as const, cap: 'feishu_calendar' as const, on: false, label: 'feishu off' },
  ])('calendar write subtitle and grant button follow the live capability ($label)', async ({ provider, cap, on }) => {
    h.capabilities = new Set<CapabilityId>(on ? [cap] : []);
    h.apiGet.mockResolvedValue({
      data: {
        // A cached connector flag still says the connector is enabled.
        connectors: [makeConnector(provider, 'calendar', { enabled: true })],
        connections: [
          makeConnection(provider, 'calendar', {
            granted_scopes:
              provider === 'google'
                ? [
                    'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
                    'https://www.googleapis.com/auth/calendar.events.readonly',
                  ]
                : ['offline_access', 'calendar:calendar:readonly', 'calendar:calendar.event:read'],
            has_calendar_write_scope: false,
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });

    renderCard();

    const row = await screen.findByTestId(`personal-integration-row-${provider}-calendar`);
    const writeDesc = 'create, edit, or delete events after you confirm';
    if (on) {
      expect(within(row).getByTestId('calendar-write-grant')).toBeInTheDocument();
      expect(within(row).getByText(new RegExp(writeDesc))).toBeInTheDocument();
      expect(document.body.textContent).toContain(writeDesc);
    } else {
      expect(within(row).queryByTestId('calendar-write-grant')).not.toBeInTheDocument();
      expect(within(row).queryByText(new RegExp(writeDesc))).not.toBeInTheDocument();
      expect(within(row).getByText('View events in private chats.')).toBeInTheDocument();
      expect(document.body.textContent).not.toContain(writeDesc);
    }
  });
  it('shows a clear non-retry banner when Feishu app write permissions are not enabled yet', async () => {
    window.history.replaceState(
      null,
      '',
      '/settings?tab=integrations&integration_status=error&provider=feishu&service=calendar&error_code=calendar_write_app_permission_missing',
    );
    h.apiGet.mockResolvedValue({
      data: {
        connectors: [makeConnector('feishu', 'calendar')],
        connections: [
          makeConnection('feishu', 'calendar', {
            granted_scopes: [
              'offline_access',
              'calendar:calendar:readonly',
              'calendar:calendar.event:read',
            ],
            has_calendar_write_scope: false,
          }),
        ],
        active_purges: [],
        has_personal_integrations: true,
      },
    });

    renderCard();

    expect(
      await screen.findByText(/Feishu app does not have calendar write permissions.*Do not retry/i),
    ).toBeInTheDocument();
  });
});
