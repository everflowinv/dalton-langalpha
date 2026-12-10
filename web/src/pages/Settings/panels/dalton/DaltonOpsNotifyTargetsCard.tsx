import { useMemo, useState, type FormEvent } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Plus, Send, Trash2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { apiErrorDetail, apiErrorReason } from '@/api/errors';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Select } from '@/components/ui/select';
import {
  DaltonAdvancedFold,
  DaltonInlineNotice,
  DaltonItemRow,
  DaltonKeyValueList,
  DaltonLoadingRow,
  DaltonRefreshButton,
  DaltonSettingsCard,
  DaltonStatusBadge,
} from '@/components/dalton/primitives';
import { isDaltonAuth } from '@/config/daltonAuth';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useCapabilities } from '@/hooks/useCapabilities';
import { parseDeploymentSettingsError } from '@/lib/dalton/deploymentCredentials';
import { queryKeys } from '@/lib/queryKeys';
import {
  fetchDaltonOpsNotifyTargets,
  testDaltonOpsNotifyTarget,
  updateDaltonOpsNotifyTargets,
  type DaltonOpsNotifyTargetCandidate,
  type DaltonOpsNotifyTargetKind,
  type DaltonOpsNotifyTargetPlatform,
  type DaltonOpsNotifyTargetsResponse,
} from '@/pages/Settings/utils/daltonApi';
import { parseDiscordChannelInput } from './DaltonDiscordChannelsCard';

const FEISHU_CHAT_RE = /^feishu:chat:oc_[A-Za-z0-9_-]{3,128}$/;
const FEISHU_USER_RE = /^feishu:user:ou_[A-Za-z0-9_-]{3,128}$/;
const BARE_FEISHU_CHAT_RE = /^oc_[A-Za-z0-9_-]{3,128}$/;
const DISCORD_CHANNEL_RE = /^discord:channel:[0-9]{5,32}$/;
const DISCORD_USER_RE = /^discord:user:[0-9]{5,32}$/;
const WEIXIN_USER_RE = /^weixin:user:[^\s:]{1,255}$/;

interface EnabledChannelCaps {
  feishu: boolean;
  discord: boolean;
  weixin: boolean;
}

interface ParsedOpsNotifyTarget {
  target: string;
  platform: DaltonOpsNotifyTargetPlatform;
  kind: DaltonOpsNotifyTargetKind;
}

interface TargetTestState {
  sending: boolean;
  ok: boolean | null;
  detail: string | null;
}

interface NoticeState {
  tone: 'success' | 'warning' | 'error' | 'info';
  text: string;
  testId: string;
  showRefresh?: boolean;
}

interface ParsedApiErr {
  status: number | null;
  code: string | null;
  currentRevision?: number;
  reasons: string[];
}

export function classifyOpsNotifyTarget(
  raw: string,
): { platform: DaltonOpsNotifyTargetPlatform; kind: DaltonOpsNotifyTargetKind } | null {
  const cleaned = raw.trim();
  if (FEISHU_CHAT_RE.test(cleaned)) return { platform: 'feishu', kind: 'group' };
  if (FEISHU_USER_RE.test(cleaned)) return { platform: 'feishu', kind: 'dm' };
  if (DISCORD_CHANNEL_RE.test(cleaned)) return { platform: 'discord', kind: 'group' };
  if (DISCORD_USER_RE.test(cleaned)) return { platform: 'discord', kind: 'dm' };
  if (WEIXIN_USER_RE.test(cleaned)) return { platform: 'weixin', kind: 'dm' };
  return null;
}

/**
 * Normalize manual user input into one of the 5 canonical ops notify targets:
 * - canonical `feishu:chat:oc_*`, `feishu:user:ou_*`, `discord:channel:<id>`, `discord:user:<id>`, `weixin:user:<id>`
 * - bare Feishu group `oc_*` -> `feishu:chat:oc_*`
 * - Discord guild channel URL or snowflake -> `discord:channel:<id>`
 */
export function normalizeOpsNotifyTargetInput(raw: string): ParsedOpsNotifyTarget | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const direct = classifyOpsNotifyTarget(trimmed);
  if (direct) {
    return { target: trimmed, ...direct };
  }
  if (BARE_FEISHU_CHAT_RE.test(trimmed)) {
    return { target: `feishu:chat:${trimmed}`, platform: 'feishu', kind: 'group' };
  }
  const discordParsed = parseDiscordChannelInput(trimmed);
  if (discordParsed.channelId) {
    return {
      target: `discord:channel:${discordParsed.channelId}`,
      platform: 'discord',
      kind: 'group',
    };
  }
  return null;
}

function isPlatformEnabled(
  platform: DaltonOpsNotifyTargetPlatform,
  caps: EnabledChannelCaps,
): boolean {
  if (platform === 'feishu') return caps.feishu;
  if (platform === 'discord') return caps.discord;
  return caps.weixin;
}

function parseOpsNotifyError(err: unknown): ParsedApiErr {
  const parsed = parseDeploymentSettingsError(err);
  if (parsed.status !== null || parsed.code !== null || parsed.reasons.length > 0) {
    return {
      status: parsed.status,
      code: parsed.code,
      currentRevision: parsed.currentRevision,
      reasons: parsed.reasons,
    };
  }
  const resp = (err as { response?: { status?: unknown; data?: unknown } })?.response;
  const status = typeof resp?.status === 'number' ? resp.status : null;
  const data =
    resp?.data && typeof resp.data === 'object'
      ? (resp.data as Record<string, unknown>)
      : {};
  const detail =
    data.detail && typeof data.detail === 'object'
      ? (data.detail as Record<string, unknown>)
      : null;
  const code =
    (typeof data.code === 'string' && data.code) ||
    (detail && typeof detail.code === 'string' && detail.code) ||
    null;
  const currentRevision =
    typeof data.current_revision === 'number' ? data.current_revision : undefined;
  const reasons: string[] = [];
  if (Array.isArray(data.errors)) {
    for (const item of data.errors) {
      if (item && typeof item === 'object' && typeof (item as Record<string, unknown>).reason === 'string') {
        reasons.push(String((item as Record<string, unknown>).reason));
      }
    }
  }
  return { status, code, currentRevision, reasons };
}

function arraysEqual(a: readonly string[], b: readonly string[]): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

function formatKindLabel(
  platform: DaltonOpsNotifyTargetPlatform,
  kind: DaltonOpsNotifyTargetKind,
  t: (key: string) => string,
): string {
  if (platform === 'feishu') {
    return kind === 'group'
      ? t('settings:dalton.opsNotifyTargets.kindFeishuGroup')
      : t('settings:dalton.opsNotifyTargets.kindFeishuDm');
  }
  if (platform === 'discord') {
    return kind === 'group'
      ? t('settings:dalton.opsNotifyTargets.kindDiscordChannel')
      : t('settings:dalton.opsNotifyTargets.kindDiscordDm');
  }
  return t('settings:dalton.opsNotifyTargets.kindWeixinDm');
}

function extractTestErrorDetail(err: unknown, fallback: string): string {
  const detail = apiErrorDetail(err);
  if (typeof detail === 'string' && detail.trim()) return detail.trim();
  if (detail && typeof detail === 'object') {
    const rec = detail as Record<string, unknown>;
    if (typeof rec.message === 'string' && rec.message.trim()) return rec.message.trim();
    if (typeof rec.detail === 'string' && rec.detail.trim()) return rec.detail.trim();
  }
  const respData = (err as { response?: { data?: unknown } })?.response?.data;
  if (respData && typeof respData === 'object') {
    const rec = respData as Record<string, unknown>;
    if (typeof rec.detail === 'string' && rec.detail.trim()) return rec.detail.trim();
    if (typeof rec.message === 'string' && rec.message.trim()) return rec.message.trim();
  }
  const reason = apiErrorReason(err);
  if (reason && reason.trim()) return reason.trim();
  if (err instanceof Error && err.message.trim()) return err.message.trim();
  return fallback;
}

/** The words for a 422 test refusal's reasons, or null when none is known. */
function testRefusalDetail(
  reasons: readonly string[],
  t: (key: string) => string,
): string | null {
  if (reasons.includes('target_not_saved')) {
    return t('settings:dalton.opsNotifyTargets.testSaveFirst');
  }
  if (reasons.includes('channel_capability_disabled')) {
    return t('settings:dalton.opsNotifyTargets.validationCapabilityDisabled');
  }
  if (reasons.includes('invalid_target')) {
    return t('settings:dalton.opsNotifyTargets.validationInvalidTarget');
  }
  return null;
}

/**
 * Admin-only global operations notification targets configuration card in
 * Settings -> Team Management -> Team Channels & Ops.
 */
export function DaltonOpsNotifyTargetsCard() {
  const { t } = useTranslation('settings');
  const queryClient = useQueryClient();
  const identity = useCallerIdentity();
  const { hasCapability, isLoaded: capsLoaded } = useCapabilities();
  // Wait for the real capability list: Everflow builds report isLoading=false while defaults stand in.
  const capsLoading = !capsLoaded;

  const canGateway = hasCapability('channel_gateway');
  const canFeishu = hasCapability('channel_feishu');
  const canDiscord = hasCapability('channel_discord');
  const canWeixin = hasCapability('channel_weixin');
  const hasAnySubchannel = canFeishu || canDiscord || canWeixin;
  const enabledCaps = useMemo<EnabledChannelCaps>(
    () => ({
      feishu: canFeishu,
      discord: canDiscord,
      weixin: canWeixin,
    }),
    [canFeishu, canDiscord, canWeixin],
  );

  const isOssMode =
    identity.isSingleUserOss ||
    identity.authMode === 'oss' ||
    (!isDaltonAuth && identity.status === 'ready' && !identity.isMultiUserAuth);

  const canFetch =
    !capsLoading &&
    canGateway &&
    hasAnySubchannel &&
    !isOssMode &&
    identity.status === 'ready' &&
    identity.isAdmin;

  const [draft, setDraft] = useState<{ targets: string[]; baseRevision: number } | null>(null);
  const [selectedCandidate, setSelectedCandidate] = useState('');
  const [manualInput, setManualInput] = useState('');
  const [formError, setFormError] = useState<string | null>(null);
  const [notice, setNotice] = useState<NoticeState | null>(null);
  const [testStates, setTestStates] = useState<Record<string, TargetTestState>>({});
  const [refreshFailed, setRefreshFailed] = useState(false);

  const opsQuery = useQuery<DaltonOpsNotifyTargetsResponse>({
    queryKey: queryKeys.dalton.opsNotifyTargets(),
    queryFn: fetchDaltonOpsNotifyTargets,
    enabled: canFetch,
    retry: false,
  });

  const serverTargets = useMemo(
    () => opsQuery.data?.targets ?? [],
    [opsQuery.data?.targets],
  );
  const serverRevision = opsQuery.data?.revision ?? 0;
  const maxTargets = opsQuery.data?.max_targets ?? 10;
  const encryptionReady = opsQuery.data?.encryption_configured ?? true;

  const candidates = useMemo<DaltonOpsNotifyTargetCandidate[]>(() => {
    const raw = opsQuery.data?.candidates ?? [];
    return raw.filter((item) => isPlatformEnabled(item.platform, enabledCaps));
  }, [opsQuery.data?.candidates, enabledCaps]);

  const candidateByTarget = useMemo(() => {
    const map = new Map<string, DaltonOpsNotifyTargetCandidate>();
    for (const item of candidates) {
      map.set(item.target, item);
    }
    return map;
  }, [candidates]);

  const displayedTargets = draft ? draft.targets : serverTargets;
  const isDirty = draft !== null && !arraysEqual(draft.targets, serverTargets);

  const availableCandidates = useMemo(
    () => candidates.filter((item) => !displayedTargets.includes(item.target)),
    [candidates, displayedTargets],
  );

  const saveMutation = useMutation({
    mutationFn: (vars: { expectedRevision: number; targets: string[] }) =>
      updateDaltonOpsNotifyTargets({
        expected_revision: vars.expectedRevision,
        targets: vars.targets,
      }),
    onSuccess: (res) => {
      queryClient.setQueryData<DaltonOpsNotifyTargetsResponse>(
        queryKeys.dalton.opsNotifyTargets(),
        (prev) => ({
          revision: res.revision,
          configured: res.configured,
          targets: res.targets,
          updated_at: new Date().toISOString(),
          encryption_configured: prev?.encryption_configured ?? true,
          max_targets: prev?.max_targets ?? 10,
          candidates: prev?.candidates ?? [],
        }),
      );
      setDraft(null);
      setFormError(null);
      setNotice({
        tone: 'success',
        text:
          res.targets.length === 0
            ? t('settings:dalton.opsNotifyTargets.savedEmptyNotice')
            : t('settings:dalton.opsNotifyTargets.savedNotice'),
        testId:
          res.targets.length === 0
            ? 'dalton-ops-notify-saved-empty'
            : 'dalton-ops-notify-saved',
      });
    },
    onError: (err) => {
      const parsed = parseOpsNotifyError(err);
      if (parsed.status === 409 && parsed.code === 'revision_conflict') {
        setNotice({
          tone: 'warning',
          text:
            parsed.currentRevision !== undefined
              ? t('settings:dalton.opsNotifyTargets.conflictNoticeWithRev', {
                  revision: parsed.currentRevision,
                })
              : t('settings:dalton.opsNotifyTargets.conflictNotice'),
          testId: 'dalton-ops-notify-conflict',
          showRefresh: true,
        });
        return;
      }
      if (parsed.status === 503 && parsed.code === 'encryption_not_configured') {
        setNotice({
          tone: 'warning',
          text: t('settings:dalton.opsNotifyTargets.encryptionMissing'),
          testId: 'dalton-ops-notify-error',
        });
        return;
      }
      if (parsed.status === 403 && parsed.code === 'login_mode_required') {
        setNotice({
          tone: 'info',
          text: t('settings:dalton.opsNotifyTargets.loginModeRequired'),
          testId: 'dalton-ops-notify-login-required',
        });
        return;
      }
      if (parsed.status === 403) {
        setNotice({
          tone: 'warning',
          text: t('settings:dalton.opsNotifyTargets.adminRequired'),
          testId: 'dalton-ops-notify-error',
        });
        return;
      }
      if (parsed.status === 422 && parsed.code === 'validation_error') {
        if (parsed.reasons.includes('too_many_targets')) {
          setNotice({
            tone: 'error',
            text: t('settings:dalton.opsNotifyTargets.validationTooMany', { max: maxTargets }),
            testId: 'dalton-ops-notify-error',
          });
          return;
        }
        if (parsed.reasons.includes('channel_capability_disabled')) {
          setNotice({
            tone: 'error',
            text: t('settings:dalton.opsNotifyTargets.validationCapabilityDisabled'),
            testId: 'dalton-ops-notify-error',
          });
          return;
        }
        if (parsed.reasons.includes('invalid_target')) {
          setNotice({
            tone: 'error',
            text: t('settings:dalton.opsNotifyTargets.validationInvalidTarget'),
            testId: 'dalton-ops-notify-error',
          });
          return;
        }
      }
      setNotice({
        tone: 'error',
        text: t('settings:dalton.opsNotifyTargets.saveFailed'),
        testId: 'dalton-ops-notify-error',
      });
    },
  });

  if (capsLoading || !canGateway || !hasAnySubchannel) {
    return null;
  }

  if (identity.status === 'loading') {
    return (
      <DaltonSettingsCard
        id="dalton-ops-notify-targets"
        testId="dalton-ops-notify-targets-card"
        title={t('settings:dalton.opsNotifyTargets.title')}
        description={t('settings:dalton.opsNotifyTargets.description')}
      >
        <DaltonLoadingRow label={t('settings:dalton.opsNotifyTargets.loading')} />
      </DaltonSettingsCard>
    );
  }

  if (!isOssMode && !identity.isAdmin) {
    return null;
  }

  const queryErr = opsQuery.isError ? parseOpsNotifyError(opsQuery.error) : null;
  const showLoginModeRequired =
    isOssMode || (queryErr?.status === 403 && queryErr.code === 'login_mode_required');

  if (showLoginModeRequired) {
    return (
      <DaltonSettingsCard
        id="dalton-ops-notify-targets"
        testId="dalton-ops-notify-targets-card"
        title={t('settings:dalton.opsNotifyTargets.title')}
        description={t('settings:dalton.opsNotifyTargets.description')}
      >
        <DaltonInlineNotice tone="info" testId="dalton-ops-notify-login-required">
          {t('settings:dalton.opsNotifyTargets.loginModeRequired')}
        </DaltonInlineNotice>
      </DaltonSettingsCard>
    );
  }

  const canWrite =
    identity.status === 'ready' &&
    !identity.isConfirming &&
    identity.isAdmin &&
    encryptionReady &&
    !saveMutation.isPending;

  const updateDraftTargets = (nextTargets: string[]) => {
    const baseRevision = draft ? draft.baseRevision : serverRevision;
    setDraft({ targets: nextTargets, baseRevision });
    setFormError(null);
    setNotice(null);
  };

  const appendTarget = (target: string, platform: DaltonOpsNotifyTargetPlatform) => {
    if (!isPlatformEnabled(platform, enabledCaps)) {
      setFormError(t('settings:dalton.opsNotifyTargets.validationCapabilityDisabled'));
      return false;
    }
    if (displayedTargets.includes(target)) {
      setFormError(t('settings:dalton.opsNotifyTargets.validationDuplicate'));
      return false;
    }
    if (displayedTargets.length >= maxTargets) {
      setFormError(t('settings:dalton.opsNotifyTargets.validationTooMany', { max: maxTargets }));
      return false;
    }
    updateDraftTargets([...displayedTargets, target]);
    return true;
  };

  const handleAddCandidate = () => {
    if (!selectedCandidate) return;
    const found = availableCandidates.find((item) => item.target === selectedCandidate);
    if (!found) return;
    if (appendTarget(found.target, found.platform)) {
      setSelectedCandidate('');
    }
  };

  const handleAddManual = (e: FormEvent) => {
    e.preventDefault();
    const parsed = normalizeOpsNotifyTargetInput(manualInput);
    if (!parsed) {
      setFormError(t('settings:dalton.opsNotifyTargets.validationInvalidTarget'));
      return;
    }
    if (appendTarget(parsed.target, parsed.platform)) {
      setManualInput('');
    }
  };

  const handleRemoveTarget = (target: string) => {
    updateDraftTargets(displayedTargets.filter((item) => item !== target));
  };

  const handleDiscard = () => {
    setDraft(null);
    setFormError(null);
    setNotice(null);
  };

  // Only the conflict notice's refresh discards the draft; a failed refresh
  // leaves the notice and the draft as they were.
  const handleRefresh = async (discardDraft: boolean) => {
    setFormError(null);
    const result = await opsQuery.refetch();
    if (result.isError || !result.data) {
      setRefreshFailed(true);
      return;
    }
    setRefreshFailed(false);
    if (discardDraft || draft === null) {
      setDraft(null);
      setNotice(null);
    }
  };

  const handleSave = () => {
    if (!canWrite || !opsQuery.data) return;
    const latest = identity.getLatestIdentity();
    if (latest.isConfirming || latest.status !== 'ready' || !latest.isAdmin) return;
    setFormError(null);
    setNotice(null);
    saveMutation.mutate({
      expectedRevision: draft ? draft.baseRevision : serverRevision,
      targets: displayedTargets,
    });
  };

  const handleSendTest = async (target: string) => {
    setTestStates((prev) => ({
      ...prev,
      [target]: { sending: true, ok: null, detail: null },
    }));
    try {
      const res = await testDaltonOpsNotifyTarget(target);
      const rawDetail = (res.detail || res.error_code || '').trim() || null;
      setTestStates((prev) => ({
        ...prev,
        [target]: {
          sending: false,
          ok: res.ok,
          detail: rawDetail,
        },
      }));
    } catch (err: unknown) {
      const parsed = parseOpsNotifyError(err);
      const reasonDetail =
        parsed.status === 422 ? testRefusalDetail(parsed.reasons, t) : null;
      const rawDetail = reasonDetail ?? (extractTestErrorDetail(err, '').trim() || null);
      setTestStates((prev) => ({
        ...prev,
        [target]: {
          sending: false,
          ok: false,
          detail: rawDetail,
        },
      }));
    }
  };

  const selectionHintKey =
    canFeishu && canDiscord
      ? 'settings:dalton.opsNotifyTargets.selectionHint'
      : canFeishu
        ? 'settings:dalton.opsNotifyTargets.selectionHintNoDiscord'
        : canDiscord
          ? 'settings:dalton.opsNotifyTargets.selectionHintDiscordOnly'
          : 'settings:dalton.opsNotifyTargets.selectionHintWeixinOnly';

  const manualPlaceholderKey =
    canFeishu && canDiscord
      ? 'settings:dalton.opsNotifyTargets.manualPlaceholder'
      : canFeishu
        ? 'settings:dalton.opsNotifyTargets.manualPlaceholderNoDiscord'
        : canDiscord
          ? 'settings:dalton.opsNotifyTargets.manualPlaceholderDiscordOnly'
          : 'settings:dalton.opsNotifyTargets.manualPlaceholderWeixinOnly';

  const isWeixinOnlyList =
    displayedTargets.length > 0 &&
    displayedTargets.every((item) => item.startsWith('weixin:user:')) &&
    (canFeishu || canDiscord);

  const weixinOnlyHintKey =
    canFeishu && canDiscord
      ? 'settings:dalton.opsNotifyTargets.weixinOnlyHint'
      : canFeishu
        ? 'settings:dalton.opsNotifyTargets.weixinOnlyHintFeishu'
        : 'settings:dalton.opsNotifyTargets.weixinOnlyHintDiscord';

  const isConfigured = opsQuery.data?.configured === true;
  const isUnconfiguredDefault =
    opsQuery.data !== undefined &&
    !isDirty &&
    !isConfigured;
  const isPausedSaved =
    opsQuery.data !== undefined &&
    !isDirty &&
    isConfigured &&
    displayedTargets.length === 0;
  const canSave = canWrite && opsQuery.data !== undefined && (isDirty || !isConfigured);

  return (
    <DaltonSettingsCard
      id="dalton-ops-notify-targets"
      testId="dalton-ops-notify-targets-card"
      title={t('settings:dalton.opsNotifyTargets.title')}
      description={t('settings:dalton.opsNotifyTargets.description')}
      layout="padded"
      bodyClassName="space-y-4"
      action={
        <div className="flex items-center gap-2">
          {isDirty && (
            <DaltonStatusBadge
              tone="warning"
              label={t('settings:dalton.opsNotifyTargets.unsavedBadge')}
              testId="dalton-ops-notify-unsaved-badge"
            />
          )}
          {isUnconfiguredDefault && (
            <DaltonStatusBadge
              dot
              tone="accent"
              label={t('settings:dalton.opsNotifyTargets.defaultBadge')}
              testId="dalton-ops-notify-default-badge"
            />
          )}
          {isPausedSaved && (
            <DaltonStatusBadge
              dot
              tone="neutral"
              label={t('settings:dalton.opsNotifyTargets.pausedBadge')}
              testId="dalton-ops-notify-paused-badge"
            />
          )}
          <DaltonRefreshButton
            busy={opsQuery.isFetching}
            onClick={() => void handleRefresh(false)}
            testId="dalton-ops-notify-refresh"
          />
        </div>
      }
    >
      {opsQuery.isLoading ? (
        <DaltonLoadingRow label={t('settings:dalton.opsNotifyTargets.loading')} />
      ) : opsQuery.isError && !opsQuery.data ? (
        <DaltonInlineNotice tone="error" testId="dalton-ops-notify-load-error">
          {t('settings:dalton.opsNotifyTargets.loadFailed')}
        </DaltonInlineNotice>
      ) : (
        <>
          <p className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
            {t(selectionHintKey)}
          </p>

          {!encryptionReady && (
            <DaltonInlineNotice tone="warning" testId="dalton-ops-notify-encryption-missing">
              {t('settings:dalton.opsNotifyTargets.encryptionMissing')}
            </DaltonInlineNotice>
          )}

          <div className="space-y-3">
            <div className="space-y-1.5">
              <label
                htmlFor="dalton-ops-notify-candidate-select"
                className="block text-xs font-medium"
                style={{ color: 'var(--color-text-primary)' }}
              >
                {t('settings:dalton.opsNotifyTargets.candidateLabel')}
              </label>
              <div className="flex flex-wrap items-center gap-2">
                <Select
                  id="dalton-ops-notify-candidate-select"
                  value={selectedCandidate}
                  onChange={(e) => {
                    setSelectedCandidate(e.target.value);
                    setFormError(null);
                  }}
                  disabled={!canWrite || availableCandidates.length === 0}
                  aria-label={t('settings:dalton.opsNotifyTargets.candidateLabel')}
                  data-testid="dalton-ops-notify-candidate-select"
                  className="w-full md:w-80 text-xs"
                >
                  <option value="">
                    {availableCandidates.length === 0
                      ? t('settings:dalton.opsNotifyTargets.candidateEmpty')
                      : t('settings:dalton.opsNotifyTargets.candidatePlaceholder')}
                  </option>
                  {availableCandidates.map((item) => (
                    <option key={item.target} value={item.target}>
                      {`${formatKindLabel(item.platform, item.kind, t)} · ${item.label}`}
                    </option>
                  ))}
                </Select>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="h-9 gap-1 text-xs"
                  disabled={!canWrite || !selectedCandidate}
                  onClick={handleAddCandidate}
                  data-testid="dalton-ops-notify-candidate-add"
                >
                  <Plus className="h-3.5 w-3.5" />
                  <span>{t('settings:dalton.opsNotifyTargets.addSelectedButton')}</span>
                </Button>
              </div>
            </div>

            <DaltonAdvancedFold
              label={t('settings:dalton.opsNotifyTargets.manualFold')}
              testId="dalton-ops-notify-manual-fold"
            >
            <form onSubmit={handleAddManual} className="space-y-1.5">
              <label
                htmlFor="dalton-ops-notify-manual-input"
                className="block text-xs font-medium"
                style={{ color: 'var(--color-text-primary)' }}
              >
                {t('settings:dalton.opsNotifyTargets.manualLabel')}
              </label>
              <div className="flex flex-wrap items-center gap-2">
                <Input
                  id="dalton-ops-notify-manual-input"
                  value={manualInput}
                  onChange={(e) => {
                    setManualInput(e.target.value);
                    setFormError(null);
                  }}
                  disabled={!canWrite}
                  aria-label={t('settings:dalton.opsNotifyTargets.manualLabel')}
                  placeholder={t(manualPlaceholderKey)}
                  data-testid="dalton-ops-notify-manual-input"
                  className="h-9 w-full md:w-80 text-xs font-mono"
                />
                <Button
                  type="submit"
                  variant="outline"
                  size="sm"
                  className="h-9 gap-1 text-xs"
                  disabled={!canWrite || !manualInput.trim()}
                  data-testid="dalton-ops-notify-manual-add"
                >
                  <Plus className="h-3.5 w-3.5" />
                  <span>{t('settings:dalton.opsNotifyTargets.addManualButton')}</span>
                </Button>
              </div>
            </form>
            </DaltonAdvancedFold>
          </div>

          {formError && (
            <DaltonInlineNotice tone="error" testId="dalton-ops-notify-form-error">
              {formError}
            </DaltonInlineNotice>
          )}

          {notice && (
            <DaltonInlineNotice tone={notice.tone} testId={notice.testId}>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span>{notice.text}</span>
                {notice.showRefresh && (
                  <div className="flex flex-wrap items-center gap-2">
                    <span
                      className="text-xs"
                      style={{ color: 'var(--color-text-secondary)' }}
                      data-testid="dalton-ops-notify-conflict-refresh-hint"
                    >
                      {t('settings:dalton.opsNotifyTargets.refreshDiscardsDraftHint')}
                    </span>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      className="tap-target h-7 text-xs"
                      disabled={opsQuery.isFetching}
                      onClick={() => void handleRefresh(true)}
                      data-testid="dalton-ops-notify-conflict-refresh"
                    >
                      {t('settings:dalton.opsNotifyTargets.refreshLatestButton')}
                    </Button>
                  </div>
                )}
              </div>
            </DaltonInlineNotice>
          )}

          {refreshFailed && (
            <DaltonInlineNotice tone="error" testId="dalton-ops-notify-refresh-error">
              {t('settings:dalton.opsNotifyTargets.loadFailed')}
            </DaltonInlineNotice>
          )}

          {isWeixinOnlyList && (
            <DaltonInlineNotice tone="warning" testId="dalton-ops-notify-weixin-only-hint">
              {t(weixinOnlyHintKey)}
            </DaltonInlineNotice>
          )}

          <div className="space-y-2">
            <div className="flex items-center justify-between gap-2">
              <h4
                className="text-xs font-medium"
                style={{ color: 'var(--color-text-primary)' }}
              >
                {t('settings:dalton.opsNotifyTargets.listTitle', {
                  count: displayedTargets.length,
                  max: maxTargets,
                })}
              </h4>
            </div>

            <DaltonKeyValueList
              isEmpty={displayedTargets.length === 0}
              empty={
                <span data-testid="dalton-ops-notify-empty-hint">
                  {isConfigured
                    ? t('settings:dalton.opsNotifyTargets.emptyListState')
                    : t('settings:dalton.opsNotifyTargets.emptyUnconfiguredState')}
                </span>
              }
            >
              {displayedTargets.map((target) => {
                const candidate = candidateByTarget.get(target);
                const classified = candidate
                  ? { platform: candidate.platform, kind: candidate.kind }
                  : classifyOpsNotifyTarget(target);
                const kindLabel = classified
                  ? formatKindLabel(classified.platform, classified.kind, t)
                  : null;
                const displayTitle =
                  candidate && candidate.label && candidate.label !== target
                    ? candidate.label
                    : target;
                const test = testStates[target];
                const isSaved = serverTargets.includes(target);

                return (
                  <DaltonItemRow
                    key={target}
                    testId={`dalton-ops-notify-row-${target}`}
                    title={
                      <span className="inline-flex flex-wrap items-center gap-2">
                        {kindLabel && (
                          <DaltonStatusBadge tone="neutral" label={kindLabel} />
                        )}
                        <span
                          className={
                            displayTitle === target
                              ? 'font-mono text-xs max-md:break-all'
                              : 'text-xs font-medium break-words'
                          }
                        >
                          {displayTitle}
                        </span>
                      </span>
                    }
                    meta={
                      displayTitle !== target ? (
                        <span className="font-mono max-md:break-all">{target}</span>
                      ) : undefined
                    }
                    trailing={
                      <div className="flex flex-wrap items-center gap-1.5">
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          className="h-8 gap-1 text-xs"
                          disabled={test?.sending === true || !isSaved}
                          title={
                            isSaved
                              ? undefined
                              : t('settings:dalton.opsNotifyTargets.testSaveFirst')
                          }
                          aria-label={`${t('settings:dalton.opsNotifyTargets.testButton')} ${displayTitle}`}
                          onClick={() => void handleSendTest(target)}
                          data-testid={`dalton-ops-notify-test-${target}`}
                        >
                          <Send className="h-3.5 w-3.5" />
                          <span>
                            {test?.sending === true
                              ? t('settings:dalton.opsNotifyTargets.testingButton')
                              : t('settings:dalton.opsNotifyTargets.testButton')}
                          </span>
                        </Button>
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          className="h-8 gap-1 text-xs"
                          disabled={!canWrite}
                          aria-label={`${t('settings:dalton.opsNotifyTargets.removeButton')} ${displayTitle}`}
                          onClick={() => handleRemoveTarget(target)}
                          data-testid={`dalton-ops-notify-remove-${target}`}
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                          <span>{t('settings:dalton.opsNotifyTargets.removeButton')}</span>
                        </Button>
                      </div>
                    }
                  >
                    {test?.ok === true && (
                      <DaltonInlineNotice
                        tone="success"
                        testId={`dalton-ops-notify-test-ok-${target}`}
                      >
                        {t('settings:dalton.opsNotifyTargets.testSuccess', { target })}
                      </DaltonInlineNotice>
                    )}
                    {test?.ok === false && (
                      <DaltonInlineNotice
                        tone="error"
                        testId={`dalton-ops-notify-test-err-${target}`}
                      >
                        {test.detail
                          ? t('settings:dalton.opsNotifyTargets.testFailedWithDetail', {
                              detail: test.detail,
                            })
                          : t('settings:dalton.opsNotifyTargets.testFailed')}
                      </DaltonInlineNotice>
                    )}
                  </DaltonItemRow>
                );
              })}
            </DaltonKeyValueList>
          </div>

          <div
            className="flex flex-wrap items-center justify-between gap-3 pt-2 border-t"
            style={{ borderColor: 'var(--color-border-muted)' }}
          >
            <p
              className="text-xs"
              style={{ color: 'var(--color-text-tertiary)' }}
              data-testid="dalton-ops-notify-empty-policy"
            >
              {t('settings:dalton.opsNotifyTargets.emptySavePolicyHint')}
            </p>
            <div className="flex items-center gap-2">
              {isDirty && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="h-8 text-xs"
                  disabled={saveMutation.isPending}
                  onClick={handleDiscard}
                  data-testid="dalton-ops-notify-discard"
                >
                  {t('settings:dalton.opsNotifyTargets.discardButton')}
                </Button>
              )}
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="h-8 text-xs"
                disabled={!canSave}
                onClick={handleSave}
                data-testid="dalton-ops-notify-save"
              >
                {saveMutation.isPending
                  ? t('settings:dalton.opsNotifyTargets.savingButton')
                  : t('settings:dalton.opsNotifyTargets.saveButton')}
              </Button>
            </div>
          </div>
        </>
      )}
    </DaltonSettingsCard>
  );
}
