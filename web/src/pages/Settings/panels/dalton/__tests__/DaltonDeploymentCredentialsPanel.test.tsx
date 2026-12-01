import { afterEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ApiError } from '@/api/client';
import i18n from '@/i18n';
import type { CapabilityId } from '@/hooks/useCapabilities';
import {
  PROBE_REQUEST_TIMEOUT_MS,
  parseDeploymentSettingsError,
  type DeploymentSettingField,
  type DeploymentSettingsResponse,
  type fetchDeploymentSettings,
  type testDeploymentCredentials,
  type updateDeploymentSettings,
} from '@/lib/dalton/deploymentCredentials';
import { queryKeys } from '@/lib/queryKeys';

const mocks = vi.hoisted(() => ({
  profile: 'core' as 'core' | 'everflow',
  brandName: 'Dalton',
  authMode: 'local' as 'local' | 'supabase' | 'oss',
  isSingleUserOss: false,
  isMultiUserAuth: true,
  isDaltonAuth: true,
  capabilities: new Set<CapabilityId>(['company_wiki']),
  fetchMock: vi.fn<typeof fetchDeploymentSettings>(),
  updateMock: vi.fn<typeof updateDeploymentSettings>(),
  testMock: vi.fn<typeof testDeploymentCredentials>(),
  openComputersPanelMock: vi.fn(),
}));

vi.mock('@/pages/ChatAgent/hooks/computerPanelStore', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/pages/ChatAgent/hooks/computerPanelStore')>();
  return {
    ...actual,
    openComputersPanel: (...args: Parameters<typeof actual.openComputersPanel>) =>
      mocks.openComputersPanelMock(...args),
  };
});

vi.mock('@/config/daltonAuth', () => ({
  get DALTON_AUTH_MODE() {
    return mocks.authMode;
  },
  get isDaltonAuth() {
    return mocks.isDaltonAuth;
  },
  get isDaltonLocalAuth() {
    return mocks.authMode === 'local';
  },
  get isDaltonSupabaseAuth() {
    return mocks.authMode === 'supabase';
  },
}));

vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  return {
    ...actual,
    useCapabilities: () => ({
      profile: mocks.profile,
      capabilities: mocks.capabilities,
      hasCapability: (req: Parameters<typeof actual.hasRequiredCapability>[1]) =>
        actual.hasRequiredCapability(mocks.capabilities, req),
      brandName: mocks.brandName,
      fingerprint: 'fp-test',
      tickerLogosEnabled: false,
      isLoading: false,
      isLoaded: true,
      isCoreBuild: mocks.profile === 'core',
      isEverflowBuild: mocks.profile === 'everflow',
    }),
  };
});

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => {
    const snap = {
      tier: 'admin' as const,
      status: 'ready' as const,
      authMode: mocks.authMode,
      isPlatform: false,
      isKnown: true,
      isConfirming: false,
      isMultiUserAuth: mocks.isMultiUserAuth,
      isSingleUserOss: mocks.isSingleUserOss,
      isAdmin: true,
      isInternal: true,
      isExternal: false,
      canActAsOwner: true,
      canPublishPublic: true,
      canInvite: true,
      isTeamCredentialsShared: false,
      canManageCredentials: true,
      isPm: true,
      colleagueSharingEnabled: false,
    };
    return {
      ...snap,
      getLatestIdentity: () => snap,
      isConfirmingNow: () => false,
      revalidate: vi.fn(async () => undefined),
    };
  },
}));

vi.mock('@/lib/dalton/deploymentCredentials', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/dalton/deploymentCredentials')>();
  return {
    ...actual,
    fetchDeploymentSettings: (...args: Parameters<typeof fetchDeploymentSettings>) =>
      mocks.fetchMock(...args),
    updateDeploymentSettings: (...args: Parameters<typeof updateDeploymentSettings>) =>
      mocks.updateMock(...args),
    testDeploymentCredentials: (...args: Parameters<typeof testDeploymentCredentials>) =>
      mocks.testMock(...args),
  };
});

import DaltonDeploymentCredentialsPanel from '../DaltonDeploymentCredentialsPanel';

function makeBaseFields(
  overrides: Partial<Record<string, Partial<DeploymentSettingField>>> = {},
): DeploymentSettingField[] {
  const defaults: DeploymentSettingField[] = [
    {
      name: 'DALTON_GOOGLE_OAUTH_CLIENT_ID',
      section: 'calendar_mail',
      label_zh: 'Google OAuth 客户端 ID',
      label_en: 'Google OAuth Client ID',
      secret: false,
      credential_group: 'google_oauth',
      pair_with: 'DALTON_GOOGLE_OAUTH_CLIENT_SECRET',
      input_kind: 'text',
      requires_restart: 'none',
      test_kind: 'google_oauth',
      batch: 1,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
      value: null,
    },
    {
      name: 'DALTON_GOOGLE_OAUTH_CLIENT_SECRET',
      section: 'calendar_mail',
      label_zh: 'Google OAuth 客户端密钥',
      label_en: 'Google OAuth Client Secret',
      secret: true,
      credential_group: 'google_oauth',
      pair_with: 'DALTON_GOOGLE_OAUTH_CLIENT_ID',
      input_kind: 'secret',
      requires_restart: 'none',
      test_kind: 'google_oauth',
      batch: 1,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
    },
    {
      name: 'DALTON_FEISHU_APP_ID',
      section: 'feishu_app',
      label_zh: '飞书应用 App ID',
      label_en: 'Feishu App ID',
      secret: false,
      credential_group: 'feishu_app',
      pair_with: 'DALTON_FEISHU_APP_SECRET',
      input_kind: 'text',
      requires_restart: 'gateway_hint',
      test_kind: 'feishu_app',
      batch: 1,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
      value: null,
    },
    {
      name: 'DALTON_FEISHU_APP_SECRET',
      section: 'feishu_app',
      label_zh: '飞书应用 App Secret',
      label_en: 'Feishu App Secret',
      secret: true,
      credential_group: 'feishu_app',
      pair_with: 'DALTON_FEISHU_APP_ID',
      input_kind: 'secret',
      requires_restart: 'gateway_hint',
      test_kind: 'feishu_app',
      batch: 1,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
    },
    {
      name: 'DALTON_FEISHU_ENCRYPT_KEY',
      section: 'feishu_app',
      label_zh: '飞书事件加密密钥（Encrypt Key）',
      label_en: 'Feishu Event Encrypt Key',
      secret: true,
      credential_group: 'feishu_event',
      pair_with: 'DALTON_FEISHU_VERIFICATION_TOKEN',
      input_kind: 'secret',
      requires_restart: 'none',
      test_kind: null,
      batch: 1,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
    },
    {
      name: 'DALTON_FEISHU_VERIFICATION_TOKEN',
      section: 'feishu_app',
      label_zh: '飞书事件验证令牌（Verification Token）',
      label_en: 'Feishu Event Verification Token',
      secret: true,
      credential_group: 'feishu_event',
      pair_with: 'DALTON_FEISHU_ENCRYPT_KEY',
      input_kind: 'secret',
      requires_restart: 'none',
      test_kind: null,
      batch: 1,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
    },
  ];

  return defaults.map((f) => (overrides[f.name] ? { ...f, ...overrides[f.name] } : f));
}

function makeResponse(partial: Partial<DeploymentSettingsResponse> = {}): DeploymentSettingsResponse {
  return {
    profile: 'core',
    revision: 4,
    encryption_configured: true,
    fields: makeBaseFields(),
    redirect_uris: {
      google: 'https://research.example.com/api/v1/dalton/integrations/google/callback',
      feishu: 'https://research.example.com/api/v1/dalton/integrations/feishu/callback',
    },
    feishu_events_url: 'https://research.example.com/api/v1/dalton/integrations/feishu/events',
    google_redirect_uri_eligible: true,
    google_redirect_uri_reason: null,
    ...partial,
  };
}

function makeApiError(status: number, data: Record<string, unknown>) {
  return new ApiError(`Request failed with status code ${status}`, 'ERR_BAD_REQUEST', {
    status,
    statusText: String(status),
    headers: {},
    data,
  });
}

function renderPanel() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const invalidateSpy = vi.spyOn(client, 'invalidateQueries');
  const view = render(
    <QueryClientProvider client={client}>
      <DaltonDeploymentCredentialsPanel />
    </QueryClientProvider>,
  );
  return { ...view, client, invalidateSpy };
}

afterEach(async () => {
  mocks.profile = 'core';
  mocks.brandName = 'Dalton';
  mocks.authMode = 'local';
  mocks.isSingleUserOss = false;
  mocks.isMultiUserAuth = true;
  mocks.isDaltonAuth = true;
  mocks.capabilities = new Set<CapabilityId>(['company_wiki']);
  mocks.fetchMock.mockReset();
  mocks.updateMock.mockReset();
  mocks.testMock.mockReset();
  mocks.openComputersPanelMock.mockReset();
  await i18n.changeLanguage('en-US');
});

describe('DaltonDeploymentCredentialsPanel', () => {
  it('shows static notice in OSS mode without calling deployment-settings API', async () => {
    await i18n.changeLanguage('zh-CN');
    mocks.authMode = 'oss';
    mocks.isSingleUserOss = true;
    mocks.isMultiUserAuth = false;
    mocks.isDaltonAuth = false;

    renderPanel();

    expect(screen.getByTestId('deployment-credentials-oss-notice')).toBeInTheDocument();
    expect(screen.getByTestId('deployment-credentials-oss-banner')).toHaveTextContent(
      '请先启用管理员登录模式（DALTON_AUTH_MODE=local）',
    );
    expect(mocks.fetchMock).not.toHaveBeenCalled();
  });

  it('displays copyable callback URLs, shows banner and disables Google switches when google_redirect_uri_eligible is false', async () => {
    await i18n.changeLanguage('zh-CN');
    const writeText = vi.fn(async (_text: string) => undefined);
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });

    const fieldsWithGoogleToggle: DeploymentSettingField[] = [
      ...makeBaseFields(),
      {
        name: 'DALTON_CAP_GOOGLE_WORKSPACE',
        section: 'calendar_mail',
        label_zh: 'Google 个人连接器',
        label_en: 'Google Personal Connector',
        secret: false,
        credential_group: null,
        pair_with: null,
        input_kind: 'boolean',
        requires_restart: 'none',
        test_kind: null,
        batch: 1,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        value: 'false',
        effective_value: false,
      },
    ];
    mocks.fetchMock.mockResolvedValueOnce(
      makeResponse({
        fields: fieldsWithGoogleToggle,
        redirect_uris: {
          google: 'https://192.168.1.10/api/v1/dalton/integrations/google/callback',
          feishu: 'https://192.168.1.10/api/v1/dalton/integrations/feishu/callback',
        },
        google_redirect_uri_eligible: false,
        google_redirect_uri_reason: 'raw_ip_not_allowed',
      }),
    );

    renderPanel();

    const banner = await screen.findByTestId('google-redirect-uri-ineligible-banner');
    expect(banner).toBeInTheDocument();
    expect(banner.textContent).toContain('公共顶级域名后缀');

    // Copyable Google callback URI works
    expect(screen.getByTestId('google-redirect-uri')).toHaveTextContent(
      'https://192.168.1.10/api/v1/dalton/integrations/google/callback',
    );
    fireEvent.click(screen.getByTestId('google-redirect-uri-copy'));
    await waitFor(() => {
      expect(writeText).toHaveBeenCalledWith(
        'https://192.168.1.10/api/v1/dalton/integrations/google/callback',
      );
    });

    // Google switch is disabled when redirect URI is ineligible
    const switchRow = screen.getByTestId('switch-row-DALTON_CAP_GOOGLE_WORKSPACE');
    const toggleBtn = switchRow.querySelector('button[role="switch"]');
    expect(toggleBtn).toBeDisabled();

    // Core UI must not contain proprietary Everflow branding
    expect(document.body.textContent?.toLowerCase()).not.toContain('everflow');
  });

  it('shows coming-soon status for personal calendar switches and callback guidance when no boolean switches are registered', async () => {
    await i18n.changeLanguage('zh-CN');
    mocks.fetchMock.mockResolvedValueOnce(makeResponse());

    renderPanel();

    expect(await screen.findByTestId('google-connector-availability-badge')).toHaveTextContent(
      '个人连接器即将推出',
    );
    expect(screen.getByTestId('feishu-connector-availability-badge')).toHaveTextContent(
      '个人连接器即将推出',
    );
    const googleRow = screen.getByTestId('switch-row-coming-soon-google');
    const feishuRow = screen.getByTestId('switch-row-coming-soon-feishu');
    expect(googleRow).toHaveTextContent('即将推出');
    expect(feishuRow).toHaveTextContent('即将推出');
    expect(googleRow.querySelector('button[role="switch"]')).toBeDisabled();
    expect(feishuRow.querySelector('button[role="switch"]')).toBeDisabled();
  });

  it('hides plaintext IDs behind per-field configured/source badges, locks env-provided feishu_app while keeping feishu_event editable', async () => {
    await i18n.changeLanguage('zh-CN');

    // env-locked feishu_app: shows configured status & source without prefilling plaintext App ID; feishu_event stays editable
    const envLockedResp = makeResponse({
      revision: 7,
      fields: makeBaseFields({
        DALTON_GOOGLE_OAUTH_CLIENT_ID: {
          source: 'saved',
          readonly: false,
          configured: true,
          value: 'test-client-id-not-prefilled.apps.googleusercontent.com',
        },
        DALTON_GOOGLE_OAUTH_CLIENT_SECRET: {
          source: 'saved',
          readonly: false,
          configured: true,
        },
        DALTON_FEISHU_APP_ID: {
          source: 'env',
          readonly: true,
          configured: true,
          value: 'cli_env_locked_001',
        },
        DALTON_FEISHU_APP_SECRET: {
          source: 'env',
          readonly: true,
          configured: true,
        },
      }),
    });
    mocks.fetchMock.mockResolvedValue(envLockedResp);
    mocks.updateMock.mockResolvedValueOnce({
      revision: 8,
      changed: ['DALTON_FEISHU_ENCRYPT_KEY'],
      pending_apply: false,
      warnings: [],
    });

    const first = renderPanel();
    const envBadge = await screen.findByTestId('feishu-app-source-badge');
    expect(envBadge).toHaveTextContent('由服务器环境变量提供（只读）');
    expect(screen.getByTestId('feishu-app-env-locked-notice')).toBeInTheDocument();
    expect(screen.queryByTestId('feishu-vault-readonly-notice')).not.toBeInTheDocument();
    expect(screen.queryByTestId('feishu-vault-error-notice')).not.toBeInTheDocument();

    // Neither Google Client ID nor Feishu App ID prefills plaintext values into inputs
    expect(screen.getByTestId('input-google-client-id')).toHaveValue('');
    expect(screen.getByTestId('input-feishu-app-id')).toHaveValue('');
    expect(document.body.textContent).not.toContain('test-client-id-not-prefilled');
    expect(document.body.textContent).not.toContain('cli_env_locked_001');

    // Per-field badges show configured + source accurately
    expect(screen.getByTestId('field-status-DALTON_GOOGLE_OAUTH_CLIENT_ID')).toHaveTextContent(
      '已设置 · 网页已保存',
    );
    expect(screen.getByTestId('field-status-DALTON_FEISHU_APP_ID')).toHaveTextContent(
      '已设置 · 环境变量',
    );
    expect(screen.getByTestId('input-feishu-app-id')).toBeDisabled();
    expect(screen.getByTestId('save-feishu-app-btn')).toBeDisabled();

    // Event keys remain editable
    const encInput = screen.getByTestId('input-feishu-encrypt-key');
    expect(encInput).not.toBeDisabled();
    fireEvent.change(encInput, { target: { value: 'test-secret-not-real-enc-0001' } });
    fireEvent.click(screen.getByTestId('save-feishu-event-btn'));

    await waitFor(() => {
      expect(mocks.updateMock).toHaveBeenCalledWith({
        expected_revision: 7,
        values: { DALTON_FEISHU_ENCRYPT_KEY: 'test-secret-not-real-enc-0001' },
      });
    });
    expect(first.invalidateSpy).toHaveBeenCalledWith({
      queryKey: queryKeys.dalton.capabilities(),
    });
    first.unmount();
  });

  it('binds drafts to their starting revision, blocks silent overwrite after refresh, and reconciles via rebase or discard', async () => {
    await i18n.changeLanguage('zh-CN');
    mocks.fetchMock
      .mockResolvedValueOnce(makeResponse({ revision: 5 }))
      .mockResolvedValueOnce(makeResponse({ revision: 9 }));

    renderPanel();
    await screen.findByTestId('google-oauth-card');

    // Begin editing on v5
    fireEvent.change(screen.getByTestId('input-google-client-id'), {
      target: { value: 'draft-client-id-v5' },
    });
    fireEvent.change(screen.getByTestId('input-google-client-secret'), {
      target: { value: 'test-secret-not-real-v5-0001' },
    });

    // Another admin updates server to v9; this admin refreshes
    fireEvent.click(screen.getByTestId('deployment-credentials-refresh'));

    const staleNotice = await screen.findByTestId('google_oauth-stale-draft-notice');
    expect(staleNotice.textContent).toContain('v9');
    expect(staleNotice.textContent).toContain('v5');
    // Save button stays locked until the admin reviews and explicitly reconciles
    expect(screen.getByTestId('save-google-oauth-btn')).toBeDisabled();

    // Explicitly re-base draft after reviewing the group
    fireEvent.click(screen.getByTestId('google_oauth-rebase-draft-btn'));
    expect(screen.queryByTestId('google_oauth-stale-draft-notice')).not.toBeInTheDocument();
    expect(screen.getByTestId('save-google-oauth-btn')).not.toBeDisabled();

    mocks.updateMock.mockResolvedValueOnce({
      revision: 10,
      changed: ['DALTON_GOOGLE_OAUTH_CLIENT_ID', 'DALTON_GOOGLE_OAUTH_CLIENT_SECRET'],
      pending_apply: false,
      warnings: [],
    });
    fireEvent.click(screen.getByTestId('save-google-oauth-btn'));
    await waitFor(() => {
      expect(mocks.updateMock).toHaveBeenCalledWith({
        expected_revision: 9,
        values: {
          DALTON_GOOGLE_OAUTH_CLIENT_ID: 'draft-client-id-v5',
          DALTON_GOOGLE_OAUTH_CLIENT_SECRET: 'test-secret-not-real-v5-0001',
        },
      });
    });
  });

  it('shares Save/Test draft resolution, clears stale probe verdicts on edit or revision change, and shows dedicated probe timeout/error messages', async () => {
    await i18n.changeLanguage('zh-CN');
    mocks.fetchMock
      .mockResolvedValueOnce(makeResponse({ revision: 5 }))
      .mockResolvedValueOnce(makeResponse({ revision: 6 }));

    renderPanel();
    await screen.findByTestId('google-oauth-card');

    // 1) Half-filled unset group sends identical payload (with null partner) to Save and Test
    fireEvent.change(screen.getByTestId('input-google-client-id'), {
      target: { value: 'google-client-id-1' },
    });
    mocks.updateMock.mockRejectedValueOnce(
      makeApiError(422, {
        code: 'validation_error',
        errors: [
          {
            setting_name: 'DALTON_GOOGLE_OAUTH_CLIENT_SECRET',
            reason: 'incomplete_credential_group',
          },
        ],
      }),
    );
    fireEvent.click(screen.getByTestId('save-google-oauth-btn'));
    const err422 = await screen.findByTestId('deployment-credentials-notice');
    expect(err422.textContent).toContain('成对填写完整');
    expect(mocks.updateMock).toHaveBeenCalledWith({
      expected_revision: 5,
      values: {
        DALTON_GOOGLE_OAUTH_CLIENT_ID: 'google-client-id-1',
        DALTON_GOOGLE_OAUTH_CLIENT_SECRET: null,
      },
    });

    mocks.testMock.mockResolvedValueOnce({
      ok: false,
      network_reachable: false,
      credentials_valid: null,
      verdict: 'format_invalid',
      detail_code: 'incomplete_credential_group',
    });
    fireEvent.click(screen.getByTestId('test-google-oauth-btn'));
    await screen.findByTestId('google-oauth-probe-result');
    expect(mocks.testMock).toHaveBeenCalledWith(
      'google_oauth',
      {
        DALTON_GOOGLE_OAUTH_CLIENT_ID: 'google-client-id-1',
        DALTON_GOOGLE_OAUTH_CLIENT_SECRET: null,
      },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );

    // 2) 409 revision_conflict & 409 env_locked
    mocks.updateMock.mockRejectedValueOnce(
      makeApiError(409, { code: 'revision_conflict', current_revision: 9 }),
    );
    fireEvent.change(screen.getByTestId('input-google-client-secret'), {
      target: { value: 'test-secret-not-real-google-0001' },
    });
    // Editing the secret immediately cleared the previous probe verdict
    expect(screen.queryByTestId('google-oauth-probe-result')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('save-google-oauth-btn'));
    const errConflict = await screen.findByTestId('deployment-credentials-notice');
    expect(errConflict.textContent).toContain('v9');

    mocks.updateMock.mockRejectedValueOnce(
      makeApiError(409, { code: 'env_locked', setting_name: 'DALTON_GOOGLE_OAUTH_CLIENT_ID' }),
    );
    fireEvent.click(screen.getByTestId('save-google-oauth-btn'));
    const errEnv = await screen.findByTestId('deployment-credentials-notice');
    expect(errEnv.textContent).toContain('环境变量');

    // 3) Successful probe -> editing input clears green result
    mocks.testMock.mockResolvedValueOnce({
      ok: true,
      network_reachable: true,
      credentials_valid: true,
      verdict: 'valid',
      detail_code: 'invalid_grant_verified',
    });
    fireEvent.click(screen.getByTestId('test-google-oauth-btn'));
    const probeOk = await screen.findByTestId('google-oauth-probe-result');
    expect(probeOk.textContent).toContain('凭据有效');
    expect(mocks.testMock).toHaveBeenLastCalledWith(
      'google_oauth',
      {
        DALTON_GOOGLE_OAUTH_CLIENT_ID: 'google-client-id-1',
        DALTON_GOOGLE_OAUTH_CLIENT_SECRET: 'test-secret-not-real-google-0001',
      },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );

    fireEvent.change(screen.getByTestId('input-google-client-id'), {
      target: { value: 'google-client-id-2' },
    });
    expect(screen.queryByTestId('google-oauth-probe-result')).not.toBeInTheDocument();

    // 4) Client timeout (ECONNABORTED) renders dedicated probe timeout error (never "保存未完成") & re-enables buttons
    mocks.testMock.mockRejectedValueOnce(
      new ApiError(`timeout of ${PROBE_REQUEST_TIMEOUT_MS}ms exceeded`, 'ECONNABORTED'),
    );
    fireEvent.click(screen.getByTestId('test-google-oauth-btn'));
    const timeoutErr = await screen.findByTestId('google-oauth-probe-error');
    expect(timeoutErr.textContent).toContain('测试请求超时');
    expect(timeoutErr.textContent).not.toContain('保存未完成');
    expect(screen.getByTestId('test-google-oauth-btn')).not.toBeDisabled();
    expect(screen.getByTestId('test-feishu-app-btn')).not.toBeDisabled();

    // 5) Revision refresh also clears stale probe errors/results
    fireEvent.click(screen.getByTestId('deployment-credentials-refresh'));
    await waitFor(() => {
      expect(screen.getByTestId('deployment-credentials-revision-badge')).toHaveTextContent('v6');
    });
    expect(screen.queryByTestId('google-oauth-probe-error')).not.toBeInTheDocument();
  });

  it('uses useCapabilities().profile and brandName for the profile badge and parses client timeout errors', async () => {
    await i18n.changeLanguage('zh-CN');
    mocks.profile = 'everflow';
    mocks.brandName = 'Everflow';
    mocks.fetchMock.mockResolvedValueOnce(makeResponse({ profile: 'core', revision: 2 }));

    renderPanel();

    const profileBadge = await screen.findByTestId('deployment-credentials-profile-badge');
    expect(profileBadge).toHaveTextContent('Everflow');
    expect(profileBadge.textContent).not.toContain('标准管理形态');

    const parsedTimeout = parseDeploymentSettingsError(
      new ApiError('timeout of 12000ms exceeded', 'ECONNABORTED'),
    );
    expect(parsedTimeout.isTimeout).toBe(true);
    expect(parsedTimeout.isNetworkError).toBe(false);
    expect(PROBE_REQUEST_TIMEOUT_MS).toBeGreaterThanOrEqual(10_000);
  });

  it('locks group inputs while probing and discards late probe responses after draft change or refresh', async () => {
    await i18n.changeLanguage('zh-CN');
    mocks.fetchMock
      .mockResolvedValueOnce(makeResponse({ revision: 5 }))
      .mockResolvedValueOnce(makeResponse({ revision: 5 }));

    renderPanel();
    await screen.findByTestId('google-oauth-card');

    const googleIdInput = screen.getByTestId('input-google-client-id');
    const googleSecretInput = screen.getByTestId('input-google-client-secret');
    const feishuIdInput = screen.getByTestId('input-feishu-app-id');
    const feishuSecretInput = screen.getByTestId('input-feishu-app-secret');

    fireEvent.change(googleIdInput, { target: { value: 'google-client-id-live' } });
    fireEvent.change(googleSecretInput, { target: { value: 'test-secret-not-real-0001' } });

    let resolveGoogleProbe!: (value: Awaited<ReturnType<typeof testDeploymentCredentials>>) => void;
    let googleProbeSignal: AbortSignal | undefined;
    mocks.testMock.mockImplementationOnce(
      (_target, _values, opts) =>
        new Promise((resolve) => {
          googleProbeSignal = opts?.signal;
          resolveGoogleProbe = resolve;
        }),
    );

    fireEvent.click(screen.getByTestId('test-google-oauth-btn'));

    // While probing Google OAuth, Google inputs & save button are locked; Feishu inputs remain editable
    expect(googleIdInput).toBeDisabled();
    expect(googleSecretInput).toBeDisabled();
    expect(screen.getByTestId('save-google-oauth-btn')).toBeDisabled();
    expect(screen.getByTestId('test-google-oauth-btn')).toBeDisabled();
    expect(screen.getByTestId('test-feishu-app-btn')).toBeDisabled();
    expect(feishuIdInput).not.toBeDisabled();

    // Even if a draft change fires while the request is in flight, the probe epoch advances and aborts the flight
    fireEvent.change(googleSecretInput, { target: { value: 'test-secret-not-real-0002' } });
    expect(googleProbeSignal?.aborted).toBe(true);
    expect(googleIdInput).not.toBeDisabled();

    // Late resolution from the superseded probe is discarded instead of stamping "凭据有效" onto the new draft
    resolveGoogleProbe({
      ok: true,
      network_reachable: true,
      credentials_valid: true,
      verdict: 'valid',
      detail_code: 'invalid_grant_verified',
    });
    await Promise.resolve();
    await Promise.resolve();
    expect(screen.queryByTestId('google-oauth-probe-result')).not.toBeInTheDocument();
    expect(document.body.textContent).not.toContain('test-secret-not-real-0001');
    expect(document.body.textContent).not.toContain('test-secret-not-real-0002');

    // Feishu app probe locks Feishu inputs and discards late response when Refresh is clicked in flight
    fireEvent.change(feishuIdInput, { target: { value: 'cli_probe_lock_001' } });
    fireEvent.change(feishuSecretInput, { target: { value: 'test-secret-not-real-0003' } });

    let resolveFeishuProbe!: (value: Awaited<ReturnType<typeof testDeploymentCredentials>>) => void;
    let feishuProbeSignal: AbortSignal | undefined;
    mocks.testMock.mockImplementationOnce(
      (_target, _values, opts) =>
        new Promise((resolve) => {
          feishuProbeSignal = opts?.signal;
          resolveFeishuProbe = resolve;
        }),
    );

    fireEvent.click(screen.getByTestId('test-feishu-app-btn'));
    expect(feishuIdInput).toBeDisabled();
    expect(feishuSecretInput).toBeDisabled();
    expect(screen.getByTestId('save-feishu-app-btn')).toBeDisabled();

    fireEvent.click(screen.getByTestId('deployment-credentials-refresh'));
    expect(feishuProbeSignal?.aborted).toBe(true);

    resolveFeishuProbe({
      ok: true,
      network_reachable: true,
      credentials_valid: true,
      verdict: 'valid',
      detail_code: 'feishu_token_ok',
    });
    await waitFor(() => {
      expect(mocks.fetchMock).toHaveBeenCalledTimes(2);
    });
    expect(screen.queryByTestId('feishu-app-probe-result')).not.toBeInTheDocument();
    expect(feishuIdInput).not.toBeDisabled();
  });

  it('clears prior green probe verdict after same-revision refresh and displays accurate Feishu events URL guidance', async () => {
    await i18n.changeLanguage('zh-CN');
    const savedResp = makeResponse({
      revision: 7,
      fields: makeBaseFields({
        DALTON_FEISHU_APP_ID: {
          source: 'saved',
          readonly: false,
          configured: true,
          value: 'cli_saved_same_rev_001',
        },
        DALTON_FEISHU_APP_SECRET: {
          source: 'saved',
          readonly: false,
          configured: true,
        },
      }),
    });
    // Both initial load and subsequent refresh return the same deployment revision v7
    mocks.fetchMock.mockResolvedValueOnce(savedResp).mockResolvedValueOnce({ ...savedResp });
    mocks.testMock.mockResolvedValueOnce({
      ok: true,
      network_reachable: true,
      credentials_valid: true,
      verdict: 'valid',
      detail_code: 'feishu_token_ok',
    });

    renderPanel();
    await screen.findByTestId('feishu-credentials-card');

    // Bilingual guidance tells admins to register the Events URL only after event subscriptions launch
    const zhHint = screen.getByTestId('feishu-callback-availability-hint');
    expect(zhHint.textContent).toContain('事件订阅上线后');
    expect(zhHint.textContent).toContain('保存事件验签凭据');

    await i18n.changeLanguage('en-US');
    const enHint = await screen.findByTestId('feishu-callback-availability-hint');
    expect(enHint.textContent).toContain('after event subscriptions go live');

    await i18n.changeLanguage('zh-CN');
    fireEvent.click(screen.getByTestId('test-feishu-app-btn'));
    const greenBadge = await screen.findByTestId('feishu-app-probe-result');
    expect(greenBadge.textContent).toContain('凭据有效');

    // Vault key rotated out-of-band without incrementing deployment revision -> Refresh must clear old green badge
    fireEvent.click(screen.getByTestId('deployment-credentials-refresh'));
    await waitFor(() => {
      expect(mocks.fetchMock).toHaveBeenCalledTimes(2);
    });
    expect(screen.queryByTestId('feishu-app-probe-result')).not.toBeInTheDocument();
  });
});

function makeBatch2Fields(
  overrides: Partial<Record<string, Partial<DeploymentSettingField>>> = {},
): DeploymentSettingField[] {
  const b2: DeploymentSettingField[] = [
    {
      name: 'SEC_USER_AGENT',
      section: 'market_sec',
      label_zh: 'SEC EDGAR 合规身份（User-Agent）',
      label_en: 'SEC EDGAR Identity (User-Agent)',
      secret: false,
      credential_group: 'sec_identity',
      pair_with: null,
      input_kind: 'text',
      requires_restart: 'sandbox_hint',
      test_kind: null,
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
      value: null,
    },
    {
      name: 'FMP_API_KEY',
      section: 'market_sec',
      label_zh: 'FMP 金融行情与财务 API 密钥',
      label_en: 'FMP Financial Data API Key',
      secret: true,
      credential_group: 'fmp',
      pair_with: null,
      input_kind: 'secret',
      requires_restart: 'sandbox_hint',
      test_kind: 'fmp',
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
    },
    {
      name: 'TAVILY_API_KEY',
      section: 'web_search',
      label_zh: 'Tavily 网页搜索 API 密钥',
      label_en: 'Tavily Search API Key',
      secret: true,
      credential_group: 'tavily',
      pair_with: null,
      input_kind: 'secret',
      requires_restart: 'next_turn',
      test_kind: 'tavily',
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
    },
    {
      name: 'SERPER_API_KEY',
      section: 'web_search',
      label_zh: 'Serper Google 搜索 API 密钥',
      label_en: 'Serper Search API Key',
      secret: true,
      credential_group: 'serper',
      pair_with: null,
      input_kind: 'secret',
      requires_restart: 'next_turn',
      test_kind: 'serper',
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
    },
    {
      name: 'EXA_API_KEY',
      section: 'web_search',
      label_zh: 'Exa 语义搜索 API 密钥',
      label_en: 'Exa Search API Key',
      secret: true,
      credential_group: 'exa',
      pair_with: null,
      input_kind: 'secret',
      requires_restart: 'next_turn',
      test_kind: 'exa',
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
    },
    {
      name: 'BOCHA_API_KEY',
      section: 'web_search',
      label_zh: '博查（Bocha）中文搜索 API 密钥',
      label_en: 'Bocha Search API Key',
      secret: true,
      credential_group: 'bocha',
      pair_with: null,
      input_kind: 'secret',
      requires_restart: 'next_turn',
      test_kind: 'bocha',
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
    },
    {
      name: 'PARALLEL_API_KEY',
      section: 'web_search',
      label_zh: 'Parallel 网页深度检索 API 密钥',
      label_en: 'Parallel Search API Key',
      secret: true,
      credential_group: 'parallel',
      pair_with: null,
      input_kind: 'secret',
      requires_restart: 'next_turn',
      test_kind: 'parallel',
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
    },
    {
      name: 'FIRECRAWL_API_KEY',
      section: 'web_search',
      label_zh: 'Firecrawl 网页抓取密钥池',
      label_en: 'Firecrawl API Key Pool',
      secret: true,
      credential_group: 'firecrawl_keys',
      pair_with: null,
      input_kind: 'secret_list',
      requires_restart: 'none',
      test_kind: 'firecrawl_keys',
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
      slot_count: 0,
      slots: [],
      max_web_slots: 16,
      env_exceeds_web_limit: false,
      pool_warning: null,
    },
    {
      name: 'SANDBOX_PROVIDER',
      section: 'sandbox',
      label_zh: '默认代码执行沙箱提供商',
      label_en: 'Default Sandbox Provider',
      secret: false,
      credential_group: null,
      pair_with: null,
      input_kind: 'select',
      requires_restart: 'new_sandbox',
      test_kind: null,
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
      value: 'docker',
    },
    {
      name: 'DAYTONA_API_KEY',
      section: 'sandbox',
      label_zh: 'Daytona 云沙箱 API 密钥',
      label_en: 'Daytona API Key',
      secret: true,
      credential_group: 'daytona',
      pair_with: null,
      input_kind: 'secret',
      requires_restart: 'new_sandbox',
      test_kind: 'daytona',
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
    },
    {
      name: 'E2B_API_KEY',
      section: 'sandbox',
      label_zh: 'E2B 云沙箱 API 密钥',
      label_en: 'E2B API Key',
      secret: true,
      credential_group: 'e2b',
      pair_with: null,
      input_kind: 'secret',
      requires_restart: 'new_sandbox',
      test_kind: 'e2b',
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
    },
    {
      name: 'BRAND_NAME',
      section: 'general_policy',
      label_zh: '系统显示品牌名称',
      label_en: 'Display Brand Name',
      secret: false,
      credential_group: null,
      pair_with: null,
      input_kind: 'text',
      requires_restart: 'rebuild_edge',
      test_kind: null,
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
      value: null,
    },
    {
      name: 'DALTON_TIMEZONE',
      section: 'general_policy',
      label_zh: '部署默认时区（IANA）',
      label_en: 'Deployment Default Timezone (IANA)',
      secret: false,
      credential_group: null,
      pair_with: null,
      input_kind: 'text',
      requires_restart: 'next_turn',
      test_kind: null,
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
      value: null,
    },
    {
      name: 'DALTON_INVITE_EMAIL_DOMAIN',
      section: 'general_policy',
      label_zh: '本地账号默认内部邮箱域名后缀',
      label_en: 'Local Account Default Email Domain',
      secret: false,
      credential_group: null,
      pair_with: null,
      input_kind: 'text',
      requires_restart: 'none',
      test_kind: null,
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
      value: null,
    },
    {
      name: 'DALTON_DISABLED_PROVIDERS',
      section: 'general_policy',
      label_zh: '全局熔断禁用模型供应商列表',
      label_en: 'Globally Disabled Model Providers',
      secret: false,
      credential_group: null,
      pair_with: null,
      input_kind: 'text',
      requires_restart: 'none',
      test_kind: null,
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
      value: null,
    },
    {
      name: 'DALTON_ASSIST_FALLBACK_MODEL',
      section: 'general_policy',
      label_zh: '辅助任务兜底模型列表',
      label_en: 'Assist Task Fallback Models',
      secret: false,
      credential_group: null,
      pair_with: null,
      input_kind: 'text',
      requires_restart: 'none',
      test_kind: null,
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
      value: null,
    },
    {
      name: 'DALTON_BUDGET_GATE',
      section: 'general_policy',
      label_zh: '团队每日费用硬门禁开关',
      label_en: 'Team Daily Budget Hard Gate',
      secret: false,
      credential_group: null,
      pair_with: null,
      input_kind: 'boolean_one',
      requires_restart: 'none',
      test_kind: null,
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
      value: null,
      effective_value: false,
    },
    {
      name: 'DALTON_ARTIFACT_PUBLISHING_ENABLED',
      section: 'general_policy',
      label_zh: '产物发布、版本与划词评论总开关',
      label_en: 'Artifact Publishing & Comments',
      secret: false,
      credential_group: null,
      pair_with: null,
      input_kind: 'boolean',
      requires_restart: 'next_turn',
      test_kind: null,
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
      value: null,
      effective_value: true,
    },
    {
      name: 'DALTON_CAP_COLLEAGUE_SHARING',
      section: 'general_policy',
      label_zh: '同事工作区共享与跨区访问能力',
      label_en: 'Colleague Workspace Sharing',
      secret: false,
      credential_group: null,
      pair_with: null,
      input_kind: 'boolean',
      requires_restart: 'next_turn',
      test_kind: null,
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
      value: null,
      effective_value: false,
    },
    {
      name: 'DALTON_COLLEAGUE_DISPATCH_ENABLED',
      section: 'general_policy',
      label_zh: '研究总监向同事工作区派活开关',
      label_en: 'Colleague Workspace Task Dispatch',
      secret: false,
      credential_group: null,
      pair_with: null,
      input_kind: 'boolean',
      requires_restart: 'next_turn',
      test_kind: null,
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
      value: null,
      effective_value: false,
    },
    {
      name: 'PLUGIN_MARKETPLACE_URL',
      section: 'extensions_push',
      label_zh: '外部插件市场目录地址',
      label_en: 'Plugin Marketplace Catalog URL',
      secret: false,
      credential_group: 'plugin_marketplace',
      pair_with: 'PLUGIN_MARKETPLACE_TOKEN',
      input_kind: 'url',
      requires_restart: 'none',
      test_kind: 'plugin_marketplace',
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
      value: null,
    },
    {
      name: 'PLUGIN_MARKETPLACE_TOKEN',
      section: 'extensions_push',
      label_zh: '私有插件市场只读令牌',
      label_en: 'Plugin Marketplace Read-Only Token',
      secret: true,
      credential_group: 'plugin_marketplace',
      pair_with: 'PLUGIN_MARKETPLACE_URL',
      input_kind: 'secret',
      requires_restart: 'none',
      test_kind: 'plugin_marketplace',
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
    },
    {
      name: 'APNS_KEY_ID',
      section: 'extensions_push',
      label_zh: 'APNs 密钥标识（Key ID）',
      label_en: 'APNs Key ID',
      secret: false,
      credential_group: 'apns',
      pair_with: null,
      input_kind: 'text',
      requires_restart: 'none',
      test_kind: null,
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
      value: null,
    },
    {
      name: 'APNS_TEAM_ID',
      section: 'extensions_push',
      label_zh: 'Apple 开发者团队 ID（Team ID）',
      label_en: 'Apple Team ID',
      secret: false,
      credential_group: 'apns',
      pair_with: null,
      input_kind: 'text',
      requires_restart: 'none',
      test_kind: null,
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
      value: null,
    },
    {
      name: 'APNS_PRIVATE_KEY',
      section: 'extensions_push',
      label_zh: 'APNs .p8 私钥（PEM）',
      label_en: 'APNs .p8 Private Key (PEM)',
      secret: true,
      credential_group: 'apns',
      pair_with: null,
      input_kind: 'textarea',
      requires_restart: 'none',
      test_kind: null,
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
    },
    {
      name: 'APNS_BUNDLE_IDS',
      section: 'extensions_push',
      label_zh: '允许推送的客户端 Bundle ID 列表',
      label_en: 'Allowed APNs Bundle IDs',
      secret: false,
      credential_group: 'apns',
      pair_with: null,
      input_kind: 'text',
      requires_restart: 'none',
      test_kind: null,
      batch: 2,
      configured: false,
      source: 'unset',
      readonly: false,
      updated_at: null,
      value: null,
    },
  ];
  return [
    ...makeBaseFields(overrides),
    ...b2.map((f) => (overrides[f.name] ? { ...f, ...overrides[f.name] } : f)),
  ];
}

describe('DaltonDeploymentCredentialsPanel Batch 2 (Cards A-E)', () => {
  it('Card A opens Computers dialog via Manage Computers button and shows env alias lock on SEC_USER_AGENT', async () => {
    await i18n.changeLanguage('zh-CN');
    mocks.fetchMock.mockResolvedValueOnce(
      makeResponse({
        revision: 11,
        fields: makeBatch2Fields({
          SEC_USER_AGENT: {
            source: 'env',
            readonly: true,
            configured: true,
            value: 'AcmeDesk sec@acme.example',
            locked_by_env_key: 'EDGAR_IDENTITY',
          },
          FMP_API_KEY: {
            source: 'env',
            readonly: true,
            configured: true,
          },
        }),
      }),
    );

    renderPanel();

    const cardA = await screen.findByTestId('market-sec-card');
    expect(cardA).toBeInTheDocument();

    // Blue env-locked badge names the alias variable and shows standard .env unlock hint
    expect(screen.getByTestId('sec-identity-source-badge')).toHaveTextContent('EDGAR_IDENTITY');
    expect(screen.getByTestId('sec-identity-env-locked-notice')).toHaveTextContent(
      'docker compose up -d backend',
    );
    expect(screen.getByTestId('input-SEC_USER_AGENT')).toBeDisabled();
    expect(screen.getByTestId('input-SEC_USER_AGENT')).toHaveValue('AcmeDesk sec@acme.example');
    expect(screen.getByTestId('input-FMP_API_KEY')).toBeDisabled();
    expect(screen.getByTestId('input-FMP_API_KEY')).toHaveAttribute('placeholder', '••••••••');

    // Manage Computers action invokes openComputersPanel({ view: 'list' })
    const manageBtn = screen.getByTestId('open-computers-panel-btn');
    fireEvent.click(manageBtn);
    expect(mocks.openComputersPanelMock).toHaveBeenCalledWith({ view: 'list' });
  });

  it('Card C disables clear for required cloud providers and opens rotation confirmation dialog when cloud computers exist', async () => {
    await i18n.changeLanguage('zh-CN');
    mocks.fetchMock.mockResolvedValue(
      makeResponse({
        revision: 12,
        required_cloud_providers: ['e2b'],
        existing_cloud_computer_counts: { daytona: 3, e2b: 0 },
        fields: makeBatch2Fields({
          SANDBOX_PROVIDER: {
            source: 'unset',
            value: 'docker',
          },
          E2B_API_KEY: {
            source: 'saved',
            readonly: false,
            configured: true,
          },
          DAYTONA_API_KEY: {
            source: 'saved',
            readonly: false,
            configured: true,
          },
        }),
      }),
    );
    mocks.updateMock.mockResolvedValueOnce({
      revision: 13,
      changed: ['DAYTONA_API_KEY'],
      pending_apply: false,
      warnings: [],
    });

    renderPanel();
    await screen.findByTestId('sandbox-card');

    // E2B is required via YAML offered_providers -> clear button disabled with explanation even with 0 computers
    expect(screen.getByTestId('clear-E2B_API_KEY-btn')).toBeDisabled();
    expect(screen.getByTestId('cloud-clear-blocked-e2b')).toHaveTextContent('YAML');

    // Daytona has 3 existing computers -> rotating key opens confirmation dialog before calling PUT
    fireEvent.change(screen.getByTestId('input-DAYTONA_API_KEY'), {
      target: { value: 'test-daytona-rotated-0002' },
    });
    fireEvent.click(screen.getByTestId('save-DAYTONA_API_KEY-btn'));

    const dialog = await screen.findByTestId('cloud-key-rotation-dialog');
    expect(dialog).toHaveTextContent('3');
    expect(mocks.updateMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId('confirm-cloud-rotation-btn'));
    await waitFor(() => {
      expect(mocks.updateMock).toHaveBeenCalledWith({
        expected_revision: 12,
        values: { DAYTONA_API_KEY: 'test-daytona-rotated-0002' },
        confirm_cloud_key_rotation: true,
      });
    });
  });

  it('Card B Firecrawl key pool supports 16-slot web editing, compact save via key_pools, and revision-fenced slot probing', async () => {
    await i18n.changeLanguage('zh-CN');
    mocks.fetchMock.mockResolvedValue(
      makeResponse({
        revision: 15,
        fields: makeBatch2Fields({
          FIRECRAWL_API_KEY: {
            source: 'saved',
            readonly: false,
            configured: true,
            slot_count: 2,
            slots: [
              { slot: 1, key: 'FIRECRAWL_API_KEY', configured: true },
              { slot: 2, key: 'FIRECRAWL_API_KEY_2', configured: true },
            ],
            max_web_slots: 16,
            env_exceeds_web_limit: false,
            pool_warning: null,
          },
        }),
      }),
    );
    mocks.testMock.mockResolvedValueOnce({
      ok: true,
      network_reachable: true,
      credentials_valid: true,
      verdict: 'valid',
      detail_code: 'vendor_verified',
    });
    mocks.updateMock.mockResolvedValueOnce({
      revision: 16,
      changed: ['FIRECRAWL_API_KEY', 'FIRECRAWL_API_KEY_2'],
      pending_apply: false,
      warnings: [],
    });

    renderPanel();
    await screen.findByTestId('firecrawl-key-pool-section');

    // Probing saved slot #2 sends expectedRevision and slot: 2
    fireEvent.click(screen.getByTestId('firecrawl-test-slot-2'));
    await screen.findByTestId('firecrawl-slot-probe-result-2');
    expect(mocks.testMock).toHaveBeenCalledWith(
      'firecrawl_keys',
      {},
      expect.objectContaining({
        expectedRevision: 15,
        slot: 2,
        signal: expect.any(AbortSignal),
      }),
    );

    // Add slots up to 16 -> add button disables at 16
    for (let i = 3; i <= 16; i += 1) {
      fireEvent.click(screen.getByTestId('firecrawl-add-slot-btn'));
    }
    expect(screen.getByTestId('firecrawl-add-slot-btn')).toBeDisabled();
    expect(screen.getByTestId('firecrawl-slot-row-16')).toBeInTheDocument();

    // Remove slot #1 -> fill slot #15 -> save via key_pools.firecrawl_keys preserving slot #2
    fireEvent.click(screen.getByTestId('firecrawl-remove-slot-1'));
    fireEvent.change(screen.getByTestId('firecrawl-slot-input-2'), {
      target: { value: 'fc-new-key-0003' },
    });
    fireEvent.click(screen.getByTestId('firecrawl-save-pool-btn'));

    await waitFor(() => {
      expect(mocks.updateMock).toHaveBeenCalledWith({
        expected_revision: 15,
        values: {},
        key_pools: {
          firecrawl_keys: [
            { keep_slot: 2, source_revision: 15 },
            { value: 'fc-new-key-0003' },
          ],
        },
      });
    });
  });

  it('Card B Firecrawl key pool renders >16 env slots read-only with limit & backup-without-primary notices and supports slot probing', async () => {
    await i18n.changeLanguage('zh-CN');
    const envSlots = Array.from({ length: 18 }, (_, i) => ({
      slot: i + 1,
      key: i === 0 ? 'FIRECRAWL_API_KEY' : `FIRECRAWL_API_KEY_${i + 1}`,
      configured: true,
    }));
    mocks.fetchMock.mockResolvedValueOnce(
      makeResponse({
        revision: 20,
        fields: makeBatch2Fields({
          FIRECRAWL_API_KEY: {
            source: 'env',
            readonly: true,
            configured: true,
            slot_count: 18,
            slots: envSlots,
            max_web_slots: 16,
            env_exceeds_web_limit: true,
            pool_warning: 'env_backup_without_primary',
          },
        }),
      }),
    );
    mocks.testMock.mockResolvedValueOnce({
      ok: true,
      network_reachable: true,
      credentials_valid: true,
      verdict: 'valid',
      detail_code: 'vendor_verified',
    });

    renderPanel();
    await screen.findByTestId('firecrawl-env-slots-list');

    expect(screen.getByTestId('firecrawl-pool-source-badge')).toHaveTextContent(
      '由服务器环境变量提供（只读）',
    );
    expect(screen.getByTestId('firecrawl-env-exceeds-limit-notice')).toHaveTextContent('18');
    expect(screen.getByTestId('firecrawl-backup-without-primary-notice')).toHaveTextContent(
      'FIRECRAWL_API_KEY',
    );
    expect(screen.getByTestId('firecrawl-env-slot-row-18')).toBeInTheDocument();
    expect(screen.queryByTestId('firecrawl-add-slot-btn')).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId('firecrawl-test-slot-18'));
    await screen.findByTestId('firecrawl-slot-probe-result-18');
    expect(mocks.testMock).toHaveBeenCalledWith(
      'firecrawl_keys',
      {},
      expect.objectContaining({ expectedRevision: 20, slot: 18 }),
    );
  });

  it('Card D gates colleague dispatch on colleague_sharing and Card E enforces marketplace URL rebind confirmation & collapsed APNs group', async () => {
    await i18n.changeLanguage('zh-CN');
    mocks.capabilities = new Set<CapabilityId>(['company_wiki']);
    mocks.fetchMock.mockResolvedValue(
      makeResponse({
        revision: 21,
        fields: makeBatch2Fields({
          PLUGIN_MARKETPLACE_URL: {
            source: 'saved',
            readonly: false,
            configured: true,
            value: 'https://github.com/org/old-plugins',
          },
          PLUGIN_MARKETPLACE_TOKEN: {
            source: 'saved',
            readonly: false,
            configured: true,
          },
          APNS_KEY_ID: {
            source: 'env',
            readonly: true,
            configured: true,
            value: 'AB12CD34EF',
            locked_by_env_key: 'APNS_PRIVATE_KEY_PATH',
          },
          APNS_TEAM_ID: {
            source: 'env',
            readonly: true,
            configured: true,
            value: '9876543210',
            locked_by_env_key: 'APNS_PRIVATE_KEY_PATH',
          },
          APNS_PRIVATE_KEY: {
            source: 'env',
            readonly: true,
            configured: true,
            locked_by_env_key: 'APNS_PRIVATE_KEY_PATH',
          },
          APNS_BUNDLE_IDS: {
            source: 'env',
            readonly: true,
            configured: true,
            value: 'com.example.app',
            locked_by_env_key: 'APNS_PRIVATE_KEY_PATH',
          },
        }),
      }),
    );
    mocks.updateMock.mockResolvedValueOnce({
      revision: 22,
      changed: ['PLUGIN_MARKETPLACE_URL', 'PLUGIN_MARKETPLACE_TOKEN'],
      pending_apply: false,
      warnings: [],
    });

    renderPanel();
    await screen.findByTestId('general-policy-card');

    // Card D: colleague dispatch toggle is disabled when colleague_sharing capability is off
    const dispatchRow = screen.getByTestId('switch-row-DALTON_COLLEAGUE_DISPATCH_ENABLED');
    expect(dispatchRow.querySelector('button[role="switch"]')).toBeDisabled();
    expect(screen.getByTestId('colleague-dispatch-prerequisite-hint')).toBeInTheDocument();

    // Card E: APNs is collapsed by default and expands to show env-locked APNS_PRIVATE_KEY_PATH notice
    expect(screen.queryByTestId('apns-section-body')).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId('toggle-apns-section'));
    expect(screen.getByTestId('apns-section-body')).toBeInTheDocument();
    expect(screen.getByTestId('apns-env-locked-notice')).toHaveTextContent('APNS_PRIVATE_KEY_PATH');
    expect(screen.getByTestId('input-APNS_PRIVATE_KEY')).toBeDisabled();

    // Card E: Changing marketplace URL while a saved token exists requires token re-entry + confirmation dialog
    fireEvent.change(screen.getByTestId('input-PLUGIN_MARKETPLACE_URL'), {
      target: { value: 'https://github.com/org/new-plugins' },
    });
    expect(screen.getByTestId('marketplace-url-change-token-notice')).toBeInTheDocument();

    // Saving without re-entering token shows warning and does not call PUT
    fireEvent.click(screen.getByTestId('save-plugin-marketplace-btn'));
    expect(mocks.updateMock).not.toHaveBeenCalled();

    // Re-enter token -> opens rebind confirmation dialog -> confirm submits confirm_url_rebind: true
    fireEvent.change(screen.getByTestId('input-PLUGIN_MARKETPLACE_TOKEN'), {
      target: { value: 'ghp_reentered_token_0001' },
    });
    fireEvent.click(screen.getByTestId('save-plugin-marketplace-btn'));
    const rebindDialog = await screen.findByTestId('marketplace-rebind-dialog');
    expect(rebindDialog).toHaveTextContent('https://github.com/org/new-plugins');

    fireEvent.click(screen.getByTestId('confirm-marketplace-rebind-btn'));
    await waitFor(() => {
      expect(mocks.updateMock).toHaveBeenCalledWith({
        expected_revision: 21,
        values: {
          PLUGIN_MARKETPLACE_URL: 'https://github.com/org/new-plugins',
          PLUGIN_MARKETPLACE_TOKEN: 'ghp_reentered_token_0001',
        },
        confirm_url_rebind: true,
      });
    });
  });

  it('Card B Firecrawl pool clears stale slot selections on concurrent [A,B,C]->[B,C,D] change and keeps only newly entered plaintext keys', async () => {
    await i18n.changeLanguage('zh-CN');
    const rev10Response = makeResponse({
      revision: 10,
      applied_revision: 10,
      pending_apply: false,
      fields: makeBatch2Fields({
        FIRECRAWL_API_KEY: {
          source: 'saved',
          readonly: false,
          configured: true,
          slot_count: 3,
          slots: [
            { slot: 1, key: 'FIRECRAWL_API_KEY', configured: true, revision: 10 },
            { slot: 2, key: 'FIRECRAWL_API_KEY_2', configured: true, revision: 10 },
            { slot: 3, key: 'FIRECRAWL_API_KEY_3', configured: true, revision: 10 },
          ],
          max_web_slots: 16,
          env_exceeds_web_limit: false,
          pool_warning: null,
        },
      }),
    });
    const rev11Response = makeResponse({
      revision: 11,
      applied_revision: 11,
      pending_apply: false,
      fields: makeBatch2Fields({
        FIRECRAWL_API_KEY: {
          source: 'saved',
          readonly: false,
          configured: true,
          slot_count: 3,
          slots: [
            { slot: 1, key: 'FIRECRAWL_API_KEY', configured: true, revision: 11 },
            { slot: 2, key: 'FIRECRAWL_API_KEY_2', configured: true, revision: 11 },
            { slot: 3, key: 'FIRECRAWL_API_KEY_3', configured: true, revision: 11 },
          ],
          max_web_slots: 16,
          env_exceeds_web_limit: false,
          pool_warning: null,
        },
      }),
    });
    mocks.fetchMock.mockResolvedValueOnce(rev10Response).mockResolvedValue(rev11Response);
    mocks.updateMock.mockResolvedValueOnce({
      revision: 12,
      changed: ['FIRECRAWL_API_KEY', 'FIRECRAWL_API_KEY_2', 'FIRECRAWL_API_KEY_3'],
      pending_apply: false,
      warnings: [],
    });

    renderPanel();
    await screen.findByTestId('firecrawl-key-pool-section');

    // Admin edits based on rev 10 ([A,B,C]): remove slot #1 (A), replace slot #2 with plaintext, add extra plaintext
    fireEvent.click(screen.getByTestId('firecrawl-remove-slot-1'));
    fireEvent.change(screen.getByTestId('firecrawl-slot-input-1'), {
      target: { value: 'fc-replaced-plaintext-01' },
    });
    fireEvent.click(screen.getByTestId('firecrawl-add-slot-btn'));
    fireEvent.change(screen.getByTestId('firecrawl-slot-input-3'), {
      target: { value: 'fc-added-plaintext-02' },
    });

    // Server concurrently moved to rev 11 ([B,C,D]); admin refreshes
    fireEvent.click(screen.getByTestId('deployment-credentials-refresh'));
    await screen.findByTestId('firecrawl_keys-stale-draft-notice');
    expect(screen.getByTestId('firecrawl-save-pool-btn')).toBeDisabled();

    // Keep draft: marks rev-11 slots (#1..#3) as pending confirmation (Keep / Delete),
    // preserves only the 2 newly entered plaintext keys as rows #4 and #5, and keeps Save disabled
    fireEvent.click(screen.getByTestId('firecrawl_keys-rebase-draft-btn'));
    await screen.findByTestId('firecrawl_keys-rebased-slots-notice');

    expect(screen.getByTestId('firecrawl-slot-row-1')).toHaveAttribute('data-pending-confirm', 'true');
    expect(screen.getByTestId('firecrawl-slot-row-2')).toHaveAttribute('data-pending-confirm', 'true');
    expect(screen.getByTestId('firecrawl-slot-row-3')).toHaveAttribute('data-pending-confirm', 'true');
    expect(screen.getByTestId('firecrawl-slot-badge-1')).toHaveTextContent('待确认');
    expect(screen.getByTestId('firecrawl-slot-badge-2')).toHaveTextContent('待确认');
    expect(screen.getByTestId('firecrawl-slot-badge-3')).toHaveTextContent('待确认');
    expect(screen.getByTestId('firecrawl-slot-input-1')).toHaveValue('');
    expect(screen.getByTestId('firecrawl-slot-input-2')).toHaveValue('');
    expect(screen.getByTestId('firecrawl-slot-input-3')).toHaveValue('');
    expect(screen.getByTestId('firecrawl-slot-input-4')).toHaveValue('fc-replaced-plaintext-01');
    expect(screen.getByTestId('firecrawl-slot-input-5')).toHaveValue('fc-added-plaintext-02');
    expect(screen.getByTestId('firecrawl-save-pool-btn')).toBeDisabled();
    expect(screen.getByTestId('firecrawl-clear-all-btn')).toBeDisabled();

    // Confirm Keep on slot #1 -> still 2 pending, Save and Clear All remain disabled
    fireEvent.click(screen.getByTestId('firecrawl-confirm-keep-slot-1'));
    expect(screen.getByTestId('firecrawl-slot-row-1')).toHaveAttribute('data-pending-confirm', 'false');
    expect(screen.getByTestId('firecrawl-save-pool-btn')).toBeDisabled();
    expect(screen.getByTestId('firecrawl-clear-all-btn')).toBeDisabled();

    // Confirm Keep on slot #2 -> still 1 pending, Save and Clear All remain disabled
    fireEvent.click(screen.getByTestId('firecrawl-confirm-keep-slot-2'));
    expect(screen.getByTestId('firecrawl-slot-row-2')).toHaveAttribute('data-pending-confirm', 'false');
    expect(screen.getByTestId('firecrawl-save-pool-btn')).toBeDisabled();
    expect(screen.getByTestId('firecrawl-clear-all-btn')).toBeDisabled();

    // Confirm Delete on slot #3 -> all latest slots confirmed, Save and Clear All become enabled
    fireEvent.click(screen.getByTestId('firecrawl-confirm-delete-slot-3'));
    expect(screen.getByTestId('firecrawl-save-pool-btn')).not.toBeDisabled();
    expect(screen.getByTestId('firecrawl-clear-all-btn')).not.toBeDisabled();
    fireEvent.click(screen.getByTestId('firecrawl-save-pool-btn'));

    await waitFor(() => {
      expect(mocks.updateMock).toHaveBeenCalledWith({
        expected_revision: 11,
        values: {},
        key_pools: {
          firecrawl_keys: [
            { keep_slot: 1, source_revision: 11 },
            { keep_slot: 2, source_revision: 11 },
            { value: 'fc-replaced-plaintext-01' },
            { value: 'fc-added-plaintext-02' },
          ],
        },
      });
    });
  });

  it('Card B Firecrawl clear-all requires all rebased latest slots to be confirmed before submitting null pool', async () => {
    await i18n.changeLanguage('zh-CN');
    const rev10Response = makeResponse({
      revision: 10,
      applied_revision: 10,
      pending_apply: false,
      fields: makeBatch2Fields({
        FIRECRAWL_API_KEY: {
          source: 'saved',
          readonly: false,
          configured: true,
          slot_count: 2,
          slots: [
            { slot: 1, key: 'FIRECRAWL_API_KEY', configured: true, revision: 10 },
            { slot: 2, key: 'FIRECRAWL_API_KEY_2', configured: true, revision: 10 },
          ],
          max_web_slots: 16,
          env_exceeds_web_limit: false,
          pool_warning: null,
        },
      }),
    });
    const rev11Response = makeResponse({
      revision: 11,
      applied_revision: 11,
      pending_apply: false,
      fields: makeBatch2Fields({
        FIRECRAWL_API_KEY: {
          source: 'saved',
          readonly: false,
          configured: true,
          slot_count: 2,
          slots: [
            { slot: 1, key: 'FIRECRAWL_API_KEY', configured: true, revision: 11 },
            { slot: 2, key: 'FIRECRAWL_API_KEY_2', configured: true, revision: 11 },
          ],
          max_web_slots: 16,
          env_exceeds_web_limit: false,
          pool_warning: null,
        },
      }),
    });
    mocks.fetchMock.mockResolvedValueOnce(rev10Response).mockResolvedValue(rev11Response);
    mocks.updateMock.mockResolvedValueOnce({
      revision: 12,
      changed: ['FIRECRAWL_API_KEY', 'FIRECRAWL_API_KEY_2'],
      pending_apply: false,
      warnings: [],
    });

    renderPanel();
    await screen.findByTestId('firecrawl-key-pool-section');

    // Make local draft dirty on rev 10, then refresh into rev 11
    fireEvent.change(screen.getByTestId('firecrawl-slot-input-1'), {
      target: { value: 'fc-local-draft-01' },
    });
    fireEvent.click(screen.getByTestId('deployment-credentials-refresh'));
    await screen.findByTestId('firecrawl_keys-stale-draft-notice');
    expect(screen.getByTestId('firecrawl-clear-all-btn')).toBeDisabled();

    // Keep draft -> latest slots #1/#2 are pending confirmation, clear-all must stay blocked
    fireEvent.click(screen.getByTestId('firecrawl_keys-rebase-draft-btn'));
    await screen.findByTestId('firecrawl_keys-rebased-slots-notice');
    const clearAllBtn = screen.getByTestId('firecrawl-clear-all-btn');
    expect(clearAllBtn).toBeDisabled();
    fireEvent.click(clearAllBtn);
    expect(mocks.updateMock).not.toHaveBeenCalled();

    // Confirm slot #1 only -> slot #2 still pending, clear-all remains disabled
    fireEvent.click(screen.getByTestId('firecrawl-confirm-keep-slot-1'));
    expect(screen.getByTestId('firecrawl-clear-all-btn')).toBeDisabled();
    fireEvent.click(screen.getByTestId('firecrawl-clear-all-btn'));
    expect(mocks.updateMock).not.toHaveBeenCalled();

    // Confirm slot #2 -> all latest slots confirmed, clear-all becomes enabled and submits null pool
    fireEvent.click(screen.getByTestId('firecrawl-confirm-keep-slot-2'));
    expect(screen.getByTestId('firecrawl-clear-all-btn')).not.toBeDisabled();
    fireEvent.click(screen.getByTestId('firecrawl-clear-all-btn'));

    await waitFor(() => {
      expect(mocks.updateMock).toHaveBeenCalledWith({
        expected_revision: 11,
        values: {},
        key_pools: { firecrawl_keys: null },
      });
    });
  });

  it('Card B shows primary search unavailable on Everflow when backend reports primary_provider=null', async () => {
    await i18n.changeLanguage('zh-CN');
    mocks.profile = 'everflow';
    mocks.fetchMock.mockResolvedValueOnce(
      makeResponse({
        profile: 'everflow',
        revision: 14,
        fields: makeBatch2Fields(),
        search_routing: {
          configured_search_api: 'gemini_grounding',
          primary_provider: null,
          primary_display_name: null,
          providers: {
            gemini_grounding: {
              display_name: 'Gemini Grounding',
              primary: false,
              selectable: false,
              status: 'standby',
            },
            tavily: { display_name: 'Tavily', primary: false, selectable: false, status: 'standby' },
            serper: { display_name: 'Serper', primary: false, selectable: false, status: 'standby' },
            bocha: { display_name: 'Bocha', primary: false, selectable: false, status: 'standby' },
            exa: { display_name: 'Exa', primary: false, selectable: false, status: 'standby' },
            parallel: { display_name: 'Parallel', primary: false, selectable: false, status: 'standby' },
          },
        },
      }),
    );

    renderPanel();
    await screen.findByTestId('web-search-card');

    const hint = screen.getByTestId('web-search-routing-hint');
    expect(hint).toHaveTextContent('gemini_grounding');
    expect(hint).toHaveTextContent('尚未配置可用的默认主搜索服务商');
    expect(hint).not.toHaveTextContent('当前生效默认主搜索服务商为 Gemini Grounding');
  });

  it('Card B renders backend-resolved primary search provider and member selectability (Bocha + Exa only)', async () => {
    await i18n.changeLanguage('zh-CN');
    mocks.fetchMock.mockResolvedValueOnce(
      makeResponse({
        revision: 14,
        fields: makeBatch2Fields({
          BOCHA_API_KEY: { source: 'saved', configured: true },
          EXA_API_KEY: { source: 'saved', configured: true },
        }),
        search_routing: {
          configured_search_api: 'tavily',
          primary_provider: 'bocha',
          primary_display_name: 'Bocha',
          providers: {
            tavily: { display_name: 'Tavily', primary: false, selectable: false, status: 'standby' },
            serper: { display_name: 'Serper', primary: false, selectable: false, status: 'standby' },
            bocha: { display_name: 'Bocha', primary: true, selectable: true, status: 'primary' },
            exa: { display_name: 'Exa', primary: false, selectable: true, status: 'selectable' },
            parallel: { display_name: 'Parallel', primary: false, selectable: false, status: 'standby' },
          },
        },
      }),
    );

    renderPanel();
    await screen.findByTestId('web-search-card');

    expect(screen.getByTestId('web-search-routing-hint')).toHaveTextContent('Bocha');
    expect(screen.getByTestId('web-search-routing-hint')).toHaveTextContent('tavily');
    // Bocha is primary per backend manifest resolver even though Exa appears earlier in the form list
    expect(screen.getByTestId('search-route-badge-BOCHA_API_KEY')).toHaveTextContent('当前默认主搜索');
    expect(screen.getByTestId('search-route-badge-EXA_API_KEY')).toHaveTextContent('成员可选');
    expect(screen.getByTestId('search-route-badge-TAVILY_API_KEY')).toHaveTextContent('待配置');
  });

  it('Card C opens rotation confirmation dialog on first web write when existing cloud computers exist (migrating from .env)', async () => {
    await i18n.changeLanguage('zh-CN');
    mocks.fetchMock.mockResolvedValue(
      makeResponse({
        revision: 16,
        existing_cloud_computer_counts: { daytona: 2, e2b: 0 },
        fields: makeBatch2Fields({
          DAYTONA_API_KEY: {
            source: 'unset',
            readonly: false,
            configured: false,
          },
        }),
      }),
    );
    mocks.updateMock.mockResolvedValueOnce({
      revision: 17,
      changed: ['DAYTONA_API_KEY'],
      pending_apply: false,
      warnings: [],
    });

    renderPanel();
    await screen.findByTestId('sandbox-card');

    fireEvent.change(screen.getByTestId('input-DAYTONA_API_KEY'), {
      target: { value: 'daytona-first-web-write-0001' },
    });
    fireEvent.click(screen.getByTestId('save-DAYTONA_API_KEY-btn'));

    const dialog = await screen.findByTestId('cloud-key-rotation-dialog');
    expect(dialog).toHaveTextContent('2');
    expect(mocks.updateMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId('confirm-cloud-rotation-btn'));
    await waitFor(() => {
      expect(mocks.updateMock).toHaveBeenCalledWith({
        expected_revision: 16,
        values: { DAYTONA_API_KEY: 'daytona-first-web-write-0001' },
        confirm_cloud_key_rotation: true,
      });
    });
  });

  it('Card D renders backend-resolved effective_value across Core/Everflow defaults and env truthy forms while source controls restore-default', async () => {
    await i18n.changeLanguage('zh-CN');
    // Core defaults: artifact publishing ON (unset), colleague sharing OFF (unset), budget gate env '1' -> ON
    mocks.profile = 'core';
    mocks.fetchMock.mockResolvedValueOnce(
      makeResponse({
        profile: 'core',
        revision: 18,
        fields: makeBatch2Fields({
          DALTON_ARTIFACT_PUBLISHING_ENABLED: {
            source: 'unset',
            readonly: false,
            configured: false,
            value: null,
            effective_value: true,
          },
          DALTON_CAP_COLLEAGUE_SHARING: {
            source: 'unset',
            readonly: false,
            configured: false,
            value: null,
            effective_value: false,
          },
          DALTON_BUDGET_GATE: {
            source: 'env',
            readonly: true,
            configured: true,
            value: '1',
            effective_value: true,
          },
        }),
      }),
    );

    const { unmount } = renderPanel();
    await screen.findByTestId('general-policy-card');

    const artifactSwitchCore = screen
      .getByTestId('switch-row-DALTON_ARTIFACT_PUBLISHING_ENABLED')
      .querySelector('button[role="switch"]');
    expect(artifactSwitchCore).toHaveAttribute('aria-checked', 'true');
    expect(screen.queryByTestId('reset-switch-DALTON_ARTIFACT_PUBLISHING_ENABLED')).not.toBeInTheDocument();

    const sharingSwitchCore = screen
      .getByTestId('switch-row-DALTON_CAP_COLLEAGUE_SHARING')
      .querySelector('button[role="switch"]');
    expect(sharingSwitchCore).toHaveAttribute('aria-checked', 'false');

    const budgetSwitchCore = screen
      .getByTestId('switch-row-DALTON_BUDGET_GATE')
      .querySelector('button[role="switch"]');
    expect(budgetSwitchCore).toHaveAttribute('aria-checked', 'true');
    expect(budgetSwitchCore).toBeDisabled();
    expect(screen.queryByTestId('reset-switch-DALTON_BUDGET_GATE')).not.toBeInTheDocument();

    unmount();

    // Everflow defaults: colleague sharing ON (unset), artifact publishing OFF (unset), env 'YES' -> ON, saved -> shows restore-default
    mocks.profile = 'everflow';
    mocks.fetchMock.mockResolvedValueOnce(
      makeResponse({
        profile: 'everflow',
        revision: 19,
        fields: makeBatch2Fields({
          DALTON_ARTIFACT_PUBLISHING_ENABLED: {
            source: 'unset',
            readonly: false,
            configured: false,
            value: null,
            effective_value: false,
          },
          DALTON_CAP_COLLEAGUE_SHARING: {
            source: 'unset',
            readonly: false,
            configured: false,
            value: null,
            effective_value: true,
          },
          DALTON_COLLEAGUE_DISPATCH_ENABLED: {
            source: 'saved',
            readonly: false,
            configured: true,
            value: 'true',
            effective_value: true,
          },
        }),
      }),
    );

    renderPanel();
    await screen.findByTestId('general-policy-card');

    const artifactSwitchEf = screen
      .getByTestId('switch-row-DALTON_ARTIFACT_PUBLISHING_ENABLED')
      .querySelector('button[role="switch"]');
    expect(artifactSwitchEf).toHaveAttribute('aria-checked', 'false');

    const sharingSwitchEf = screen
      .getByTestId('switch-row-DALTON_CAP_COLLEAGUE_SHARING')
      .querySelector('button[role="switch"]');
    expect(sharingSwitchEf).toHaveAttribute('aria-checked', 'true');
    expect(screen.queryByTestId('reset-switch-DALTON_CAP_COLLEAGUE_SHARING')).not.toBeInTheDocument();

    const dispatchSwitchEf = screen
      .getByTestId('switch-row-DALTON_COLLEAGUE_DISPATCH_ENABLED')
      .querySelector('button[role="switch"]');
    expect(dispatchSwitchEf).toHaveAttribute('aria-checked', 'true');
    expect(dispatchSwitchEf).not.toBeDisabled();
    expect(screen.getByTestId('reset-switch-DALTON_COLLEAGUE_DISPATCH_ENABLED')).toBeInTheDocument();
  });

  it('keeps pending-apply banner across manual refresh until GET confirms applied_revision reaches target revision', async () => {
    await i18n.changeLanguage('zh-CN');
    const initialRes = makeResponse({
      revision: 24,
      applied_revision: 24,
      pending_apply: false,
      fields: makeBatch2Fields(),
    });
    const pendingRes = makeResponse({
      revision: 25,
      applied_revision: 24,
      pending_apply: true,
      fields: makeBatch2Fields({ BRAND_NAME: { source: 'saved', configured: true, value: 'Acme' } }),
    });
    const appliedRes = makeResponse({
      revision: 25,
      applied_revision: 25,
      pending_apply: false,
      fields: makeBatch2Fields({ BRAND_NAME: { source: 'saved', configured: true, value: 'Acme' } }),
    });
    mocks.fetchMock
      .mockResolvedValueOnce(initialRes)
      .mockResolvedValueOnce(pendingRes)
      .mockResolvedValueOnce(pendingRes)
      .mockResolvedValue(appliedRes);
    mocks.updateMock.mockResolvedValueOnce({
      revision: 25,
      changed: ['BRAND_NAME'],
      pending_apply: true,
      warnings: ['local_refresh_deferred'],
    });

    renderPanel();
    await screen.findByTestId('general-policy-card');
    expect(screen.queryByTestId('deployment-credentials-pending-apply-banner')).not.toBeInTheDocument();

    fireEvent.change(screen.getByTestId('input-BRAND_NAME'), { target: { value: 'Acme' } });
    fireEvent.click(screen.getByTestId('save-BRAND_NAME-btn'));

    await screen.findByTestId('deployment-credentials-pending-apply-banner');
    expect(screen.getByTestId('deployment-credentials-pending-apply-badge')).toBeInTheDocument();

    // First manual refresh: server still at applied_revision=24 (< 25) -> banner MUST persist
    fireEvent.click(screen.getByTestId('deployment-credentials-refresh'));
    await waitFor(() => {
      expect(mocks.fetchMock).toHaveBeenCalledTimes(3);
    });
    expect(screen.getByTestId('deployment-credentials-pending-apply-banner')).toBeInTheDocument();
    expect(screen.getByTestId('deployment-credentials-pending-apply-badge')).toBeInTheDocument();

    // Second manual refresh: server confirms applied_revision=25 and pending_apply=false -> banner clears
    fireEvent.click(screen.getByTestId('deployment-credentials-refresh'));
    await waitFor(() => {
      expect(screen.queryByTestId('deployment-credentials-pending-apply-banner')).not.toBeInTheDocument();
    });
    expect(screen.queryByTestId('deployment-credentials-pending-apply-badge')).not.toBeInTheDocument();
  });

  it('keeps pending-apply banner and shows refresh error when manual refresh fails, then clears after retry confirms', async () => {
    await i18n.changeLanguage('zh-CN');
    const initialRes = makeResponse({
      revision: 24,
      applied_revision: 24,
      pending_apply: false,
      fields: makeBatch2Fields(),
    });
    const pendingRes = makeResponse({
      revision: 25,
      applied_revision: 24,
      pending_apply: true,
      fields: makeBatch2Fields({ BRAND_NAME: { source: 'saved', configured: true, value: 'Acme' } }),
    });
    const appliedRes = makeResponse({
      revision: 25,
      applied_revision: 25,
      pending_apply: false,
      fields: makeBatch2Fields({ BRAND_NAME: { source: 'saved', configured: true, value: 'Acme' } }),
    });
    mocks.fetchMock
      .mockResolvedValueOnce(initialRes)
      .mockResolvedValueOnce(pendingRes)
      .mockRejectedValueOnce(new Error('HTTP 500'))
      .mockResolvedValueOnce(pendingRes)
      .mockResolvedValue(appliedRes);
    mocks.updateMock.mockResolvedValueOnce({
      revision: 25,
      changed: ['BRAND_NAME'],
      pending_apply: true,
      warnings: ['local_refresh_deferred'],
    });

    renderPanel();
    await screen.findByTestId('general-policy-card');

    fireEvent.change(screen.getByTestId('input-BRAND_NAME'), { target: { value: 'Acme' } });
    fireEvent.click(screen.getByTestId('save-BRAND_NAME-btn'));

    await screen.findByTestId('deployment-credentials-pending-apply-banner');
    await waitFor(() => {
      expect(mocks.fetchMock).toHaveBeenCalledTimes(2);
    });

    // Manual refresh fails -> refresh error appears while pending-apply banner & badge remain visible
    fireEvent.click(screen.getByTestId('deployment-credentials-refresh'));
    await screen.findByTestId('deployment-credentials-refresh-error');
    expect(screen.getByTestId('deployment-credentials-pending-apply-banner')).toBeInTheDocument();
    expect(screen.getByTestId('deployment-credentials-pending-apply-badge')).toBeInTheDocument();

    // First retry succeeds but still at applied_revision=24 -> refresh error clears, pending-apply persists
    fireEvent.click(screen.getByTestId('deployment-credentials-refresh'));
    await waitFor(() => {
      expect(screen.queryByTestId('deployment-credentials-refresh-error')).not.toBeInTheDocument();
    });
    expect(screen.getByTestId('deployment-credentials-pending-apply-banner')).toBeInTheDocument();

    // Second retry confirms applied_revision=25 and pending_apply=false -> pending-apply clears
    fireEvent.click(screen.getByTestId('deployment-credentials-refresh'));
    await waitFor(() => {
      expect(screen.queryByTestId('deployment-credentials-pending-apply-banner')).not.toBeInTheDocument();
    });
    expect(screen.queryByTestId('deployment-credentials-pending-apply-badge')).not.toBeInTheDocument();
  });

  it('tracks target revision on save and refuses to show applied notice when another worker lags and auto-refresh fails', async () => {
    await i18n.changeLanguage('zh-CN');
    const initialRes = makeResponse({
      revision: 24,
      applied_revision: 24,
      pending_apply: false,
      fields: makeBatch2Fields(),
    });
    const peerLaggingRes = makeResponse({
      revision: 25,
      applied_revision: 24,
      pending_apply: true,
      fields: makeBatch2Fields({ BRAND_NAME: { source: 'saved', configured: true, value: 'Acme' } }),
    });
    const allSyncedRes = makeResponse({
      revision: 25,
      applied_revision: 25,
      pending_apply: false,
      fields: makeBatch2Fields({ BRAND_NAME: { source: 'saved', configured: true, value: 'Acme' } }),
    });
    mocks.fetchMock
      .mockResolvedValueOnce(initialRes)
      .mockRejectedValueOnce(new Error('HTTP 500'))
      .mockResolvedValueOnce(peerLaggingRes)
      .mockResolvedValue(allSyncedRes);
    // Saving worker applied rev 25 locally while another active worker is still on rev 24;
    // even if PUT returned pending_apply=false, the UI tracks target revision 25 until GET confirms.
    mocks.updateMock.mockResolvedValueOnce({
      revision: 25,
      changed: ['BRAND_NAME'],
      pending_apply: false,
      warnings: [],
    });

    renderPanel();
    await screen.findByTestId('general-policy-card');
    expect(screen.queryByTestId('deployment-credentials-pending-apply-banner')).not.toBeInTheDocument();

    fireEvent.change(screen.getByTestId('input-BRAND_NAME'), { target: { value: 'Acme' } });
    fireEvent.click(screen.getByTestId('save-BRAND_NAME-btn'));

    // Auto-refresh after save fails while cache still holds old rev 24 (pending_apply: false):
    // page MUST keep pending-apply banner for v25, show refresh error, and NOT show "已生效".
    await screen.findByTestId('deployment-credentials-refresh-error');
    expect(screen.getByTestId('deployment-credentials-pending-apply-banner')).toHaveTextContent('v25');
    expect(screen.getByTestId('deployment-credentials-pending-apply-badge')).toBeInTheDocument();
    expect(screen.getByTestId('deployment-credentials-notice')).not.toHaveTextContent('已生效');

    // Manual refresh succeeds but peer worker is still at applied_revision=24 -> banner persists, still not "已生效"
    fireEvent.click(screen.getByTestId('deployment-credentials-refresh'));
    await waitFor(() => {
      expect(screen.queryByTestId('deployment-credentials-refresh-error')).not.toBeInTheDocument();
    });
    expect(screen.getByTestId('deployment-credentials-pending-apply-banner')).toHaveTextContent('v25');
    expect(screen.queryByTestId('deployment-credentials-notice')).not.toBeInTheDocument();

    // Next manual refresh confirms all workers reached applied_revision=25 and pending_apply=false ->
    // pending-apply clears and "已加密保存并生效" notice is finally displayed.
    fireEvent.click(screen.getByTestId('deployment-credentials-refresh'));
    await waitFor(() => {
      expect(screen.queryByTestId('deployment-credentials-pending-apply-banner')).not.toBeInTheDocument();
    });
    expect(screen.queryByTestId('deployment-credentials-pending-apply-badge')).not.toBeInTheDocument();
    expect(screen.getByTestId('deployment-credentials-notice')).toHaveTextContent(
      '已加密保存并生效（当前版本 v25）',
    );
  });

  it('Card E APNs private key uses default-masked multiline input, preserves PEM newlines, and clears draft after save', async () => {
    await i18n.changeLanguage('zh-CN');
    mocks.fetchMock.mockResolvedValue(
      makeResponse({
        revision: 30,
        applied_revision: 30,
        pending_apply: false,
        fields: makeBatch2Fields(),
      }),
    );
    mocks.updateMock.mockResolvedValueOnce({
      revision: 31,
      changed: ['APNS_KEY_ID', 'APNS_TEAM_ID', 'APNS_PRIVATE_KEY', 'APNS_BUNDLE_IDS'],
      pending_apply: false,
      warnings: [],
    });

    renderPanel();
    await screen.findByTestId('extensions-push-card');

    fireEvent.click(screen.getByTestId('toggle-apns-section'));
    const pemInput = screen.getByTestId('input-APNS_PRIVATE_KEY');
    expect(pemInput.tagName).toBe('TEXTAREA');
    expect(pemInput).toHaveAttribute('data-masked', 'true');

    // Toggle visibility reveals and hides again
    fireEvent.click(screen.getByTestId('toggle-apns-private-key-visibility'));
    expect(pemInput).toHaveAttribute('data-masked', 'false');

    const samplePem =
      '-----BEGIN PRIVATE KEY-----\nMIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEH\n-----END PRIVATE KEY-----';
    fireEvent.change(screen.getByTestId('input-APNS_KEY_ID'), { target: { value: 'AB12CD34EF' } });
    fireEvent.change(screen.getByTestId('input-APNS_TEAM_ID'), { target: { value: '9876543210' } });
    fireEvent.change(pemInput, { target: { value: samplePem } });
    fireEvent.change(screen.getByTestId('input-APNS_BUNDLE_IDS'), {
      target: { value: 'com.example.app' },
    });

    fireEvent.click(screen.getByTestId('save-apns-btn'));
    await waitFor(() => {
      expect(mocks.updateMock).toHaveBeenCalledWith({
        expected_revision: 30,
        values: {
          APNS_KEY_ID: 'AB12CD34EF',
          APNS_TEAM_ID: '9876543210',
          APNS_PRIVATE_KEY: samplePem,
          APNS_BUNDLE_IDS: 'com.example.app',
        },
      });
    });

    // After save success, draft is cleared and input reverts to masked
    await waitFor(() => {
      expect(screen.getByTestId('input-APNS_PRIVATE_KEY')).toHaveValue('');
      expect(screen.getByTestId('input-APNS_PRIVATE_KEY')).toHaveAttribute('data-masked', 'true');
    });

    // Pasting a new private key after revealing and saving stays masked
    const nextPem =
      '-----BEGIN PRIVATE KEY-----\nNEXTKEYLINE1234567890\n-----END PRIVATE KEY-----';
    fireEvent.change(screen.getByTestId('input-APNS_PRIVATE_KEY'), { target: { value: nextPem } });
    expect(screen.getByTestId('input-APNS_PRIVATE_KEY')).toHaveValue(nextPem);
    expect(screen.getByTestId('input-APNS_PRIVATE_KEY')).toHaveAttribute('data-masked', 'true');
  });

  function makeBatch3ChannelFields(
    overrides: Record<string, Partial<DeploymentSettingField>> = {},
  ): DeploymentSettingField[] {
    const channelFields: DeploymentSettingField[] = [
      {
        name: 'DALTON_CAP_CHANNEL_GATEWAY',
        section: 'channels',
        label_zh: '消息渠道网关总能力开关',
        label_en: 'Channel Gateway Capability',
        secret: false,
        credential_group: null,
        pair_with: null,
        input_kind: 'boolean',
        requires_restart: 'gateway_hint',
        test_kind: null,
        batch: 3,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        effective_value: true,
      },
      {
        name: 'DALTON_CAP_CHANNEL_FEISHU',
        section: 'channels',
        label_zh: '飞书机器人与卡片通知能力开关',
        label_en: 'Feishu Channel Capability',
        secret: false,
        credential_group: null,
        pair_with: null,
        input_kind: 'boolean',
        requires_restart: 'gateway_hint',
        test_kind: null,
        batch: 3,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        effective_value: false,
      },
      {
        name: 'DALTON_CAP_CHANNEL_DISCORD',
        section: 'channels',
        label_zh: 'Discord 机器人频道与私信能力开关',
        label_en: 'Discord Channel Capability',
        secret: false,
        credential_group: null,
        pair_with: null,
        input_kind: 'boolean',
        requires_restart: 'gateway_hint',
        test_kind: null,
        batch: 3,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        effective_value: false,
      },
      {
        name: 'DALTON_CAP_CHANNEL_WEIXIN',
        section: 'channels',
        label_zh: '微信机器人能力开关',
        label_en: 'Weixin Channel Capability',
        secret: false,
        credential_group: null,
        pair_with: null,
        input_kind: 'boolean',
        requires_restart: 'gateway_hint',
        test_kind: null,
        batch: 3,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        effective_value: false,
      },
      {
        name: 'DALTON_NOTIFY_VIA_GATEWAY',
        section: 'channels',
        label_zh: '通知统一经由渠道网关投递',
        label_en: 'Deliver Notifications via Channel Gateway',
        secret: false,
        credential_group: null,
        pair_with: null,
        input_kind: 'boolean',
        requires_restart: 'none',
        test_kind: null,
        batch: 3,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        effective_value: true,
      },
      {
        name: 'FEISHU_SEND_CARD_TIMEOUT_S',
        section: 'channels',
        label_zh: '飞书消息卡片发送超时（秒）',
        label_en: 'Feishu Card Send Timeout (seconds)',
        secret: false,
        credential_group: null,
        pair_with: null,
        input_kind: 'text',
        requires_restart: 'none',
        test_kind: null,
        batch: 3,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        value: null,
      },
      {
        name: 'DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS',
        section: 'channels',
        label_zh: '微信同时在线绑定账号上限',
        label_en: 'Max Concurrent Weixin Accounts',
        secret: false,
        credential_group: null,
        pair_with: null,
        input_kind: 'text',
        requires_restart: 'none',
        test_kind: null,
        batch: 3,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        value: null,
      },
      {
        name: 'DALTON_DISCORD_BOT_TOKEN',
        section: 'channels',
        label_zh: 'Discord 机器人令牌（Bot Token）',
        label_en: 'Discord Bot Token',
        secret: true,
        credential_group: 'discord_bot',
        pair_with: 'DALTON_DISCORD_APPLICATION_ID',
        input_kind: 'secret',
        requires_restart: 'gateway_hint',
        test_kind: 'discord_bot',
        batch: 3,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
      },
      {
        name: 'DALTON_DISCORD_APPLICATION_ID',
        section: 'channels',
        label_zh: 'Discord 应用 ID（Application ID，选填）',
        label_en: 'Discord Application ID (Optional)',
        secret: false,
        credential_group: 'discord_bot',
        pair_with: 'DALTON_DISCORD_BOT_TOKEN',
        input_kind: 'text',
        requires_restart: 'gateway_hint',
        test_kind: 'discord_bot',
        batch: 3,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        value: null,
      },
      {
        name: 'WEB_BASE_URL',
        section: 'channels',
        label_zh: '渠道消息卡片前端跳转根地址',
        label_en: 'Channel Card Web Base URL',
        secret: false,
        credential_group: null,
        pair_with: null,
        input_kind: 'url',
        requires_restart: 'gateway_hint',
        test_kind: null,
        batch: 3,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        value: null,
      },
      {
        name: 'DALTON_FEISHU_ENABLED',
        section: 'channels',
        label_zh: '网关启用飞书机器人适配器',
        label_en: 'Enable Feishu Adapter in Gateway',
        secret: false,
        credential_group: null,
        pair_with: null,
        input_kind: 'boolean',
        requires_restart: 'gateway_hint',
        test_kind: null,
        batch: 3,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        effective_value: false,
      },
      {
        name: 'DALTON_DISCORD_ENABLED',
        section: 'channels',
        label_zh: '网关启用 Discord 机器人适配器',
        label_en: 'Enable Discord Adapter in Gateway',
        secret: false,
        credential_group: null,
        pair_with: null,
        input_kind: 'boolean',
        requires_restart: 'gateway_hint',
        test_kind: null,
        batch: 3,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        effective_value: false,
      },
      {
        name: 'DALTON_WEIXIN_ENABLED',
        section: 'channels',
        label_zh: '网关启用微信机器人适配器',
        label_en: 'Enable Weixin Adapter in Gateway',
        secret: false,
        credential_group: null,
        pair_with: null,
        input_kind: 'boolean',
        requires_restart: 'gateway_hint',
        test_kind: null,
        batch: 3,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        effective_value: false,
      },
      {
        name: 'DALTON_STATUS_FEEDBACK_ENABLED',
        section: 'channels',
        label_zh: '渠道对话进度反馈总开关',
        label_en: 'Channel Status Feedback Master Switch',
        secret: false,
        credential_group: null,
        pair_with: null,
        input_kind: 'boolean',
        requires_restart: 'gateway_hint',
        test_kind: null,
        batch: 3,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        effective_value: true,
      },
      {
        name: 'DALTON_FEISHU_STATUS_FEEDBACK_ENABLED',
        section: 'channels',
        label_zh: '飞书对话进度反馈子开关',
        label_en: 'Feishu Status Feedback',
        secret: false,
        credential_group: null,
        pair_with: null,
        input_kind: 'boolean',
        requires_restart: 'gateway_hint',
        test_kind: null,
        batch: 3,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        effective_value: true,
      },
      {
        name: 'DALTON_DISCORD_STATUS_FEEDBACK_ENABLED',
        section: 'channels',
        label_zh: 'Discord 对话进度反馈子开关',
        label_en: 'Discord Status Feedback',
        secret: false,
        credential_group: null,
        pair_with: null,
        input_kind: 'boolean',
        requires_restart: 'gateway_hint',
        test_kind: null,
        batch: 3,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        effective_value: true,
      },
      {
        name: 'DALTON_WEIXIN_STATUS_FEEDBACK_ENABLED',
        section: 'channels',
        label_zh: '微信对话进度反馈子开关',
        label_en: 'Weixin Status Feedback',
        secret: false,
        credential_group: null,
        pair_with: null,
        input_kind: 'boolean',
        requires_restart: 'gateway_hint',
        test_kind: null,
        batch: 3,
        configured: false,
        source: 'unset',
        readonly: false,
        updated_at: null,
        effective_value: true,
      },
    ];
    return [
      ...makeBatch2Fields(overrides),
      ...channelFields.map((f) => (overrides[f.name] ? { ...f, ...overrides[f.name] } : f)),
    ];
  }

  it('Batch 3 Card F renders all 17 channel fields on Everflow, supports discord_bot probe/save, confirms Feishu App ID change, and displays gateway restart banner', async () => {
    await i18n.changeLanguage('zh-CN');
    mocks.profile = 'everflow';
    mocks.brandName = 'Everflow';
    mocks.capabilities = new Set<CapabilityId>([
      'channel_gateway',
      'channel_feishu',
      'channel_discord',
      'channel_weixin',
    ]);

    const efResp = makeResponse({
      profile: 'everflow',
      revision: 40,
      applied_revision: 40,
      pending_apply: false,
      fields: makeBatch3ChannelFields({
        DALTON_FEISHU_APP_ID: {
          source: 'saved',
          readonly: false,
          configured: true,
          value: 'cli_existing_feishu_01',
        },
        DALTON_FEISHU_APP_SECRET: {
          source: 'saved',
          readonly: false,
          configured: true,
        },
      }),
    });
    mocks.fetchMock.mockResolvedValue(efResp);

    renderPanel();
    await screen.findByTestId('channels-card');

    // Channel toggles live in Card F, not in the Batch 1 connector switches card
    expect(screen.getByTestId('switch-row-DALTON_CAP_CHANNEL_GATEWAY')).toBeInTheDocument();
    expect(screen.getByTestId('switch-row-DALTON_FEISHU_ENABLED')).toBeInTheDocument();
    expect(screen.getByTestId('switch-row-DALTON_STATUS_FEEDBACK_ENABLED')).toBeInTheDocument();
    expect(screen.getByTestId('input-FEISHU_SEND_CARD_TIMEOUT_S')).toBeInTheDocument();
    expect(screen.getByTestId('input-DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS')).toBeInTheDocument();
    expect(screen.getByTestId('input-WEB_BASE_URL')).toBeInTheDocument();

    // 1. Discord Bot connectivity probe & save -> shows gateway restart banner with launchctl command
    mocks.testMock.mockResolvedValueOnce({
      ok: true,
      network_reachable: true,
      credentials_valid: true,
      verdict: 'valid',
      detail_code: 'discord_verified',
    });
    fireEvent.change(screen.getByTestId('input-DALTON_DISCORD_BOT_TOKEN'), {
      target: { value: 'test-secret-not-real-discord-0001' },
    });
    fireEvent.change(screen.getByTestId('input-DALTON_DISCORD_APPLICATION_ID'), {
      target: { value: '123456789012345678' },
    });
    fireEvent.click(screen.getByTestId('test-discord-bot-btn'));
    await waitFor(() => {
      expect(mocks.testMock).toHaveBeenCalledWith(
        'discord_bot',
        {
          DALTON_DISCORD_BOT_TOKEN: 'test-secret-not-real-discord-0001',
          DALTON_DISCORD_APPLICATION_ID: '123456789012345678',
        },
        expect.objectContaining({ expectedRevision: 40 }),
      );
    });
    expect(await screen.findByTestId('discord-bot-probe-result')).toHaveTextContent('凭据有效');

    mocks.updateMock.mockResolvedValueOnce({
      revision: 41,
      changed: ['DALTON_DISCORD_BOT_TOKEN', 'DALTON_DISCORD_APPLICATION_ID'],
      pending_apply: false,
      warnings: [],
    });
    fireEvent.click(screen.getByTestId('save-discord-bot-btn'));
    await waitFor(() => {
      expect(mocks.updateMock).toHaveBeenCalledWith({
        expected_revision: 40,
        values: {
          DALTON_DISCORD_BOT_TOKEN: 'test-secret-not-real-discord-0001',
          DALTON_DISCORD_APPLICATION_ID: '123456789012345678',
        },
      });
    });

    const restartBanner = await screen.findByTestId('deployment-credentials-gateway-restart-banner');
    expect(restartBanner).toHaveTextContent('重启渠道网关');
    expect(restartBanner).toHaveTextContent('DALTON_FEISHU_CREDENTIAL_SOURCE=deployment');
    expect(restartBanner).not.toHaveTextContent('docker compose restart channel-gateway');
    expect(screen.getByTestId('gateway-restart-command')).toHaveTextContent(
      'launchctl kickstart -k gui/$(id -u)/com.dalton.channel-gateway',
    );

    // Dismissing the banner hides it; toggling a channel capability switch shows it again
    fireEvent.click(screen.getByTestId('dismiss-gateway-restart-banner-btn'));
    expect(
      screen.queryByTestId('deployment-credentials-gateway-restart-banner'),
    ).not.toBeInTheDocument();

    mocks.updateMock.mockResolvedValueOnce({
      revision: 42,
      changed: ['DALTON_CAP_CHANNEL_WEIXIN'],
      pending_apply: false,
      warnings: [],
    });
    const weixinCapSwitch = screen
      .getByTestId('switch-row-DALTON_CAP_CHANNEL_WEIXIN')
      .querySelector('button[role="switch"]');
    expect(weixinCapSwitch).not.toBeNull();
    fireEvent.click(weixinCapSwitch!);
    expect(
      await screen.findByTestId('deployment-credentials-gateway-restart-banner'),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('dismiss-gateway-restart-banner-btn'));

    // 2. Changing an already-saved DALTON_FEISHU_APP_ID triggers confirmation dialog
    fireEvent.change(screen.getByTestId('input-feishu-app-id'), {
      target: { value: 'cli_new_feishu_02' },
    });
    fireEvent.click(screen.getByTestId('save-feishu-app-btn'));
    const confirmDialog = await screen.findByTestId('feishu-app-id-change-dialog');
    expect(confirmDialog).toHaveTextContent('重启渠道网关');
    expect(confirmDialog).toHaveTextContent('重新完成飞书授权与账号绑定');
    expect(mocks.updateMock).toHaveBeenCalledTimes(2);

    // Cancel aborts save
    fireEvent.click(screen.getByTestId('cancel-feishu-app-id-change-btn'));
    await waitFor(() => {
      expect(screen.queryByTestId('feishu-app-id-change-dialog')).not.toBeInTheDocument();
    });
    expect(mocks.updateMock).toHaveBeenCalledTimes(2);

    // Confirm submits save and shows gateway restart banner again
    mocks.updateMock.mockResolvedValueOnce({
      revision: 43,
      changed: ['DALTON_FEISHU_APP_ID'],
      pending_apply: false,
      warnings: [],
    });
    fireEvent.click(screen.getByTestId('save-feishu-app-btn'));
    await screen.findByTestId('feishu-app-id-change-dialog');
    fireEvent.click(screen.getByTestId('confirm-feishu-app-id-change-btn'));
    await waitFor(() => {
      expect(mocks.updateMock).toHaveBeenCalledTimes(3);
      expect(mocks.updateMock).toHaveBeenLastCalledWith({
        expected_revision: 40,
        values: { DALTON_FEISHU_APP_ID: 'cli_new_feishu_02' },
      });
    });
    expect(
      await screen.findByTestId('deployment-credentials-gateway-restart-banner'),
    ).toBeInTheDocument();
  });

  it('hides Batch 3 Card F on Core profile responses', async () => {
    await i18n.changeLanguage('zh-CN');
    mocks.profile = 'core';
    mocks.brandName = 'Dalton';
    mocks.capabilities = new Set<CapabilityId>();
    mocks.fetchMock.mockResolvedValue(
      makeResponse({
        profile: 'core',
        revision: 12,
        fields: makeBatch2Fields(),
      }),
    );

    renderPanel();
    await screen.findByTestId('extensions-push-card');
    expect(screen.queryByTestId('channels-card')).not.toBeInTheDocument();
  });
});
