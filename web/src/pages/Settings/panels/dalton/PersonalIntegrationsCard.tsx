import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { ExternalLink, RefreshCw, ShieldCheck } from 'lucide-react';
import { ApiError } from '@/api/client';
import { getPrivacyUrl } from '@/config/supportLinks';
import { Button } from '@/components/ui/button';
import { ModalShell } from '@/components/ui/ModalShell';
import { OverlayPortal } from '@/components/ui/overlay-portal';
import { Select } from '@/components/ui/select';
import {
  DaltonInlineNotice,
  DaltonItemRow,
  DaltonKeyValueList,
  DaltonLoadingRow,
  DaltonRefreshButton,
  DaltonSettingsCard,
  DaltonStatusBadge,
} from '@/components/dalton/primitives';
import { useBfcacheRestore } from '@/hooks/useBfcacheRestore';
import {
  PERSONAL_INTEGRATION_CAPABILITIES,
  useCapabilities,
  type CapabilityId,
} from '@/hooks/useCapabilities';
import { useLocale } from '@/hooks/useLocale';
import { isDesktopShell } from '@/lib/desktop';
import { formatTimestamp } from '@/lib/format';
import { queryKeys } from '@/lib/queryKeys';
import {
  authorizePersonalIntegration,
  confirmPersonalIntegration,
  disconnectPersonalIntegrationProvider,
  disconnectPersonalIntegrationService,
  retryPersonalIntegrationRevoke,
  updatePersonalIntegrationPreferences,
  usePersonalGoogleCalendarsQuery,
  usePersonalIntegrationsQuery,
  type AuthorizePersonalIntegrationRequest,
  type PersonalIntegrationConnection,
  type PersonalIntegrationConnectorInfo,
  type PersonalIntegrationProvider,
  type PersonalIntegrationPurgeLedger,
  type PersonalIntegrationService,
  type PersonalIntegrationsListResponse,
} from '@/lib/dalton/personalIntegrationsApi';

interface BannerPurgeTracking {
  kind: 'service' | 'provider_all' | 'switch' | 'retry_revoke';
  provider: PersonalIntegrationProvider;
  service?: PersonalIntegrationService;
  purgeIds: string[];
  baselineData: PersonalIntegrationsListResponse | undefined;
  feishuSuffix?: string;
  remoteMode?: 'remote_if_sole' | 'local_only';
}

interface BannerState {
  tone: 'info' | 'success' | 'warning' | 'error';
  text: string;
  tracking?: BannerPurgeTracking;
}

interface PendingAccountSwitchState {
  confirmationToken: string;
  provider: PersonalIntegrationProvider;
  service: PersonalIntegrationService;
  previousEmail: string | null;
  newEmail: string | null;
}

interface DisconnectDialogState {
  connection: PersonalIntegrationConnection;
  hasGoogleSibling: boolean;
}

const SERVICE_META: Record<
  `${PersonalIntegrationProvider}:${PersonalIntegrationService}`,
  { title: string; titleKey: string; subtitle: string; subtitleKey?: string; capability: CapabilityId }
> = {
  'google:calendar': {
    title: 'Google 日历',
    titleKey: 'settings:dalton.personalIntegrations.services.googleCalendar',
    subtitle: '',
    subtitleKey: 'settings:dalton.personalCalendarWrite.serviceSubtitle',
    capability: 'google_calendar',
  },
  'feishu:calendar': {
    title: '飞书日历',
    titleKey: 'settings:dalton.personalIntegrations.services.feishuCalendar',
    subtitle: '',
    subtitleKey: 'settings:dalton.personalCalendarWrite.serviceSubtitle',
    capability: 'feishu_calendar',
  },
  'feishu:mail': {
    title: '飞书邮箱',
    titleKey: 'settings:dalton.personalIntegrations.services.feishuMail',
    subtitle: '连接本人飞书邮箱并查看授权状态（当前为只读授权）。',
    capability: 'feishu_mail',
  },
  'google:mail': {
    title: 'Gmail',
    titleKey: 'settings:dalton.personalIntegrations.services.googleMail',
    subtitle: '在私密对话中检索和阅读本人邮件，并可按需保存邮件草稿。',
    capability: 'google_gmail',
  },
};

function serviceKey(
  provider: PersonalIntegrationProvider,
  service: PersonalIntegrationService,
): `${PersonalIntegrationProvider}:${PersonalIntegrationService}` {
  return `${provider}:${service}`;
}

interface PurgeStatusSummaryItem {
  local_purge_status?: string;
  remote_revoke_status?: string;
}

function resolveGoogleDisconnectBanner(
  kind: 'service' | 'provider_all',
  purges: PurgeStatusSummaryItem[],
  opts: {
    allTrackedFound: boolean;
    hasPurgingConn?: boolean;
    remoteMode?: 'remote_if_sole' | 'local_only';
    allowOmittedRemoteAsLocalDone?: boolean;
  },
): { tone: 'info' | 'success' | 'warning' | 'error'; text: string } {
  const hasRunningLocal =
    Boolean(opts.hasPurgingConn) || purges.some((p) => p.local_purge_status === 'running');
  const hasRetryableRemote = purges.some((p) => p.remote_revoke_status === 'failed_retryable');
  const hasPendingRemote = purges.some((p) => p.remote_revoke_status === 'pending');
  const anyRemoteSuperseded = purges.some((p) => p.remote_revoke_status === 'superseded');
  const hasPurges = opts.allTrackedFound && purges.length > 0;
  const allLocalCompleted =
    hasPurges &&
    purges.every(
      (p) => p.local_purge_status === 'completed' || p.local_purge_status === 'not_required',
    );
  const allRemoteTerminalOk =
    hasPurges &&
    purges.every(
      (p) =>
        p.remote_revoke_status === 'succeeded' || p.remote_revoke_status === 'not_applicable',
    );
  const anyRemoteSucceeded =
    hasPurges && purges.some((p) => p.remote_revoke_status === 'succeeded');
  const allRemoteNotApplicable =
    hasPurges && purges.every((p) => p.remote_revoke_status === 'not_applicable');
  const allRemoteOmitted =
    opts.allowOmittedRemoteAsLocalDone &&
    hasPurges &&
    purges.every((p) => !p.remote_revoke_status);

  if (kind === 'provider_all') {
    if (hasRunningLocal) {
      return {
        tone: 'info',
        text: '已断开全部 Google 服务，正在后台清理关联本地个人数据，清理完成后将自动撤销 Google 授权。',
      };
    }
    if (hasRetryableRemote) {
      return {
        tone: 'warning',
        text: '已断开全部 Google 服务，关联本地个人数据已清理完成，Google 远端撤销待重试。',
      };
    }
    if (hasPendingRemote) {
      return {
        tone: 'info',
        text: '已断开全部 Google 服务，关联本地个人数据已清理完成，正在后台撤销 Google 授权。',
      };
    }
    if (anyRemoteSuperseded) {
      return {
        tone: 'info',
        text: '已断开原 Google 服务，因检测到新的授权，旧的 Google 远端撤销任务已终止。',
      };
    }
    if (allLocalCompleted && allRemoteTerminalOk && anyRemoteSucceeded) {
      return {
        tone: 'success',
        text: '已断开全部 Google 服务，关联本地个人数据已清理完成，Google 授权已撤销。',
      };
    }
    if ((allLocalCompleted && (allRemoteNotApplicable || allRemoteOmitted)) || (opts.allowOmittedRemoteAsLocalDone && purges.length === 0)) {
      return {
        tone: 'success',
        text: '已断开全部 Google 服务，关联本地个人数据已清理完成。',
      };
    }
    return {
      tone: 'info',
      text: '已断开全部 Google 服务，暂未收到 Google 远端撤销的明确确认结果，请稍后刷新查看。',
    };
  }

  if (hasRunningLocal) {
    return {
      tone: 'info',
      text: '已断开连接，正在后台清理关联对话个人数据。',
    };
  }
  if (hasRetryableRemote) {
    return {
      tone: 'warning',
      text: '已断开连接，关联个人数据已清理完成，Google 远端撤销待重试。',
    };
  }
  if (hasPendingRemote) {
    return {
      tone: 'info',
      text: '已断开连接，关联个人数据已清理完成，正在后台撤销 Google 授权。',
    };
  }
  if (anyRemoteSuperseded) {
    return {
      tone: 'info',
      text: '已断开原连接，因检测到新的授权，旧的 Google 远端撤销任务已终止。',
    };
  }
  if (allLocalCompleted && allRemoteTerminalOk && anyRemoteSucceeded) {
    return {
      tone: 'success',
      text: '已断开连接，关联个人数据已清理完成，Google 授权已撤销。',
    };
  }
  if (
    allLocalCompleted &&
    (opts.remoteMode !== 'remote_if_sole' || allRemoteNotApplicable || allRemoteOmitted)
  ) {
    return {
      tone: 'success',
      text: '已断开连接，关联个人数据已清理完成。',
    };
  }
  return {
    tone: 'info',
    text:
      opts.remoteMode === 'remote_if_sole'
        ? '已断开连接，暂未收到 Google 远端撤销的明确确认结果，请稍后刷新查看。'
        : '已断开连接，请稍后刷新确认关联个人数据清理状态。',
  };
}

function statusBadgeMeta(
  conn: PersonalIntegrationConnection | undefined,
  connector: PersonalIntegrationConnectorInfo | undefined,
): { label: string; tone: 'success' | 'warning' | 'accent' | 'neutral' } {
  if (conn) {
    switch (conn.status) {
      case 'connected':
        return { label: '已连接', tone: 'success' };
      case 'needs_reauth':
        return { label: '需重新授权', tone: 'warning' };
      case 'refresh_ambiguous':
        return { label: '状态待确认', tone: 'warning' };
      case 'disconnect_pending':
      case 'revoked_purging':
        return { label: '正在清理数据', tone: 'accent' };
    }
  }
  if (connector && connector.langsmith_tracing_enabled) {
    return { label: '不可用', tone: 'warning' };
  }
  if (connector && !connector.credentials_ready) {
    return { label: '待配置凭据', tone: 'neutral' };
  }
  if (connector && !connector.ready) {
    return { label: '待完成环境配置', tone: 'warning' };
  }
  return { label: '可连接', tone: 'neutral' };
}

const GOOGLE_CALENDAR_WRITE_SCOPES = new Set([
  'https://www.googleapis.com/auth/calendar.events',
  'https://www.googleapis.com/auth/calendar.events.owned',
  'https://www.googleapis.com/auth/calendar',
]);

function hasTrackerCalendarWriteScope(conn: PersonalIntegrationConnection | undefined): boolean {
  if (!conn || conn.provider !== 'google' || conn.service !== 'calendar') return false;
  if (typeof conn.has_tracker_write_scope === 'boolean') {
    return conn.has_tracker_write_scope;
  }
  return (conn.granted_scopes ?? []).some((s) => GOOGLE_CALENDAR_WRITE_SCOPES.has(s));
}

function isGmailPartialGrant(conn: PersonalIntegrationConnection): boolean {
  if (conn.provider !== 'google' || conn.service !== 'mail') return false;
  const scopes = new Set(conn.granted_scopes);
  const hasDraft =
    scopes.has('https://www.googleapis.com/auth/gmail.drafts.create') ||
    scopes.has('https://www.googleapis.com/auth/gmail.compose');
  return scopes.has('https://www.googleapis.com/auth/gmail.readonly') && !hasDraft;
}

function extractApiErrorData(err: unknown): Record<string, unknown> | null {
  if (err instanceof ApiError && err.response?.data && typeof err.response.data === 'object') {
    const data = err.response.data as Record<string, unknown>;
    if (data.detail && typeof data.detail === 'object') {
      return data.detail as Record<string, unknown>;
    }
    return data;
  }
  return null;
}

function resolvePrivacyPolicyUrl(profile: string): string | null {
  if (profile === 'everflow') {
    return '/help/everflow/privacy/';
  }
  return getPrivacyUrl();
}

/**
 * How long a browser tab may take to leave for the OAuth provider before we
 * treat the navigation as cancelled/blocked and unlock the action buttons.
 */
const REDIRECT_LEAVE_GRACE_MS = 5_000;

export function PersonalIntegrationsCard() {
  const queryClient = useQueryClient();
  const locale = useLocale();
  const { t } = useTranslation(['settings', 'daltonIntegrations']);
  const { hasCapability, profile } = useCapabilities();
  const anyCapEnabled = hasCapability(PERSONAL_INTEGRATION_CAPABILITIES);
  const { data, isLoading, isFetching, error, refetch } = usePersonalIntegrationsQuery(true);

  const [banner, setBanner] = useState<BannerState | null>(null);
  const [preSwitchTarget, setPreSwitchTarget] = useState<{
    provider: PersonalIntegrationProvider;
    service: PersonalIntegrationService;
  } | null>(null);
  const [pendingSwitch, setPendingSwitch] = useState<PendingAccountSwitchState | null>(null);
  const [disconnectDialog, setDisconnectDialog] = useState<DisconnectDialogState | null>(null);
  const [grantTrackerWrite, setGrantTrackerWrite] = useState(false);
  // An unsaved pick belongs to the account it was made for; another account starts from its saved value.
  const [trackerCalendarInput, setTrackerCalendarInput] = useState<{
    accountKey: string;
    value: string;
  } | null>(null);
  const [isRedirecting, setIsRedirecting] = useState(false);
  const preSwitchTitleId = useId();
  const confirmSwitchTitleId = useId();
  const disconnectTitleId = useId();
  const callbackHandledRef = useRef(false);
  const authorizeSeqRef = useRef(0);
  const redirectCleanupRef = useRef<(() => void) | null>(null);

  const clearRedirectGuard = () => {
    redirectCleanupRef.current?.();
    redirectCleanupRef.current = null;
  };

  useEffect(
    () => () => {
      authorizeSeqRef.current += 1;
      redirectCleanupRef.current?.();
      redirectCleanupRef.current = null;
    },
    [],
  );

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.personalIntegrations() });
  };

  // Handle OAuth callback query params + #confirmation_token fragment once on mount
  useEffect(() => {
    if (callbackHandledRef.current || typeof window === 'undefined') return;
    const url = new URL(window.location.href);
    const status = url.searchParams.get('integration_status');
    const cbProvider = url.searchParams.get('provider') as PersonalIntegrationProvider | null;
    const cbService = url.searchParams.get('service') as PersonalIntegrationService | null;
    const errorCode = url.searchParams.get('error_code');
    const partialGrant = url.searchParams.get('partial_grant') === '1';

    const hashParams = new URLSearchParams(url.hash.replace(/^#/, ''));
    const confirmToken = hashParams.get('confirmation_token');

    if (!status && !confirmToken) return;
    callbackHandledRef.current = true;

    // Scrub sensitive fragment token and transient callback params from address bar immediately
    for (const key of [
      'integration_status',
      'provider',
      'service',
      'error_code',
      'partial_grant',
    ]) {
      url.searchParams.delete(key);
    }
    hashParams.delete('confirmation_token');
    const nextHash = hashParams.toString();
    url.hash = nextHash ? `#${nextHash}` : '#dalton-personal-integrations';
    window.history.replaceState(null, '', url.pathname + url.search + url.hash);

    if (status === 'connected') {
      setBanner({
        tone: 'success',
        text: partialGrant
          ? '已连接账号（当前为只读授权，如需额外写入权限可重新授权并勾选）。'
          : '已成功连接个人账号。',
      });
      invalidate();
      return;
    }

    if (status === 'error') {
      if (errorCode === 'missing_required_scopes') {
        setBanner({
          tone: 'warning',
          text:
            cbService === 'mail'
              ? '授权时请勾选「邮箱读取」等基础权限，重新点击连接即可完成配置。'
              : '授权时请勾选「日历事件」等基础权限，重新点击连接即可完成配置。',
        });
      } else if (errorCode === 'unexpected_write_scopes') {
        setBanner({
          tone: 'warning',
          text: 'Google 返回了未请求的写入权限，为安全起见本次连接未保存；请先在 Google 账号权限页撤销旧授权后再重新连接。',
        });
      } else if (errorCode === 'missing_refresh_token_on_account_switch') {
        setBanner({
          tone: 'warning',
          text: '换账号时需重新授予离线访问权限，已保持原账号连接，请重试换账号。',
        });
      } else if (errorCode === 'calendar_write_app_permission_missing') {
        setBanner({
          tone: 'warning',
          text: t('daltonIntegrations:personalCalendarWrite.appPermissionMissingBanner'),
        });
      } else {
        setBanner({
          tone: 'warning',
          text: '本次授权尚未完成，请重新点击连接后再试。',
        });
      }
      invalidate();
      return;
    }

    if (
      confirmToken &&
      (status === 'confirmation_required' || status === 'account_switch_confirmation_required')
    ) {
      void (async () => {
        try {
          const res = await confirmPersonalIntegration({
            confirmation_token: confirmToken,
            confirm_account_switch: false,
          });
          if (res.status === 'connected') {
            setBanner({ tone: 'success', text: '已确认登录身份并启用个人连接。' });
            invalidate();
          } else if (res.status === 'account_switch_confirmation_required') {
            setPendingSwitch({
              confirmationToken: confirmToken,
              provider: res.provider,
              service: res.service,
              previousEmail: res.previous_account_email ?? null,
              newEmail: res.new_account_email ?? null,
            });
          }
        } catch (err) {
          const payload = extractApiErrorData(err);
          if (payload?.code === 'account_switch_confirmation_required') {
            setPendingSwitch({
              confirmationToken: confirmToken,
              provider:
                (payload.provider as PersonalIntegrationProvider) || cbProvider || 'google',
              service:
                (payload.service as PersonalIntegrationService) || cbService || 'calendar',
              previousEmail:
                typeof payload.previous_account_email === 'string'
                  ? payload.previous_account_email
                  : null,
              newEmail:
                typeof payload.new_account_email === 'string'
                  ? payload.new_account_email
                  : null,
            });
            return;
          }
          setBanner({
            tone: 'error',
            text:
              typeof payload?.message === 'string'
                ? payload.message
                : '确认授权时出现问题，请重新发起连接。',
          });
        }
      })();
    }
  }, []);

  const saveTrackerCalendarMutation = useMutation({
    mutationFn: async (calendarId: string) => {
      return updatePersonalIntegrationPreferences('google', 'calendar', {
        tracker_calendar_id: calendarId.trim(),
      });
    },
    onSuccess: (res) => {
      setTrackerCalendarInput({
        accountKey: `${res.connection.provider_account_id ?? ''}:${res.connection.auth_epoch ?? ''}`,
        value: res.connection.preferences.tracker_calendar_id ?? '',
      });
      setBanner({
        tone: 'success',
        text: '已更新专用财报子日历绑定配置。',
      });
      invalidate();
    },
    onError: (err: unknown) => {
      const dataObj = extractApiErrorData(err);
      const message =
        typeof dataObj?.message === 'string'
          ? dataObj.message
          : '保存财报子日历 ID 失败，请稍后重试。';
      setBanner({ tone: 'error', text: message });
    },
  });

  const authorizeMutation = useMutation({
    onMutate: () => ({ seq: ++authorizeSeqRef.current }),
    mutationFn: async (vars: {
      provider: PersonalIntegrationProvider;
      service: PersonalIntegrationService;
      switchAccount?: boolean;
      allowTrackerCalendarWrite?: boolean;
      allowCalendarWrite?: boolean;
    }) => {
      const payload: AuthorizePersonalIntegrationRequest = {
        switch_account: Boolean(vars.switchAccount),
        return_to: '/settings?tab=integrations',
      };
      if (vars.allowTrackerCalendarWrite) {
        payload.allow_tracker_calendar_write = true;
      }
      if (vars.allowCalendarWrite) {
        payload.allow_calendar_write = true;
      }
      const res = await authorizePersonalIntegration(vars.provider, vars.service, payload);
      return res;
    },
    onSuccess: (res, _vars, onMutateResult) => {
      if (onMutateResult?.seq !== authorizeSeqRef.current) return;
      const seq = onMutateResult.seq;
      setPreSwitchTarget(null);
      if (!res.authorize_url) return;

      // In the desktop shell, will-navigate hands external OAuth URLs to the system browser
      // and cancels in-window navigation, so this page stays open and should unlock immediately.
      if (isDesktopShell()) {
        clearRedirectGuard();
        try {
          window.location.assign(res.authorize_url);
        } catch {
          // Ignore synchronous URL errors; finally ensures the buttons stay usable.
        } finally {
          setIsRedirecting(false);
        }
        return;
      }

      clearRedirectGuard();
      setIsRedirecting(true);
      let left = false;
      let timer: ReturnType<typeof setTimeout> | null = null;
      const cleanup = () => {
        if (timer !== null) {
          clearTimeout(timer);
          timer = null;
        }
        window.removeEventListener('pagehide', onPageHide);
        if (redirectCleanupRef.current === cleanup) {
          redirectCleanupRef.current = null;
        }
      };
      const onPageHide = () => {
        left = true;
        cleanup();
      };
      redirectCleanupRef.current = cleanup;
      window.addEventListener('pagehide', onPageHide, { once: true });
      try {
        window.location.assign(res.authorize_url);
      } catch {
        cleanup();
        setIsRedirecting(false);
        return;
      }
      if (!left) {
        timer = setTimeout(() => {
          cleanup();
          if (!left && authorizeSeqRef.current === seq) {
            setIsRedirecting(false);
          }
        }, REDIRECT_LEAVE_GRACE_MS);
      }
    },
    onError: (err, _vars, onMutateResult) => {
      if (onMutateResult?.seq !== authorizeSeqRef.current) return;
      clearRedirectGuard();
      setIsRedirecting(false);
      setPreSwitchTarget(null);
      const payload = extractApiErrorData(err);
      setBanner({
        tone: 'warning',
        text:
          typeof payload?.message === 'string'
            ? payload.message
            : '发起授权失败，请确认管理员已完成凭据配置后重试。',
      });
    },
  });

  useBfcacheRestore(() => {
    authorizeSeqRef.current += 1;
    clearRedirectGuard();
    setIsRedirecting(false);
    authorizeMutation.reset();
    invalidate();
  });

  const confirmSwitchMutation = useMutation({
    mutationFn: async (vars: {
      token: string;
      confirmAccountSwitch: boolean;
      cancel: boolean;
    }) =>
      confirmPersonalIntegration({
        confirmation_token: vars.token,
        confirm_account_switch: vars.confirmAccountSwitch,
        cancel: vars.cancel,
      }),
    onSuccess: (res) => {
      setPendingSwitch(null);
      if (res.status === 'connected') {
        setBanner({
          tone: 'success',
          text: '已切换为新账号，原账号留下的对话个人数据正在后台清理。',
          tracking: {
            kind: 'switch',
            provider: res.provider,
            service: res.service,
            purgeIds: res.purge_id ? [res.purge_id] : [],
            baselineData: data,
          },
        });
      } else if (res.status === 'cancelled') {
        setBanner({ tone: 'info', text: '已取消换账号，继续保留原账号连接。' });
      }
      invalidate();
    },
    onError: (err) => {
      const payload = extractApiErrorData(err);
      setBanner({
        tone: 'error',
        text:
          typeof payload?.message === 'string'
            ? payload.message
            : '换账号确认失败，请重新发起换账号。',
      });
    },
  });

  const disconnectServiceMutation = useMutation({
    mutationFn: async (vars: {
      connection: PersonalIntegrationConnection;
      mode: 'remote_if_sole' | 'local_only';
    }) => {
      const res = await disconnectPersonalIntegrationService(
        vars.connection.provider,
        vars.connection.service,
        vars.mode,
      );
      return {
        res,
        prevStatus: vars.connection.status,
        provider: vars.connection.provider,
        service: vars.connection.service,
        mode: vars.mode,
      };
    },
    onSuccess: ({ res, prevStatus, provider, service, mode }) => {
      setDisconnectDialog(null);
      const localPurgeStatus = res.local_purge_status;
      const remoteRevokeStatus = res.remote_revoke_status;
      const purgeIds = res.purge_id ? [res.purge_id] : [];
      if (provider === 'feishu') {
        const ambiguousNote =
          prevStatus === 'refresh_ambiguous'
            ? ' 此前连接处于待确认刷新状态，飞书侧可能留存最长 30 天刷新令牌，建议前往飞书客户端移除应用授权。'
            : '';
        const feishuSuffix =
          '短期访问令牌最长在 7,200 秒内自然失效，可随时在飞书客户端移除应用授权。' +
          ambiguousNote;
        const purgeSentence =
          localPurgeStatus === 'running'
            ? '已在本地断开飞书连接，正在后台清理相关对话个人数据。'
            : localPurgeStatus === 'completed' || localPurgeStatus === 'not_required'
              ? '已在本地断开飞书连接，相关对话个人数据已清理完成。'
              : '已在本地断开飞书连接并启动关联对话个人数据清理。';
        setBanner({
          tone: 'info',
          text: purgeSentence + feishuSuffix,
          tracking:
            localPurgeStatus === 'running' || !localPurgeStatus
              ? {
                  kind: 'service',
                  provider,
                  service,
                  purgeIds,
                  baselineData: data,
                  feishuSuffix,
                  remoteMode: mode,
                }
              : undefined,
        });
      } else {
        const resolved = resolveGoogleDisconnectBanner(
          'service',
          [
            {
              local_purge_status: localPurgeStatus,
              remote_revoke_status: remoteRevokeStatus,
            },
          ],
          {
            allTrackedFound: Boolean(localPurgeStatus || remoteRevokeStatus),
            remoteMode: mode,
            allowOmittedRemoteAsLocalDone: true,
          },
        );
        const needsTracking =
          localPurgeStatus === 'running' ||
          remoteRevokeStatus === 'pending' ||
          remoteRevokeStatus === 'failed_retryable' ||
          !localPurgeStatus;
        setBanner({
          ...resolved,
          tracking: needsTracking
            ? {
                kind: 'service',
                provider,
                service,
                purgeIds,
                baselineData: data,
                remoteMode: mode,
              }
            : undefined,
        });
      }
      invalidate();
    },
    onError: (err) => {
      const payload = extractApiErrorData(err);
      setBanner({
        tone: 'error',
        text:
          typeof payload?.message === 'string'
            ? payload.message
            : '断开连接失败，请稍后重试。',
      });
    },
  });

  const disconnectAllGoogleMutation = useMutation({
    mutationFn: () => disconnectPersonalIntegrationProvider('google', 'remote_if_sole'),
    onSuccess: (res) => {
      setDisconnectDialog(null);
      const purges = Array.isArray(res?.purges) ? res.purges : [];
      const purgeIds = purges
        .map((p) => p.purge_id)
        .filter((id): id is string => typeof id === 'string' && id.length > 0);
      const hasRunningLocal = purges.some((p) => p.local_purge_status === 'running');
      const hasRetryableRemote = purges.some((p) => p.remote_revoke_status === 'failed_retryable');
      const hasPendingRemote = purges.some((p) => p.remote_revoke_status === 'pending');
      const tracking: BannerPurgeTracking | undefined =
        hasRunningLocal || hasRetryableRemote || hasPendingRemote
          ? {
              kind: 'provider_all',
              provider: 'google',
              purgeIds,
              baselineData: data,
              remoteMode: 'remote_if_sole',
            }
          : undefined;
      const resolved = resolveGoogleDisconnectBanner('provider_all', purges, {
        allTrackedFound: true,
        remoteMode: 'remote_if_sole',
        allowOmittedRemoteAsLocalDone: true,
      });
      setBanner({
        ...resolved,
        tracking,
      });
      invalidate();
    },
    onError: (err) => {
      const payload = extractApiErrorData(err);
      setBanner({
        tone: 'error',
        text:
          typeof payload?.message === 'string'
            ? payload.message
            : '断开全部 Google 服务失败，请稍后重试。',
      });
    },
  });

  const retryRevokeMutation = useMutation({
    mutationFn: (purgeId: string) => retryPersonalIntegrationRevoke(purgeId),
    onSuccess: () => {
      setBanner({ tone: 'success', text: '已触发 Google 远端撤销重试。' });
      invalidate();
    },
    onError: (err) => {
      const payload = extractApiErrorData(err);
      setBanner({
        tone: 'warning',
        text:
          typeof payload?.message === 'string'
            ? payload.message
            : '远端撤销重试暂未完成，系统会继续自动重试。',
      });
    },
  });

  const connectorMap = useMemo(() => {
    const map = new Map<string, PersonalIntegrationConnectorInfo>();
    for (const c of data?.connectors ?? []) {
      map.set(serviceKey(c.provider, c.service), c);
    }
    return map;
  }, [data?.connectors]);

  const connectionMap = useMemo(() => {
    const map = new Map<string, PersonalIntegrationConnection>();
    for (const c of data?.connections ?? []) {
      map.set(serviceKey(c.provider, c.service), c);
    }
    return map;
  }, [data?.connections]);

  const visibleRows = useMemo(() => {
    const keys: Array<`${PersonalIntegrationProvider}:${PersonalIntegrationService}`> = [
      'google:calendar',
      'feishu:calendar',
      'feishu:mail',
      'google:mail',
    ];
    return keys
      .map((k) => {
        const meta = SERVICE_META[k];
        const connector = connectorMap.get(k);
        const connection = connectionMap.get(k);
        const liveCapOn = hasCapability(meta.capability);
        const capOn = liveCapOn || Boolean(connector?.enabled);
        // Show service row when its capability is enabled OR a historical connection exists (§6 item 3)
        if (!capOn && !connection) return null;
        const service = k.split(':')[1] as PersonalIntegrationService;
        return {
          key: k,
          provider: k.split(':')[0] as PersonalIntegrationProvider,
          service,
          title: meta.title,
          subtitle:
            service === 'calendar' && !liveCapOn
              ? t('settings:dalton.personalCalendarWrite.serviceSubtitleReadOnly')
              : meta.subtitleKey
                ? t(meta.subtitleKey)
                : meta.subtitle,
          capOn,
          liveCapOn,
          connector,
          connection,
        };
      })
      .filter((item): item is NonNullable<typeof item> => item !== null);
  }, [connectorMap, connectionMap, hasCapability, t]);

  // The sub-calendar picker lists the connected Google account's calendars.
  const googleCalendarRow = visibleRows.find((row) => row.key === 'google:calendar');
  const trackerBindingVisible = Boolean(
    googleCalendarRow?.capOn &&
      hasCapability('fund_automations') &&
      googleCalendarRow.connector?.tracker_calendar_write_eligible &&
      googleCalendarRow.connection?.status === 'connected',
  );
  const googleCalendarConn = googleCalendarRow?.connection;
  const disconnectPending =
    disconnectServiceMutation.isPending || disconnectAllGoogleMutation.isPending;
  const googleCalendarAccountKey = `${googleCalendarConn?.provider_account_id ?? ''}:${googleCalendarConn?.auth_epoch ?? ''}`;
  const googleCalendarsQuery = usePersonalGoogleCalendarsQuery(
    trackerBindingVisible,
    googleCalendarAccountKey,
  );

  const retryablePurges: PersonalIntegrationPurgeLedger[] = useMemo(
    () =>
      (data?.active_purges ?? []).filter(
        (p) =>
          p.remote_revoke_status === 'failed_retryable' ||
          p.remote_revoke_status === 'pending' ||
          p.local_purge_status === 'running',
      ),
    [data?.active_purges],
  );

  // Keep the top banner in sync with polled purge records once a post-mutation query response lands.
  // Never infer "revoked" from a missing ledger row or a `superseded` revoke status.
  const displayBanner = useMemo<{
    tone: 'info' | 'success' | 'warning' | 'error';
    text: string;
  } | null>(() => {
    if (!banner) return null;
    const tracking = banner.tracking;
    if (!tracking || !data || data === tracking.baselineData) {
      return banner;
    }

    const activePurges = data.active_purges ?? [];
    const purgeById = new Map<string, PersonalIntegrationPurgeLedger>();
    for (const p of data.recent_purges ?? []) {
      purgeById.set(p.purge_id, p);
    }
    for (const p of activePurges) {
      purgeById.set(p.purge_id, p);
    }
    const allKnownPurges = Array.from(purgeById.values());

    const trackedPurges =
      tracking.purgeIds.length > 0
        ? tracking.purgeIds
            .map((id) => purgeById.get(id))
            .filter((p): p is PersonalIntegrationPurgeLedger => p !== undefined)
        : allKnownPurges.filter(
            (p) =>
              p.provider === tracking.provider &&
              (!tracking.service || !p.service || p.service === tracking.service),
          );
    const allTrackedFound =
      tracking.purgeIds.length > 0 && trackedPurges.length === tracking.purgeIds.length;

    const hasPurgingConn = (data.connections ?? []).some(
      (c) =>
        c.provider === tracking.provider &&
        (!tracking.service || c.service === tracking.service) &&
        (c.status === 'disconnect_pending' || c.status === 'revoked_purging'),
    );
    const hasRunningLocal =
      hasPurgingConn || trackedPurges.some((p) => p.local_purge_status === 'running');
    const allLocalCompleted =
      allTrackedFound &&
      trackedPurges.every(
        (p) => p.local_purge_status === 'completed' || p.local_purge_status === 'not_required',
      );

    if (tracking.kind === 'provider_all') {
      return resolveGoogleDisconnectBanner('provider_all', trackedPurges, {
        allTrackedFound,
        hasPurgingConn,
        remoteMode: tracking.remoteMode,
      });
    }

    if (tracking.kind === 'switch') {
      if (hasRunningLocal) {
        return {
          tone: 'info',
          text: '已切换为新账号，原账号留下的对话个人数据正在后台清理。',
        };
      }
      if (allLocalCompleted) {
        return {
          tone: 'success',
          text: '已切换为新账号，原账号留下的对话个人数据已清理完成。',
        };
      }
      return {
        tone: 'info',
        text: '已切换为新账号，请稍后刷新确认原账号数据清理状态。',
      };
    }

    if (tracking.provider === 'feishu') {
      const suffix = tracking.feishuSuffix ?? '';
      if (hasRunningLocal) {
        return {
          tone: 'info',
          text: '已在本地断开飞书连接，正在后台清理相关对话个人数据。' + suffix,
        };
      }
      if (allLocalCompleted) {
        return {
          tone: 'info',
          text: '已在本地断开飞书连接，相关对话个人数据已清理完成。' + suffix,
        };
      }
      return {
        tone: 'info',
        text: '已在本地断开飞书连接，请稍后刷新确认相关对话个人数据清理状态。' + suffix,
      };
    }

    return resolveGoogleDisconnectBanner('service', trackedPurges, {
      allTrackedFound,
      hasPurgingConn,
      remoteMode: tracking.remoteMode,
    });
  }, [banner, data]);

  const privacyUrl = resolvePrivacyPolicyUrl(profile);
  const hasExistingHistory = Boolean(
    data?.has_personal_integrations ||
      (data?.connections?.length ?? 0) > 0 ||
      (data?.active_purges?.length ?? 0) > 0,
  );

  const hasVisibleFeishuMail = visibleRows.some(
    (row) => row.provider === 'feishu' && row.service === 'mail',
  );
  const hasVisibleGoogleMail = visibleRows.some(
    (row) => row.provider === 'google' && row.service === 'mail',
  );
  // Calendar writes follow the live capability only, never a cached connector flag.
  const calendarWriteOn = visibleRows.some(
    (row) => row.service === 'calendar' && row.liveCapOn,
  );
  const cardDescription = hasVisibleGoogleMail
    ? t('settings:dalton.personalIntegrationsDescWithMail')
    : hasVisibleFeishuMail
      ? t('settings:dalton.personalIntegrationsDescWithFeishuMail')
      : calendarWriteOn
        ? t('settings:dalton.personalIntegrationsDesc')
        : t('settings:dalton.personalIntegrationsDescReadOnly');

  if (!anyCapEnabled && !hasExistingHistory && !displayBanner && !isLoading) {
    return null;
  }

  return (
    <DaltonSettingsCard
      id="dalton-personal-integrations"
      title="个人日历与邮箱连接"
      description={cardDescription}
      layout="padded"
      bodyClassName="space-y-4"
      action={
        <DaltonRefreshButton
          onClick={() => void refetch()}
          busy={isFetching}
          label="刷新连接状态"
        />
      }
    >
      {displayBanner && (
        <DaltonInlineNotice tone={displayBanner.tone} testId="personal-integrations-banner">
          {displayBanner.text}
        </DaltonInlineNotice>
      )}

      {isLoading && <DaltonLoadingRow label="正在加载个人连接状态…" />}

      {error && !isLoading && (
        <DaltonInlineNotice tone="warning" testId="personal-integrations-error">
          读取个人连接状态时遇到问题，可点击右上角刷新重试。
        </DaltonInlineNotice>
      )}

      {!isLoading && visibleRows.length > 0 && (
        <DaltonKeyValueList>
          {visibleRows.map((row) => {
            const badge = statusBadgeMeta(row.connection, row.connector);
            const conn = row.connection;
            const isBusy =
              authorizeMutation.isPending ||
              isRedirecting ||
              disconnectServiceMutation.isPending ||
              disconnectAllGoogleMutation.isPending;
            const credsReady = row.connector ? row.connector.credentials_ready : true;
            const isReady = row.connector ? row.connector.ready : true;
            const canConnect = row.capOn && isReady;
            const googleSiblings =
              conn?.provider === 'google'
                ? (data?.connections ?? []).filter(
                    (c) =>
                      c.provider === 'google' &&
                      c.provider_account_id === conn.provider_account_id &&
                      c.service !== conn.service,
                  )
                : [];
            const showConnect = !conn && row.capOn;
            const showReauth = Boolean(
              conn &&
                row.capOn &&
                (conn.status === 'needs_reauth' ||
                  conn.status === 'refresh_ambiguous' ||
                  conn.client_rotated ||
                  isGmailPartialGrant(conn)),
            );
            const trackerWriteEligible = Boolean(
              row.provider === 'google' &&
                row.service === 'calendar' &&
                row.capOn &&
                hasCapability('fund_automations') &&
                row.connector?.tracker_calendar_write_eligible,
            );
            const trackerWriteGranted =
              trackerWriteEligible && hasTrackerCalendarWriteScope(conn);
            const currentTrackerCalId =
              trackerCalendarInput?.accountKey === googleCalendarAccountKey
                ? trackerCalendarInput.value
                : (conn?.preferences?.tracker_calendar_id ?? '');
            const showTrackerCalendarBinding = Boolean(
              trackerWriteEligible && conn && conn.status === 'connected',
            );
            const showTrackerWriteCheckbox = Boolean(
              trackerWriteEligible && (!conn || showReauth),
            );
            const showTrackerWriteGrantBtn = Boolean(
              trackerWriteEligible &&
                conn &&
                conn.status === 'connected' &&
                !conn.client_rotated &&
                !trackerWriteGranted,
            );
            const calendarWriteGranted = Boolean(
              row.service === 'calendar' && conn?.has_calendar_write_scope,
            );
            const showCalendarWriteState = Boolean(
              row.service === 'calendar' &&
                row.liveCapOn &&
                conn &&
                conn.status === 'connected',
            );
            const showCalendarWriteGrantBtn = Boolean(
              showCalendarWriteState && !conn?.client_rotated && !calendarWriteGranted,
            );
            const showSwitch = Boolean(
              conn && row.capOn && row.provider === 'google' && conn.status === 'connected',
            );
            const showDisconnect = Boolean(
              conn &&
                conn.status !== 'disconnect_pending' &&
                conn.status !== 'revoked_purging',
            );
            const hasActions =
              showConnect ||
              showReauth ||
              showCalendarWriteGrantBtn ||
              showTrackerWriteGrantBtn ||
              showSwitch ||
              showDisconnect;
            const showLangsmithNote = Boolean(
              row.connector?.langsmith_tracing_enabled && row.service === 'calendar',
            );
            const showNotReadyNote = Boolean(
              !conn && !isReady && row.capOn && !row.connector?.langsmith_tracing_enabled,
            );
            const hasMeta = Boolean(
              conn || showLangsmithNote || showNotReadyNote || trackerWriteEligible,
            );

            return (
              <DaltonItemRow
                key={row.key}
                testId={`personal-integration-row-${row.provider}-${row.service}`}
                title={
                  <>
                    <span>{row.title}</span>
                    <DaltonStatusBadge tone={badge.tone} label={badge.label} />
                    {!row.capOn && conn && (
                      <DaltonStatusBadge tone="neutral" label="历史连接" />
                    )}
                    {showCalendarWriteState && (
                      <DaltonStatusBadge
                        tone={calendarWriteGranted ? 'success' : 'neutral'}
                        label={
                          calendarWriteGranted
                            ? t('settings:dalton.personalCalendarWrite.writable')
                            : t('settings:dalton.personalCalendarWrite.readOnly')
                        }
                      />
                    )}
                    {trackerWriteGranted && (
                      <DaltonStatusBadge tone="success" label="已授财报写入权限" />
                    )}
                    {conn && isGmailPartialGrant(conn) && (
                      <DaltonStatusBadge tone="accent" label="只读授权" />
                    )}
                  </>
                }
                subtitle={row.subtitle}
                meta={
                  hasMeta ? (
                    <span className="block space-y-0.5">
                      {conn?.provider_email && (
                        <span className="block">已连接账号：{conn.provider_email}</span>
                      )}
                      {conn?.last_refresh_at && (
                        <span className="block">
                          最近同步：{formatTimestamp(conn.last_refresh_at, locale)}
                        </span>
                      )}
                      {conn?.client_rotated && (
                        <span className="block text-(--color-warning)">
                          管理员已更新 OAuth 客户端，点击「重新授权」即可原地续接并保留历史对话。
                        </span>
                      )}
                      {conn && conn.status === 'needs_reauth' && !conn.client_rotated && (
                        <span className="block text-(--color-warning)">
                          {conn.last_error_code === 'missing_required_scopes'
                            ? row.service === 'mail'
                              ? '请重新授权并勾选邮箱读取权限。'
                              : '请重新授权并勾选「日历事件」权限。'
                            : '当前授权已失效，点击「重新授权」即可恢复使用。'}
                        </span>
                      )}
                      {conn?.status === 'refresh_ambiguous' && (
                        <span className="block text-(--color-warning)">
                          上次刷新结果待确认，点击「重新授权」可立即恢复稳定连接。
                        </span>
                      )}
                      {conn && isGmailPartialGrant(conn) && (
                        <span className="block">
                          当前为只读授权，如需创建邮件草稿可重新授权并勾选草稿权限。
                        </span>
                      )}
                      {showCalendarWriteState && (
                        <span
                          className="block text-(--color-text-secondary)"
                          data-testid="calendar-write-status-hint"
                        >
                          {calendarWriteGranted
                            ? t('settings:dalton.personalCalendarWrite.writableHint')
                            : t('settings:dalton.personalCalendarWrite.readOnlyHint')}
                        </span>
                      )}
                      {showTrackerWriteCheckbox && (
                        <label
                          className="mt-1.5 flex items-start gap-2 text-xs text-(--color-text-secondary) cursor-pointer"
                          data-testid="tracker-calendar-write-option"
                        >
                          <input
                            type="checkbox"
                            className="mt-0.5 h-3.5 w-3.5 rounded border-(--color-border-muted)"
                            checked={grantTrackerWrite}
                            disabled={!canConnect || isBusy}
                            onChange={(e) => setGrantTrackerWrite(e.target.checked)}
                          />
                          <span>
                            <span className="font-medium text-(--color-text-primary)">
                              额外授予财报日历写入权限
                            </span>
                            <span className="block text-(--color-text-tertiary)">
                              供财报同步任务维护跟踪日程，连接时一并申请 Google 日历事件写入权限。
                            </span>
                          </span>
                        </label>
                      )}
                      {showTrackerWriteGrantBtn && (
                        <span
                          className="block text-(--color-text-secondary)"
                          data-testid="tracker-calendar-write-hint"
                        >
                          当前为只读连接，点击「额外授予财报日历写入权限」可为财报同步任务补充写入权限。
                        </span>
                      )}
                      {trackerWriteGranted && conn?.status === 'connected' && (
                        <span
                          className="block text-(--color-text-secondary)"
                          data-testid="tracker-calendar-write-granted"
                        >
                          已包含财报日历写入权限，供财报同步任务维护跟踪日程；断开连接即可同步撤销该权限。
                        </span>
                      )}
                      {showTrackerCalendarBinding && (
                        <div
                          className="mt-2 flex flex-wrap items-center gap-2"
                          data-testid="tracker-calendar-id-binding"
                        >
                          <label
                            htmlFor="tracker-calendar-id-select"
                            className="text-xs text-(--color-text-secondary)"
                          >
                            {t('settings:dalton.personalIntegrations.trackerCalendar.label')}
                          </label>
                          <Select
                            id="tracker-calendar-id-select"
                            className="min-w-[240px] flex-1"
                            value={currentTrackerCalId}
                            onChange={(e) =>
                              setTrackerCalendarInput({
                                accountKey: googleCalendarAccountKey,
                                value: e.target.value,
                              })
                            }
                            data-testid="tracker-calendar-id-select"
                            disabled={
                              saveTrackerCalendarMutation.isPending ||
                              googleCalendarsQuery.isLoading
                            }
                          >
                            <option value="">
                              {googleCalendarsQuery.isLoading
                                ? t('settings:dalton.personalIntegrations.trackerCalendar.loading')
                                : t('settings:dalton.personalIntegrations.trackerCalendar.placeholder')}
                            </option>
                            {currentTrackerCalId &&
                              !(googleCalendarsQuery.data ?? []).some(
                                (c) => c.calendar_id === currentTrackerCalId,
                              ) && (
                                <option value={currentTrackerCalId}>
                                  {t('settings:dalton.personalIntegrations.trackerCalendar.currentNotListed', {
                                    id: currentTrackerCalId,
                                  })}
                                </option>
                              )}
                            {(googleCalendarsQuery.data ?? []).map((c) => (
                              <option key={c.calendar_id} value={c.calendar_id}>
                                {(c.summary || c.calendar_id) +
                                  (c.primary
                                    ? t('settings:dalton.personalIntegrations.trackerCalendar.primarySuffix')
                                    : '')}
                              </option>
                            ))}
                          </Select>
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            className="h-9 px-2 text-xs"
                            disabled={saveTrackerCalendarMutation.isPending}
                            onClick={() =>
                              saveTrackerCalendarMutation.mutate(currentTrackerCalId)
                            }
                            data-testid="tracker-calendar-id-save"
                          >
                            {saveTrackerCalendarMutation.isPending
                              ? t('settings:dalton.personalIntegrations.trackerCalendar.saving')
                              : t('settings:dalton.personalIntegrations.trackerCalendar.save')}
                          </Button>
                          {googleCalendarsQuery.isError && (
                            <span className="block w-full text-(--color-warning)">
                              {t('settings:dalton.personalIntegrations.trackerCalendar.loadError')}
                            </span>
                          )}
                        </div>
                      )}
                      {showLangsmithNote && (
                        <span className="block text-(--color-warning)">
                          当前部署开启了调用追踪，个人日历不可用
                        </span>
                      )}
                      {showNotReadyNote && (
                        <span className="block">
                          {!credsReady
                            ? '管理员在「部署设置 → 集成凭据」完成配置后即可连接。'
                            : '管理员完成公开回调地址与服务端加密配置后即可连接。'}
                        </span>
                      )}
                    </span>
                  ) : undefined
                }
                trailing={
                  hasActions ? (
                    <div className="flex flex-wrap items-center gap-1.5">
                      {showConnect && (
                        <Button
                          type="button"
                          size="sm"
                          className="h-8 px-2 text-xs"
                          disabled={!canConnect || isBusy}
                          onClick={() =>
                            authorizeMutation.mutate({
                              provider: row.provider,
                              service: row.service,
                              allowTrackerCalendarWrite:
                                showTrackerWriteCheckbox && grantTrackerWrite,
                            })
                          }
                        >
                          连接
                        </Button>
                      )}

                      {showReauth && (
                        <Button
                          type="button"
                          size="sm"
                          className="h-8 px-2 text-xs"
                          disabled={!canConnect || isBusy}
                          onClick={() =>
                            authorizeMutation.mutate({
                              provider: row.provider,
                              service: row.service,
                              allowTrackerCalendarWrite:
                                showTrackerWriteCheckbox && grantTrackerWrite,
                            })
                          }
                        >
                          重新授权
                        </Button>
                      )}

                      {showCalendarWriteGrantBtn && (
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          className="h-8 px-2 text-xs"
                          disabled={!canConnect || isBusy}
                          data-testid="calendar-write-grant"
                          onClick={() =>
                            authorizeMutation.mutate({
                              provider: row.provider,
                              service: row.service,
                              allowCalendarWrite: true,
                            })
                          }
                        >
                          {t('settings:dalton.personalCalendarWrite.grantButton')}
                        </Button>
                      )}

                      {showTrackerWriteGrantBtn && (
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          className="h-8 px-2 text-xs"
                          disabled={!canConnect || isBusy}
                          onClick={() =>
                            authorizeMutation.mutate({
                              provider: row.provider,
                              service: row.service,
                              allowTrackerCalendarWrite: true,
                            })
                          }
                        >
                          额外授予财报日历写入权限
                        </Button>
                      )}

                      {showSwitch && (
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          className="h-8 px-2 text-xs"
                          disabled={!canConnect || isBusy}
                          onClick={() =>
                            setPreSwitchTarget({
                              provider: row.provider,
                              service: row.service,
                            })
                          }
                        >
                          换账号
                        </Button>
                      )}

                      {showDisconnect && conn && (
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          className="h-8 px-2 text-xs"
                          disabled={isBusy}
                          onClick={() =>
                            setDisconnectDialog({
                              connection: conn,
                              hasGoogleSibling: googleSiblings.length > 0,
                            })
                          }
                        >
                          断开连接
                        </Button>
                      )}
                    </div>
                  ) : undefined
                }
              />
            );
          })}
        </DaltonKeyValueList>
      )}

      {retryablePurges.length > 0 && (
        <div className="rounded-lg border border-(--color-border-muted) p-3 space-y-2">
          <div className="text-xs font-medium text-(--color-text-primary)">
            断开与远端撤销进度
          </div>
          {retryablePurges.map((purge) => {
            const purgeProviderLabel = purge.provider === 'google' ? 'Google' : '飞书';
            const statusText =
              purge.local_purge_status === 'running'
                ? ` — 正在清理本地${purgeProviderLabel}对话个人数据`
                : purge.remote_revoke_status === 'failed_retryable'
                  ? ` — 本地已清理，${purgeProviderLabel} 远端撤销待重试`
                  : purge.remote_revoke_status === 'pending'
                    ? ` — 本地已清理，正在后台撤销 ${purgeProviderLabel} 授权`
                    : ` — ${purgeProviderLabel} 本地个人数据已清理`;
            return (
              <div
                key={purge.purge_id}
                data-testid={`personal-integration-purge-${purge.purge_id}`}
                className="flex flex-wrap items-center justify-between gap-2 text-xs text-(--color-text-secondary)"
              >
                <span>
                  {purgeProviderLabel}
                  {purge.service ? ` · ${purge.service === 'calendar' ? '日历' : '邮箱'}` : ''}
                  {statusText}
                </span>
                {purge.remote_revoke_status === 'failed_retryable' && (
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    className="h-8 gap-1 text-xs"
                    disabled={retryRevokeMutation.isPending}
                    onClick={() => retryRevokeMutation.mutate(purge.purge_id)}
                  >
                    <RefreshCw className="h-3.5 w-3.5" />
                    <span>重试远端撤销</span>
                  </Button>
                )}
              </div>
            );
          })}
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-2 pt-1 text-xs text-(--color-text-tertiary)">
        <span className="inline-flex items-center gap-1.5">
          <ShieldCheck className="h-3.5 w-3.5 shrink-0" />
          个人连接数据仅在本人私密会话中使用，断开后会自动清除关联对话内容。
        </span>
        {privacyUrl && (
          <a
            href={privacyUrl}
            target="_blank"
            rel="noreferrer"
            className="inline-flex items-center gap-1 underline hover:text-(--color-text-primary)"
          >
            隐私权政策
            <ExternalLink className="h-3 w-3" />
          </a>
        )}
      </div>

      {/* Pre-redirect Google account switch confirmation modal */}
      {preSwitchTarget && (
        <OverlayPortal>
          <div data-testid="pre-account-switch-dialog" style={{ display: 'contents' }}>
            <ModalShell
              labelId={preSwitchTitleId}
              title={t('settings:dalton.personalIntegrations.preSwitch.title')}
              width="narrow"
              closeDisabled={authorizeMutation.isPending || isRedirecting}
              onClose={() => setPreSwitchTarget(null)}
              footer={
                <div className="flex justify-end gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={authorizeMutation.isPending || isRedirecting}
                    onClick={() => setPreSwitchTarget(null)}
                  >
                    {t('settings:dalton.personalIntegrations.cancel')}
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    disabled={authorizeMutation.isPending || isRedirecting}
                    onClick={() =>
                      authorizeMutation.mutate({
                        provider: preSwitchTarget.provider,
                        service: preSwitchTarget.service,
                        switchAccount: true,
                      })
                    }
                  >
                    {t('settings:dalton.personalIntegrations.preSwitch.continue')}
                  </Button>
                </div>
              }
            >
              <p className="text-sm text-(--color-text-secondary)">
                {t('settings:dalton.personalIntegrations.preSwitch.body')}
              </p>
            </ModalShell>
          </div>
        </OverlayPortal>
      )}

      {/* Post-callback account switch confirmation modal (Step 2 409 state) */}
      {pendingSwitch && (
        <OverlayPortal>
          <div data-testid="confirm-account-switch-dialog" style={{ display: 'contents' }}>
            <ModalShell
              labelId={confirmSwitchTitleId}
              title={t('settings:dalton.personalIntegrations.confirmSwitch.title')}
              width="narrow"
              dismissable={false}
              onClose={() => undefined}
              footer={
                <div className="flex justify-end gap-2">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={confirmSwitchMutation.isPending}
                    onClick={() =>
                      confirmSwitchMutation.mutate({
                        token: pendingSwitch.confirmationToken,
                        confirmAccountSwitch: false,
                        cancel: true,
                      })
                    }
                  >
                    {t('settings:dalton.personalIntegrations.cancel')}
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    disabled={confirmSwitchMutation.isPending}
                    onClick={() =>
                      confirmSwitchMutation.mutate({
                        token: pendingSwitch.confirmationToken,
                        confirmAccountSwitch: true,
                        cancel: false,
                      })
                    }
                  >
                    {t('settings:dalton.personalIntegrations.confirmSwitch.confirm')}
                  </Button>
                </div>
              }
            >
              <div className="rounded-lg border border-(--color-border-muted) p-3 text-sm space-y-1 text-(--color-text-secondary)">
                {pendingSwitch.previousEmail && (
                  <div>{t('settings:dalton.personalIntegrations.confirmSwitch.previous', { email: pendingSwitch.previousEmail })}</div>
                )}
                {pendingSwitch.newEmail && (
                  <div>{t('settings:dalton.personalIntegrations.confirmSwitch.next', { email: pendingSwitch.newEmail })}</div>
                )}
              </div>
              <p className="text-sm text-(--color-text-secondary)">
                {t('settings:dalton.personalIntegrations.confirmSwitch.body')}
              </p>
            </ModalShell>
          </div>
        </OverlayPortal>
      )}

      {/* Disconnect modal (Google sole vs sibling vs Feishu) */}
      {disconnectDialog && (
        <OverlayPortal>
          <div data-testid="disconnect-integration-dialog" style={{ display: 'contents' }}>
            <ModalShell
              labelId={disconnectTitleId}
              title={t('settings:dalton.personalIntegrations.disconnect.title', {
                service: t(
                  SERVICE_META[
                    serviceKey(
                      disconnectDialog.connection.provider,
                      disconnectDialog.connection.service,
                    )
                  ].titleKey,
                ),
              })}
              subtitle={t('settings:dalton.personalIntegrations.disconnect.body')}
              width="narrow"
              closeDisabled={
                disconnectPending
              }
              onClose={() => setDisconnectDialog(null)}
              footer={
                <div className="flex justify-end">
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    disabled={
                      disconnectPending
                    }
                    onClick={() => setDisconnectDialog(null)}
                  >
                    {t('settings:dalton.personalIntegrations.cancel')}
                  </Button>
                </div>
              }
            >
              {disconnectDialog.connection.provider === 'google' &&
                disconnectDialog.hasGoogleSibling && (
                  <div className="space-y-2 text-sm text-(--color-text-secondary)">
                    <p>{t('settings:dalton.personalIntegrations.disconnect.googleSiblingNote')}</p>
                    <div className="flex flex-col gap-2 pt-1">
                      <Button
                        type="button"
                        size="sm"
                        disabled={disconnectPending}
                        onClick={() =>
                          disconnectServiceMutation.mutate({
                            connection: disconnectDialog.connection,
                            mode: 'local_only',
                          })
                        }
                      >
                        {t('settings:dalton.personalIntegrations.disconnect.serviceOnly')}
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={disconnectPending}
                        onClick={() => disconnectAllGoogleMutation.mutate()}
                      >
                        {t('settings:dalton.personalIntegrations.disconnect.allGoogle')}
                      </Button>
                    </div>
                  </div>
                )}

              {disconnectDialog.connection.provider === 'google' &&
                !disconnectDialog.hasGoogleSibling && (
                  <div className="space-y-2">
                    <div className="flex flex-col gap-2">
                      <Button
                        type="button"
                        size="sm"
                        disabled={disconnectPending}
                        onClick={() =>
                          disconnectServiceMutation.mutate({
                            connection: disconnectDialog.connection,
                            mode: 'remote_if_sole',
                          })
                        }
                      >
                        {t('settings:dalton.personalIntegrations.disconnect.remoteRevoke')}
                      </Button>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={disconnectPending}
                        onClick={() =>
                          disconnectServiceMutation.mutate({
                            connection: disconnectDialog.connection,
                            mode: 'local_only',
                          })
                        }
                      >
                        {t('settings:dalton.personalIntegrations.disconnect.localOnly')}
                      </Button>
                    </div>
                    <a
                      href="https://myaccount.google.com/permissions"
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex items-center gap-1 text-xs underline text-(--color-text-tertiary)"
                    >
                      {t('settings:dalton.personalIntegrations.disconnect.googlePermissions')}
                      <ExternalLink className="h-3 w-3" />
                    </a>
                  </div>
                )}

              {disconnectDialog.connection.provider === 'feishu' && (
                <div className="space-y-3">
                  <p className="text-xs text-(--color-text-tertiary)">
                    {t('settings:dalton.personalIntegrations.disconnect.feishuNote')}
                  </p>
                  <div className="flex justify-end">
                    <Button
                      type="button"
                      size="sm"
                      disabled={disconnectPending}
                      onClick={() =>
                        disconnectServiceMutation.mutate({
                          connection: disconnectDialog.connection,
                          mode: 'local_only',
                        })
                      }
                    >
                      {t('settings:dalton.personalIntegrations.disconnect.confirm')}
                    </Button>
                  </div>
                </div>
              )}
            </ModalShell>
          </div>
        </OverlayPortal>
      )}
    </DaltonSettingsCard>
  );
}
