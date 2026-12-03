import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import i18n from '@/i18n';
import {
  DaltonMcpGrantsCard,
  DaltonMcpPatsCard,
  OAuthMcpConsentPage,
  type McpPatCreateResponse,
  type McpPatRecord,
} from '../McpOAuthViews';

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  delete: vi.fn(),
  copyText: vi.fn<(text: string) => Promise<void>>(),
}));

vi.mock('@/api/client', () => ({
  api: {
    get: (...args: unknown[]) => mocks.get(...args),
    post: (...args: unknown[]) => mocks.post(...args),
    delete: (...args: unknown[]) => mocks.delete(...args),
  },
}));

vi.mock('@/lib/clipboard', () => ({
  copyText: (text: string) => mocks.copyText(text),
}));

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ isInitialized: true, isLoggedIn: true }),
}));

function renderPatsCard() {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  const utils = render(
    <QueryClientProvider client={queryClient}>
      <DaltonMcpPatsCard />
    </QueryClientProvider>,
  );
  return { ...utils, queryClient };
}

function renderGrantsCard() {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <DaltonMcpGrantsCard />
    </QueryClientProvider>,
  );
}

function renderConsentPage(initialEntry = '/oauth/mcp/consent?req_id=req-test-1') {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <QueryClientProvider client={queryClient}>
        <OAuthMcpConsentPage />
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

describe('DaltonMcpPatsCard', () => {
  beforeEach(() => {
    mocks.get.mockReset();
    mocks.post.mockReset();
    mocks.delete.mockReset();
    mocks.copyText.mockReset();
    mocks.copyText.mockResolvedValue(undefined);
  });

  afterEach(async () => {
    await i18n.changeLanguage('en-US');
  });

  it('defaults to read-only scopes, keeps plaintext out of React Query cache, and dismisses it', async () => {
    const existing: McpPatRecord[] = [];
    const created: McpPatCreateResponse = {
      id: 'pat-101',
      name: 'Claude Code',
      token: 'dmcp_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA',
      token_prefix: 'dmcp_AAA',
      scopes: ['agent:read', 'data:read'],
      created_at: '2026-12-03T12:00:00Z',
      last_used_at: null,
      expires_at: '2027-03-03T12:00:00Z',
    };

    mocks.get
      .mockResolvedValueOnce({ data: { pats: existing } })
      .mockResolvedValueOnce({
        data: {
          pats: [
            {
              id: created.id,
              name: created.name,
              token_prefix: created.token_prefix,
              scopes: created.scopes,
              created_at: created.created_at,
              last_used_at: null,
              expires_at: created.expires_at,
            },
          ],
        },
      });
    mocks.post.mockResolvedValueOnce({ data: created });

    const { queryClient } = renderPatsCard();

    // Wait for initial empty list load.
    await waitFor(() => {
      expect(mocks.get).toHaveBeenCalledWith('/api/v1/oauth/mcp/pats');
    });

    // Open create form and verify default scopes are strictly agent:read and data:read.
    fireEvent.click(screen.getByRole('button', { name: /New token|生成令牌/i }));
    const form = screen.getByTestId('mcp-pat-create-form');
    expect(form).toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: 'agent:read' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'data:read' })).toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'agent:run' })).not.toBeChecked();
    expect(screen.getByRole('checkbox', { name: 'workspace:write' })).not.toBeChecked();

    // Fill token name.
    const nameInput = screen.getByLabelText(/Token name|令牌名称/i);
    fireEvent.change(nameInput, { target: { value: 'Claude Code' } });

    // Choose 90 days expiry.
    const expirySelect = screen.getByLabelText(/Expiration|有效期/i);
    fireEvent.change(expirySelect, { target: { value: '90' } });

    // Submit form with default scopes.
    fireEvent.click(screen.getByRole('button', { name: /Create token|确认生成/i }));

    await waitFor(() => {
      expect(mocks.post).toHaveBeenCalledWith('/api/v1/oauth/mcp/pats', {
        name: 'Claude Code',
        scopes: ['agent:read', 'data:read'],
        expires_in_days: 90,
      });
    });

    // One-time plaintext token is shown in component state.
    const plaintextEl = await screen.findByTestId('mcp-pat-plaintext-token');
    expect(plaintextEl).toHaveTextContent(created.token);

    // React Query mutation & query caches retain metadata only—never the plaintext token.
    const mutations = queryClient.getMutationCache().getAll();
    expect(mutations.length).toBeGreaterThan(0);
    const createdMeta = mutations[0]?.state.data as Record<string, unknown> | undefined;
    expect(createdMeta?.id).toBe(created.id);
    expect(createdMeta?.token_prefix).toBe(created.token_prefix);
    expect(createdMeta).not.toHaveProperty('token');
    for (const m of mutations) {
      expect(JSON.stringify(m.state.data ?? null)).not.toContain(created.token);
    }
    for (const q of queryClient.getQueryCache().getAll()) {
      expect(JSON.stringify(q.state.data ?? null)).not.toContain(created.token);
    }

    // Copy button copies exact plaintext token.
    fireEvent.click(screen.getByRole('button', { name: /Copy token|复制令牌/i }));
    await waitFor(() => {
      expect(mocks.copyText).toHaveBeenCalledWith(created.token);
    });

    // Dismissing hides the plaintext token while the list row shows only the prefix.
    fireEvent.click(screen.getByRole('button', { name: /Done|我已保存/i }));
    expect(screen.queryByTestId('mcp-pat-plaintext-token')).not.toBeInTheDocument();

    const row = await screen.findByTestId('mcp-pat-row-pat-101');
    expect(row).toHaveTextContent('Claude Code');
    expect(row).toHaveTextContent('dmcp_AAA…');
    expect(row).not.toHaveTextContent(created.token);
  });

  it('requires confirmation dialog showing token name before revoking a PAT', async () => {
    const initialPat: McpPatRecord = {
      id: 'pat-202',
      name: 'Cursor CLI',
      token_prefix: 'dmcp_XYZ',
      scopes: ['agent:read'],
      created_at: '2026-12-01T10:00:00Z',
      last_used_at: '2026-12-02T10:00:00Z',
      expires_at: null,
    };

    mocks.get
      .mockResolvedValueOnce({ data: { pats: [initialPat] } })
      .mockResolvedValueOnce({ data: { pats: [] } });
    mocks.delete.mockResolvedValueOnce({ data: { revoked: true, id: 'pat-202' } });

    renderPatsCard();

    const row = await screen.findByTestId('mcp-pat-row-pat-202');
    expect(row).toHaveTextContent('Cursor CLI');
    expect(row).toHaveTextContent('dmcp_XYZ…');

    // Clicking Revoke opens ConfirmDialog showing the token name instead of calling API directly.
    fireEvent.click(screen.getByTestId('mcp-pat-revoke-pat-202'));
    expect(mocks.delete).not.toHaveBeenCalled();

    const dialog = await screen.findByRole('dialog');
    expect(dialog).toHaveTextContent('Cursor CLI');

    // Canceling closes the dialog without revoking.
    fireEvent.click(screen.getByRole('button', { name: /Cancel|取消/i }));
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    });
    expect(mocks.delete).not.toHaveBeenCalled();

    // Confirming calls DELETE and removes the row.
    fireEvent.click(screen.getByTestId('mcp-pat-revoke-pat-202'));
    await screen.findByRole('dialog');
    fireEvent.click(screen.getByRole('button', { name: /Revoke token|确认吊销/i }));

    await waitFor(() => {
      expect(mocks.delete).toHaveBeenCalledWith('/api/v1/oauth/mcp/pats/pat-202');
    });

    await waitFor(() => {
      expect(screen.queryByTestId('mcp-pat-row-pat-202')).not.toBeInTheDocument();
    });
  });

  it('sends expires_in_days=null when No expiration is chosen and supports opting into write scopes', async () => {
    mocks.get.mockResolvedValue({ data: { pats: [] } });
    mocks.post.mockResolvedValueOnce({
      data: {
        id: 'pat-303',
        name: 'SDK Forever',
        token: 'dmcp_BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB',
        token_prefix: 'dmcp_BBB',
        scopes: ['agent:read', 'data:read', 'agent:run', 'workspace:write'],
        created_at: '2026-12-03T12:00:00Z',
        last_used_at: null,
        expires_at: null,
      },
    });

    renderPatsCard();
    await waitFor(() => {
      expect(mocks.get).toHaveBeenCalledTimes(1);
    });

    fireEvent.click(screen.getByRole('button', { name: /New token|生成令牌/i }));
    fireEvent.change(screen.getByLabelText(/Token name|令牌名称/i), {
      target: { value: 'SDK Forever' },
    });
    fireEvent.click(screen.getByRole('checkbox', { name: 'agent:run' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'workspace:write' }));
    fireEvent.change(screen.getByLabelText(/Expiration|有效期/i), {
      target: { value: 'never' },
    });
    fireEvent.click(screen.getByRole('button', { name: /Create token|确认生成/i }));

    await waitFor(() => {
      expect(mocks.post).toHaveBeenCalledWith('/api/v1/oauth/mcp/pats', {
        name: 'SDK Forever',
        scopes: ['agent:read', 'data:read', 'agent:run', 'workspace:write'],
        expires_in_days: null,
      });
    });
  });

  it('validates non-empty name and at least one scope before submitting', async () => {
    mocks.get.mockResolvedValue({ data: { pats: [] } });
    renderPatsCard();
    await waitFor(() => {
      expect(mocks.get).toHaveBeenCalledTimes(1);
    });

    fireEvent.click(screen.getByRole('button', { name: /New token|生成令牌/i }));
    fireEvent.click(screen.getByRole('button', { name: /Create token|确认生成/i }));
    expect(mocks.post).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText(/Token name|令牌名称/i), {
      target: { value: 'Empty Scopes' },
    });
    for (const scope of ['agent:read', 'data:read']) {
      fireEvent.click(screen.getByRole('checkbox', { name: scope }));
    }
    fireEvent.click(screen.getByRole('button', { name: /Create token|确认生成/i }));
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it('maps API errors by status/code to localized messages instead of showing raw backend English', async () => {
    const existingPat: McpPatRecord = {
      id: 'pat-404',
      name: 'Stale Token',
      token_prefix: 'dmcp_OLD',
      scopes: ['agent:read'],
      created_at: '2026-12-01T10:00:00Z',
      last_used_at: null,
      expires_at: null,
    };
    mocks.get.mockResolvedValue({ data: { pats: [existingPat] } });
    mocks.post.mockRejectedValueOnce({
      response: { status: 403, data: { detail: 'Account must be an active member' } },
    });
    mocks.delete.mockRejectedValueOnce({
      response: { status: 404, data: { detail: 'Personal access token not found' } },
    });

    renderPatsCard();
    await screen.findByTestId('mcp-pat-row-pat-404');

    // Create failure: 403 maps to localized permissionRequired instead of raw backend English.
    fireEvent.click(screen.getByRole('button', { name: /New token|生成令牌/i }));
    fireEvent.change(screen.getByLabelText(/Token name|令牌名称/i), {
      target: { value: 'Blocked Token' },
    });
    fireEvent.click(screen.getByRole('button', { name: /Create token|确认生成/i }));

    await waitFor(() => {
      expect(
        screen.getByText(/Additional account permissions are needed|当前账号需要相应操作权限/i),
      ).toBeInTheDocument();
    });
    expect(screen.queryByText(/Account must be an active member/i)).not.toBeInTheDocument();

    // Revoke failure: 404 maps to localized revokeNotFound instead of raw backend English.
    fireEvent.click(screen.getByTestId('mcp-pat-revoke-pat-404'));
    await screen.findByRole('dialog');
    fireEvent.click(screen.getByRole('button', { name: /Revoke token|确认吊销/i }));

    await waitFor(() => {
      expect(
        screen.getByText(/already been removed|该令牌已失效或已移除/i),
      ).toBeInTheDocument();
    });
    expect(screen.queryByText(/Personal access token not found/i)).not.toBeInTheDocument();
  });

  it('resets the create form to default read-only scopes when canceled via either cancel button', async () => {
    mocks.get.mockResolvedValue({ data: { pats: [] } });
    renderPatsCard();
    await waitFor(() => {
      expect(mocks.get).toHaveBeenCalledTimes(1);
    });

    // Open form, mutate all fields, and cancel via the bottom form cancel button.
    fireEvent.click(screen.getByRole('button', { name: /New token|生成令牌/i }));
    let form = screen.getByTestId('mcp-pat-create-form');
    fireEvent.change(within(form).getByLabelText(/Token name|令牌名称/i), {
      target: { value: 'Draft One' },
    });
    fireEvent.click(within(form).getByRole('checkbox', { name: 'data:read' }));
    fireEvent.click(within(form).getByRole('checkbox', { name: 'agent:run' }));
    fireEvent.click(within(form).getByRole('checkbox', { name: 'workspace:write' }));
    fireEvent.change(within(form).getByLabelText(/Expiration|有效期/i), {
      target: { value: 'never' },
    });

    fireEvent.click(within(form).getByRole('button', { name: /Cancel|取消/i }));
    expect(screen.queryByTestId('mcp-pat-create-form')).not.toBeInTheDocument();

    // Re-open and confirm form reset to only agent:read and data:read.
    fireEvent.click(screen.getByRole('button', { name: /New token|生成令牌/i }));
    form = screen.getByTestId('mcp-pat-create-form');
    expect(within(form).getByLabelText(/Token name|令牌名称/i)).toHaveValue('');
    expect(within(form).getByLabelText(/Expiration|有效期/i)).toHaveValue('30');
    expect(within(form).getByRole('checkbox', { name: 'agent:read' })).toBeChecked();
    expect(within(form).getByRole('checkbox', { name: 'data:read' })).toBeChecked();
    expect(within(form).getByRole('checkbox', { name: 'agent:run' })).not.toBeChecked();
    expect(within(form).getByRole('checkbox', { name: 'workspace:write' })).not.toBeChecked();

    // Mutate fields again and cancel via the header toggle cancel button.
    fireEvent.change(within(form).getByLabelText(/Token name|令牌名称/i), {
      target: { value: 'Draft Two' },
    });
    fireEvent.click(within(form).getByRole('checkbox', { name: 'agent:run' }));
    fireEvent.click(within(form).getByRole('checkbox', { name: 'workspace:write' }));
    fireEvent.change(within(form).getByLabelText(/Expiration|有效期/i), {
      target: { value: '90' },
    });

    const cancelButtons = screen.getAllByRole('button', { name: /Cancel|取消/i });
    const headerCancel = cancelButtons.find((btn) => !form.contains(btn));
    expect(headerCancel).toBeDefined();
    fireEvent.click(headerCancel!);
    expect(screen.queryByTestId('mcp-pat-create-form')).not.toBeInTheDocument();

    // Re-open again and confirm only agent:read and data:read are checked.
    fireEvent.click(screen.getByRole('button', { name: /New token|生成令牌/i }));
    form = screen.getByTestId('mcp-pat-create-form');
    expect(within(form).getByLabelText(/Token name|令牌名称/i)).toHaveValue('');
    expect(within(form).getByLabelText(/Expiration|有效期/i)).toHaveValue('30');
    expect(within(form).getByRole('checkbox', { name: 'agent:read' })).toBeChecked();
    expect(within(form).getByRole('checkbox', { name: 'data:read' })).toBeChecked();
    expect(within(form).getByRole('checkbox', { name: 'agent:run' })).not.toBeChecked();
    expect(within(form).getByRole('checkbox', { name: 'workspace:write' })).not.toBeChecked();
  });

  it('distinguishes 401 re-login, 403 permission, and account_suspended status messages in both languages', async () => {
    mocks.get.mockResolvedValue({ data: { pats: [] } });
    mocks.post
      .mockRejectedValueOnce({ response: { status: 401 } })
      .mockRejectedValueOnce({ response: { status: 403, data: { detail: 'Forbidden' } } })
      .mockRejectedValueOnce({
        response: { status: 403, data: { detail: { code: 'account_suspended' } } },
      })
      .mockRejectedValueOnce({ response: { status: 401 } })
      .mockRejectedValueOnce({ response: { status: 403 } })
      .mockRejectedValueOnce({
        response: { status: 403, data: { code: 'account_suspended' } },
      });

    await i18n.changeLanguage('en-US');
    renderPatsCard();
    await waitFor(() => {
      expect(mocks.get).toHaveBeenCalledTimes(1);
    });

    fireEvent.click(screen.getByRole('button', { name: 'New token' }));
    fireEvent.change(screen.getByLabelText('Token name'), { target: { value: 'CLI Key' } });

    // 401 -> re-login
    fireEvent.click(screen.getByRole('button', { name: 'Create token' }));
    expect(await screen.findByText('Please sign in again to continue.')).toBeInTheDocument();

    // 403 -> permission notice (distinct from re-login)
    fireEvent.click(screen.getByRole('button', { name: 'Create token' }));
    expect(
      await screen.findByText(
        'Additional account permissions are needed for this action. Please check with your team admin and try again.',
      ),
    ).toBeInTheDocument();

    // account_suspended -> account status notice (distinct from 401 and generic 403)
    fireEvent.click(screen.getByRole('button', { name: 'Create token' }));
    expect(
      await screen.findByText(
        'An active account is required to continue. Please check your account status with an admin and try again.',
      ),
    ).toBeInTheDocument();

    // Switch to zh-CN and verify localized positive Chinese messages for all 3 cases.
    await i18n.changeLanguage('zh-CN');

    fireEvent.click(screen.getByRole('button', { name: '确认生成' }));
    expect(await screen.findByText('请重新登录后继续操作。')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '确认生成' }));
    expect(
      await screen.findByText('当前账号需要相应操作权限，请联系团队管理员确认后再试。'),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '确认生成' }));
    expect(
      await screen.findByText('该操作需要处于正常启用状态的账号，请联系管理员确认账号状态后再试。'),
    ).toBeInTheDocument();
  });

  it('localizes error messages in OAuthMcpConsentPage and DaltonMcpGrantsCard according to active UI language', async () => {
    await i18n.changeLanguage('en-US');

    // 1. OAuthMcpConsentPage load error (:363) in en-US
    mocks.get
      .mockResolvedValueOnce({ status: 200, data: { resource: 'https://dalton.example/mcp' } })
      .mockRejectedValueOnce({ response: { status: 404 } });
    const consentLoad = renderConsentPage();
    expect(
      await screen.findByText(
        'This authorization request has expired. Please start the connection again from your client.',
      ),
    ).toBeInTheDocument();
    consentLoad.unmount();

    // 2. OAuthMcpConsentPage submit error (:320) in en-US
    mocks.get
      .mockResolvedValueOnce({ status: 200, data: { resource: 'https://dalton.example/mcp' } })
      .mockResolvedValueOnce({
        data: {
          req_id: 'req-submit-1',
          client_id: 'client-1',
          client_name: 'Claude Code',
          registration_source: 'dcr',
          resource: 'https://dalton.example/mcp',
          scopes: [{ scope: 'agent:read', label: 'Read', description: 'Read access' }],
          user: { user_id: 'u1', email: 'a@example.com', tier: 'internal' },
        },
      });
    mocks.post.mockRejectedValueOnce({ response: { status: 409 } });
    const consentSubmit = renderConsentPage('/oauth/mcp/consent?req_id=req-submit-1');
    const approveBtn = await screen.findByRole('button', { name: '允许连接' });
    fireEvent.click(approveBtn);
    expect(
      await screen.findByText(
        'This authorization request has already been handled. Please check the connection status in your client.',
      ),
    ).toBeInTheDocument();
    consentSubmit.unmount();

    // 3. DaltonMcpGrantsCard load error (:614) in en-US
    mocks.get.mockRejectedValueOnce({ response: { status: 503 } });
    const grantsLoad = renderGrantsCard();
    expect(
      await screen.findByText('The service is momentarily busy. Please refresh shortly.'),
    ).toBeInTheDocument();
    grantsLoad.unmount();

    // 4. DaltonMcpGrantsCard revoke error (:578) in en-US and zh-CN
    mocks.get.mockResolvedValue({
      data: {
        grants: [
          {
            grant_id: 'grant-1',
            client_id: 'client-1',
            client_name: 'Cursor',
            scopes: ['agent:read'],
            created_at: '2026-12-01T00:00:00Z',
            last_used_at: null,
          },
        ],
      },
    });
    mocks.delete
      .mockRejectedValueOnce({ response: { status: 404 } })
      .mockRejectedValueOnce({ response: { status: 404 } });
    const grantsRevoke = renderGrantsCard();
    const row = await screen.findByTestId('mcp-grant-row-grant-1');
    fireEvent.click(within(row).getByRole('button', { name: '断开连接' }));
    expect(
      await screen.findByText(
        'This client authorization has already been disconnected. Refresh the list to view the latest status.',
      ),
    ).toBeInTheDocument();

    await act(async () => {
      await i18n.changeLanguage('zh-CN');
    });
    const refreshedRow = screen.getByTestId('mcp-grant-row-grant-1');
    fireEvent.click(within(refreshedRow).getByRole('button', { name: '断开连接' }));
    expect(
      await screen.findByText('该客户端授权已断开，请刷新列表查看最新状态。'),
    ).toBeInTheDocument();
    grantsRevoke.unmount();
  });
});
