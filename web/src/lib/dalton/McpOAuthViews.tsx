import React, { Suspense, useEffect, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ShieldCheck, Unlink } from 'lucide-react';
import { useLocation } from 'react-router';
import { api } from '@/api/client';
import { BrandMark } from '@/components/brand/BrandMark';
import {
  DaltonInlineNotice,
  DaltonItemRow,
  DaltonLoadingRow,
  DaltonRefreshButton,
  DaltonSettingsCard,
  DaltonStatusBadge,
} from '@/components/dalton/primitives';
import PageLoading from '@/components/PageLoading/PageLoading';
import { Button } from '@/components/ui/button';
import { BRAND_NAME } from '@/config/brand';
import { useAuth } from '@/contexts/AuthContext';
import '@/pages/Login/AuthPage.css';
import '@/pages/Login/LoginPage.css';

const LoginPage = React.lazy(() => import('@/pages/Login/LoginPage'));

const MCP_GRANTS_QUERY_KEY = ['dalton', 'mcp-grants'] as const;
const RESOURCE_SCOPES = new Set(['agent:read', 'data:read', 'agent:run', 'workspace:write']);

interface McpConsentScope {
  scope: string;
  label: string;
  description: string;
}

interface McpConsentDetails {
  req_id: string;
  client_id: string;
  client_name: string;
  client_name_self_asserted?: boolean;
  client_uri?: string | null;
  logo_uri?: string | null;
  registration_source: string;
  redirect_uri_origin?: string;
  resource: string;
  scopes: McpConsentScope[];
  user: {
    user_id: string;
    email?: string | null;
    tier: string;
  };
}

interface McpConsentDecisionResponse {
  redirect_url: string;
}

export interface McpGrantRecord {
  grant_id: string;
  client_id: string;
  client_name: string;
  scopes: string[];
  created_at: string | null;
  last_used_at: string | null;
}

interface McpGrantsListResponse {
  grants: McpGrantRecord[];
}

const SCOPE_SHORT_LABELS: Record<string, string> = {
  'agent:read': '读取工作区与任务',
  'data:read': '检索研究与市场数据',
  'agent:run': '提交后台研究与建模',
  'workspace:write': '创建工作区与写文件',
  offline_access: '连续使用自动续期',
};

const TIER_LABELS: Record<string, string> = {
  admin: '管理员',
  internal: '内部成员',
  external: '外部账号',
};

function extractApiError(err: unknown, fallback: string): string {
  if (err && typeof err === 'object') {
    const resp = (err as { response?: { data?: { detail?: unknown; message?: unknown } } }).response;
    const detail = resp?.data?.detail;
    if (typeof detail === 'string' && detail.trim()) {
      return detail;
    }
    if (detail && typeof detail === 'object' && typeof (detail as { message?: unknown }).message === 'string') {
      return String((detail as { message: string }).message);
    }
    if (typeof resp?.data?.message === 'string' && resp.data.message.trim()) {
      return resp.data.message;
    }
    const msg = (err as { message?: unknown }).message;
    if (typeof msg === 'string' && msg.trim()) {
      return msg;
    }
  }
  return fallback;
}

function formatDateTime(iso: string | null): string {
  if (!iso) return '尚未使用';
  try {
    return new Date(iso).toLocaleString();
  } catch {
    return iso;
  }
}

function isSafeRedirectUrl(raw: string): boolean {
  try {
    const url = new URL(raw);
    if (url.username || url.password || url.hash) return false;
    if (url.protocol === 'https:') {
      return url.hostname !== 'localhost' && !url.hostname.endsWith('.localhost');
    }
    const normalizedHost = url.hostname.replace(/^\[|\]$/g, '');
    if (url.protocol === 'http:' && (normalizedHost === '127.0.0.1' || normalizedHost === '::1')) {
      return true;
    }
    return false;
  } catch {
    return false;
  }
}

async function probeMcpGatewayEnabled(): Promise<boolean> {
  try {
    const { status, data } = await api.get<{ resource?: string }>(
      '/.well-known/oauth-protected-resource/mcp',
    );
    return status === 200 && typeof data?.resource === 'string' && data.resource.startsWith('https://');
  } catch {
    return false;
  }
}

/**
 * OAuth 2.1 consent page (`/oauth/mcp/consent?req_id=...`).
 *
 * - Probes whether the MCP gateway is enabled first; when disabled, renders "未找到"
 *   immediately without showing the login page.
 * - When enabled and unauthenticated, renders `<LoginPage />` inline so signing in
 *   flips `isLoggedIn` in-place without losing `?req_id=...`.
 * - Displays callback scheme/host/port, CIMD client_id URL, self-asserted notice for
 *   DCR client names, and per-scope checkboxes passed as `approved_scopes`.
 */
export function OAuthMcpConsentPage() {
  const { search } = useLocation();
  const { isInitialized, isLoggedIn } = useAuth();
  const [submitting, setSubmitting] = useState<'approve' | 'deny' | null>(null);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [selectedScopes, setSelectedScopes] = useState<string[] | null>(null);

  const reqId = new URLSearchParams(search).get('req_id')?.trim() ?? '';

  const gatewayProbe = useQuery<boolean>({
    queryKey: ['dalton', 'mcp-gateway-enabled-probe'],
    queryFn: probeMcpGatewayEnabled,
    staleTime: 60_000,
    retry: false,
  });

  const gatewayEnabled = gatewayProbe.data === true;

  const consentQuery = useQuery<McpConsentDetails>({
    queryKey: ['dalton', 'mcp-consent', reqId],
    queryFn: async () => {
      const { data } = await api.get<McpConsentDetails>(
        `/api/v1/oauth/mcp/consent/${encodeURIComponent(reqId)}`,
      );
      return data;
    },
    enabled: gatewayEnabled && isInitialized && isLoggedIn && Boolean(reqId),
    retry: false,
  });

  const details = consentQuery.data;
  const initializedReqIdRef = useRef<string | null>(null);

  useEffect(() => {
    if (details && initializedReqIdRef.current !== details.req_id) {
      initializedReqIdRef.current = details.req_id;
      setSelectedScopes(details.scopes.map((s) => s.scope));
    }
  }, [details]);

  if (gatewayProbe.isPending) {
    return <PageLoading />;
  }

  if (!gatewayEnabled) {
    return (
      <div className="login-page owns-its-edge">
        <div className="login-page__card" style={{ maxWidth: '420px', width: '100%' }}>
          <div className="login-page__card-header">
            <BrandMark className="login-page__logo-icon" />
            <h1 className="login-page__title">未找到</h1>
          </div>
          <p className="login-page__subtitle">未找到该页面。</p>
        </div>
      </div>
    );
  }

  if (!isInitialized) {
    return <PageLoading />;
  }

  if (!isLoggedIn) {
    return (
      <Suspense fallback={<PageLoading />}>
        <LoginPage />
      </Suspense>
    );
  }

  const effectiveSelected = selectedScopes ?? (details ? details.scopes.map((s) => s.scope) : []);
  const hasAnyResourceScope = effectiveSelected.some((s) => RESOURCE_SCOPES.has(s));

  const toggleScope = (scope: string) => {
    setSelectedScopes((prev) => {
      const current = prev ?? (details ? details.scopes.map((s) => s.scope) : []);
      if (current.includes(scope)) {
        return current.filter((item) => item !== scope);
      }
      return [...current, scope];
    });
  };

  const handleDecision = async (decision: 'approve' | 'deny') => {
    if (!reqId || submitting) return;
    if (decision === 'approve' && !hasAnyResourceScope) {
      setSubmitError('请至少保留一项访问权限。');
      return;
    }
    setSubmitError(null);
    setSubmitting(decision);
    try {
      const payload =
        decision === 'approve'
          ? { decision, approved_scopes: effectiveSelected }
          : { decision };
      const { data } = await api.post<McpConsentDecisionResponse>(
        `/api/v1/oauth/mcp/consent/${encodeURIComponent(reqId)}`,
        payload,
      );
      if (!data?.redirect_url || !isSafeRedirectUrl(data.redirect_url)) {
        throw new Error('服务器返回了无效的回调地址');
      }
      window.location.assign(data.redirect_url);
    } catch (err: unknown) {
      setSubmitError(extractApiError(err, '授权提交失败，请返回客户端重试'));
      setSubmitting(null);
    }
  };

  const isCimd = details?.registration_source === 'cimd';
  const isSelfAssertedName = details?.client_name_self_asserted ?? !isCimd;

  return (
    <div className="login-page owns-its-edge">
      <div className="login-page__card" style={{ maxWidth: '500px', width: '100%' }}>
        <div className="login-page__card-header">
          <BrandMark className="login-page__logo-icon" />
          <h1 className="login-page__title">{BRAND_NAME} 远程 MCP 授权</h1>
        </div>

        {!reqId && (
          <div className="login-page__form">
            <div className="login-page__error" role="alert">
              缺少授权请求标识（req_id），请从外部客户端重新发起连接。
            </div>
          </div>
        )}

        {reqId && consentQuery.isPending && (
          <p className="login-page__subtitle">正在读取授权请求详情…</p>
        )}

        {reqId && consentQuery.isError && (
          <div className="login-page__form">
            <div className="login-page__error" role="alert">
              {extractApiError(consentQuery.error, '授权请求不存在或已过期，请从客户端重新发起连接。')}
            </div>
          </div>
        )}

        {details && (
          <div className="space-y-4 text-left">
            <div
              className="rounded-lg border p-3.5 space-y-2"
              style={{
                borderColor: 'var(--color-border-default)',
                backgroundColor: 'var(--color-bg-subtle)',
              }}
            >
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs font-medium" style={{ color: 'var(--color-text-tertiary)' }}>
                  请求授权的客户端
                </span>
                <DaltonStatusBadge
                  tone={isCimd ? 'accent' : 'warning'}
                  label={isCimd ? 'CIMD 验证客户端' : 'DCR 自报名称'}
                />
              </div>
              <div className="text-base font-semibold" style={{ color: 'var(--color-text-primary)' }}>
                {details.client_name}
              </div>
              {isSelfAssertedName && (
                <p className="text-xs" style={{ color: 'var(--color-warning)' }}>
                  提示：该客户端名称由对方动态注册时自报，请核对下方回调地址后再决定是否授权。
                </p>
              )}
              {isCimd && (
                <div className="space-y-0.5">
                  <div className="text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
                    客户端元数据地址（client_id）
                  </div>
                  <div
                    className="text-xs break-all font-mono"
                    style={{ color: 'var(--color-text-secondary)' }}
                  >
                    {details.client_id}
                  </div>
                </div>
              )}
              {details.redirect_uri_origin && (
                <div className="space-y-0.5 pt-1 border-t" style={{ borderColor: 'var(--color-border-muted)' }}>
                  <div className="text-[11px]" style={{ color: 'var(--color-text-tertiary)' }}>
                    授权回调目标（协议 / 主机 / 端口）
                  </div>
                  <div
                    className="text-xs break-all font-mono font-medium"
                    style={{ color: 'var(--color-text-primary)' }}
                  >
                    {details.redirect_uri_origin}
                  </div>
                </div>
              )}
            </div>

            <div
              className="rounded-lg border p-3.5 space-y-1"
              style={{ borderColor: 'var(--color-border-default)' }}
            >
              <div className="flex items-center justify-between gap-2">
                <span className="text-xs font-medium" style={{ color: 'var(--color-text-tertiary)' }}>
                  当前授权账号
                </span>
                <DaltonStatusBadge
                  tone="neutral"
                  label={TIER_LABELS[details.user.tier] ?? details.user.tier}
                />
              </div>
              <div className="text-sm font-medium" style={{ color: 'var(--color-text-primary)' }}>
                {details.user.email || details.user.user_id}
              </div>
              {details.user.tier === 'external' && (
                <p className="text-xs pt-1" style={{ color: 'var(--color-text-secondary)' }}>
                  外部账号仅能访问您本人的工作区与授权研究数据，无法访问团队内部共享资料。
                </p>
              )}
            </div>

            <div className="space-y-2">
              <div
                className="flex items-center gap-1.5 text-xs font-medium"
                style={{ color: 'var(--color-text-secondary)' }}
              >
                <ShieldCheck className="h-4 w-4" />
                <span>选择授予该客户端的权限（已选 {effectiveSelected.length} / {details.scopes.length} 项）：</span>
              </div>
              <ul
                className="rounded-lg border divide-y"
                style={{ borderColor: 'var(--color-border-default)' }}
              >
                {details.scopes.map((item) => {
                  const checked = effectiveSelected.includes(item.scope);
                  return (
                    <li key={item.scope} className="px-3.5 py-2.5">
                      <label className="flex items-start gap-2.5 cursor-pointer">
                        <input
                          type="checkbox"
                          className="mt-1 h-4 w-4 shrink-0"
                          checked={checked}
                          onChange={() => toggleScope(item.scope)}
                        />
                        <div className="min-w-0 flex-1 space-y-0.5">
                          <div className="flex items-center justify-between gap-2">
                            <span
                              className="text-sm font-medium"
                              style={{ color: 'var(--color-text-primary)' }}
                            >
                              {item.label}
                            </span>
                            <code
                              className="text-[11px] px-1.5 py-0.5 rounded"
                              style={{
                                color: 'var(--color-text-tertiary)',
                                backgroundColor: 'var(--color-bg-subtle)',
                              }}
                            >
                              {item.scope}
                            </code>
                          </div>
                          {item.description && (
                            <p className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
                              {item.description}
                            </p>
                          )}
                        </div>
                      </label>
                    </li>
                  );
                })}
              </ul>
              <p className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
                连续使用会自动续期，可随时在设置里断开。
              </p>
            </div>

            {!hasAnyResourceScope && (
              <DaltonInlineNotice tone="warning">请至少勾选一项访问权限后再允许连接。</DaltonInlineNotice>
            )}

            {submitError && (
              <DaltonInlineNotice tone="error">{submitError}</DaltonInlineNotice>
            )}

            <div className="flex items-center justify-end gap-2 pt-2">
              <Button
                type="button"
                variant="outline"
                disabled={submitting !== null}
                onClick={() => void handleDecision('deny')}
              >
                {submitting === 'deny' ? '正在拒绝…' : '拒绝'}
              </Button>
              <Button
                type="button"
                disabled={submitting !== null || !hasAnyResourceScope}
                onClick={() => void handleDecision('approve')}
              >
                {submitting === 'approve' ? '正在授权…' : '允许连接'}
              </Button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

/**
 * Settings → Integrations card listing active remote MCP OAuth grants with instant disconnect.
 */
export function DaltonMcpGrantsCard() {
  const queryClient = useQueryClient();
  const [notice, setNotice] = useState<{ tone: 'success' | 'error'; text: string } | null>(null);
  const [revokingId, setRevokingId] = useState<string | null>(null);

  const grantsQuery = useQuery<McpGrantsListResponse>({
    queryKey: MCP_GRANTS_QUERY_KEY,
    queryFn: async () => {
      const { data } = await api.get<McpGrantsListResponse>('/api/v1/dalton/integrations/mcp-grants');
      return data;
    },
    staleTime: 30_000,
  });

  const revokeMutation = useMutation({
    mutationFn: async (grantId: string) => {
      setRevokingId(grantId);
      await api.delete(`/api/v1/dalton/integrations/mcp-grants/${encodeURIComponent(grantId)}`);
    },
    onSuccess: () => {
      setNotice({ tone: 'success', text: '已断开该客户端授权，旧访问令牌将立即失效。' });
      void queryClient.invalidateQueries({ queryKey: MCP_GRANTS_QUERY_KEY });
    },
    onError: (err: unknown) => {
      setNotice({ tone: 'error', text: extractApiError(err, '断开授权失败，请稍后重试。') });
    },
    onSettled: () => {
      setRevokingId(null);
    },
  });

  const grants = grantsQuery.data?.grants ?? [];

  return (
    <DaltonSettingsCard
      testId="dalton-mcp-grants-card"
      title="外部 MCP 客户端授权"
      description="管理通过 OAuth 2.1 连接本账号的外部 MCP 客户端。连续使用会自动续期，可随时在此断开。"
      layout="rows"
      action={
        <DaltonRefreshButton
          busy={grantsQuery.isFetching}
          onClick={() => void grantsQuery.refetch()}
        />
      }
      below={notice ? <DaltonInlineNotice tone={notice.tone}>{notice.text}</DaltonInlineNotice> : undefined}
    >
      {grantsQuery.isPending && <DaltonLoadingRow label="正在加载授权记录…" />}

      {grantsQuery.isError && (
        <div className="px-4 py-3">
          <DaltonInlineNotice tone="error">
            {extractApiError(grantsQuery.error, '无法加载外部 MCP 授权列表。')}
          </DaltonInlineNotice>
        </div>
      )}

      {!grantsQuery.isPending && !grantsQuery.isError && grants.length === 0 && (
        <div
          className="px-[18px] py-3.5 text-xs"
          style={{ color: 'var(--color-text-tertiary)' }}
        >
          暂无已授权的外部 MCP 客户端。
        </div>
      )}

      {grants.map((grant) => {
        const scopeSummary = grant.scopes
          .map((s) => SCOPE_SHORT_LABELS[s] ?? s)
          .join(' · ');
        const busy = revokingId === grant.grant_id;
        return (
          <DaltonItemRow
            key={grant.grant_id}
            testId={`mcp-grant-row-${grant.grant_id}`}
            title={
              <>
                <span>{grant.client_name}</span>
                <DaltonStatusBadge tone="success" label="已连接" />
              </>
            }
            subtitle={scopeSummary || grant.scopes.join(', ')}
            meta={`授权时间：${formatDateTime(grant.created_at)} · 最近使用：${formatDateTime(grant.last_used_at)}`}
            trailing={
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={busy}
                onClick={() => revokeMutation.mutate(grant.grant_id)}
                className="h-8 gap-1.5 text-xs"
              >
                <Unlink className="h-3.5 w-3.5" />
                <span>{busy ? '断开中…' : '断开连接'}</span>
              </Button>
            }
          />
        );
      })}
    </DaltonSettingsCard>
  );
}

export default OAuthMcpConsentPage;
