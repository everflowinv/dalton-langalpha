import { useEffect, useId, useRef, useState, type CSSProperties } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  ExternalLink,
  Eye,
  EyeOff,
  FlaskConical,
  Monitor,
  ShieldAlert,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { Input } from '@/components/ui/input';
import { Loader } from '@/components/ui/loader';
import { Select } from '@/components/ui/select';
import { ToggleSwitch } from '@/components/ui/switch';
import { Textarea } from '@/components/ui/textarea';
import {
  DaltonInlineNotice,
  DaltonLoadingRow,
  DaltonRefreshButton,
  DaltonSettingsCard,
  DaltonStatusBadge,
  type DaltonStatusTone,
} from '@/components/dalton/primitives';
import { isDaltonAuth } from '@/config/daltonAuth';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useCapabilities } from '@/hooks/useCapabilities';
import {
  ADMIN_INTEGRATIONS_HELP_URL,
  fetchDeploymentSettings,
  parseDeploymentSettingsError,
  testDeploymentCredentials,
  updateDeploymentSettings,
  type CloudSandboxProvider,
  type CredentialSource,
  type DeploymentCredentialProbeResponse,
  type DeploymentSettingField,
  type DeploymentSettingsResponse,
  type DeploymentSettingsUpdatePayload,
  type EmbeddingProviderOption,
  type FirecrawlKeyPoolItem,
  type ParsedDeploymentSettingsError,
  type ProbeTarget,
  type SandboxProviderOption,
  type SearchProviderRouteStatus,
  type StaticProbeTarget,
} from '@/lib/dalton/deploymentCredentials';
import { queryKeys } from '@/lib/queryKeys';
import { openComputersPanel } from '@/pages/ChatAgent/hooks/computerPanelStore';
import { FirecrawlKeyPoolField } from './components/FirecrawlKeyPoolField';

// ── Batch 1 keys ────────────────────────────────────────────────────────────
const GOOGLE_ID_KEY = 'DALTON_GOOGLE_OAUTH_CLIENT_ID';
const GOOGLE_SECRET_KEY = 'DALTON_GOOGLE_OAUTH_CLIENT_SECRET';
const FEISHU_APP_ID_KEY = 'DALTON_FEISHU_APP_ID';
const FEISHU_APP_SECRET_KEY = 'DALTON_FEISHU_APP_SECRET';
const FEISHU_ENCRYPT_KEY = 'DALTON_FEISHU_ENCRYPT_KEY';
const FEISHU_VERIFY_TOKEN_KEY = 'DALTON_FEISHU_VERIFICATION_TOKEN';

// ── Batch 2 keys ────────────────────────────────────────────────────────────
const SEC_USER_AGENT_KEY = 'SEC_USER_AGENT';
const FMP_API_KEY = 'FMP_API_KEY';

const TAVILY_API_KEY = 'TAVILY_API_KEY';
const SERPER_API_KEY = 'SERPER_API_KEY';
const EXA_API_KEY = 'EXA_API_KEY';
const BOCHA_API_KEY = 'BOCHA_API_KEY';
const PARALLEL_API_KEY = 'PARALLEL_API_KEY';
const FIRECRAWL_API_KEY = 'FIRECRAWL_API_KEY';

const SANDBOX_PROVIDER_KEY = 'SANDBOX_PROVIDER';
const DAYTONA_API_KEY = 'DAYTONA_API_KEY';
const E2B_API_KEY = 'E2B_API_KEY';

const BRAND_NAME_KEY = 'BRAND_NAME';
const DALTON_TIMEZONE_KEY = 'DALTON_TIMEZONE';
const DALTON_INVITE_EMAIL_DOMAIN_KEY = 'DALTON_INVITE_EMAIL_DOMAIN';
const DALTON_DISABLED_PROVIDERS_KEY = 'DALTON_DISABLED_PROVIDERS';
const DALTON_ASSIST_FALLBACK_MODEL_KEY = 'DALTON_ASSIST_FALLBACK_MODEL';
const DALTON_BUDGET_GATE_KEY = 'DALTON_BUDGET_GATE';
const DALTON_ARTIFACT_PUBLISHING_ENABLED_KEY = 'DALTON_ARTIFACT_PUBLISHING_ENABLED';
const DALTON_CAP_COLLEAGUE_SHARING_KEY = 'DALTON_CAP_COLLEAGUE_SHARING';
const DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY = 'DALTON_COLLEAGUE_DISPATCH_ENABLED';

const PLUGIN_MARKETPLACE_URL_KEY = 'PLUGIN_MARKETPLACE_URL';
const PLUGIN_MARKETPLACE_TOKEN_KEY = 'PLUGIN_MARKETPLACE_TOKEN';

const APNS_KEY_ID_KEY = 'APNS_KEY_ID';
const APNS_TEAM_ID_KEY = 'APNS_TEAM_ID';
const APNS_PRIVATE_KEY_KEY = 'APNS_PRIVATE_KEY';
const APNS_BUNDLE_IDS_KEY = 'APNS_BUNDLE_IDS';

// ── Batch 3 keys (B5: channel bots & runtime toggles, EVERFLOW only) ────────
const DALTON_CAP_CHANNEL_GATEWAY_KEY = 'DALTON_CAP_CHANNEL_GATEWAY';
const DALTON_CAP_CHANNEL_FEISHU_KEY = 'DALTON_CAP_CHANNEL_FEISHU';
const DALTON_CAP_CHANNEL_DISCORD_KEY = 'DALTON_CAP_CHANNEL_DISCORD';
const DALTON_CAP_CHANNEL_WEIXIN_KEY = 'DALTON_CAP_CHANNEL_WEIXIN';

const DALTON_NOTIFY_VIA_GATEWAY_KEY = 'DALTON_NOTIFY_VIA_GATEWAY';
const FEISHU_SEND_CARD_TIMEOUT_S_KEY = 'FEISHU_SEND_CARD_TIMEOUT_S';
const DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY = 'DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS';

const DALTON_DISCORD_BOT_TOKEN_KEY = 'DALTON_DISCORD_BOT_TOKEN';
const DALTON_DISCORD_APPLICATION_ID_KEY = 'DALTON_DISCORD_APPLICATION_ID';

const WEB_BASE_URL_KEY = 'WEB_BASE_URL';
const DALTON_FEISHU_ENABLED_KEY = 'DALTON_FEISHU_ENABLED';
const DALTON_DISCORD_ENABLED_KEY = 'DALTON_DISCORD_ENABLED';
const DALTON_WEIXIN_ENABLED_KEY = 'DALTON_WEIXIN_ENABLED';
const DALTON_STATUS_FEEDBACK_ENABLED_KEY = 'DALTON_STATUS_FEEDBACK_ENABLED';
const DALTON_FEISHU_STATUS_FEEDBACK_ENABLED_KEY = 'DALTON_FEISHU_STATUS_FEEDBACK_ENABLED';
const DALTON_DISCORD_STATUS_FEEDBACK_ENABLED_KEY = 'DALTON_DISCORD_STATUS_FEEDBACK_ENABLED';
const DALTON_WEIXIN_STATUS_FEEDBACK_ENABLED_KEY = 'DALTON_WEIXIN_STATUS_FEEDBACK_ENABLED';

const GATEWAY_RESTART_COMMAND = 'launchctl kickstart -k gui/$(id -u)/com.dalton.channel-gateway';
const TRANSCRIPTION_RESTART_COMMAND = 'docker compose --profile transcription restart transcription';

// ── Batch 4 keys (B6: fallback LLMs, embeddings, and Whisper transcription) ──
const DALTON_CAP_CONVERSATION_ARCHIVE_KEY = 'DALTON_CAP_CONVERSATION_ARCHIVE';
const DALTON_EMBEDDING_PROVIDER_KEY = 'DALTON_EMBEDDING_PROVIDER';
const DALTON_EMBEDDING_MODEL_KEY = 'DALTON_EMBEDDING_MODEL';
const DALTON_EMBEDDING_API_MODEL_KEY = 'DALTON_EMBEDDING_API_MODEL';
const DALTON_EMBEDDING_DIMENSIONS_KEY = 'DALTON_EMBEDDING_DIMENSIONS';
const DALTON_EMBEDDING_API_KEY = 'DALTON_EMBEDDING_API_KEY';
const DALTON_EMBEDDING_TASK_TYPE_DOC_KEY = 'DALTON_EMBEDDING_TASK_TYPE_DOC';
const DALTON_EMBEDDING_TASK_TYPE_QUERY_KEY = 'DALTON_EMBEDDING_TASK_TYPE_QUERY';
const DALTON_EMBED_MAX_CONCURRENCY_KEY = 'DALTON_EMBED_MAX_CONCURRENCY';

const DALTON_CAP_TRANSCRIPTION_KEY = 'DALTON_CAP_TRANSCRIPTION';
const DALTON_WHISPER_API_KEY = 'DALTON_WHISPER_API_KEY';
const DALTON_WHISPER_MODEL_KEY = 'DALTON_WHISPER_MODEL';
const DALTON_WHISPER_RESPONSE_FORMAT_KEY = 'DALTON_WHISPER_RESPONSE_FORMAT';
const DALTON_WHISPER_ALLOW_NO_AUTH_KEY = 'DALTON_WHISPER_ALLOW_NO_AUTH';

const EMBEDDING_FIELD_KEYS: readonly string[] = [
  DALTON_EMBEDDING_PROVIDER_KEY,
  DALTON_EMBEDDING_MODEL_KEY,
  DALTON_EMBEDDING_API_MODEL_KEY,
  DALTON_EMBEDDING_DIMENSIONS_KEY,
  DALTON_EMBEDDING_API_KEY,
  DALTON_EMBEDDING_TASK_TYPE_DOC_KEY,
  DALTON_EMBEDDING_TASK_TYPE_QUERY_KEY,
  DALTON_EMBED_MAX_CONCURRENCY_KEY,
];

const WHISPER_FIELD_KEYS: readonly string[] = [
  DALTON_WHISPER_API_KEY,
  DALTON_WHISPER_MODEL_KEY,
  DALTON_WHISPER_RESPONSE_FORMAT_KEY,
  DALTON_WHISPER_ALLOW_NO_AUTH_KEY,
];

const TRANSCRIPTION_HINT_KEYS: ReadonlySet<string> = new Set(WHISPER_FIELD_KEYS);

const CHANNEL_CAPABILITY_TOGGLE_KEYS: readonly string[] = [
  DALTON_CAP_CHANNEL_GATEWAY_KEY,
  DALTON_CAP_CHANNEL_FEISHU_KEY,
  DALTON_CAP_CHANNEL_DISCORD_KEY,
  DALTON_CAP_CHANNEL_WEIXIN_KEY,
];

const CHANNEL_GATEWAY_ADAPTER_TOGGLE_KEYS: readonly string[] = [
  DALTON_FEISHU_ENABLED_KEY,
  DALTON_DISCORD_ENABLED_KEY,
  DALTON_WEIXIN_ENABLED_KEY,
];

const CHANNEL_STATUS_FEEDBACK_TOGGLE_KEYS: readonly string[] = [
  DALTON_STATUS_FEEDBACK_ENABLED_KEY,
  DALTON_FEISHU_STATUS_FEEDBACK_ENABLED_KEY,
  DALTON_DISCORD_STATUS_FEEDBACK_ENABLED_KEY,
  DALTON_WEIXIN_STATUS_FEEDBACK_ENABLED_KEY,
];

const GATEWAY_HINT_KEYS: ReadonlySet<string> = new Set([
  FEISHU_APP_ID_KEY,
  FEISHU_APP_SECRET_KEY,
  DALTON_CAP_CHANNEL_GATEWAY_KEY,
  DALTON_CAP_CHANNEL_FEISHU_KEY,
  DALTON_CAP_CHANNEL_DISCORD_KEY,
  DALTON_CAP_CHANNEL_WEIXIN_KEY,
  DALTON_DISCORD_BOT_TOKEN_KEY,
  DALTON_DISCORD_APPLICATION_ID_KEY,
  WEB_BASE_URL_KEY,
  DALTON_FEISHU_ENABLED_KEY,
  DALTON_DISCORD_ENABLED_KEY,
  DALTON_WEIXIN_ENABLED_KEY,
  DALTON_STATUS_FEEDBACK_ENABLED_KEY,
  DALTON_FEISHU_STATUS_FEEDBACK_ENABLED_KEY,
  DALTON_DISCORD_STATUS_FEEDBACK_ENABLED_KEY,
  DALTON_WEIXIN_STATUS_FEEDBACK_ENABLED_KEY,
]);

const SEARCH_ENGINE_ITEMS: ReadonlyArray<{ key: string; target: ProbeTarget }> = [
  { key: TAVILY_API_KEY, target: 'tavily' },
  { key: SERPER_API_KEY, target: 'serper' },
  { key: EXA_API_KEY, target: 'exa' },
  { key: BOCHA_API_KEY, target: 'bocha' },
  { key: PARALLEL_API_KEY, target: 'parallel' },
];

const CLOUD_SANDBOX_ITEMS: ReadonlyArray<{
  provider: CloudSandboxProvider;
  key: string;
  target: ProbeTarget;
}> = [
  { provider: 'daytona', key: DAYTONA_API_KEY, target: 'daytona' },
  { provider: 'e2b', key: E2B_API_KEY, target: 'e2b' },
];

const GENERAL_POLICY_TEXT_KEYS: readonly string[] = [
  BRAND_NAME_KEY,
  DALTON_TIMEZONE_KEY,
  DALTON_INVITE_EMAIL_DOMAIN_KEY,
  DALTON_DISABLED_PROVIDERS_KEY,
  DALTON_ASSIST_FALLBACK_MODEL_KEY,
];

const GENERAL_POLICY_TOGGLE_KEYS: readonly string[] = [
  DALTON_BUDGET_GATE_KEY,
  DALTON_ARTIFACT_PUBLISHING_ENABLED_KEY,
  DALTON_CAP_COLLEAGUE_SHARING_KEY,
  DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY,
];

type StaticEditableGroup =
  | 'google_oauth'
  | 'feishu_app'
  | 'feishu_event'
  | 'sec_identity'
  | 'fmp'
  | 'tavily'
  | 'serper'
  | 'exa'
  | 'bocha'
  | 'parallel'
  | 'sandbox_provider'
  | 'daytona'
  | 'e2b'
  | 'brand_name'
  | 'timezone'
  | 'invite_domain'
  | 'disabled_providers'
  | 'assist_fallback'
  | 'plugin_marketplace'
  | 'apns'
  | 'feishu_send_card_timeout'
  | 'weixin_max_accounts'
  | 'discord_bot'
  | 'web_base_url'
  | 'embedding'
  | 'whisper_asr';

type EditableGroup = StaticEditableGroup | `${string}_llm`;

const GROUP_FIELDS: Record<StaticEditableGroup, readonly string[]> = {
  google_oauth: [GOOGLE_ID_KEY, GOOGLE_SECRET_KEY],
  feishu_app: [FEISHU_APP_ID_KEY, FEISHU_APP_SECRET_KEY],
  feishu_event: [FEISHU_ENCRYPT_KEY, FEISHU_VERIFY_TOKEN_KEY],
  sec_identity: [SEC_USER_AGENT_KEY],
  fmp: [FMP_API_KEY],
  tavily: [TAVILY_API_KEY],
  serper: [SERPER_API_KEY],
  exa: [EXA_API_KEY],
  bocha: [BOCHA_API_KEY],
  parallel: [PARALLEL_API_KEY],
  sandbox_provider: [SANDBOX_PROVIDER_KEY],
  daytona: [DAYTONA_API_KEY],
  e2b: [E2B_API_KEY],
  brand_name: [BRAND_NAME_KEY],
  timezone: [DALTON_TIMEZONE_KEY],
  invite_domain: [DALTON_INVITE_EMAIL_DOMAIN_KEY],
  disabled_providers: [DALTON_DISABLED_PROVIDERS_KEY],
  assist_fallback: [DALTON_ASSIST_FALLBACK_MODEL_KEY],
  plugin_marketplace: [PLUGIN_MARKETPLACE_URL_KEY, PLUGIN_MARKETPLACE_TOKEN_KEY],
  apns: [APNS_KEY_ID_KEY, APNS_TEAM_ID_KEY, APNS_PRIVATE_KEY_KEY, APNS_BUNDLE_IDS_KEY],
  feishu_send_card_timeout: [FEISHU_SEND_CARD_TIMEOUT_S_KEY],
  weixin_max_accounts: [DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY],
  discord_bot: [DALTON_DISCORD_BOT_TOKEN_KEY, DALTON_DISCORD_APPLICATION_ID_KEY],
  web_base_url: [WEB_BASE_URL_KEY],
  embedding: EMBEDDING_FIELD_KEYS,
  whisper_asr: WHISPER_FIELD_KEYS,
};

const FIELD_TO_GROUP: Record<string, StaticEditableGroup> = {
  [GOOGLE_ID_KEY]: 'google_oauth',
  [GOOGLE_SECRET_KEY]: 'google_oauth',
  [FEISHU_APP_ID_KEY]: 'feishu_app',
  [FEISHU_APP_SECRET_KEY]: 'feishu_app',
  [FEISHU_ENCRYPT_KEY]: 'feishu_event',
  [FEISHU_VERIFY_TOKEN_KEY]: 'feishu_event',
  [SEC_USER_AGENT_KEY]: 'sec_identity',
  [FMP_API_KEY]: 'fmp',
  [TAVILY_API_KEY]: 'tavily',
  [SERPER_API_KEY]: 'serper',
  [EXA_API_KEY]: 'exa',
  [BOCHA_API_KEY]: 'bocha',
  [PARALLEL_API_KEY]: 'parallel',
  [SANDBOX_PROVIDER_KEY]: 'sandbox_provider',
  [DAYTONA_API_KEY]: 'daytona',
  [E2B_API_KEY]: 'e2b',
  [BRAND_NAME_KEY]: 'brand_name',
  [DALTON_TIMEZONE_KEY]: 'timezone',
  [DALTON_INVITE_EMAIL_DOMAIN_KEY]: 'invite_domain',
  [DALTON_DISABLED_PROVIDERS_KEY]: 'disabled_providers',
  [DALTON_ASSIST_FALLBACK_MODEL_KEY]: 'assist_fallback',
  [PLUGIN_MARKETPLACE_URL_KEY]: 'plugin_marketplace',
  [PLUGIN_MARKETPLACE_TOKEN_KEY]: 'plugin_marketplace',
  [APNS_KEY_ID_KEY]: 'apns',
  [APNS_TEAM_ID_KEY]: 'apns',
  [APNS_PRIVATE_KEY_KEY]: 'apns',
  [APNS_BUNDLE_IDS_KEY]: 'apns',
  [FEISHU_SEND_CARD_TIMEOUT_S_KEY]: 'feishu_send_card_timeout',
  [DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY]: 'weixin_max_accounts',
  [DALTON_DISCORD_BOT_TOKEN_KEY]: 'discord_bot',
  [DALTON_DISCORD_APPLICATION_ID_KEY]: 'discord_bot',
  [WEB_BASE_URL_KEY]: 'web_base_url',
  [DALTON_EMBEDDING_PROVIDER_KEY]: 'embedding',
  [DALTON_EMBEDDING_MODEL_KEY]: 'embedding',
  [DALTON_EMBEDDING_API_MODEL_KEY]: 'embedding',
  [DALTON_EMBEDDING_DIMENSIONS_KEY]: 'embedding',
  [DALTON_EMBEDDING_API_KEY]: 'embedding',
  [DALTON_EMBEDDING_TASK_TYPE_DOC_KEY]: 'embedding',
  [DALTON_EMBEDDING_TASK_TYPE_QUERY_KEY]: 'embedding',
  [DALTON_EMBED_MAX_CONCURRENCY_KEY]: 'embedding',
  [DALTON_WHISPER_API_KEY]: 'whisper_asr',
  [DALTON_WHISPER_MODEL_KEY]: 'whisper_asr',
  [DALTON_WHISPER_RESPONSE_FORMAT_KEY]: 'whisper_asr',
  [DALTON_WHISPER_ALLOW_NO_AUTH_KEY]: 'whisper_asr',
};

const STATIC_PROBE_TARGETS: readonly StaticProbeTarget[] = [
  'google_oauth',
  'feishu_app',
  'fmp',
  'tavily',
  'serper',
  'exa',
  'bocha',
  'parallel',
  'daytona',
  'e2b',
  'plugin_marketplace',
  'discord_bot',
  'embedding',
  'whisper_asr',
];

const GROUP_TO_PROBE_TARGET: Partial<Record<StaticEditableGroup, StaticProbeTarget>> = {
  google_oauth: 'google_oauth',
  feishu_app: 'feishu_app',
  fmp: 'fmp',
  tavily: 'tavily',
  serper: 'serper',
  exa: 'exa',
  bocha: 'bocha',
  parallel: 'parallel',
  daytona: 'daytona',
  e2b: 'e2b',
  plugin_marketplace: 'plugin_marketplace',
  discord_bot: 'discord_bot',
  embedding: 'embedding',
  whisper_asr: 'whisper_asr',
};

const SINGLE_KEY_PROBE_KEY: Partial<Record<StaticProbeTarget, string>> = {
  fmp: FMP_API_KEY,
  tavily: TAVILY_API_KEY,
  serper: SERPER_API_KEY,
  exa: EXA_API_KEY,
  bocha: BOCHA_API_KEY,
  parallel: PARALLEL_API_KEY,
  daytona: DAYTONA_API_KEY,
  e2b: E2B_API_KEY,
};

/**
 * Explicit registry of capability switch keys gated on Google redirect URI eligibility,
 * aligned with the personal calendar/mail integration capability constants.
 */
const GOOGLE_CONNECTOR_SWITCH_KEYS: ReadonlySet<string> = new Set([
  'DALTON_CAP_GOOGLE_WORKSPACE',
  'DALTON_CAP_GOOGLE_CALENDAR',
  'DALTON_CAP_GOOGLE_MAIL',
]);

function isGoogleConnectorSwitch(field: DeploymentSettingField): boolean {
  return GOOGLE_CONNECTOR_SWITCH_KEYS.has(field.name) || field.section === 'calendar_mail';
}

const MASKED_TEXTAREA_STYLE: CSSProperties & { WebkitTextSecurity: string } = {
  WebkitTextSecurity: 'disc',
};

const SOURCE_TONE: Record<CredentialSource, DaltonStatusTone> = {
  env: 'accent',
  saved: 'success',
  unset: 'neutral',
};

function sourceBadgeLabel(
  source: CredentialSource,
  t: (key: string, opts?: Record<string, unknown>) => string,
  lockedEnvKey?: string | null,
  fieldName?: string,
): string {
  switch (source) {
    case 'env':
      if (lockedEnvKey && lockedEnvKey !== fieldName) {
        return t('settings:dalton.deploymentCredentials.sourceEnvWithKey', {
          envKey: lockedEnvKey,
        });
      }
      return t('settings:dalton.deploymentCredentials.sourceEnv');
    case 'saved':
      return t('settings:dalton.deploymentCredentials.sourceSaved');
    case 'unset':
      return t('settings:dalton.deploymentCredentials.sourceUnset');
  }
}

function sourceShortLabel(
  source: CredentialSource,
  t: (key: string) => string,
): string | null {
  switch (source) {
    case 'env':
      return t('settings:dalton.deploymentCredentials.sourceShortEnv');
    case 'saved':
      return t('settings:dalton.deploymentCredentials.sourceShortSaved');
    case 'unset':
      return null;
  }
}

function FieldStatusBadge({
  field,
  testId,
}: {
  field: DeploymentSettingField | undefined;
  testId: string;
}) {
  const { t } = useTranslation();
  const source: CredentialSource = field?.source ?? 'unset';
  if (field?.configured) {
    const shortSource = sourceShortLabel(source, t);
    const aliasTag =
      source === 'env' && field.locked_by_env_key && field.locked_by_env_key !== field.name
        ? ` (${field.locked_by_env_key})`
        : '';
    const label = shortSource
      ? `${t('settings:dalton.deploymentCredentials.fieldConfigured')} · ${shortSource}${aliasTag}`
      : t('settings:dalton.deploymentCredentials.fieldConfigured');
    return <DaltonStatusBadge tone={SOURCE_TONE[source]} label={label} testId={testId} />;
  }
  return (
    <DaltonStatusBadge
      tone="neutral"
      label={t('settings:dalton.deploymentCredentials.fieldUnset')}
      testId={testId}
    />
  );
}

function EnvLockedHint({
  envKey,
  testId,
}: {
  envKey?: string | null;
  testId?: string;
}) {
  const { t } = useTranslation();
  return (
    <DaltonInlineNotice tone="info" testId={testId}>
      {envKey
        ? t('settings:dalton.deploymentCredentials.envLockedHintWithKey', { envKey })
        : t('settings:dalton.deploymentCredentials.envLockedHint')}
    </DaltonInlineNotice>
  );
}

function resolveFieldPlaceholder(
  field: DeploymentSettingField | undefined,
  options: {
    readonly: boolean;
    secret: boolean;
    emptyPlaceholder: string;
    t: (key: string) => string;
  },
): string {
  const { readonly, secret, emptyPlaceholder, t } = options;
  if (readonly) {
    if (field?.configured) {
      return secret
        ? '••••••••'
        : t('settings:dalton.deploymentCredentials.readonlyConfiguredPlaceholder');
    }
    return t('settings:dalton.deploymentCredentials.readonlyUnsetPlaceholder');
  }
  if (field?.configured) {
    return secret
      ? t('settings:dalton.deploymentCredentials.secretSavedPlaceholder')
      : t('settings:dalton.deploymentCredentials.idSavedPlaceholder');
  }
  return emptyPlaceholder;
}

/**
 * Shared draft-to-payload resolver for both Save (`PUT`) and Connectivity Test (`POST /test`).
 *
 * - Non-empty drafts submit the trimmed replacement value.
 * - Blank secret inputs always omit the secret key (never sending `null`) so the backend
 *   validates against any stored ciphertext without clearing it.
 * - Blank non-secret ID inputs on unconfigured fields emit `null` so incomplete pairs
 *   surface clear validation verdicts.
 */
function buildPairedGroupPayload(
  idKey: string,
  secretKey: string,
  idField: DeploymentSettingField | undefined,
  _secretField: DeploymentSettingField | undefined,
  drafts: Readonly<Record<string, string>>,
): Record<string, string | null> {
  const values: Record<string, string | null> = {};
  const idVal = (drafts[idKey] ?? '').trim();
  const secretVal = (drafts[secretKey] ?? '').trim();

  if (idVal) {
    values[idKey] = idVal;
  } else if (!idField?.configured) {
    values[idKey] = null;
  }

  if (secretVal) {
    values[secretKey] = secretVal;
  }

  return values;
}

function redirectReasonMessage(
  reason: string | null,
  t: (key: string) => string,
): string {
  switch (reason) {
    case 'raw_ip_not_allowed':
      return t('settings:dalton.deploymentCredentials.googleReasonRawIp');
    case 'private_tld_not_allowed':
      return t('settings:dalton.deploymentCredentials.googleReasonPrivateTld');
    case 'https_required':
    default:
      return t('settings:dalton.deploymentCredentials.googleReasonHttpsRequired');
  }
}

function formatSaveErrorMessage(
  parsed: ParsedDeploymentSettingsError,
  t: (key: string, opts?: Record<string, unknown>) => string,
): string {
  if (parsed.status === 409) {
    if (parsed.code === 'revision_conflict') {
      return parsed.currentRevision !== undefined
        ? t('settings:dalton.deploymentCredentials.errRevisionConflictWithRev', {
            revision: parsed.currentRevision,
          })
        : t('settings:dalton.deploymentCredentials.errRevisionConflict');
    }
    if (parsed.code === 'env_locked') {
      return t('settings:dalton.deploymentCredentials.errEnvLocked');
    }
    if (parsed.code === 'cloud_computers_reconnect_at_risk') {
      return t('settings:dalton.deploymentCredentials.errCloudRotationRequired', {
        count: parsed.affectedComputers ?? 1,
      });
    }
  }
  if (parsed.status === 422) {
    if (parsed.reasons.includes('owner_disabled')) {
      return t('settings:dalton.deploymentCredentials.errOwnerDisabled');
    }
    if (parsed.reasons.includes('transcription_prerequisites_missing')) {
      return t('settings:dalton.deploymentCredentials.errTranscriptionPrereqMissing');
    }
    if (parsed.reasons.includes('invalid_embedding_provider')) {
      return t('settings:dalton.deploymentCredentials.errInvalidEmbeddingProvider');
    }
    if (parsed.reasons.includes('invalid_embedding_task_type')) {
      return t('settings:dalton.deploymentCredentials.errInvalidEmbeddingTaskType');
    }
    if (parsed.reasons.includes('invalid_embedding_config')) {
      return t('settings:dalton.deploymentCredentials.errInvalidEmbeddingConfig');
    }
    if (parsed.reasons.includes('gemini_custom_embedding_base_url_unsupported')) {
      return t('settings:dalton.deploymentCredentials.errGeminiCustomEmbeddingBaseUrl');
    }
    if (parsed.reasons.includes('api_key_required_on_endpoint_change')) {
      return t('settings:dalton.deploymentCredentials.errApiKeyRequiredOnEndpointChange');
    }
    if (parsed.reasons.includes('embedding_dimension_mismatch')) {
      return t('settings:dalton.deploymentCredentials.errEmbeddingDimensionMismatch');
    }
    if (parsed.reasons.includes('embedding_metadata_mismatch')) {
      return t('settings:dalton.deploymentCredentials.errEmbeddingMetadataMismatch');
    }
    if (parsed.reasons.includes('whisper_base_url_required_for_no_auth')) {
      return t('settings:dalton.deploymentCredentials.errWhisperBaseUrlRequiredForNoAuth');
    }
    if (parsed.reasons.includes('whisper_api_key_required_for_custom_endpoint')) {
      return t('settings:dalton.deploymentCredentials.errWhisperApiKeyRequiredForCustomEndpoint');
    }
    if (parsed.reasons.includes('invalid_discord_bot_token')) {
      return t('settings:dalton.deploymentCredentials.errInvalidDiscordBotToken');
    }
    if (parsed.reasons.includes('invalid_discord_application_id')) {
      return t('settings:dalton.deploymentCredentials.errInvalidDiscordAppId');
    }
    if (parsed.reasons.includes('invalid_number_range')) {
      return t('settings:dalton.deploymentCredentials.errInvalidNumberRange');
    }
    if (parsed.reasons.includes('invalid_web_base_url')) {
      return t('settings:dalton.deploymentCredentials.errInvalidWebBaseUrl');
    }
    if (parsed.reasons.includes('channel_credentials_required')) {
      return t('settings:dalton.deploymentCredentials.errChannelCredentialsRequired');
    }
    if (parsed.reasons.includes('active_sandbox_provider_key_required')) {
      return t('settings:dalton.deploymentCredentials.errActiveSandboxKeyRequired');
    }
    if (parsed.reasons.includes('token_reentry_required_on_url_change')) {
      return t('settings:dalton.deploymentCredentials.errMarketplaceTokenReentry');
    }
    if (parsed.reasons.includes('url_contains_userinfo')) {
      return t('settings:dalton.deploymentCredentials.errMarketplaceUserinfo');
    }
    if (parsed.reasons.includes('invalid_marketplace_url')) {
      return t('settings:dalton.deploymentCredentials.errMarketplaceInvalidUrl');
    }
    if (parsed.reasons.includes('token_requires_github_repo')) {
      return t('settings:dalton.deploymentCredentials.errMarketplaceTokenGithubOnly');
    }
    if (parsed.reasons.includes('invalid_sec_user_agent')) {
      return t('settings:dalton.deploymentCredentials.errInvalidSecUserAgent');
    }
    if (parsed.reasons.includes('invalid_sandbox_provider')) {
      return t('settings:dalton.deploymentCredentials.errInvalidSandboxProvider');
    }
    if (parsed.reasons.includes('invalid_timezone')) {
      return t('settings:dalton.deploymentCredentials.errInvalidTimezone');
    }
    if (parsed.reasons.includes('invalid_domain')) {
      return t('settings:dalton.deploymentCredentials.errInvalidDomain');
    }
    if (parsed.reasons.includes('invalid_provider_id')) {
      return t('settings:dalton.deploymentCredentials.errInvalidProviderId');
    }
    if (
      parsed.reasons.includes('forbidden_model_variant') ||
      parsed.reasons.includes('unknown_model')
    ) {
      return t('settings:dalton.deploymentCredentials.errInvalidAssistModel');
    }
    if (parsed.reasons.includes('invalid_apns_id')) {
      return t('settings:dalton.deploymentCredentials.errInvalidApnsId');
    }
    if (parsed.reasons.includes('invalid_apns_private_key')) {
      return t('settings:dalton.deploymentCredentials.errInvalidApnsPrivateKey');
    }
    if (parsed.reasons.includes('invalid_bundle_id')) {
      return t('settings:dalton.deploymentCredentials.errInvalidBundleId');
    }
    if (parsed.reasons.includes('prerequisite_capability_disabled')) {
      const isChannelPrereq = parsed.errors.some((item) =>
        item.setting_name.startsWith('DALTON_CAP_CHANNEL_'),
      );
      return isChannelPrereq
        ? t('settings:dalton.deploymentCredentials.errChannelGatewayPrereq')
        : t('settings:dalton.deploymentCredentials.errPrerequisiteCapability');
    }
    if (parsed.reasons.includes('pool_size_exceeded')) {
      return t('settings:dalton.deploymentCredentials.errPoolSizeExceeded');
    }
    if (parsed.reasons.includes('invalid_slot_reference')) {
      return t('settings:dalton.deploymentCredentials.errInvalidSlotReference');
    }
    if (parsed.reasons.includes('use_key_pools_field')) {
      return t('settings:dalton.deploymentCredentials.errUseKeyPoolsField');
    }
    if (parsed.reasons.includes('incomplete_credential_group')) {
      return t('settings:dalton.deploymentCredentials.errIncompleteGroup');
    }
    if (parsed.reasons.includes('value_too_long')) {
      return t('settings:dalton.deploymentCredentials.errValueTooLong');
    }
    if (parsed.reasons.includes('unknown_setting')) {
      return t('settings:dalton.deploymentCredentials.errUnknownSetting');
    }
    return t('settings:dalton.deploymentCredentials.errInvalidFormat');
  }
  if (parsed.status === 503 && parsed.code === 'encryption_key_unconfigured') {
    return t('settings:dalton.deploymentCredentials.errEncryptionUnconfigured');
  }
  if (parsed.status === 503 && parsed.code === 'team_model_catalog_unavailable') {
    return t('settings:dalton.deploymentCredentials.errModelCatalogUnavailable');
  }
  if (parsed.status === 403 && parsed.code === 'login_mode_required') {
    return t('settings:dalton.deploymentCredentials.ossTitle');
  }
  return t('settings:dalton.deploymentCredentials.errSaveGeneric');
}

function formatProbeErrorMessage(
  parsed: ParsedDeploymentSettingsError,
  t: (key: string, opts?: Record<string, unknown>) => string,
): string {
  if (parsed.isTimeout) {
    return t('settings:dalton.deploymentCredentials.probeClientTimeout');
  }
  if (parsed.isNetworkError) {
    return t('settings:dalton.deploymentCredentials.probeRequestNetworkError');
  }
  if (parsed.status === 409 && parsed.code === 'revision_conflict') {
    return parsed.currentRevision !== undefined
      ? t('settings:dalton.deploymentCredentials.errRevisionConflictWithRev', {
          revision: parsed.currentRevision,
        })
      : t('settings:dalton.deploymentCredentials.errRevisionConflict');
  }
  if (parsed.status === 401 || parsed.status === 403) {
    return t('settings:dalton.deploymentCredentials.probeAuthError');
  }
  if (parsed.status === 503 && parsed.code === 'team_model_catalog_unavailable') {
    return t('settings:dalton.deploymentCredentials.errModelCatalogUnavailable');
  }
  if (parsed.status === 422) {
    return t('settings:dalton.deploymentCredentials.probeFormatInvalid');
  }
  return t('settings:dalton.deploymentCredentials.errProbeGeneric');
}

function formatProbeMessage(
  result: DeploymentCredentialProbeResponse,
  t: (key: string) => string,
): { tone: 'success' | 'error' | 'warning'; text: string } {
  if (result.ok && result.verdict === 'valid') {
    return {
      tone: 'success',
      text: t('settings:dalton.deploymentCredentials.probeValid'),
    };
  }
  if (result.verdict === 'network_error') {
    if (result.detail_code === 'network_timeout' || result.detail_code === 'probe_timeout') {
      return {
        tone: 'error',
        text: t('settings:dalton.deploymentCredentials.probeTimeout'),
      };
    }
    return {
      tone: 'error',
      text: t('settings:dalton.deploymentCredentials.probeNetworkError'),
    };
  }
  if (result.verdict === 'rate_limited') {
    return {
      tone: 'warning',
      text: t('settings:dalton.deploymentCredentials.probeRateLimited'),
    };
  }
  if (result.verdict === 'format_invalid') {
    if (result.detail_code === 'invalid_embedding_provider') {
      return {
        tone: 'warning',
        text: t('settings:dalton.deploymentCredentials.errInvalidEmbeddingProvider'),
      };
    }
    if (result.detail_code === 'invalid_embedding_task_type') {
      return {
        tone: 'warning',
        text: t('settings:dalton.deploymentCredentials.errInvalidEmbeddingTaskType'),
      };
    }
    if (result.detail_code === 'invalid_embedding_config') {
      return {
        tone: 'warning',
        text: t('settings:dalton.deploymentCredentials.errInvalidEmbeddingConfig'),
      };
    }
    if (result.detail_code === 'gemini_custom_embedding_base_url_unsupported') {
      return {
        tone: 'warning',
        text: t('settings:dalton.deploymentCredentials.errGeminiCustomEmbeddingBaseUrl'),
      };
    }
    if (result.detail_code === 'api_key_required_on_endpoint_change') {
      return {
        tone: 'warning',
        text: t('settings:dalton.deploymentCredentials.errApiKeyRequiredOnEndpointChange'),
      };
    }
    if (result.detail_code === 'whisper_base_url_required_for_no_auth') {
      return {
        tone: 'warning',
        text: t('settings:dalton.deploymentCredentials.errWhisperBaseUrlRequiredForNoAuth'),
      };
    }
    if (result.detail_code === 'whisper_api_key_required_for_custom_endpoint') {
      return {
        tone: 'warning',
        text: t('settings:dalton.deploymentCredentials.errWhisperApiKeyRequiredForCustomEndpoint'),
      };
    }
    if (result.detail_code === 'embedding_dimension_mismatch') {
      return {
        tone: 'error',
        text: t('settings:dalton.deploymentCredentials.probeEmbeddingDimensionMismatch'),
      };
    }
    if (result.detail_code === 'embedding_invalid_response') {
      return {
        tone: 'error',
        text: t('settings:dalton.deploymentCredentials.probeEmbeddingInvalidResponse'),
      };
    }
    if (result.detail_code === 'invalid_discord_bot_token') {
      return {
        tone: 'warning',
        text: t('settings:dalton.deploymentCredentials.probeInvalidDiscordBotToken'),
      };
    }
    if (result.detail_code === 'invalid_discord_application_id') {
      return {
        tone: 'warning',
        text: t('settings:dalton.deploymentCredentials.probeInvalidDiscordAppId'),
      };
    }
    if (result.detail_code === 'incomplete_credential_group') {
      return {
        tone: 'warning',
        text: t('settings:dalton.deploymentCredentials.probeIncomplete'),
      };
    }
    if (result.detail_code === 'url_contains_userinfo') {
      return {
        tone: 'warning',
        text: t('settings:dalton.deploymentCredentials.errMarketplaceUserinfo'),
      };
    }
    if (result.detail_code === 'invalid_marketplace_url') {
      return {
        tone: 'warning',
        text: t('settings:dalton.deploymentCredentials.errMarketplaceInvalidUrl'),
      };
    }
    if (result.detail_code === 'token_requires_github_repo') {
      return {
        tone: 'warning',
        text: t('settings:dalton.deploymentCredentials.errMarketplaceTokenGithubOnly'),
      };
    }
    if (result.detail_code === 'token_reentry_required_on_url_change') {
      return {
        tone: 'warning',
        text: t('settings:dalton.deploymentCredentials.errMarketplaceTokenReentry'),
      };
    }
    if (result.detail_code === 'egress_blocked') {
      return {
        tone: 'error',
        text: t('settings:dalton.deploymentCredentials.probeEgressBlocked'),
      };
    }
    if (result.detail_code === 'invalid_slot_reference') {
      return {
        tone: 'warning',
        text: t('settings:dalton.deploymentCredentials.errInvalidSlotReference'),
      };
    }
    return {
      tone: 'warning',
      text: t('settings:dalton.deploymentCredentials.probeFormatInvalid'),
    };
  }
  // invalid_credentials
  if (result.detail_code === 'feishu_invalid_param') {
    return {
      tone: 'error',
      text: t('settings:dalton.deploymentCredentials.probeFeishuInvalidParam'),
    };
  }
  if (result.detail_code === 'feishu_app_unavailable') {
    return {
      tone: 'error',
      text: t('settings:dalton.deploymentCredentials.probeFeishuAppUnavailable'),
    };
  }
  if (result.detail_code === 'feishu_invalid_secret') {
    return {
      tone: 'error',
      text: t('settings:dalton.deploymentCredentials.probeFeishuInvalidSecret'),
    };
  }
  if (result.detail_code === 'discord_invalid_token') {
    return {
      tone: 'error',
      text: t('settings:dalton.deploymentCredentials.probeDiscordInvalidToken'),
    };
  }
  if (result.detail_code === 'discord_app_id_mismatch') {
    return {
      tone: 'error',
      text: t('settings:dalton.deploymentCredentials.probeDiscordAppIdMismatch'),
    };
  }
  if (result.detail_code === 'marketplace_access_denied') {
    return {
      tone: 'error',
      text: t('settings:dalton.deploymentCredentials.probeMarketplaceAccessDenied'),
    };
  }
  return {
    tone: 'error',
    text: t('settings:dalton.deploymentCredentials.probeInvalidCredentials'),
  };
}

function CopyableUrlRow({
  label,
  url,
  testId,
}: {
  label: string;
  url: string;
  testId: string;
}) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    if (!url) return;
    try {
      await navigator.clipboard?.writeText(url);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      setCopied(false);
    }
  };

  return (
    <div className="space-y-1">
      <div className="text-xs font-medium text-[var(--color-text-secondary)]">{label}</div>
      <div className="flex items-center gap-2">
        <code
          data-testid={testId}
          className="flex-1 truncate rounded-md border border-[var(--color-border-muted)] bg-[var(--color-bg-elevated)] px-2.5 py-1.5 font-mono text-xs text-[var(--color-text-primary)] select-all"
        >
          {url || t('settings:dalton.deploymentCredentials.callbackUrlUnset')}
        </code>
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={!url}
          onClick={() => {
            void handleCopy();
          }}
          data-testid={`${testId}-copy`}
          className="h-8 shrink-0 gap-1.5 text-xs"
        >
          {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
          <span>
            {copied
              ? t('settings:dalton.deploymentCredentials.copied')
              : t('settings:dalton.deploymentCredentials.copy')}
          </span>
        </Button>
      </div>
    </div>
  );
}

/** Static guidance view shown in passwordless OSS mode (`DALTON_AUTH_MODE=oss`) without firing any API call. */
function OssLoginModeRequiredView() {
  const { t } = useTranslation();
  return (
    <div
      id="dalton-deployment-credentials"
      className="space-y-6"
      data-testid="deployment-credentials-oss-notice"
    >
      <DaltonSettingsCard
        title={t('settings:dalton.deploymentCredentials.ossTitle')}
        description={t('settings:dalton.deploymentCredentials.ossDesc')}
      >
        <div className="space-y-4">
          <DaltonInlineNotice tone="warning" testId="deployment-credentials-oss-banner">
            <div className="flex items-start gap-2">
              <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" />
              <span>{t('settings:dalton.deploymentCredentials.ossBanner')}</span>
            </div>
          </DaltonInlineNotice>
          <div className="space-y-2 text-xs text-[var(--color-text-secondary)]">
            <p className="font-medium text-[var(--color-text-primary)]">
              {t('settings:dalton.deploymentCredentials.ossStepsHeading')}
            </p>
            <pre className="overflow-x-auto rounded-md border border-[var(--color-border-muted)] bg-[var(--color-bg-elevated)] p-3 font-mono text-xs text-[var(--color-text-primary)]">
              {`bash scripts/standalone/init.sh --domain research.example.com --tls-mode auto`}
            </pre>
            <p>{t('settings:dalton.deploymentCredentials.ossLocalLoopbackHint')}</p>
          </div>
          <div>
            <a
              href={ADMIN_INTEGRATIONS_HELP_URL}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1.5 text-xs font-medium text-[var(--color-accent-primary)] hover:underline"
            >
              <span>{t('settings:dalton.deploymentCredentials.helpGuideLink')}</span>
              <ExternalLink className="h-3.5 w-3.5" />
            </a>
          </div>
        </div>
      </DaltonSettingsCard>
    </div>
  );
}

function resolveGroupSource(
  fields: readonly DeploymentSettingField[],
  groupName: string,
): CredentialSource {
  const match = fields.find((f) => f.credential_group === groupName);
  return match?.source ?? 'unset';
}

function resolveGroupLockedEnvKey(
  fields: readonly DeploymentSettingField[],
  groupName: string,
): string | null {
  const match = fields.find(
    (f) => f.credential_group === groupName && f.locked_by_env_key,
  );
  return match?.locked_by_env_key ?? null;
}

function findField(
  fields: readonly DeploymentSettingField[],
  name: string,
): DeploymentSettingField | undefined {
  return fields.find((f) => f.name === name);
}

interface PendingCloudRotationConfirm {
  provider: CloudSandboxProvider;
  count: number;
  payload: DeploymentSettingsUpdatePayload;
}

interface PendingMarketplaceRebindConfirm {
  mode: 'save' | 'probe';
  targetUrl: string;
  clearingToken: boolean;
  payload?: DeploymentSettingsUpdatePayload;
  probeValues?: Record<string, string | null>;
  expectedRevision: number;
}

interface PendingFeishuAppIdChangeConfirm {
  payload: DeploymentSettingsUpdatePayload;
}

/** Lazy-loaded Settings -> Team Management -> Integration Credentials panel (§2.2, §5). */
export default function DaltonDeploymentCredentialsPanel() {
  const { t, i18n } = useTranslation();
  const queryClient = useQueryClient();
  const identity = useCallerIdentity();
  const { profile, brandName, hasCapability } = useCapabilities();
  const baseId = useId();

  const isOssMode =
    identity.isSingleUserOss ||
    identity.authMode === 'oss' ||
    (!isDaltonAuth && identity.status === 'ready' && !identity.isMultiUserAuth);

  const canFetchSettings =
    !isOssMode && identity.status === 'ready' && identity.isAdmin;

  // Draft values keyed by env name.
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  // Draft capability switch overrides keyed by DALTON_CAP_* env name for instant expand/collapse
  // and atomic single-PUT enable-and-fill (§2.1, §5.4.2).
  const [capDrafts, setCapDrafts] = useState<Record<string, boolean>>({});
  // Each edited group records the revision active when editing began so concurrent saves never bypass 409.
  const [draftBaseRevisions, setDraftBaseRevisions] = useState<
    Partial<Record<EditableGroup, number>>
  >({});
  const [statusNotice, setStatusNotice] = useState<{
    tone: 'success' | 'error' | 'warning' | 'info';
    text: string;
    showRefresh?: boolean;
  } | null>(null);
  const [pendingApplyTarget, setPendingApplyTarget] = useState<{
    revision: number;
    savedAtSeq: number;
  } | null>(null);
  const [poolSaveSuccessSeq, setPoolSaveSuccessSeq] = useState(0);

  // Card E collapsible groups: plugin_marketplace expanded by default, apns collapsed by default (§5.2.1).
  const [marketplaceOpen, setMarketplaceOpen] = useState(true);
  const [apnsOpen, setApnsOpen] = useState(false);
  const [apnsPrivateKeyRevealed, setApnsPrivateKeyRevealed] = useState(false);
  const [marketplaceClearTokenOnRebind, setMarketplaceClearTokenOnRebind] = useState(false);

  // Card G collapsible sub-sections (§2.2, §5.4.2).
  const [llmFallbackOpen, setLlmFallbackOpen] = useState(true);
  const [embeddingSectionOpen, setEmbeddingSectionOpen] = useState(true);
  const [transcriptionSectionOpen, setTranscriptionSectionOpen] = useState(true);

  // Confirmation dialogs for cloud sandbox key rotation, plugin marketplace URL rebind, & Feishu App ID change.
  const [pendingCloudRotation, setPendingCloudRotation] =
    useState<PendingCloudRotationConfirm | null>(null);
  const [pendingMarketplaceRebind, setPendingMarketplaceRebind] =
    useState<PendingMarketplaceRebindConfirm | null>(null);
  const [pendingFeishuAppIdChange, setPendingFeishuAppIdChange] =
    useState<PendingFeishuAppIdChangeConfirm | null>(null);
  const [showGatewayRestartHint, setShowGatewayRestartHint] = useState(false);
  const [showTranscriptionRestartHint, setShowTranscriptionRestartHint] = useState(false);

  const [probeResults, setProbeResults] = useState<
    Partial<
      Record<
        ProbeTarget,
        { revision: number; snapshotSeq: number; result: DeploymentCredentialProbeResponse }
      >
    >
  >({});
  const [probeErrors, setProbeErrors] = useState<
    Partial<Record<ProbeTarget, { revision: number; snapshotSeq: number; text: string }>>
  >({});
  const [probingTarget, setProbingTarget] = useState<ProbeTarget | null>(null);

  // Monotonic per-target epoch ensures any edit, discard, rebase, or refresh supersedes in-flight probes.
  const probeEpochRef = useRef<Record<string, number>>({});
  const probeAbortRef = useRef<Partial<Record<ProbeTarget, AbortController>>>({});
  // Monotonic fetch sequence expires prior probe verdicts on every refresh even when server revision is unchanged.
  const snapshotSeqRef = useRef(0);
  const [snapshotSeq, setSnapshotSeq] = useState(0);

  const invalidateProbeForTarget = (target: ProbeTarget) => {
    probeEpochRef.current[target] = (probeEpochRef.current[target] ?? 0) + 1;
    const activeController = probeAbortRef.current[target];
    if (activeController) {
      delete probeAbortRef.current[target];
      activeController.abort();
    }
    setProbingTarget((cur) => (cur === target ? null : cur));
    setProbeResults((prev) => {
      if (!prev[target]) return prev;
      const next = { ...prev };
      delete next[target];
      return next;
    });
    setProbeErrors((prev) => {
      if (!prev[target]) return prev;
      const next = { ...prev };
      delete next[target];
      return next;
    });
  };

  const invalidateProbeForGroup = (group: EditableGroup) => {
    const target: ProbeTarget | undefined =
      group in GROUP_TO_PROBE_TARGET
        ? GROUP_TO_PROBE_TARGET[group as StaticEditableGroup]
        : group.endsWith('_llm')
          ? (group as `${string}_llm`)
          : undefined;
    if (target) invalidateProbeForTarget(target);
  };

  const invalidateAllProbes = () => {
    const targets = new Set<ProbeTarget>(STATIC_PROBE_TARGETS);
    for (const tKey of Object.keys(probeAbortRef.current)) {
      targets.add(tKey as ProbeTarget);
    }
    for (const tKey of Object.keys(probeEpochRef.current)) {
      targets.add(tKey as ProbeTarget);
    }
    for (const target of targets) {
      invalidateProbeForTarget(target);
    }
  };

  useEffect(() => {
    const activeProbes = probeAbortRef.current;
    return () => {
      for (const ctrl of Object.values(activeProbes)) {
        ctrl?.abort();
      }
    };
  }, []);

  const settingsQuery = useQuery<DeploymentSettingsResponse>({
    queryKey: queryKeys.dalton.deploymentSettings(),
    queryFn: async () => {
      const res = await fetchDeploymentSettings();
      snapshotSeqRef.current += 1;
      setSnapshotSeq(snapshotSeqRef.current);
      invalidateAllProbes();
      return res;
    },
    enabled: canFetchSettings,
    retry: false,
  });

  useEffect(() => {
    if (
      pendingApplyTarget === null ||
      !settingsQuery.data ||
      settingsQuery.isError ||
      snapshotSeq <= pendingApplyTarget.savedAtSeq
    ) {
      return;
    }
    const appliedRev = settingsQuery.data.applied_revision;
    const serverPending = settingsQuery.data.pending_apply;
    if (
      typeof appliedRev === 'number' &&
      appliedRev >= pendingApplyTarget.revision &&
      serverPending === false
    ) {
      const confirmedRevision = pendingApplyTarget.revision;
      setPendingApplyTarget(null);
      setStatusNotice({
        tone: 'success',
        text: t('settings:dalton.deploymentCredentials.saveSuccess', {
          revision: confirmedRevision,
        }),
      });
    }
  }, [pendingApplyTarget, settingsQuery.data, settingsQuery.isError, snapshotSeq, t]);

  const saveMutation = useMutation({
    mutationFn: (payload: DeploymentSettingsUpdatePayload) =>
      updateDeploymentSettings(payload),
    onSuccess: (res, variables) => {
      const submittedKeys = Object.keys(variables.values);
      const currentFields = settingsQuery.data?.fields ?? [];
      const touchedGroups = new Set<EditableGroup>();
      for (const key of submittedKeys) {
        const staticGrp = FIELD_TO_GROUP[key];
        if (staticGrp) {
          touchedGroups.add(staticGrp);
          continue;
        }
        const dynamicMatch = currentFields.find((f) => f.name === key);
        if (dynamicMatch?.credential_group?.endsWith('_llm')) {
          touchedGroups.add(dynamicMatch.credential_group as `${string}_llm`);
        }
      }
      const apnsTouched = touchedGroups.has('apns');
      setDrafts((prev) => {
        const next = { ...prev };
        for (const key of submittedKeys) {
          delete next[key];
        }
        if (apnsTouched) {
          for (const apnsKey of GROUP_FIELDS.apns) {
            delete next[apnsKey];
          }
        }
        return next;
      });
      setCapDrafts((prev) => {
        let changed = false;
        const next = { ...prev };
        for (const key of submittedKeys) {
          if (key in next) {
            delete next[key];
            changed = true;
          }
        }
        return changed ? next : prev;
      });
      if (touchedGroups.has('plugin_marketplace')) {
        setMarketplaceClearTokenOnRebind(false);
      }
      if (apnsTouched) {
        setApnsPrivateKeyRevealed(false);
      }
      if (touchedGroups.size > 0) {
        setDraftBaseRevisions((prev) => {
          const next = { ...prev };
          for (const grp of touchedGroups) {
            delete next[grp];
          }
          return next;
        });
        for (const grp of touchedGroups) {
          invalidateProbeForGroup(grp);
        }
      }
      if (variables.key_pools && 'firecrawl_keys' in variables.key_pools) {
        setPoolSaveSuccessSeq((seq) => seq + 1);
      }
      const targetRevision = res.revision;
      const savedAtSeq = snapshotSeqRef.current;
      const gatewayActiveOnDeployment =
        profile === 'everflow' || currentFields.some((f) => f.section === 'channels');
      if (gatewayActiveOnDeployment) {
        const touchedGatewayField = submittedKeys.some((key) => {
          if (GATEWAY_HINT_KEYS.has(key)) return true;
          const matched = currentFields.find((f) => f.name === key);
          return matched?.requires_restart === 'gateway_hint';
        });
        if (touchedGatewayField) {
          setShowGatewayRestartHint(true);
        }
      }
      const touchedTranscriptionHintField = submittedKeys.some((key) => {
        if (TRANSCRIPTION_HINT_KEYS.has(key)) return true;
        const matched = currentFields.find((f) => f.name === key);
        return matched?.requires_restart === 'transcription_hint';
      });
      if (touchedTranscriptionHintField) {
        setShowTranscriptionRestartHint(true);
      }
      setPendingApplyTarget((prev) => ({
        revision: prev === null ? targetRevision : Math.max(prev.revision, targetRevision),
        savedAtSeq,
      }));
      setStatusNotice({
        tone: 'warning',
        text: t('settings:dalton.deploymentCredentials.savePendingApply', {
          revision: targetRevision,
        }),
      });
      void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.deploymentSettings() });
      void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.capabilities() });
    },
    onError: (err, variables) => {
      const parsed = parseDeploymentSettingsError(err);
      // Fallback: if backend reports concurrent cloud computers at risk, surface the rotation confirmation dialog.
      if (
        parsed.status === 409 &&
        parsed.code === 'cloud_computers_reconnect_at_risk' &&
        !variables.confirm_cloud_key_rotation
      ) {
        const provider: CloudSandboxProvider =
          parsed.settingName === E2B_API_KEY || E2B_API_KEY in variables.values
            ? 'e2b'
            : 'daytona';
        setPendingCloudRotation({
          provider,
          count: parsed.affectedComputers ?? 1,
          payload: { ...variables, confirm_cloud_key_rotation: true },
        });
        return;
      }
      setStatusNotice({
        tone: 'error',
        text: formatSaveErrorMessage(parsed, t),
        showRefresh: parsed.status === 409 && parsed.code === 'revision_conflict',
      });
    },
  });

  if (isOssMode) {
    return <OssLoginModeRequiredView />;
  }

  if (identity.status === 'loading' || settingsQuery.isPending) {
    return (
      <div id="dalton-deployment-credentials" className="space-y-6">
        <DaltonSettingsCard title={t('settings:section.deploymentCredentials')}>
          <DaltonLoadingRow label={t('common.loading')} />
        </DaltonSettingsCard>
      </div>
    );
  }

  if (settingsQuery.isError) {
    const parsed = parseDeploymentSettingsError(settingsQuery.error);
    if (parsed.status === 403 && parsed.code === 'login_mode_required') {
      return <OssLoginModeRequiredView />;
    }
  }

  if (!settingsQuery.data) {
    return (
      <div id="dalton-deployment-credentials" className="space-y-6">
        <DaltonSettingsCard
          title={t('settings:section.deploymentCredentials')}
          action={
            <DaltonRefreshButton
              onClick={() => {
                void settingsQuery.refetch();
              }}
              busy={settingsQuery.isFetching}
            />
          }
        >
          <DaltonInlineNotice tone="error" testId="deployment-credentials-load-error">
            {t('settings:dalton.deploymentCredentials.loadError')}
          </DaltonInlineNotice>
        </DaltonSettingsCard>
      </div>
    );
  }

  const hasRefreshError = settingsQuery.isError;
  const data = settingsQuery.data;
  const fields = data.fields;

  // Batch 1 fields
  const googleIdField = findField(fields, GOOGLE_ID_KEY);
  const googleSecretField = findField(fields, GOOGLE_SECRET_KEY);
  const feishuIdField = findField(fields, FEISHU_APP_ID_KEY);
  const feishuSecretField = findField(fields, FEISHU_APP_SECRET_KEY);
  const feishuEncryptField = findField(fields, FEISHU_ENCRYPT_KEY);
  const feishuVerifyField = findField(fields, FEISHU_VERIFY_TOKEN_KEY);

  const googleSource = resolveGroupSource(fields, 'google_oauth');
  const feishuAppSource = resolveGroupSource(fields, 'feishu_app');
  const feishuEventSource = resolveGroupSource(fields, 'feishu_event');

  const googleReadonly = googleSource === 'env';
  const feishuAppReadonly = feishuAppSource === 'env';
  const feishuEventReadonly = feishuEventSource === 'env';

  // Personal connector capability switches (kept separate from Card D general_policy, Card F channels, and Card G llm_embedding_asr)
  const connectorBooleanFields = fields.filter(
    (f) =>
      (f.input_kind === 'boolean' || f.input_kind === 'boolean_one') &&
      f.section !== 'general_policy' &&
      f.section !== 'channels' &&
      f.section !== 'llm_embedding_asr',
  );

  // Batch 1–4 section presence flags driven by backend owner-filtered dynamic fields
  const hasGoogleOAuthSection = Boolean(googleIdField || googleSecretField);
  const hasFeishuAppFields = Boolean(feishuIdField || feishuSecretField);
  const hasFeishuEventFields = Boolean(feishuEncryptField || feishuVerifyField);
  const hasFeishuSection = hasFeishuAppFields || hasFeishuEventFields;
  const hasConnectorSwitchesSection =
    connectorBooleanFields.length > 0 || hasGoogleOAuthSection || hasFeishuSection;
  const hasMarketSecSection = fields.some((f) => f.section === 'market_sec');
  const hasWebSearchSection = fields.some((f) => f.section === 'web_search');
  const hasSandboxSection = fields.some((f) => f.section === 'sandbox');
  const hasGeneralPolicySection = fields.some((f) => f.section === 'general_policy');
  const hasExtensionsPushSection = fields.some((f) => f.section === 'extensions_push');
  const modelCatalogAvailable = data.model_catalog_available !== false;
  const hasChannelsSection = fields.some((f) => f.section === 'channels');
  const hasLlmEmbeddingAsrSection =
    fields.some((f) => f.section === 'llm_embedding_asr') || !modelCatalogAvailable;

  // Helper resolving effective capability toggle state (draft override > backend field > useCapabilities fallback)
  const effectiveCapState = (capKey: string, fallback = false): boolean => {
    if (capKey in capDrafts) return capDrafts[capKey];
    const matched = findField(fields, capKey);
    if (typeof matched?.effective_value === 'boolean') return matched.effective_value;
    return fallback;
  };

  // Batch 2 Card A fields
  const secField = findField(fields, SEC_USER_AGENT_KEY);
  const fmpField = findField(fields, FMP_API_KEY);

  // Batch 2 Card B fields
  const firecrawlField = findField(fields, FIRECRAWL_API_KEY);
  const searchRouting = data.search_routing;

  // Batch 2 Card C fields
  const sandboxProviderField = findField(fields, SANDBOX_PROVIDER_KEY);
  const requiredCloudSet = new Set<CloudSandboxProvider>(data.required_cloud_providers ?? []);
  const effectiveSandboxProvider = (
    (SANDBOX_PROVIDER_KEY in drafts
      ? drafts[SANDBOX_PROVIDER_KEY]
      : sandboxProviderField?.value) || 'docker'
  ).toLowerCase() as SandboxProviderOption;
  const isCloudProviderRequired = (provider: CloudSandboxProvider): boolean =>
    requiredCloudSet.has(provider) || effectiveSandboxProvider === provider;

  // Batch 2 Card D fields
  const colleagueSharingField = findField(fields, DALTON_CAP_COLLEAGUE_SHARING_KEY);
  const colleagueDispatchField = findField(fields, DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY);
  const colleagueDispatchServerEnabled = Boolean(colleagueDispatchField?.effective_value);
  const colleagueDispatchEnvLocked = colleagueDispatchField?.source === 'env';
  const colleagueSharingServerEnabled =
    typeof colleagueSharingField?.effective_value === 'boolean'
      ? colleagueSharingField.effective_value
      : hasCapability('colleague_sharing');
  const colleagueSharingReady = effectiveCapState(
    DALTON_CAP_COLLEAGUE_SHARING_KEY,
    hasCapability('colleague_sharing'),
  );
  const colleagueSharingCapDraftDirty =
    DALTON_CAP_COLLEAGUE_SHARING_KEY in capDrafts &&
    capDrafts[DALTON_CAP_COLLEAGUE_SHARING_KEY] !== colleagueSharingServerEnabled;
  const colleagueSharingDisableBlockedByEnvDispatch =
    colleagueSharingCapDraftDirty &&
    !colleagueSharingReady &&
    colleagueDispatchServerEnabled &&
    colleagueDispatchEnvLocked;

  // Batch 2 Card E fields
  const marketplaceUrlField = findField(fields, PLUGIN_MARKETPLACE_URL_KEY);
  const marketplaceTokenField = findField(fields, PLUGIN_MARKETPLACE_TOKEN_KEY);
  const marketplaceSource = resolveGroupSource(fields, 'plugin_marketplace');
  const marketplaceLockedEnvKey = resolveGroupLockedEnvKey(fields, 'plugin_marketplace');
  const marketplaceReadonly = marketplaceSource === 'env';

  const apnsKeyIdField = findField(fields, APNS_KEY_ID_KEY);
  const apnsTeamIdField = findField(fields, APNS_TEAM_ID_KEY);
  const apnsPrivateKeyField = findField(fields, APNS_PRIVATE_KEY_KEY);
  const apnsBundleIdsField = findField(fields, APNS_BUNDLE_IDS_KEY);
  const apnsSource = resolveGroupSource(fields, 'apns');
  const apnsLockedEnvKey = resolveGroupLockedEnvKey(fields, 'apns');
  const apnsReadonly = apnsSource === 'env';

  // Batch 3 Card F fields (channels, EVERFLOW only)
  const discordBotTokenField = findField(fields, DALTON_DISCORD_BOT_TOKEN_KEY);
  const discordAppIdField = findField(fields, DALTON_DISCORD_APPLICATION_ID_KEY);
  const discordBotSource = resolveGroupSource(fields, 'discord_bot');
  const discordBotReadonly = discordBotSource === 'env';

  const channelGatewayField = findField(fields, DALTON_CAP_CHANNEL_GATEWAY_KEY);
  const channelGatewayServerEnabled =
    typeof channelGatewayField?.effective_value === 'boolean'
      ? channelGatewayField.effective_value
      : hasCapability('channel_gateway');
  const channelGatewayReady = effectiveCapState(
    DALTON_CAP_CHANNEL_GATEWAY_KEY,
    hasCapability('channel_gateway'),
  );
  const channelGatewayCapDraftDirty =
    DALTON_CAP_CHANNEL_GATEWAY_KEY in capDrafts &&
    capDrafts[DALTON_CAP_CHANNEL_GATEWAY_KEY] !== channelGatewayServerEnabled;

  const resolveChannelSubordinateSavedState = (key: string, fallback = false): boolean => {
    const matched = findField(fields, key);
    if (typeof matched?.effective_value === 'boolean') return matched.effective_value;
    if (typeof data.channel_subordinate_switch_states?.[key] === 'boolean') {
      return data.channel_subordinate_switch_states[key];
    }
    return fallback;
  };

  const channelFeishuServerEnabled = resolveChannelSubordinateSavedState(
    DALTON_CAP_CHANNEL_FEISHU_KEY,
    hasCapability('channel_feishu'),
  );
  const channelFeishuEffectiveEnabled =
    channelGatewayReady &&
    (DALTON_CAP_CHANNEL_FEISHU_KEY in capDrafts
      ? capDrafts[DALTON_CAP_CHANNEL_FEISHU_KEY]
      : channelFeishuServerEnabled);
  const channelFeishuCapDraftDirty =
    DALTON_CAP_CHANNEL_FEISHU_KEY in capDrafts &&
    capDrafts[DALTON_CAP_CHANNEL_FEISHU_KEY] !== channelFeishuServerEnabled;

  const channelDiscordServerEnabled = resolveChannelSubordinateSavedState(
    DALTON_CAP_CHANNEL_DISCORD_KEY,
    hasCapability('channel_discord'),
  );
  const channelDiscordEffectiveEnabled =
    channelGatewayReady &&
    (DALTON_CAP_CHANNEL_DISCORD_KEY in capDrafts
      ? capDrafts[DALTON_CAP_CHANNEL_DISCORD_KEY]
      : channelDiscordServerEnabled);
  const channelDiscordCapDraftDirty =
    DALTON_CAP_CHANNEL_DISCORD_KEY in capDrafts &&
    capDrafts[DALTON_CAP_CHANNEL_DISCORD_KEY] !== channelDiscordServerEnabled;
  const channelDiscordDraftEnabled = Boolean(
    channelDiscordCapDraftDirty && capDrafts[DALTON_CAP_CHANNEL_DISCORD_KEY] === true,
  );

  const channelWeixinServerEnabled = resolveChannelSubordinateSavedState(
    DALTON_CAP_CHANNEL_WEIXIN_KEY,
    hasCapability('channel_weixin'),
  );
  const channelWeixinEffectiveEnabled =
    channelGatewayReady &&
    (DALTON_CAP_CHANNEL_WEIXIN_KEY in capDrafts
      ? capDrafts[DALTON_CAP_CHANNEL_WEIXIN_KEY]
      : channelWeixinServerEnabled);
  const channelWeixinCapDraftDirty =
    DALTON_CAP_CHANNEL_WEIXIN_KEY in capDrafts &&
    capDrafts[DALTON_CAP_CHANNEL_WEIXIN_KEY] !== channelWeixinServerEnabled;

  const hasDirtyChannelCapDrafts =
    channelGatewayCapDraftDirty ||
    (channelGatewayReady &&
      (channelFeishuCapDraftDirty || channelDiscordCapDraftDirty || channelWeixinCapDraftDirty));
  const showDiscordBotSection = channelDiscordEffectiveEnabled;
  const feishuAppCredentialsReady = Boolean(
    feishuIdField?.configured && feishuSecretField?.configured,
  );

  // Fallback field descriptors for subordinate fields omitted by GET while their owning
  // capability was disabled on the server, so toggling the switch ON in draft expands them
  // with their persisted/resolved boolean state matching what saving the gateway produces.
  const makeDraftSubordinateField = (
    name: string,
    section: string,
    labelZh: string,
    labelEn: string,
    inputKind: DeploymentSettingField['input_kind'] = 'boolean',
    requiresRestart: DeploymentSettingField['requires_restart'] = 'none',
    batch = 3,
    defaultEffectiveValue = false,
  ): DeploymentSettingField => ({
    name,
    section,
    label_zh: labelZh,
    label_en: labelEn,
    secret: false,
    credential_group: null,
    pair_with: null,
    input_kind: inputKind,
    requires_restart: requiresRestart,
    test_kind: null,
    batch,
    configured: false,
    source: 'unset',
    readonly: false,
    updated_at: null,
    value: null,
    effective_value: defaultEffectiveValue,
  });

  const resolveSubordinateField = (
    name: string,
    section: string,
    labelZh: string,
    labelEn: string,
    inputKind: DeploymentSettingField['input_kind'] = 'boolean',
    requiresRestart: DeploymentSettingField['requires_restart'] = 'none',
    batch = 3,
  ): DeploymentSettingField =>
    findField(fields, name) ??
    makeDraftSubordinateField(
      name,
      section,
      labelZh,
      labelEn,
      inputKind,
      requiresRestart,
      batch,
      section === 'channels' ? resolveChannelSubordinateSavedState(name, false) : false,
    );

  const effectiveNotifyViaGatewayField = channelGatewayReady
    ? resolveSubordinateField(
        DALTON_NOTIFY_VIA_GATEWAY_KEY,
        'channels',
        '经渠道网关推送通知',
        'Notify via Channel Gateway',
      )
    : undefined;
  const effectiveFeishuSendCardTimeoutField = channelFeishuEffectiveEnabled
    ? resolveSubordinateField(
        FEISHU_SEND_CARD_TIMEOUT_S_KEY,
        'channels',
        '飞书卡片发送超时（秒）',
        'Feishu Send Card Timeout (seconds)',
        'text',
      )
    : undefined;
  const effectiveWeixinMaxAccountsField = channelWeixinEffectiveEnabled
    ? resolveSubordinateField(
        DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY,
        'channels',
        '微信最大并发账号数',
        'Weixin Max Concurrent Accounts',
        'text',
      )
    : undefined;
  const effectiveWebBaseUrlField = channelGatewayReady
    ? resolveSubordinateField(
        WEB_BASE_URL_KEY,
        'channels',
        '网关卡片跳转前端基址',
        'Gateway Web Base URL',
        'url',
        'gateway_hint',
      )
    : undefined;

  // Batch 4 Card G fields (`llm_embedding_asr`: dynamic LLM keys + embedding + Whisper ASR)
  const llmFallbackFields = fields.filter(
    (f) => f.section === 'llm_embedding_asr' && Boolean(f.credential_group?.endsWith('_llm')),
  );
  const archiveCapField = findField(fields, DALTON_CAP_CONVERSATION_ARCHIVE_KEY);
  const archiveServerEnabled = Boolean(archiveCapField?.effective_value);
  const archiveEffectiveEnabled = effectiveCapState(
    DALTON_CAP_CONVERSATION_ARCHIVE_KEY,
    hasCapability('conversation_archive'),
  );
  const archiveCapDraftDirty =
    DALTON_CAP_CONVERSATION_ARCHIVE_KEY in capDrafts &&
    capDrafts[DALTON_CAP_CONVERSATION_ARCHIVE_KEY] !== archiveServerEnabled;

  const embeddingProviderField = findField(fields, DALTON_EMBEDDING_PROVIDER_KEY);
  const embeddingModelField = findField(fields, DALTON_EMBEDDING_MODEL_KEY);
  const embeddingApiModelField = findField(fields, DALTON_EMBEDDING_API_MODEL_KEY);
  const embeddingDimensionsField = findField(fields, DALTON_EMBEDDING_DIMENSIONS_KEY);
  const embeddingApiKeyField = findField(fields, DALTON_EMBEDDING_API_KEY);
  const embeddingTaskDocField = findField(fields, DALTON_EMBEDDING_TASK_TYPE_DOC_KEY);
  const embeddingTaskQueryField = findField(fields, DALTON_EMBEDDING_TASK_TYPE_QUERY_KEY);
  const embeddingConcurrencyField = findField(fields, DALTON_EMBED_MAX_CONCURRENCY_KEY);
  const embeddingSource = resolveGroupSource(fields, 'embedding');
  const embeddingReadonly = embeddingSource === 'env';
  const defaultEmbeddingProvider: EmbeddingProviderOption =
    profile === 'everflow' ? 'gemini' : 'openai';
  const effectiveEmbeddingProvider = (
    (DALTON_EMBEDDING_PROVIDER_KEY in drafts
      ? drafts[DALTON_EMBEDDING_PROVIDER_KEY]
      : embeddingProviderField?.value) || defaultEmbeddingProvider
  ).toLowerCase() as EmbeddingProviderOption;

  const transcriptionCapField = findField(fields, DALTON_CAP_TRANSCRIPTION_KEY);
  const transcriptionServerEnabled = Boolean(transcriptionCapField?.effective_value);
  const transcriptionEffectiveEnabled = effectiveCapState(
    DALTON_CAP_TRANSCRIPTION_KEY,
    hasCapability('transcription'),
  );
  const transcriptionCapDraftDirty =
    DALTON_CAP_TRANSCRIPTION_KEY in capDrafts &&
    capDrafts[DALTON_CAP_TRANSCRIPTION_KEY] !== transcriptionServerEnabled;

  const whisperApiKeyField = findField(fields, DALTON_WHISPER_API_KEY);
  const whisperModelField = findField(fields, DALTON_WHISPER_MODEL_KEY);
  const whisperResponseFormatField = findField(fields, DALTON_WHISPER_RESPONSE_FORMAT_KEY);
  const whisperAllowNoAuthField = findField(fields, DALTON_WHISPER_ALLOW_NO_AUTH_KEY);
  const hasWhisperFieldsFromServer = Boolean(
    whisperApiKeyField ||
      whisperModelField ||
      whisperResponseFormatField ||
      whisperAllowNoAuthField,
  );
  // Uses backend-computed worker eligibility from GET response (falls back to server Whisper fields).
  const whisperWorkerEligible =
    typeof data.whisper_worker_eligible === 'boolean'
      ? data.whisper_worker_eligible
      : hasWhisperFieldsFromServer;
  const whisperSource = resolveGroupSource(fields, 'whisper_asr');
  const whisperReadonly = whisperSource === 'env';
  const effectiveWhisperAllowNoAuth =
    DALTON_WHISPER_ALLOW_NO_AUTH_KEY in drafts
      ? drafts[DALTON_WHISPER_ALLOW_NO_AUTH_KEY] === 'true'
      : Boolean(whisperAllowNoAuthField?.effective_value);

  const resolveGroupForKey = (name: string): EditableGroup | undefined => {
    const staticGrp = FIELD_TO_GROUP[name];
    if (staticGrp) return staticGrp;
    const matched = findField(fields, name);
    if (matched?.credential_group?.endsWith('_llm')) {
      return matched.credential_group as `${string}_llm`;
    }
    return undefined;
  };

  const resolveFieldsForGroup = (group: EditableGroup): readonly string[] => {
    if (group in GROUP_FIELDS) {
      return GROUP_FIELDS[group as StaticEditableGroup];
    }
    return fields.filter((f) => f.credential_group === group).map((f) => f.name);
  };

  // Profile and brand always come from the single frontend capability source (`useCapabilities()`).
  const profileLabel =
    profile === 'core'
      ? t('settings:dalton.deploymentCredentials.profileCore')
      : brandName;

  const getDraftValue = (name: string): string => drafts[name] ?? '';

  const getTextOrCurrentValue = (
    name: string,
    field: DeploymentSettingField | undefined,
  ): string => {
    if (name in drafts) return drafts[name];
    return field?.value ?? '';
  };

  const setDraft = (name: string, val: string) => {
    const group = resolveGroupForKey(name);
    setDrafts((prev) => ({ ...prev, [name]: val }));
    if (group) {
      setDraftBaseRevisions((prev) =>
        prev[group] === undefined ? { ...prev, [group]: data.revision } : prev,
      );
      invalidateProbeForGroup(group);
    }
  };

  const isGroupDraftStale = (group: EditableGroup): boolean => {
    const baseRev = draftBaseRevisions[group];
    return baseRev !== undefined && baseRev !== data.revision;
  };

  const discardGroupDraft = (group: EditableGroup) => {
    const groupKeys = resolveFieldsForGroup(group);
    setDrafts((prev) => {
      const next = { ...prev };
      for (const key of groupKeys) {
        delete next[key];
      }
      return next;
    });
    setDraftBaseRevisions((prev) => {
      const next = { ...prev };
      delete next[group];
      return next;
    });
    if (group === 'plugin_marketplace') {
      setMarketplaceClearTokenOnRebind(false);
    }
    if (group === 'apns') {
      setApnsPrivateKeyRevealed(false);
    }
    invalidateProbeForGroup(group);
  };

  const rebaselineGroupDraft = (group: EditableGroup) => {
    setDraftBaseRevisions((prev) => ({ ...prev, [group]: data.revision }));
    invalidateProbeForGroup(group);
  };

  const getProbeResult = (target: ProbeTarget) =>
    probeResults[target]?.revision === data.revision &&
    probeResults[target]?.snapshotSeq === snapshotSeq
      ? probeResults[target]?.result
      : undefined;

  const getProbeError = (target: ProbeTarget) =>
    probeErrors[target]?.revision === data.revision &&
    probeErrors[target]?.snapshotSeq === snapshotSeq
      ? probeErrors[target]?.text
      : undefined;

  const collectDirtyCapabilityDrafts = (): Record<string, boolean> => {
    const dirty: Record<string, boolean> = {};
    for (const [capKey, draftVal] of Object.entries(capDrafts)) {
      if (!capKey.startsWith('DALTON_CAP_')) continue;
      const serverVal =
        capKey === DALTON_CAP_CHANNEL_FEISHU_KEY ||
        capKey === DALTON_CAP_CHANNEL_DISCORD_KEY ||
        capKey === DALTON_CAP_CHANNEL_WEIXIN_KEY
          ? resolveChannelSubordinateSavedState(capKey, false)
          : Boolean(findField(fields, capKey)?.effective_value);
      if (draftVal !== serverVal) {
        dirty[capKey] = draftVal;
      }
    }
    return dirty;
  };

  const executeProbe = async (
    target: ProbeTarget,
    probePayload: Record<string, string | null>,
    options: {
      expectedRevision?: number;
      confirmUrlRebind?: boolean;
      capabilityDrafts?: Record<string, boolean>;
    } = {},
  ) => {
    const requestRevision = data.revision;
    const requestSnapshotSeq = snapshotSeqRef.current;
    const runEpoch = (probeEpochRef.current[target] ?? 0) + 1;
    probeEpochRef.current[target] = runEpoch;
    probeAbortRef.current[target]?.abort();
    const controller = new AbortController();
    probeAbortRef.current[target] = controller;

    setProbingTarget(target);
    setProbeResults((prev) => {
      if (!prev[target]) return prev;
      const next = { ...prev };
      delete next[target];
      return next;
    });
    setProbeErrors((prev) => {
      if (!prev[target]) return prev;
      const next = { ...prev };
      delete next[target];
      return next;
    });

    const isCurrentProbe = () =>
      probeEpochRef.current[target] === runEpoch &&
      snapshotSeqRef.current === requestSnapshotSeq;

    const mergedCapDrafts: Record<string, boolean> = {
      ...collectDirtyCapabilityDrafts(),
      ...(options.capabilityDrafts ?? {}),
    };

    try {
      const res = await testDeploymentCredentials(target, probePayload, {
        signal: controller.signal,
        ...(options.expectedRevision !== undefined
          ? { expectedRevision: options.expectedRevision }
          : {}),
        ...(options.confirmUrlRebind ? { confirmUrlRebind: true } : {}),
        ...(Object.keys(mergedCapDrafts).length > 0 ? { capabilityDrafts: mergedCapDrafts } : {}),
      });
      if (!isCurrentProbe()) return;
      setProbeResults((prev) => ({
        ...prev,
        [target]: {
          revision: requestRevision,
          snapshotSeq: requestSnapshotSeq,
          result: res,
        },
      }));
    } catch (err) {
      if (!isCurrentProbe()) return;
      const parsed = parseDeploymentSettingsError(err);
      setProbeErrors((prev) => ({
        ...prev,
        [target]: {
          revision: requestRevision,
          snapshotSeq: requestSnapshotSeq,
          text: formatProbeErrorMessage(parsed, t),
        },
      }));
    } finally {
      if (probeAbortRef.current[target] === controller) {
        delete probeAbortRef.current[target];
      }
      if (probeEpochRef.current[target] === runEpoch) {
        setProbingTarget((cur) => (cur === target ? null : cur));
      }
    }
  };

  // ── Batch 1 handlers ──────────────────────────────────────────────────────
  const googleDraftStale = isGroupDraftStale('google_oauth');
  const feishuAppDraftStale = isGroupDraftStale('feishu_app');
  const feishuEventDraftStale = isGroupDraftStale('feishu_event');

  const handleSaveGoogle = () => {
    setStatusNotice(null);
    const values = buildPairedGroupPayload(
      GOOGLE_ID_KEY,
      GOOGLE_SECRET_KEY,
      googleIdField,
      googleSecretField,
      drafts,
    );
    saveMutation.mutate({
      expected_revision: draftBaseRevisions.google_oauth ?? data.revision,
      values,
    });
  };

  const handleClearGoogle = () => {
    setStatusNotice(null);
    invalidateProbeForGroup('google_oauth');
    saveMutation.mutate({
      expected_revision: draftBaseRevisions.google_oauth ?? data.revision,
      values: { [GOOGLE_ID_KEY]: null, [GOOGLE_SECRET_KEY]: null },
    });
  };

  const handleSaveFeishuApp = () => {
    setStatusNotice(null);
    const values = buildPairedGroupPayload(
      FEISHU_APP_ID_KEY,
      FEISHU_APP_SECRET_KEY,
      feishuIdField,
      feishuSecretField,
      drafts,
    );
    const payload: DeploymentSettingsUpdatePayload = {
      expected_revision: draftBaseRevisions.feishu_app ?? data.revision,
      values,
    };
    const nextAppId =
      typeof values[FEISHU_APP_ID_KEY] === 'string' ? values[FEISHU_APP_ID_KEY] : '';
    const existingSavedAppId = (feishuIdField?.value ?? '').trim();
    const isChangingSavedAppId = Boolean(
      feishuIdField?.configured &&
        feishuIdField.source === 'saved' &&
        nextAppId &&
        (!existingSavedAppId || nextAppId !== existingSavedAppId),
    );
    if (isChangingSavedAppId) {
      setPendingFeishuAppIdChange({ payload });
      return;
    }
    saveMutation.mutate(payload);
  };

  const handleClearFeishuApp = () => {
    setStatusNotice(null);
    invalidateProbeForGroup('feishu_app');
    saveMutation.mutate({
      expected_revision: draftBaseRevisions.feishu_app ?? data.revision,
      values: { [FEISHU_APP_ID_KEY]: null, [FEISHU_APP_SECRET_KEY]: null },
    });
  };

  const handleSaveFeishuEvent = () => {
    setStatusNotice(null);
    const values: Record<string, string | null> = {};
    const encVal = getDraftValue(FEISHU_ENCRYPT_KEY).trim();
    const verifyVal = getDraftValue(FEISHU_VERIFY_TOKEN_KEY).trim();
    if (encVal) values[FEISHU_ENCRYPT_KEY] = encVal;
    if (verifyVal) values[FEISHU_VERIFY_TOKEN_KEY] = verifyVal;
    if (Object.keys(values).length === 0) return;
    saveMutation.mutate({
      expected_revision: draftBaseRevisions.feishu_event ?? data.revision,
      values,
    });
  };

  const handleClearFeishuEvent = () => {
    setStatusNotice(null);
    saveMutation.mutate({
      expected_revision: draftBaseRevisions.feishu_event ?? data.revision,
      values: { [FEISHU_ENCRYPT_KEY]: null, [FEISHU_VERIFY_TOKEN_KEY]: null },
    });
  };

  const handleRunBatch1Probe = async (target: 'google_oauth' | 'feishu_app') => {
    const probePayload =
      target === 'google_oauth'
        ? buildPairedGroupPayload(
            GOOGLE_ID_KEY,
            GOOGLE_SECRET_KEY,
            googleIdField,
            googleSecretField,
            drafts,
          )
        : buildPairedGroupPayload(
            FEISHU_APP_ID_KEY,
            FEISHU_APP_SECRET_KEY,
            feishuIdField,
            feishuSecretField,
            drafts,
          );
    await executeProbe(target, probePayload);
  };

  // ── Batch 2 single-field & probe handlers ─────────────────────────────────
  const handleSaveSingleSecret = (key: string, group: EditableGroup) => {
    setStatusNotice(null);
    const trimmed = getDraftValue(key).trim();
    if (!trimmed) return;
    saveMutation.mutate({
      expected_revision: draftBaseRevisions[group] ?? data.revision,
      values: { [key]: trimmed },
    });
  };

  const handleClearSingleKey = (key: string, group: EditableGroup) => {
    setStatusNotice(null);
    invalidateProbeForGroup(group);
    saveMutation.mutate({
      expected_revision: draftBaseRevisions[group] ?? data.revision,
      values: { [key]: null },
    });
  };

  const handleSaveSingleText = (
    key: string,
    group: EditableGroup,
    field: DeploymentSettingField | undefined,
  ) => {
    setStatusNotice(null);
    const raw = getTextOrCurrentValue(key, field).trim();
    saveMutation.mutate({
      expected_revision: draftBaseRevisions[group] ?? data.revision,
      values: {
        ...enablingParentCapsForField(key),
        [key]: raw || null,
      },
    });
  };

  const handleRunSingleKeyProbe = async (target: ProbeTarget, explicitKeyName?: string) => {
    const keyName =
      explicitKeyName ??
      (target in SINGLE_KEY_PROBE_KEY
        ? SINGLE_KEY_PROBE_KEY[target as StaticProbeTarget]
        : undefined);
    if (!keyName) return;
    const trimmed = getDraftValue(keyName).trim();
    const probePayload: Record<string, string | null> = trimmed ? { [keyName]: trimmed } : {};
    await executeProbe(target, probePayload, { expectedRevision: data.revision });
  };

  // ── Card B: Firecrawl key pool save ───────────────────────────────────────
  const handleSaveFirecrawlPool = (
    items: FirecrawlKeyPoolItem[] | null,
    expectedRevision: number,
  ) => {
    setStatusNotice(null);
    saveMutation.mutate({
      expected_revision: expectedRevision,
      values: {},
      key_pools: { firecrawl_keys: items },
    });
  };

  // ── Card C: Cloud sandbox key save / clear with rotation confirmation ─────
  const handleSaveCloudKey = (provider: CloudSandboxProvider, key: string) => {
    setStatusNotice(null);
    const trimmed = getDraftValue(key).trim();
    if (!trimmed) return;
    const existingCount = data.existing_cloud_computer_counts?.[provider] ?? 0;
    const payload: DeploymentSettingsUpdatePayload = {
      expected_revision: draftBaseRevisions[provider] ?? data.revision,
      values: { [key]: trimmed },
    };
    if (existingCount > 0) {
      setPendingCloudRotation({
        provider,
        count: existingCount,
        payload: { ...payload, confirm_cloud_key_rotation: true },
      });
      return;
    }
    saveMutation.mutate(payload);
  };

  const handleClearCloudKey = (provider: CloudSandboxProvider, key: string) => {
    if (isCloudProviderRequired(provider)) return;
    setStatusNotice(null);
    invalidateProbeForGroup(provider);
    const existingCount = data.existing_cloud_computer_counts?.[provider] ?? 0;
    const payload: DeploymentSettingsUpdatePayload = {
      expected_revision: draftBaseRevisions[provider] ?? data.revision,
      values: { [key]: null },
    };
    if (existingCount > 0) {
      setPendingCloudRotation({
        provider,
        count: existingCount,
        payload: { ...payload, confirm_cloud_key_rotation: true },
      });
      return;
    }
    saveMutation.mutate(payload);
  };

  // ── Card E: Plugin Marketplace URL rebind + token re-entry confirmation ───
  const existingMarketplaceUrl = marketplaceUrlField?.value ?? '';
  const currentMarketplaceUrl = getTextOrCurrentValue(
    PLUGIN_MARKETPLACE_URL_KEY,
    marketplaceUrlField,
  ).trim();
  const marketplaceTokenDraft = getDraftValue(PLUGIN_MARKETPLACE_TOKEN_KEY).trim();
  const marketplaceUrlChangedWithSavedToken = Boolean(
    marketplaceTokenField?.configured &&
      marketplaceTokenField.source === 'saved' &&
      currentMarketplaceUrl &&
      currentMarketplaceUrl !== existingMarketplaceUrl,
  );

  const handleSaveMarketplace = () => {
    setStatusNotice(null);
    const expectedRevision = draftBaseRevisions.plugin_marketplace ?? data.revision;
    if (marketplaceUrlChangedWithSavedToken) {
      if (!marketplaceTokenDraft && !marketplaceClearTokenOnRebind) {
        setStatusNotice({
          tone: 'warning',
          text: t('settings:dalton.deploymentCredentials.errMarketplaceTokenReentry'),
        });
        return;
      }
      const values: Record<string, string | null> = {
        [PLUGIN_MARKETPLACE_URL_KEY]: currentMarketplaceUrl,
        [PLUGIN_MARKETPLACE_TOKEN_KEY]: marketplaceClearTokenOnRebind
          ? null
          : marketplaceTokenDraft,
      };
      setPendingMarketplaceRebind({
        mode: 'save',
        targetUrl: currentMarketplaceUrl,
        clearingToken: marketplaceClearTokenOnRebind,
        payload: {
          expected_revision: expectedRevision,
          values,
          confirm_url_rebind: true,
        },
        expectedRevision,
      });
      return;
    }

    const values: Record<string, string | null> = {};
    if (PLUGIN_MARKETPLACE_URL_KEY in drafts || !marketplaceUrlField?.configured) {
      values[PLUGIN_MARKETPLACE_URL_KEY] = currentMarketplaceUrl || null;
    }
    if (marketplaceTokenDraft) {
      values[PLUGIN_MARKETPLACE_TOKEN_KEY] = marketplaceTokenDraft;
    }
    if (Object.keys(values).length === 0) return;
    saveMutation.mutate({
      expected_revision: expectedRevision,
      values,
    });
  };

  const handleClearMarketplace = () => {
    setStatusNotice(null);
    invalidateProbeForGroup('plugin_marketplace');
    setMarketplaceClearTokenOnRebind(false);
    saveMutation.mutate({
      expected_revision: draftBaseRevisions.plugin_marketplace ?? data.revision,
      values: {
        [PLUGIN_MARKETPLACE_URL_KEY]: null,
        [PLUGIN_MARKETPLACE_TOKEN_KEY]: null,
      },
    });
  };

  const handleProbeMarketplace = async () => {
    if (marketplaceUrlChangedWithSavedToken) {
      if (!marketplaceTokenDraft && !marketplaceClearTokenOnRebind) {
        setProbeErrors((prev) => ({
          ...prev,
          plugin_marketplace: {
            revision: data.revision,
            snapshotSeq,
            text: t('settings:dalton.deploymentCredentials.errMarketplaceTokenReentry'),
          },
        }));
        return;
      }
      setPendingMarketplaceRebind({
        mode: 'probe',
        targetUrl: currentMarketplaceUrl,
        clearingToken: marketplaceClearTokenOnRebind,
        probeValues: {
          [PLUGIN_MARKETPLACE_URL_KEY]: currentMarketplaceUrl,
          [PLUGIN_MARKETPLACE_TOKEN_KEY]: marketplaceClearTokenOnRebind
            ? null
            : marketplaceTokenDraft,
        },
        expectedRevision: data.revision,
      });
      return;
    }

    const probeValues: Record<string, string | null> = {};
    if (PLUGIN_MARKETPLACE_URL_KEY in drafts) {
      probeValues[PLUGIN_MARKETPLACE_URL_KEY] = currentMarketplaceUrl || null;
    }
    if (marketplaceTokenDraft) {
      probeValues[PLUGIN_MARKETPLACE_TOKEN_KEY] = marketplaceTokenDraft;
    }
    await executeProbe('plugin_marketplace', probeValues, {
      expectedRevision: data.revision,
    });
  };

  // ── Card E: APNs 4-key group save / clear ─────────────────────────────────
  const handleSaveApns = () => {
    setStatusNotice(null);
    const values: Record<string, string | null> = {};
    const keyId = getTextOrCurrentValue(APNS_KEY_ID_KEY, apnsKeyIdField).trim();
    const teamId = getTextOrCurrentValue(APNS_TEAM_ID_KEY, apnsTeamIdField).trim();
    const privateKey = getDraftValue(APNS_PRIVATE_KEY_KEY).trim();
    const bundleIds = getTextOrCurrentValue(APNS_BUNDLE_IDS_KEY, apnsBundleIdsField).trim();

    if (keyId) values[APNS_KEY_ID_KEY] = keyId;
    else if (!apnsKeyIdField?.configured) values[APNS_KEY_ID_KEY] = null;

    if (teamId) values[APNS_TEAM_ID_KEY] = teamId;
    else if (!apnsTeamIdField?.configured) values[APNS_TEAM_ID_KEY] = null;

    if (privateKey) values[APNS_PRIVATE_KEY_KEY] = privateKey;

    if (bundleIds) values[APNS_BUNDLE_IDS_KEY] = bundleIds;
    else if (!apnsBundleIdsField?.configured) values[APNS_BUNDLE_IDS_KEY] = null;

    saveMutation.mutate({
      expected_revision: draftBaseRevisions.apns ?? data.revision,
      values,
    });
  };

  const handleClearApns = () => {
    setStatusNotice(null);
    saveMutation.mutate({
      expected_revision: draftBaseRevisions.apns ?? data.revision,
      values: {
        [APNS_KEY_ID_KEY]: null,
        [APNS_TEAM_ID_KEY]: null,
        [APNS_PRIVATE_KEY_KEY]: null,
        [APNS_BUNDLE_IDS_KEY]: null,
      },
    });
  };

  // ── Card F: Discord Bot credential group handlers ─────────────────────────
  const handleSaveDiscordBot = () => {
    setStatusNotice(null);
    const values: Record<string, string | null> = {};
    if (channelGatewayCapDraftDirty && channelGatewayReady) {
      values[DALTON_CAP_CHANNEL_GATEWAY_KEY] = 'true';
    }
    if (channelDiscordDraftEnabled) {
      values[DALTON_CAP_CHANNEL_DISCORD_KEY] = 'true';
    }
    const tokenDraft = getDraftValue(DALTON_DISCORD_BOT_TOKEN_KEY).trim();
    const appIdTouched = DALTON_DISCORD_APPLICATION_ID_KEY in drafts;
    const appIdDraft = getDraftValue(DALTON_DISCORD_APPLICATION_ID_KEY).trim();
    if (tokenDraft) {
      values[DALTON_DISCORD_BOT_TOKEN_KEY] = tokenDraft;
    }
    if (appIdTouched) {
      values[DALTON_DISCORD_APPLICATION_ID_KEY] = appIdDraft || null;
    }
    if (Object.keys(values).length === 0) return;
    saveMutation.mutate({
      expected_revision: draftBaseRevisions.discord_bot ?? data.revision,
      values,
    });
  };

  const handleClearDiscordBot = () => {
    setStatusNotice(null);
    invalidateProbeForGroup('discord_bot');
    saveMutation.mutate({
      expected_revision: draftBaseRevisions.discord_bot ?? data.revision,
      values: {
        [DALTON_DISCORD_BOT_TOKEN_KEY]: null,
        [DALTON_DISCORD_APPLICATION_ID_KEY]: null,
      },
    });
  };

  const handleProbeDiscordBot = async () => {
    const tokenDraft = getDraftValue(DALTON_DISCORD_BOT_TOKEN_KEY).trim();
    const appIdTouched = DALTON_DISCORD_APPLICATION_ID_KEY in drafts;
    const appIdDraft = getDraftValue(DALTON_DISCORD_APPLICATION_ID_KEY).trim();
    const probePayload: Record<string, string | null> = {};
    if (tokenDraft) {
      probePayload[DALTON_DISCORD_BOT_TOKEN_KEY] = tokenDraft;
    }
    if (appIdTouched) {
      probePayload[DALTON_DISCORD_APPLICATION_ID_KEY] = appIdDraft || null;
    }
    await executeProbe('discord_bot', probePayload, { expectedRevision: data.revision });
  };

  // ── Card G: Embedding & Whisper ASR handlers (Batch 4) ───────────────────
  const setCapDraftToggle = (capKey: string, nextChecked: boolean, serverChecked: boolean) => {
    setStatusNotice(null);
    setCapDrafts((prev) => {
      if (nextChecked === serverChecked) {
        if (!(capKey in prev)) return prev;
        const next = { ...prev };
        delete next[capKey];
        return next;
      }
      return { ...prev, [capKey]: nextChecked };
    });
  };

  const handleSaveCapDraft = (capKey: string) => {
    if (!(capKey in capDrafts)) return;
    if (
      capKey === DALTON_CAP_COLLEAGUE_SHARING_KEY &&
      !capDrafts[capKey] &&
      colleagueDispatchServerEnabled &&
      colleagueDispatchEnvLocked
    ) {
      return;
    }
    setStatusNotice(null);
    const values: Record<string, string> = {
      [capKey]: capDrafts[capKey] ? 'true' : 'false',
    };
    if (
      capKey === DALTON_CAP_COLLEAGUE_SHARING_KEY &&
      !capDrafts[capKey] &&
      colleagueDispatchServerEnabled
    ) {
      values[DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY] = 'false';
    }
    saveMutation.mutate({
      expected_revision: data.revision,
      values,
    });
  };

  const handleCancelCapDraft = (capKey: string) => {
    setCapDrafts((prev) => {
      if (!(capKey in prev)) return prev;
      const next = { ...prev };
      delete next[capKey];
      return next;
    });
  };

  const buildEmbeddingPayload = (includeCapDraft: boolean): Record<string, string | null> => {
    const values: Record<string, string | null> = {};
    if (includeCapDraft && archiveCapDraftDirty && capDrafts[DALTON_CAP_CONVERSATION_ARCHIVE_KEY]) {
      values[DALTON_CAP_CONVERSATION_ARCHIVE_KEY] = 'true';
    }
    for (const key of EMBEDDING_FIELD_KEYS) {
      if (!(key in drafts)) continue;
      const trimmed = drafts[key].trim();
      if (key === DALTON_EMBEDDING_API_KEY) {
        if (trimmed) values[key] = trimmed;
      } else {
        values[key] = trimmed || null;
      }
    }
    return values;
  };

  const handleSaveEmbedding = () => {
    setStatusNotice(null);
    const values = buildEmbeddingPayload(true);
    if (Object.keys(values).length === 0) return;
    saveMutation.mutate({
      expected_revision: draftBaseRevisions.embedding ?? data.revision,
      values,
    });
  };

  const handleClearEmbedding = () => {
    setStatusNotice(null);
    invalidateProbeForGroup('embedding');
    const values: Record<string, string | null> = {};
    for (const key of EMBEDDING_FIELD_KEYS) {
      values[key] = null;
    }
    saveMutation.mutate({
      expected_revision: draftBaseRevisions.embedding ?? data.revision,
      values,
    });
  };

  const handleProbeEmbedding = async () => {
    const probePayload = buildEmbeddingPayload(false);
    await executeProbe('embedding', probePayload, { expectedRevision: data.revision });
  };

  const buildWhisperPayload = (includeCapDraft: boolean): Record<string, string | null> => {
    const values: Record<string, string | null> = {};
    if (includeCapDraft && transcriptionCapDraftDirty && capDrafts[DALTON_CAP_TRANSCRIPTION_KEY]) {
      values[DALTON_CAP_TRANSCRIPTION_KEY] = 'true';
    }
    for (const key of WHISPER_FIELD_KEYS) {
      if (!(key in drafts)) continue;
      const trimmed = drafts[key].trim();
      if (key === DALTON_WHISPER_API_KEY) {
        if (trimmed) values[key] = trimmed;
      } else if (key === DALTON_WHISPER_ALLOW_NO_AUTH_KEY) {
        values[key] = trimmed === 'true' ? 'true' : 'false';
      } else {
        values[key] = trimmed || null;
      }
    }
    return values;
  };

  const handleSaveWhisper = () => {
    setStatusNotice(null);
    const values = buildWhisperPayload(true);
    if (Object.keys(values).length === 0) return;
    saveMutation.mutate({
      expected_revision: draftBaseRevisions.whisper_asr ?? data.revision,
      values,
    });
  };

  const handleClearWhisper = () => {
    setStatusNotice(null);
    invalidateProbeForGroup('whisper_asr');
    const values: Record<string, string | null> = {};
    for (const key of WHISPER_FIELD_KEYS) {
      values[key] = null;
    }
    saveMutation.mutate({
      expected_revision: draftBaseRevisions.whisper_asr ?? data.revision,
      values,
    });
  };

  const handleProbeWhisper = async () => {
    const probePayload = buildWhisperPayload(false);
    await executeProbe('whisper_asr', probePayload, { expectedRevision: data.revision });
  };

  const handleSaveChannelCapDrafts = () => {
    setStatusNotice(null);
    const values: Record<string, string | null> = {};
    if (channelGatewayCapDraftDirty) {
      values[DALTON_CAP_CHANNEL_GATEWAY_KEY] = channelGatewayReady ? 'true' : 'false';
    }
    if (channelGatewayReady) {
      if (channelFeishuCapDraftDirty) {
        values[DALTON_CAP_CHANNEL_FEISHU_KEY] = capDrafts[DALTON_CAP_CHANNEL_FEISHU_KEY]
          ? 'true'
          : 'false';
      }
      if (channelDiscordCapDraftDirty) {
        values[DALTON_CAP_CHANNEL_DISCORD_KEY] = capDrafts[DALTON_CAP_CHANNEL_DISCORD_KEY]
          ? 'true'
          : 'false';
      }
      if (channelWeixinCapDraftDirty) {
        values[DALTON_CAP_CHANNEL_WEIXIN_KEY] = capDrafts[DALTON_CAP_CHANNEL_WEIXIN_KEY]
          ? 'true'
          : 'false';
      }
    }
    if (Object.keys(values).length === 0) return;
    saveMutation.mutate({
      expected_revision: data.revision,
      values,
    });
  };

  const handleCancelChannelCapDrafts = () => {
    setCapDrafts((prev) => {
      const next = { ...prev };
      let changed = false;
      for (const k of CHANNEL_CAPABILITY_TOGGLE_KEYS) {
        if (k in next) {
          delete next[k];
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  };

  // Helper returning any enabling parent capability drafts needed to commit a subordinate key atomically.
  const enablingParentCapsForField = (key: string): Record<string, string> => {
    const extra: Record<string, string> = {};
    if (key === DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY) {
      if (colleagueSharingCapDraftDirty && colleagueSharingReady) {
        extra[DALTON_CAP_COLLEAGUE_SHARING_KEY] = 'true';
      }
      return extra;
    }
    const isChannelKey =
      key === DALTON_NOTIFY_VIA_GATEWAY_KEY ||
      key === FEISHU_SEND_CARD_TIMEOUT_S_KEY ||
      key === DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY ||
      key === WEB_BASE_URL_KEY ||
      CHANNEL_GATEWAY_ADAPTER_TOGGLE_KEYS.includes(
        key as (typeof CHANNEL_GATEWAY_ADAPTER_TOGGLE_KEYS)[number],
      ) ||
      CHANNEL_STATUS_FEEDBACK_TOGGLE_KEYS.includes(
        key as (typeof CHANNEL_STATUS_FEEDBACK_TOGGLE_KEYS)[number],
      );
    if (!isChannelKey) return extra;
    if (channelGatewayCapDraftDirty && channelGatewayReady) {
      extra[DALTON_CAP_CHANNEL_GATEWAY_KEY] = 'true';
    }
    if (
      (key === FEISHU_SEND_CARD_TIMEOUT_S_KEY ||
        key === DALTON_FEISHU_ENABLED_KEY ||
        key === DALTON_FEISHU_STATUS_FEEDBACK_ENABLED_KEY) &&
      channelFeishuCapDraftDirty &&
      channelFeishuEffectiveEnabled
    ) {
      extra[DALTON_CAP_CHANNEL_FEISHU_KEY] = 'true';
    }
    if (
      (key === DALTON_DISCORD_ENABLED_KEY || key === DALTON_DISCORD_STATUS_FEEDBACK_ENABLED_KEY) &&
      channelDiscordCapDraftDirty &&
      channelDiscordEffectiveEnabled
    ) {
      extra[DALTON_CAP_CHANNEL_DISCORD_KEY] = 'true';
    }
    if (
      (key === DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY ||
        key === DALTON_WEIXIN_ENABLED_KEY ||
        key === DALTON_WEIXIN_STATUS_FEEDBACK_ENABLED_KEY) &&
      channelWeixinCapDraftDirty &&
      channelWeixinEffectiveEnabled
    ) {
      extra[DALTON_CAP_CHANNEL_WEIXIN_KEY] = 'true';
    }
    return extra;
  };

  // ── Boolean toggle handlers ───────────────────────────────────────────────
  const handleToggleBoolean = (field: DeploymentSettingField, nextChecked: boolean) => {
    setStatusNotice(null);
    const encoded =
      field.input_kind === 'boolean_one'
        ? nextChecked
          ? '1'
          : null
        : nextChecked
          ? 'true'
          : 'false';
    saveMutation.mutate({
      expected_revision: data.revision,
      values: {
        ...enablingParentCapsForField(field.name),
        [field.name]: encoded,
      },
    });
  };

  const handleResetBoolean = (field: DeploymentSettingField) => {
    setStatusNotice(null);
    saveMutation.mutate({
      expected_revision: data.revision,
      values: { [field.name]: null },
    });
  };

  const isZh = i18n.language.startsWith('zh');
  const googleProbing = probingTarget === 'google_oauth';
  const feishuAppProbing = probingTarget === 'feishu_app';
  const discordBotProbing = probingTarget === 'discord_bot';

  const googleProbe = getProbeResult('google_oauth');
  const googleProbeError = getProbeError('google_oauth');
  const feishuProbe = getProbeResult('feishu_app');
  const feishuProbeError = getProbeError('feishu_app');
  const fmpProbe = getProbeResult('fmp');
  const fmpProbeError = getProbeError('fmp');
  const marketplaceProbe = getProbeResult('plugin_marketplace');
  const marketplaceProbeError = getProbeError('plugin_marketplace');
  const discordBotProbe = getProbeResult('discord_bot');
  const discordBotProbeError = getProbeError('discord_bot');

  const serverPendingApply =
    Boolean(data.pending_apply) ||
    (typeof data.applied_revision === 'number' && data.applied_revision < data.revision);
  const localPendingApply =
    pendingApplyTarget !== null &&
    (hasRefreshError ||
      snapshotSeq <= pendingApplyTarget.savedAtSeq ||
      typeof data.applied_revision !== 'number' ||
      data.applied_revision < pendingApplyTarget.revision ||
      data.pending_apply !== false);
  const showPendingApplyBanner = serverPendingApply || localPendingApply;
  const pendingBannerRevision = Math.max(pendingApplyTarget?.revision ?? 0, data.revision);

  const renderStaleDraftBanner = (group: EditableGroup) => {
    const baseRev = draftBaseRevisions[group];
    if (baseRev === undefined || baseRev === data.revision) return null;
    return (
      <DaltonInlineNotice tone="warning" testId={`${group}-stale-draft-notice`}>
        <div className="space-y-2">
          <div>
            {t('settings:dalton.deploymentCredentials.staleDraftNotice', {
              current: data.revision,
              base: baseRev,
            })}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-7 text-xs"
              data-testid={`${group}-discard-draft-btn`}
              onClick={() => discardGroupDraft(group)}
            >
              {t('settings:dalton.deploymentCredentials.discardDraft')}
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-7 text-xs"
              data-testid={`${group}-rebase-draft-btn`}
              onClick={() => rebaselineGroupDraft(group)}
            >
              {t('settings:dalton.deploymentCredentials.confirmDraftRebase', {
                revision: data.revision,
              })}
            </Button>
          </div>
        </div>
      </DaltonInlineNotice>
    );
  };

  const generalPolicyTextHint = (key: string): string | null => {
    switch (key) {
      case BRAND_NAME_KEY:
        return t('settings:dalton.deploymentCredentials.brandNameHint');
      case DALTON_TIMEZONE_KEY:
        return t('settings:dalton.deploymentCredentials.timezoneHint');
      case DALTON_INVITE_EMAIL_DOMAIN_KEY:
        return t('settings:dalton.deploymentCredentials.inviteEmailDomainHint');
      case DALTON_DISABLED_PROVIDERS_KEY:
        return t('settings:dalton.deploymentCredentials.disabledProvidersHint');
      case DALTON_ASSIST_FALLBACK_MODEL_KEY:
        return t('settings:dalton.deploymentCredentials.assistFallbackHint');
      default:
        return null;
    }
  };

  const generalPolicyPlaceholder = (key: string): string => {
    switch (key) {
      case BRAND_NAME_KEY:
        return profile === 'core' ? 'Dalton' : brandName;
      case DALTON_TIMEZONE_KEY:
        return profile === 'core' ? 'UTC' : 'Asia/Shanghai';
      case DALTON_INVITE_EMAIL_DOMAIN_KEY:
        return 'team.dalton.local';
      case DALTON_DISABLED_PROVIDERS_KEY:
        return 'provider-a,provider-b';
      case DALTON_ASSIST_FALLBACK_MODEL_KEY:
        return 'model-a,model-b';
      default:
        return '';
    }
  };

  return (
    <div
      id="dalton-deployment-credentials"
      className="space-y-6"
      data-testid="deployment-credentials-panel"
    >
      {/* Top status bar: deployment profile, encryption readiness, revision */}
      <DaltonSettingsCard
        title={t('settings:dalton.deploymentCredentials.statusTitle')}
        description={t('settings:dalton.deploymentCredentials.statusDesc')}
        action={
          <div className="flex items-center gap-2">
            <a
              href={ADMIN_INTEGRATIONS_HELP_URL}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1 text-xs text-[var(--color-accent-primary)] hover:underline"
            >
              <span>{t('settings:dalton.deploymentCredentials.helpGuideShort')}</span>
              <ExternalLink className="h-3.5 w-3.5" />
            </a>
            <DaltonRefreshButton
              onClick={() => {
                setStatusNotice(null);
                invalidateAllProbes();
                void settingsQuery.refetch();
              }}
              busy={settingsQuery.isFetching}
              testId="deployment-credentials-refresh"
            />
          </div>
        }
      >
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <DaltonStatusBadge
            tone="neutral"
            label={`${t('settings:dalton.deploymentCredentials.profileLabel')}：${profileLabel}`}
            testId="deployment-credentials-profile-badge"
          />
          <DaltonStatusBadge
            tone={data.encryption_configured ? 'success' : 'danger'}
            dot
            label={
              data.encryption_configured
                ? t('settings:dalton.deploymentCredentials.encryptionReady')
                : t('settings:dalton.deploymentCredentials.encryptionMissing')
            }
            testId="deployment-credentials-encryption-badge"
          />
          <DaltonStatusBadge
            tone="neutral"
            label={`v${data.revision}`}
            testId="deployment-credentials-revision-badge"
          />
          {showPendingApplyBanner && (
            <DaltonStatusBadge
              tone="warning"
              dot
              label={t('settings:dalton.deploymentCredentials.pendingApplyBadge')}
              testId="deployment-credentials-pending-apply-badge"
            />
          )}
        </div>
        {showPendingApplyBanner && (
          <div className="mt-3">
            <DaltonInlineNotice
              tone="warning"
              testId="deployment-credentials-pending-apply-banner"
            >
              {t('settings:dalton.deploymentCredentials.pendingApplyBanner', {
                revision: pendingBannerRevision,
              })}
            </DaltonInlineNotice>
          </div>
        )}
        {showGatewayRestartHint && (
          <div className="mt-3">
            <DaltonInlineNotice
              tone="warning"
              testId="deployment-credentials-gateway-restart-banner"
              action={
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="h-7 text-xs"
                  onClick={() => setShowGatewayRestartHint(false)}
                  data-testid="dismiss-gateway-restart-banner-btn"
                >
                  {t('settings:dalton.deploymentCredentials.dismiss')}
                </Button>
              }
            >
              <div className="space-y-1.5">
                <div className="font-medium">
                  {t('settings:dalton.deploymentCredentials.gatewayRestartBannerTitle')}
                </div>
                <p>{t('settings:dalton.deploymentCredentials.gatewayRestartBannerDesc')}</p>
                <pre
                  className="overflow-x-auto rounded border border-[var(--color-border-muted)] bg-[var(--color-bg-elevated)] px-2.5 py-1.5 font-mono text-xs text-[var(--color-text-primary)] select-all"
                  data-testid="gateway-restart-command"
                >
                  {GATEWAY_RESTART_COMMAND}
                </pre>
                <p className="text-[11px] text-[var(--color-text-tertiary)]">
                  {t('settings:dalton.deploymentCredentials.gatewayRestartBannerDeploymentNote')}
                </p>
              </div>
            </DaltonInlineNotice>
          </div>
        )}
        {showTranscriptionRestartHint && (
          <div className="mt-3">
            <DaltonInlineNotice
              tone="warning"
              testId="deployment-credentials-transcription-restart-banner"
              action={
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="h-7 text-xs"
                  onClick={() => setShowTranscriptionRestartHint(false)}
                  data-testid="dismiss-transcription-restart-banner-btn"
                >
                  {t('settings:dalton.deploymentCredentials.dismiss')}
                </Button>
              }
            >
              <div className="space-y-1.5">
                <div className="font-medium">
                  {t('settings:dalton.deploymentCredentials.transcriptionRestartBannerTitle')}
                </div>
                <p>{t('settings:dalton.deploymentCredentials.transcriptionRestartBannerDesc')}</p>
                <pre
                  className="overflow-x-auto rounded border border-[var(--color-border-muted)] bg-[var(--color-bg-elevated)] px-2.5 py-1.5 font-mono text-xs text-[var(--color-text-primary)] select-all"
                  data-testid="transcription-restart-command"
                >
                  {TRANSCRIPTION_RESTART_COMMAND}
                </pre>
                <p className="text-[11px] text-[var(--color-text-tertiary)]">
                  {t('settings:dalton.deploymentCredentials.transcriptionRestartBannerNote')}
                </p>
              </div>
            </DaltonInlineNotice>
          </div>
        )}
        {hasRefreshError && (
          <div className="mt-3">
            <DaltonInlineNotice
              tone="error"
              testId="deployment-credentials-refresh-error"
            >
              {t('settings:dalton.deploymentCredentials.loadError')}
            </DaltonInlineNotice>
          </div>
        )}
        {statusNotice && (
          <div className="mt-3">
            <DaltonInlineNotice
              tone={statusNotice.tone}
              testId="deployment-credentials-notice"
              action={
                statusNotice.showRefresh ? (
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    className="h-7 text-xs"
                    onClick={() => {
                      setStatusNotice(null);
                      invalidateAllProbes();
                      void settingsQuery.refetch();
                    }}
                  >
                    {t('settings:dalton.deploymentCredentials.reloadLatest')}
                  </Button>
                ) : undefined
              }
            >
              {statusNotice.text}
            </DaltonInlineNotice>
          </div>
        )}
      </DaltonSettingsCard>

      {/* Batch 1 · Group 1: Google OAuth 2.0 client credentials */}
      {hasGoogleOAuthSection && (
      <DaltonSettingsCard
        id="deployment-credentials-google"
        testId="google-oauth-card"
        title={t('settings:dalton.deploymentCredentials.googleTitle')}
        description={t('settings:dalton.deploymentCredentials.googleDesc')}
        action={
          <div className="flex flex-wrap items-center gap-1.5">
            {connectorBooleanFields.length === 0 && (
              <DaltonStatusBadge
                tone="neutral"
                label={t('settings:dalton.deploymentCredentials.personalConnectorComingSoonBadge')}
                testId="google-connector-availability-badge"
              />
            )}
            <DaltonStatusBadge
              tone={SOURCE_TONE[googleSource]}
              dot
              label={sourceBadgeLabel(googleSource, t)}
              testId="google-oauth-source-badge"
            />
          </div>
        }
      >
        <div className="space-y-4">
          {googleSource === 'env' && <EnvLockedHint testId="google-oauth-env-locked-notice" />}

          {!data.google_redirect_uri_eligible && (
            <DaltonInlineNotice tone="warning" testId="google-redirect-uri-ineligible-banner">
              <div className="space-y-1">
                <div className="font-medium">
                  {t('settings:dalton.deploymentCredentials.googleIneligibleTitle')}
                </div>
                <div>{redirectReasonMessage(data.google_redirect_uri_reason, t)}</div>
              </div>
            </DaltonInlineNotice>
          )}

          {connectorBooleanFields.length === 0 && (
            <p
              className="text-xs text-[var(--color-text-tertiary)]"
              data-testid="google-callback-availability-hint"
            >
              {t('settings:dalton.deploymentCredentials.googleCallbackComingSoonHint')}
            </p>
          )}

          <CopyableUrlRow
            label={t('settings:dalton.deploymentCredentials.googleCallbackLabel')}
            url={data.redirect_uris.google}
            testId="google-redirect-uri"
          />

          {renderStaleDraftBanner('google_oauth')}

          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-1">
              <div className="flex flex-wrap items-center justify-between gap-1.5">
                <label
                  htmlFor={`${baseId}-google-id`}
                  className="text-xs font-medium text-[var(--color-text-secondary)]"
                >
                  {isZh
                    ? (googleIdField?.label_zh ?? 'Google OAuth 客户端 ID')
                    : (googleIdField?.label_en ?? 'Google OAuth Client ID')}
                </label>
                <FieldStatusBadge
                  field={googleIdField}
                  testId={`field-status-${GOOGLE_ID_KEY}`}
                />
              </div>
              <Input
                id={`${baseId}-google-id`}
                type="text"
                value={getDraftValue(GOOGLE_ID_KEY)}
                disabled={googleReadonly || googleProbing || saveMutation.isPending}
                onChange={(e) => setDraft(GOOGLE_ID_KEY, e.target.value)}
                placeholder={resolveFieldPlaceholder(googleIdField, {
                  readonly: googleReadonly,
                  secret: false,
                  emptyPlaceholder: '1234567890-xxxx.apps.googleusercontent.com',
                  t,
                })}
                autoComplete="off"
                data-testid="input-google-client-id"
              />
            </div>
            <div className="space-y-1">
              <div className="flex flex-wrap items-center justify-between gap-1.5">
                <label
                  htmlFor={`${baseId}-google-secret`}
                  className="text-xs font-medium text-[var(--color-text-secondary)]"
                >
                  {isZh
                    ? (googleSecretField?.label_zh ?? 'Google OAuth 客户端密钥')
                    : (googleSecretField?.label_en ?? 'Google OAuth Client Secret')}
                </label>
                <FieldStatusBadge
                  field={googleSecretField}
                  testId={`field-status-${GOOGLE_SECRET_KEY}`}
                />
              </div>
              <Input
                id={`${baseId}-google-secret`}
                type="password"
                value={getDraftValue(GOOGLE_SECRET_KEY)}
                disabled={googleReadonly || googleProbing || saveMutation.isPending}
                onChange={(e) => setDraft(GOOGLE_SECRET_KEY, e.target.value)}
                placeholder={resolveFieldPlaceholder(googleSecretField, {
                  readonly: googleReadonly,
                  secret: true,
                  emptyPlaceholder: t('settings:dalton.deploymentCredentials.secretEmptyPlaceholder'),
                  t,
                })}
                autoComplete="new-password"
                data-testid="input-google-client-secret"
              />
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <Button
              type="button"
              size="sm"
              disabled={googleReadonly || googleDraftStale || googleProbing || saveMutation.isPending}
              onClick={handleSaveGoogle}
              data-testid="save-google-oauth-btn"
            >
              {t('settings:dalton.deploymentCredentials.saveGroup')}
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={probingTarget !== null || saveMutation.isPending}
              onClick={() => {
                void handleRunBatch1Probe('google_oauth');
              }}
              data-testid="test-google-oauth-btn"
              className="gap-1.5"
            >
              {probingTarget === 'google_oauth' ? (
                <Loader size={12} label={t('settings:dalton.deploymentCredentials.testing')} />
              ) : (
                <FlaskConical className="h-3.5 w-3.5" />
              )}
              <span>{t('settings:dalton.deploymentCredentials.testConnectivity')}</span>
            </Button>
            {googleSource === 'saved' && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                disabled={googleDraftStale || googleProbing || saveMutation.isPending}
                onClick={handleClearGoogle}
                data-testid="clear-google-oauth-btn"
              >
                {t('settings:dalton.deploymentCredentials.clearGroup')}
              </Button>
            )}
          </div>

          {googleProbe && (
            <DaltonInlineNotice
              tone={formatProbeMessage(googleProbe, t).tone}
              testId="google-oauth-probe-result"
            >
              {formatProbeMessage(googleProbe, t).text}
            </DaltonInlineNotice>
          )}
          {googleProbeError && (
            <DaltonInlineNotice tone="error" testId="google-oauth-probe-error">
              {googleProbeError}
            </DaltonInlineNotice>
          )}
        </div>
      </DaltonSettingsCard>
      )}

      {/* Batch 1 · Group 2: Feishu Open Platform App & Event Verification Credentials */}
      {hasFeishuSection && (
      <DaltonSettingsCard
        id="deployment-credentials-feishu"
        testId="feishu-credentials-card"
        title={t('settings:dalton.deploymentCredentials.feishuTitle')}
        description={t('settings:dalton.deploymentCredentials.feishuDesc')}
        action={
          <div className="flex flex-wrap items-center gap-1.5">
            {connectorBooleanFields.length === 0 && (
              <DaltonStatusBadge
                tone="neutral"
                label={t('settings:dalton.deploymentCredentials.personalConnectorComingSoonBadge')}
                testId="feishu-connector-availability-badge"
              />
            )}
            <DaltonStatusBadge
              tone={SOURCE_TONE[feishuAppSource]}
              dot
              label={sourceBadgeLabel(feishuAppSource, t)}
              testId="feishu-app-source-badge"
            />
          </div>
        }
      >
        <div className="space-y-5">
          {feishuAppSource === 'env' && <EnvLockedHint testId="feishu-app-env-locked-notice" />}

          <div className="space-y-3">
            {connectorBooleanFields.length === 0 && (
              <p
                className="text-xs text-[var(--color-text-tertiary)]"
                data-testid="feishu-callback-availability-hint"
              >
                {t('settings:dalton.deploymentCredentials.feishuCallbackComingSoonHint')}
              </p>
            )}
            <CopyableUrlRow
              label={t('settings:dalton.deploymentCredentials.feishuCallbackLabel')}
              url={data.redirect_uris.feishu}
              testId="feishu-redirect-uri"
            />
            <CopyableUrlRow
              label={t('settings:dalton.deploymentCredentials.feishuEventsLabel')}
              url={data.feishu_events_url}
              testId="feishu-events-url"
            />
          </div>

          <div className="space-y-3">
            <div className="text-xs font-medium text-[var(--color-text-primary)]">
              {t('settings:dalton.deploymentCredentials.feishuAppGroupTitle')}
            </div>

            {renderStaleDraftBanner('feishu_app')}

            <div className="grid gap-3 sm:grid-cols-2">
              <div className="space-y-1">
                <div className="flex flex-wrap items-center justify-between gap-1.5">
                  <label
                    htmlFor={`${baseId}-feishu-id`}
                    className="text-xs font-medium text-[var(--color-text-secondary)]"
                  >
                    {isZh
                      ? (feishuIdField?.label_zh ?? '飞书应用 App ID')
                      : (feishuIdField?.label_en ?? 'Feishu App ID')}
                  </label>
                  <FieldStatusBadge
                    field={feishuIdField}
                    testId={`field-status-${FEISHU_APP_ID_KEY}`}
                  />
                </div>
                <Input
                  id={`${baseId}-feishu-id`}
                  type="text"
                  value={getDraftValue(FEISHU_APP_ID_KEY)}
                  disabled={feishuAppReadonly || feishuAppProbing || saveMutation.isPending}
                  onChange={(e) => setDraft(FEISHU_APP_ID_KEY, e.target.value)}
                  placeholder={resolveFieldPlaceholder(feishuIdField, {
                    readonly: feishuAppReadonly,
                    secret: false,
                    emptyPlaceholder: 'cli_xxxxxxxxxxxxxxxx',
                    t,
                  })}
                  autoComplete="off"
                  data-testid="input-feishu-app-id"
                />
              </div>
              <div className="space-y-1">
                <div className="flex flex-wrap items-center justify-between gap-1.5">
                  <label
                    htmlFor={`${baseId}-feishu-secret`}
                    className="text-xs font-medium text-[var(--color-text-secondary)]"
                  >
                    {isZh
                      ? (feishuSecretField?.label_zh ?? '飞书应用 App Secret')
                      : (feishuSecretField?.label_en ?? 'Feishu App Secret')}
                  </label>
                  <FieldStatusBadge
                    field={feishuSecretField}
                    testId={`field-status-${FEISHU_APP_SECRET_KEY}`}
                  />
                </div>
                <Input
                  id={`${baseId}-feishu-secret`}
                  type="password"
                  value={getDraftValue(FEISHU_APP_SECRET_KEY)}
                  disabled={feishuAppReadonly || feishuAppProbing || saveMutation.isPending}
                  onChange={(e) => setDraft(FEISHU_APP_SECRET_KEY, e.target.value)}
                  placeholder={resolveFieldPlaceholder(feishuSecretField, {
                    readonly: feishuAppReadonly,
                    secret: true,
                    emptyPlaceholder: t('settings:dalton.deploymentCredentials.secretEmptyPlaceholder'),
                    t,
                  })}
                  autoComplete="new-password"
                  data-testid="input-feishu-app-secret"
                />
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <Button
                type="button"
                size="sm"
                disabled={
                  feishuAppReadonly ||
                  feishuAppDraftStale ||
                  feishuAppProbing ||
                  saveMutation.isPending
                }
                onClick={handleSaveFeishuApp}
                data-testid="save-feishu-app-btn"
              >
                {t('settings:dalton.deploymentCredentials.saveGroup')}
              </Button>
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={probingTarget !== null || saveMutation.isPending}
                onClick={() => {
                  void handleRunBatch1Probe('feishu_app');
                }}
                data-testid="test-feishu-app-btn"
                className="gap-1.5"
              >
                {probingTarget === 'feishu_app' ? (
                  <Loader size={12} label={t('settings:dalton.deploymentCredentials.testing')} />
                ) : (
                  <FlaskConical className="h-3.5 w-3.5" />
                )}
                <span>{t('settings:dalton.deploymentCredentials.testConnectivity')}</span>
              </Button>
              {feishuAppSource === 'saved' && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={feishuAppDraftStale || feishuAppProbing || saveMutation.isPending}
                  onClick={handleClearFeishuApp}
                  data-testid="clear-feishu-app-btn"
                >
                  {t('settings:dalton.deploymentCredentials.clearGroup')}
                </Button>
              )}
            </div>

            {feishuProbe && (
              <DaltonInlineNotice
                tone={formatProbeMessage(feishuProbe, t).tone}
                testId="feishu-app-probe-result"
              >
                {formatProbeMessage(feishuProbe, t).text}
              </DaltonInlineNotice>
            )}
            {feishuProbeError && (
              <DaltonInlineNotice tone="error" testId="feishu-app-probe-error">
                {feishuProbeError}
              </DaltonInlineNotice>
            )}
          </div>

          <hr className="border-[var(--color-border-muted)]" />

          {/* Independent Feishu Event Verification Keys */}
          {hasFeishuEventFields && (
          <div className="space-y-3" data-testid="feishu-event-section">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <div className="text-xs font-medium text-[var(--color-text-primary)]">
                  {t('settings:dalton.deploymentCredentials.feishuEventGroupTitle')}
                </div>
                <p className="text-xs text-[var(--color-text-tertiary)]">
                  {t('settings:dalton.deploymentCredentials.feishuEventGroupDesc')}
                </p>
              </div>
              <DaltonStatusBadge
                tone={SOURCE_TONE[feishuEventSource]}
                dot
                label={sourceBadgeLabel(feishuEventSource, t)}
                testId="feishu-event-source-badge"
              />
            </div>

            {feishuEventSource === 'env' && (
              <EnvLockedHint testId="feishu-event-env-locked-notice" />
            )}

            {renderStaleDraftBanner('feishu_event')}

            <div className="grid gap-3 sm:grid-cols-2">
              <div className="space-y-1">
                <div className="flex flex-wrap items-center justify-between gap-1.5">
                  <label
                    htmlFor={`${baseId}-feishu-encrypt`}
                    className="text-xs font-medium text-[var(--color-text-secondary)]"
                  >
                    {isZh
                      ? (feishuEncryptField?.label_zh ?? '飞书事件加密密钥（Encrypt Key）')
                      : (feishuEncryptField?.label_en ?? 'Feishu Event Encrypt Key')}
                  </label>
                  <FieldStatusBadge
                    field={feishuEncryptField}
                    testId={`field-status-${FEISHU_ENCRYPT_KEY}`}
                  />
                </div>
                <Input
                  id={`${baseId}-feishu-encrypt`}
                  type="password"
                  value={getDraftValue(FEISHU_ENCRYPT_KEY)}
                  disabled={feishuEventReadonly || saveMutation.isPending}
                  onChange={(e) => setDraft(FEISHU_ENCRYPT_KEY, e.target.value)}
                  placeholder={resolveFieldPlaceholder(feishuEncryptField, {
                    readonly: feishuEventReadonly,
                    secret: true,
                    emptyPlaceholder: t('settings:dalton.deploymentCredentials.secretEmptyPlaceholder'),
                    t,
                  })}
                  autoComplete="new-password"
                  data-testid="input-feishu-encrypt-key"
                />
              </div>
              <div className="space-y-1">
                <div className="flex flex-wrap items-center justify-between gap-1.5">
                  <label
                    htmlFor={`${baseId}-feishu-verify`}
                    className="text-xs font-medium text-[var(--color-text-secondary)]"
                  >
                    {isZh
                      ? (feishuVerifyField?.label_zh ?? '飞书事件验证令牌（Verification Token）')
                      : (feishuVerifyField?.label_en ?? 'Feishu Event Verification Token')}
                  </label>
                  <FieldStatusBadge
                    field={feishuVerifyField}
                    testId={`field-status-${FEISHU_VERIFY_TOKEN_KEY}`}
                  />
                </div>
                <Input
                  id={`${baseId}-feishu-verify`}
                  type="password"
                  value={getDraftValue(FEISHU_VERIFY_TOKEN_KEY)}
                  disabled={feishuEventReadonly || saveMutation.isPending}
                  onChange={(e) => setDraft(FEISHU_VERIFY_TOKEN_KEY, e.target.value)}
                  placeholder={resolveFieldPlaceholder(feishuVerifyField, {
                    readonly: feishuEventReadonly,
                    secret: true,
                    emptyPlaceholder: t('settings:dalton.deploymentCredentials.secretEmptyPlaceholder'),
                    t,
                  })}
                  autoComplete="new-password"
                  data-testid="input-feishu-verify-token"
                />
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <Button
                type="button"
                size="sm"
                disabled={
                  feishuEventReadonly ||
                  feishuEventDraftStale ||
                  saveMutation.isPending ||
                  (!getDraftValue(FEISHU_ENCRYPT_KEY).trim() &&
                    !getDraftValue(FEISHU_VERIFY_TOKEN_KEY).trim())
                }
                onClick={handleSaveFeishuEvent}
                data-testid="save-feishu-event-btn"
              >
                {t('settings:dalton.deploymentCredentials.saveEventKeys')}
              </Button>
              {feishuEventSource === 'saved' && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={feishuEventDraftStale || saveMutation.isPending}
                  onClick={handleClearFeishuEvent}
                  data-testid="clear-feishu-event-btn"
                >
                  {t('settings:dalton.deploymentCredentials.clearGroup')}
                </Button>
              )}
            </div>
          </div>
          )}
        </div>
      </DaltonSettingsCard>
      )}

      {/* Connector capability switches: live tri-state switches once registered, or coming-soon status in Batch 1 */}
      {hasConnectorSwitchesSection && (
      <DaltonSettingsCard
        id="deployment-credentials-switches"
        testId="deployment-switches-card"
        title={t('settings:dalton.deploymentCredentials.switchesTitle')}
        description={t('settings:dalton.deploymentCredentials.switchesDesc')}
        layout="rows"
      >
        {connectorBooleanFields.length > 0 ? (
          connectorBooleanFields.map((field) => {
            const googleBlocked =
              isGoogleConnectorSwitch(field) && !data.google_redirect_uri_eligible;
            const checked = Boolean(field.effective_value);
            const disabled = field.readonly || googleBlocked || saveMutation.isPending;
            const label = isZh ? field.label_zh : field.label_en;
            return (
              <div
                key={field.name}
                className="settings-row is-inline"
                data-testid={`switch-row-${field.name}`}
              >
                <div className="settings-row-text">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="settings-row-label">{label}</span>
                    <DaltonStatusBadge
                      tone={SOURCE_TONE[field.source]}
                      label={sourceBadgeLabel(field.source, t)}
                    />
                  </div>
                  {googleBlocked && (
                    <p className="settings-row-desc">
                      {t('settings:dalton.deploymentCredentials.googleSwitchDisabledHint')}
                    </p>
                  )}
                </div>
                <div className="settings-row-control flex items-center gap-2">
                  {field.source === 'saved' && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      disabled={saveMutation.isPending}
                      onClick={() => handleResetBoolean(field)}
                      data-testid={`reset-switch-${field.name}`}
                    >
                      {t('settings:dalton.deploymentCredentials.restoreDefault')}
                    </Button>
                  )}
                  <ToggleSwitch
                    id={`${baseId}-sw-${field.name}`}
                    checked={checked}
                    disabled={disabled}
                    ariaLabel={label}
                    onChange={() => handleToggleBoolean(field, !checked)}
                  />
                </div>
              </div>
            );
          })
        ) : (
          <>
            <div
              className="settings-row is-inline"
              data-testid="switch-row-coming-soon-google"
            >
              <div className="settings-row-text">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="settings-row-label">
                    {t('settings:dalton.deploymentCredentials.switchGoogleCalendarLabel')}
                  </span>
                  <DaltonStatusBadge
                    tone="neutral"
                    label={t('settings:dalton.deploymentCredentials.comingSoonBadge')}
                  />
                </div>
                <p className="settings-row-desc">
                  {!data.google_redirect_uri_eligible
                    ? t('settings:dalton.deploymentCredentials.googleSwitchDisabledHint')
                    : t('settings:dalton.deploymentCredentials.switchGoogleCalendarDesc')}
                </p>
              </div>
              <div className="settings-row-control">
                <ToggleSwitch
                  id={`${baseId}-sw-google-coming-soon`}
                  checked={false}
                  disabled
                  ariaLabel={t('settings:dalton.deploymentCredentials.switchGoogleCalendarLabel')}
                  onChange={() => {}}
                />
              </div>
            </div>
            <div
              className="settings-row is-inline"
              data-testid="switch-row-coming-soon-feishu"
            >
              <div className="settings-row-text">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="settings-row-label">
                    {t('settings:dalton.deploymentCredentials.switchFeishuCalendarLabel')}
                  </span>
                  <DaltonStatusBadge
                    tone="neutral"
                    label={t('settings:dalton.deploymentCredentials.comingSoonBadge')}
                  />
                </div>
                <p className="settings-row-desc">
                  {t('settings:dalton.deploymentCredentials.switchFeishuCalendarDesc')}
                </p>
              </div>
              <div className="settings-row-control">
                <ToggleSwitch
                  id={`${baseId}-sw-feishu-coming-soon`}
                  checked={false}
                  disabled
                  ariaLabel={t('settings:dalton.deploymentCredentials.switchFeishuCalendarLabel')}
                  onChange={() => {}}
                />
              </div>
            </div>
          </>
        )}
      </DaltonSettingsCard>
      )}

      {/* ── Batch 2 · Card A: Public Market Data & SEC Compliance Identity (`market_sec`) ── */}
      {hasMarketSecSection && (
        <DaltonSettingsCard
          id="deployment-credentials-market-sec"
          testId="market-sec-card"
          title={t('settings:dalton.deploymentCredentials.cardATitle')}
          description={t('settings:dalton.deploymentCredentials.cardADesc')}
        >
          <div className="space-y-5">
            {/* SEC_USER_AGENT */}
            {secField && (
              <div className="space-y-2.5" data-testid="sec-identity-section">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <label
                    htmlFor={`${baseId}-sec-ua`}
                    className="text-xs font-medium text-[var(--color-text-primary)]"
                  >
                    {isZh ? secField.label_zh : secField.label_en}
                  </label>
                  <DaltonStatusBadge
                    tone={SOURCE_TONE[secField.source]}
                    dot
                    label={sourceBadgeLabel(
                      secField.source,
                      t,
                      secField.locked_by_env_key,
                      SEC_USER_AGENT_KEY,
                    )}
                    testId="sec-identity-source-badge"
                  />
                </div>
                {secField.source === 'env' && (
                  <EnvLockedHint
                    envKey={secField.locked_by_env_key}
                    testId="sec-identity-env-locked-notice"
                  />
                )}
                {renderStaleDraftBanner('sec_identity')}
                <Input
                  id={`${baseId}-sec-ua`}
                  type="text"
                  value={getTextOrCurrentValue(SEC_USER_AGENT_KEY, secField)}
                  disabled={secField.readonly || saveMutation.isPending}
                  onChange={(e) => setDraft(SEC_USER_AGENT_KEY, e.target.value)}
                  placeholder="DaltonResearch sec-contact@example.com"
                  autoComplete="off"
                  data-testid="input-SEC_USER_AGENT"
                />
                <p className="text-xs text-[var(--color-text-tertiary)]">
                  {t('settings:dalton.deploymentCredentials.secUserAgentHint')}
                </p>
                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    type="button"
                    size="sm"
                    disabled={
                      secField.readonly ||
                      isGroupDraftStale('sec_identity') ||
                      saveMutation.isPending ||
                      !(SEC_USER_AGENT_KEY in drafts)
                    }
                    onClick={() =>
                      handleSaveSingleText(SEC_USER_AGENT_KEY, 'sec_identity', secField)
                    }
                    data-testid="save-SEC_USER_AGENT-btn"
                  >
                    {t('settings:dalton.deploymentCredentials.saveSetting')}
                  </Button>
                  {secField.source === 'saved' && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      disabled={isGroupDraftStale('sec_identity') || saveMutation.isPending}
                      onClick={() =>
                        handleClearSingleKey(SEC_USER_AGENT_KEY, 'sec_identity')
                      }
                      data-testid="clear-SEC_USER_AGENT-btn"
                    >
                      {t('settings:dalton.deploymentCredentials.restoreDefault')}
                    </Button>
                  )}
                </div>
              </div>
            )}

            {secField && fmpField && <hr className="border-[var(--color-border-muted)]" />}

            {/* FMP_API_KEY */}
            {fmpField && (
              <div className="space-y-2.5" data-testid="fmp-key-section">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <label
                    htmlFor={`${baseId}-fmp-key`}
                    className="text-xs font-medium text-[var(--color-text-primary)]"
                  >
                    {isZh ? fmpField.label_zh : fmpField.label_en}
                  </label>
                  <div className="flex flex-wrap items-center gap-1.5">
                    <FieldStatusBadge field={fmpField} testId={`field-status-${FMP_API_KEY}`} />
                    <DaltonStatusBadge
                      tone={SOURCE_TONE[fmpField.source]}
                      dot
                      label={sourceBadgeLabel(fmpField.source, t)}
                      testId="fmp-source-badge"
                    />
                  </div>
                </div>
                {fmpField.source === 'env' && (
                  <EnvLockedHint testId="fmp-env-locked-notice" />
                )}
                {renderStaleDraftBanner('fmp')}
                <Input
                  id={`${baseId}-fmp-key`}
                  type="password"
                  value={getDraftValue(FMP_API_KEY)}
                  disabled={
                    fmpField.readonly || probingTarget === 'fmp' || saveMutation.isPending
                  }
                  onChange={(e) => setDraft(FMP_API_KEY, e.target.value)}
                  placeholder={resolveFieldPlaceholder(fmpField, {
                    readonly: fmpField.readonly,
                    secret: true,
                    emptyPlaceholder: t('settings:dalton.deploymentCredentials.secretEmptyPlaceholder'),
                    t,
                  })}
                  autoComplete="new-password"
                  data-testid="input-FMP_API_KEY"
                />
                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    type="button"
                    size="sm"
                    disabled={
                      fmpField.readonly ||
                      isGroupDraftStale('fmp') ||
                      probingTarget === 'fmp' ||
                      saveMutation.isPending ||
                      !getDraftValue(FMP_API_KEY).trim()
                    }
                    onClick={() => handleSaveSingleSecret(FMP_API_KEY, 'fmp')}
                    data-testid="save-FMP_API_KEY-btn"
                  >
                    {t('settings:dalton.deploymentCredentials.saveKey')}
                  </Button>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={
                      probingTarget !== null ||
                      saveMutation.isPending ||
                      (!fmpField.configured && !getDraftValue(FMP_API_KEY).trim())
                    }
                    onClick={() => {
                      void handleRunSingleKeyProbe('fmp');
                    }}
                    data-testid="test-FMP_API_KEY-btn"
                    className="gap-1.5"
                  >
                    {probingTarget === 'fmp' ? (
                      <Loader size={12} label={t('settings:dalton.deploymentCredentials.testing')} />
                    ) : (
                      <FlaskConical className="h-3.5 w-3.5" />
                    )}
                    <span>{t('settings:dalton.deploymentCredentials.testConnectivity')}</span>
                  </Button>
                  {fmpField.source === 'saved' && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      disabled={
                        isGroupDraftStale('fmp') ||
                        probingTarget === 'fmp' ||
                        saveMutation.isPending
                      }
                      onClick={() => handleClearSingleKey(FMP_API_KEY, 'fmp')}
                      data-testid="clear-FMP_API_KEY-btn"
                    >
                      {t('settings:dalton.deploymentCredentials.clearKey')}
                    </Button>
                  )}
                </div>
                {fmpProbe && (
                  <DaltonInlineNotice
                    tone={formatProbeMessage(fmpProbe, t).tone}
                    testId="fmp-probe-result"
                  >
                    {formatProbeMessage(fmpProbe, t).text}
                  </DaltonInlineNotice>
                )}
                {fmpProbeError && (
                  <DaltonInlineNotice tone="error" testId="fmp-probe-error">
                    {fmpProbeError}
                  </DaltonInlineNotice>
                )}
              </div>
            )}

            {/* Effective scope notice + Manage Computers action entry (§2.2, §2.4.2) */}
            <DaltonInlineNotice
              tone="info"
              testId="market-sec-effect-notice"
              action={
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="h-7 gap-1.5 text-xs shrink-0"
                  data-testid="open-computers-panel-btn"
                  onClick={() => openComputersPanel({ view: 'list' })}
                >
                  <Monitor className="h-3.5 w-3.5" />
                  <span>{t('settings:dalton.deploymentCredentials.manageComputers')}</span>
                </Button>
              }
            >
              {t('settings:dalton.deploymentCredentials.marketSecEffectNotice')}
            </DaltonInlineNotice>
          </div>
        </DaltonSettingsCard>
      )}

      {/* ── Batch 2 · Card B: Web Search & Crawl (`web_search`) ── */}
      {hasWebSearchSection && (
        <DaltonSettingsCard
          id="deployment-credentials-web-search"
          testId="web-search-card"
          title={t('settings:dalton.deploymentCredentials.cardBTitle')}
          description={t('settings:dalton.deploymentCredentials.cardBDesc')}
        >
          <div className="space-y-5">
            <DaltonInlineNotice tone="info" testId="web-search-routing-hint">
              {searchRouting
                ? searchRouting.primary_provider
                  ? t('settings:dalton.deploymentCredentials.searchRoutingHintResolved', {
                      primary:
                        searchRouting.primary_display_name || searchRouting.primary_provider,
                      configured: searchRouting.configured_search_api,
                    })
                  : t('settings:dalton.deploymentCredentials.searchRoutingHintNone', {
                      configured: searchRouting.configured_search_api,
                    })
                : profile === 'core'
                  ? t('settings:dalton.deploymentCredentials.searchRoutingHintCore')
                  : t('settings:dalton.deploymentCredentials.searchRoutingHintEverflow')}
            </DaltonInlineNotice>

            <div className="space-y-4">
              {SEARCH_ENGINE_ITEMS.map(({ key, target }) => {
                const field = findField(fields, key);
                if (!field) return null;
                const group = target as EditableGroup;
                const isProbing = probingTarget === target;
                const probeRes = getProbeResult(target);
                const probeErr = getProbeError(target);
                const routeStatus: SearchProviderRouteStatus =
                  searchRouting?.providers?.[target]?.status ?? 'standby';
                const routeTone: DaltonStatusTone =
                  routeStatus === 'primary'
                    ? 'success'
                    : routeStatus === 'selectable'
                      ? 'accent'
                      : 'neutral';
                const routeLabel =
                  routeStatus === 'primary'
                    ? t('settings:dalton.deploymentCredentials.searchRouteDefaultPrimary')
                    : routeStatus === 'selectable'
                      ? t('settings:dalton.deploymentCredentials.searchRouteSelectable')
                      : t('settings:dalton.deploymentCredentials.searchRouteStandby');

                return (
                  <div
                    key={key}
                    className="space-y-2 rounded-md border border-[var(--color-border-muted)] p-3"
                    data-testid={`search-provider-row-${key}`}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <label
                        htmlFor={`${baseId}-${key}`}
                        className="text-xs font-medium text-[var(--color-text-primary)]"
                      >
                        {isZh ? field.label_zh : field.label_en}
                      </label>
                      <div className="flex flex-wrap items-center gap-1.5">
                        <FieldStatusBadge field={field} testId={`field-status-${key}`} />
                        <DaltonStatusBadge
                          tone={routeTone}
                          label={routeLabel}
                          testId={`search-route-badge-${key}`}
                        />
                      </div>
                    </div>

                    {field.source === 'env' && (
                      <EnvLockedHint testId={`env-locked-notice-${key}`} />
                    )}

                    {renderStaleDraftBanner(group)}

                    <div className="flex flex-wrap items-center gap-2">
                      <Input
                        id={`${baseId}-${key}`}
                        type="password"
                        value={getDraftValue(key)}
                        disabled={field.readonly || isProbing || saveMutation.isPending}
                        onChange={(e) => setDraft(key, e.target.value)}
                        placeholder={resolveFieldPlaceholder(field, {
                          readonly: field.readonly,
                          secret: true,
                          emptyPlaceholder: t(
                            'settings:dalton.deploymentCredentials.secretEmptyPlaceholder',
                          ),
                          t,
                        })}
                        autoComplete="new-password"
                        className="flex-1 min-w-[200px]"
                        data-testid={`input-${key}`}
                      />
                      <Button
                        type="button"
                        size="sm"
                        disabled={
                          field.readonly ||
                          isGroupDraftStale(group) ||
                          isProbing ||
                          saveMutation.isPending ||
                          !getDraftValue(key).trim()
                        }
                        onClick={() => handleSaveSingleSecret(key, group)}
                        data-testid={`save-${key}-btn`}
                      >
                        {t('settings:dalton.deploymentCredentials.saveKey')}
                      </Button>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        disabled={
                          probingTarget !== null ||
                          saveMutation.isPending ||
                          (!field.configured && !getDraftValue(key).trim())
                        }
                        onClick={() => {
                          void handleRunSingleKeyProbe(target);
                        }}
                        data-testid={`test-${key}-btn`}
                        className="gap-1.5"
                      >
                        {isProbing ? (
                          <Loader
                            size={12}
                            label={t('settings:dalton.deploymentCredentials.testing')}
                          />
                        ) : (
                          <FlaskConical className="h-3.5 w-3.5" />
                        )}
                        <span>{t('settings:dalton.deploymentCredentials.testConnectivity')}</span>
                      </Button>
                      {field.source === 'saved' && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          disabled={
                            isGroupDraftStale(group) || isProbing || saveMutation.isPending
                          }
                          onClick={() => handleClearSingleKey(key, group)}
                          data-testid={`clear-${key}-btn`}
                        >
                          {t('settings:dalton.deploymentCredentials.clearKey')}
                        </Button>
                      )}
                    </div>

                    {probeRes && (
                      <DaltonInlineNotice
                        tone={formatProbeMessage(probeRes, t).tone}
                        testId={`${target}-probe-result`}
                      >
                        {formatProbeMessage(probeRes, t).text}
                      </DaltonInlineNotice>
                    )}
                    {probeErr && (
                      <DaltonInlineNotice tone="error" testId={`${target}-probe-error`}>
                        {probeErr}
                      </DaltonInlineNotice>
                    )}
                  </div>
                );
              })}
            </div>

            {firecrawlField && (
              <>
                <hr className="border-[var(--color-border-muted)]" />
                <FirecrawlKeyPoolField
                  field={firecrawlField}
                  revision={data.revision}
                  snapshotSeq={snapshotSeq}
                  poolSaveSuccessSeq={poolSaveSuccessSeq}
                  busy={saveMutation.isPending}
                  onSavePool={handleSaveFirecrawlPool}
                  formatProbeVerdict={(res) => formatProbeMessage(res, t)}
                  formatProbeError={(parsed) => formatProbeErrorMessage(parsed, t)}
                />
              </>
            )}
          </div>
        </DaltonSettingsCard>
      )}

      {/* ── Batch 2 · Card C: Code Execution Sandbox & Cloud Provider Keys (`sandbox`) ── */}
      {hasSandboxSection && (
        <DaltonSettingsCard
          id="deployment-credentials-sandbox"
          testId="sandbox-card"
          title={t('settings:dalton.deploymentCredentials.cardCTitle')}
          description={t('settings:dalton.deploymentCredentials.cardCDesc')}
        >
          <div className="space-y-5">
            <DaltonInlineNotice tone="info" testId="sandbox-provider-effect-notice">
              {t('settings:dalton.deploymentCredentials.sandboxProviderEffectNotice')}
            </DaltonInlineNotice>

            {/* SANDBOX_PROVIDER */}
            {sandboxProviderField && (
              <div className="space-y-2.5" data-testid="sandbox-provider-section">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <label
                    htmlFor={`${baseId}-sandbox-provider`}
                    className="text-xs font-medium text-[var(--color-text-primary)]"
                  >
                    {isZh ? sandboxProviderField.label_zh : sandboxProviderField.label_en}
                  </label>
                  <DaltonStatusBadge
                    tone={SOURCE_TONE[sandboxProviderField.source]}
                    dot
                    label={sourceBadgeLabel(sandboxProviderField.source, t)}
                    testId="sandbox-provider-source-badge"
                  />
                </div>
                {sandboxProviderField.source === 'env' && (
                  <EnvLockedHint testId="sandbox-provider-env-locked-notice" />
                )}
                {renderStaleDraftBanner('sandbox_provider')}
                <div className="flex flex-wrap items-center gap-2">
                  <Select
                    id={`${baseId}-sandbox-provider`}
                    value={effectiveSandboxProvider}
                    disabled={sandboxProviderField.readonly || saveMutation.isPending}
                    onChange={(e) => setDraft(SANDBOX_PROVIDER_KEY, e.target.value)}
                    className="w-56"
                    data-testid="select-SANDBOX_PROVIDER"
                  >
                    <option value="docker">Docker</option>
                    <option value="daytona">Daytona</option>
                    <option value="e2b">E2B</option>
                  </Select>
                  <Button
                    type="button"
                    size="sm"
                    disabled={
                      sandboxProviderField.readonly ||
                      isGroupDraftStale('sandbox_provider') ||
                      saveMutation.isPending ||
                      !(SANDBOX_PROVIDER_KEY in drafts)
                    }
                    onClick={() =>
                      handleSaveSingleText(
                        SANDBOX_PROVIDER_KEY,
                        'sandbox_provider',
                        sandboxProviderField,
                      )
                    }
                    data-testid="save-SANDBOX_PROVIDER-btn"
                  >
                    {t('settings:dalton.deploymentCredentials.saveSetting')}
                  </Button>
                  {sandboxProviderField.source === 'saved' && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      disabled={
                        isGroupDraftStale('sandbox_provider') || saveMutation.isPending
                      }
                      onClick={() =>
                        handleClearSingleKey(SANDBOX_PROVIDER_KEY, 'sandbox_provider')
                      }
                      data-testid="clear-SANDBOX_PROVIDER-btn"
                    >
                      {t('settings:dalton.deploymentCredentials.restoreDefault')}
                    </Button>
                  )}
                </div>
              </div>
            )}

            <hr className="border-[var(--color-border-muted)]" />

            {/* Cloud provider API keys (DAYTONA_API_KEY, E2B_API_KEY) */}
            <div className="space-y-4">
              {CLOUD_SANDBOX_ITEMS.map(({ provider, key, target }) => {
                const field = findField(fields, key);
                if (!field) return null;
                const isProbing = probingTarget === target;
                const probeRes = getProbeResult(target);
                const probeErr = getProbeError(target);
                const clearBlocked = isCloudProviderRequired(provider);
                const existingCount = data.existing_cloud_computer_counts?.[provider] ?? 0;

                return (
                  <div
                    key={key}
                    className="space-y-2 rounded-md border border-[var(--color-border-muted)] p-3"
                    data-testid={`cloud-sandbox-row-${provider}`}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <label
                        htmlFor={`${baseId}-${key}`}
                        className="text-xs font-medium text-[var(--color-text-primary)]"
                      >
                        {isZh ? field.label_zh : field.label_en}
                      </label>
                      <div className="flex flex-wrap items-center gap-1.5">
                        {existingCount > 0 && (
                          <DaltonStatusBadge
                            tone="neutral"
                            label={t('settings:dalton.deploymentCredentials.cloudExistingCount', {
                              count: existingCount,
                            })}
                            testId={`cloud-existing-count-${provider}`}
                          />
                        )}
                        <FieldStatusBadge field={field} testId={`field-status-${key}`} />
                      </div>
                    </div>

                    {field.source === 'env' && (
                      <EnvLockedHint testId={`env-locked-notice-${key}`} />
                    )}

                    {renderStaleDraftBanner(provider)}

                    <div className="flex flex-wrap items-center gap-2">
                      <Input
                        id={`${baseId}-${key}`}
                        type="password"
                        value={getDraftValue(key)}
                        disabled={field.readonly || isProbing || saveMutation.isPending}
                        onChange={(e) => setDraft(key, e.target.value)}
                        placeholder={resolveFieldPlaceholder(field, {
                          readonly: field.readonly,
                          secret: true,
                          emptyPlaceholder: t(
                            'settings:dalton.deploymentCredentials.secretEmptyPlaceholder',
                          ),
                          t,
                        })}
                        autoComplete="new-password"
                        className="flex-1 min-w-[200px]"
                        data-testid={`input-${key}`}
                      />
                      <Button
                        type="button"
                        size="sm"
                        disabled={
                          field.readonly ||
                          isGroupDraftStale(provider) ||
                          isProbing ||
                          saveMutation.isPending ||
                          !getDraftValue(key).trim()
                        }
                        onClick={() => handleSaveCloudKey(provider, key)}
                        data-testid={`save-${key}-btn`}
                      >
                        {t('settings:dalton.deploymentCredentials.saveKey')}
                      </Button>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        disabled={
                          probingTarget !== null ||
                          saveMutation.isPending ||
                          (!field.configured && !getDraftValue(key).trim())
                        }
                        onClick={() => {
                          void handleRunSingleKeyProbe(target);
                        }}
                        data-testid={`test-${key}-btn`}
                        className="gap-1.5"
                      >
                        {isProbing ? (
                          <Loader
                            size={12}
                            label={t('settings:dalton.deploymentCredentials.testing')}
                          />
                        ) : (
                          <FlaskConical className="h-3.5 w-3.5" />
                        )}
                        <span>{t('settings:dalton.deploymentCredentials.testConnectivity')}</span>
                      </Button>
                      {field.source === 'saved' && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          disabled={
                            clearBlocked ||
                            isGroupDraftStale(provider) ||
                            isProbing ||
                            saveMutation.isPending
                          }
                          onClick={() => handleClearCloudKey(provider, key)}
                          data-testid={`clear-${key}-btn`}
                        >
                          {t('settings:dalton.deploymentCredentials.clearKey')}
                        </Button>
                      )}
                    </div>

                    {field.source === 'saved' && clearBlocked && (
                      <p
                        className="text-xs text-[var(--color-text-tertiary)]"
                        data-testid={`cloud-clear-blocked-${provider}`}
                      >
                        {t('settings:dalton.deploymentCredentials.cloudClearBlockedHint')}
                      </p>
                    )}

                    {probeRes && (
                      <DaltonInlineNotice
                        tone={formatProbeMessage(probeRes, t).tone}
                        testId={`${target}-probe-result`}
                      >
                        {formatProbeMessage(probeRes, t).text}
                      </DaltonInlineNotice>
                    )}
                    {probeErr && (
                      <DaltonInlineNotice tone="error" testId={`${target}-probe-error`}>
                        {probeErr}
                      </DaltonInlineNotice>
                    )}
                  </div>
                );
              })}
            </div>
          </div>
        </DaltonSettingsCard>
      )}

      {/* ── Batch 2 · Card D: Brand, Team Policies & Collaboration Toggles (`general_policy`) ── */}
      {hasGeneralPolicySection && (
        <DaltonSettingsCard
          id="deployment-credentials-general-policy"
          testId="general-policy-card"
          title={t('settings:dalton.deploymentCredentials.cardDTitle')}
          description={t('settings:dalton.deploymentCredentials.cardDDesc')}
        >
          <div className="space-y-5">
            {/* Text settings */}
            <div className="space-y-4">
              {GENERAL_POLICY_TEXT_KEYS.map((key) => {
                const field = findField(fields, key);
                if (!field) return null;
                const group = FIELD_TO_GROUP[key];
                const hint = generalPolicyTextHint(key);
                return (
                  <div
                    key={key}
                    className="space-y-2"
                    data-testid={`general-policy-field-${key}`}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <label
                        htmlFor={`${baseId}-${key}`}
                        className="text-xs font-medium text-[var(--color-text-primary)]"
                      >
                        {isZh ? field.label_zh : field.label_en}
                      </label>
                      <DaltonStatusBadge
                        tone={SOURCE_TONE[field.source]}
                        dot
                        label={sourceBadgeLabel(field.source, t)}
                        testId={`source-badge-${key}`}
                      />
                    </div>
                    {field.source === 'env' && (
                      <EnvLockedHint testId={`env-locked-notice-${key}`} />
                    )}
                    {group && renderStaleDraftBanner(group)}
                    <div className="flex flex-wrap items-center gap-2">
                      <Input
                        id={`${baseId}-${key}`}
                        type="text"
                        value={getTextOrCurrentValue(key, field)}
                        disabled={field.readonly || saveMutation.isPending}
                        onChange={(e) => setDraft(key, e.target.value)}
                        placeholder={generalPolicyPlaceholder(key)}
                        autoComplete="off"
                        className="flex-1 min-w-[200px]"
                        data-testid={`input-${key}`}
                      />
                      <Button
                        type="button"
                        size="sm"
                        disabled={
                          field.readonly ||
                          (group ? isGroupDraftStale(group) : false) ||
                          saveMutation.isPending ||
                          !(key in drafts)
                        }
                        onClick={() => group && handleSaveSingleText(key, group, field)}
                        data-testid={`save-${key}-btn`}
                      >
                        {t('settings:dalton.deploymentCredentials.saveSetting')}
                      </Button>
                      {field.source === 'saved' && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          disabled={
                            (group ? isGroupDraftStale(group) : false) || saveMutation.isPending
                          }
                          onClick={() => group && handleClearSingleKey(key, group)}
                          data-testid={`clear-${key}-btn`}
                        >
                          {t('settings:dalton.deploymentCredentials.restoreDefault')}
                        </Button>
                      )}
                    </div>
                    {hint && (
                      <p
                        className="text-xs text-[var(--color-text-tertiary)]"
                        data-testid={`hint-${key}`}
                      >
                        {hint}
                      </p>
                    )}
                  </div>
                );
              })}
            </div>

            <hr className="border-[var(--color-border-muted)]" />

            {/* Boolean / boolean_one policy toggles */}
            <div className="divide-y divide-[var(--color-border-muted)]">
              {GENERAL_POLICY_TOGGLE_KEYS.map((key) => {
                if (key === DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY && !colleagueSharingReady) {
                  return null;
                }
                const field =
                  key === DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY
                    ? resolveSubordinateField(
                        DALTON_COLLEAGUE_DISPATCH_ENABLED_KEY,
                        'general_policy',
                        '启用跨工作区智能体派发',
                        'Enable Cross-Workspace Agent Dispatch',
                        'boolean',
                        'none',
                        2,
                      )
                    : findField(fields, key);
                if (!field) return null;
                const label = isZh ? field.label_zh : field.label_en;
                const isSharingSwitch = key === DALTON_CAP_COLLEAGUE_SHARING_KEY;
                const checked = isSharingSwitch
                  ? colleagueSharingReady
                  : Boolean(field.effective_value);
                const disabled = field.readonly || saveMutation.isPending;

                return (
                  <div
                    key={key}
                    className="py-3 first:pt-0 last:pb-0 space-y-2"
                    data-testid={`switch-row-${key}`}
                  >
                    <div className="settings-row is-inline">
                      <div className="settings-row-text">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="settings-row-label">{label}</span>
                          <DaltonStatusBadge
                            tone={SOURCE_TONE[field.source]}
                            label={sourceBadgeLabel(field.source, t)}
                            testId={`source-badge-${key}`}
                          />
                        </div>
                        {field.source === 'env' && (
                          <p className="settings-row-desc">
                            {t('settings:dalton.deploymentCredentials.envLockedHint')}
                          </p>
                        )}
                      </div>
                      <div className="settings-row-control flex items-center gap-2">
                        {field.source === 'saved' && (
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            disabled={saveMutation.isPending}
                            onClick={() => handleResetBoolean(field)}
                            data-testid={`reset-switch-${key}`}
                          >
                            {t('settings:dalton.deploymentCredentials.restoreDefault')}
                          </Button>
                        )}
                        <ToggleSwitch
                          id={`${baseId}-sw-${key}`}
                          checked={checked}
                          disabled={disabled}
                          ariaLabel={label}
                          onChange={() => {
                            if (isSharingSwitch) {
                              setCapDraftToggle(
                                DALTON_CAP_COLLEAGUE_SHARING_KEY,
                                !checked,
                                colleagueSharingServerEnabled,
                              );
                            } else {
                              handleToggleBoolean(field, !checked);
                            }
                          }}
                        />
                      </div>
                    </div>
                    {isSharingSwitch && colleagueSharingCapDraftDirty && (
                      <div
                        className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-[var(--color-border-muted)] bg-[var(--color-surface-subtle)] px-3 py-2"
                        data-testid="colleague-sharing-switch-draft-notice"
                      >
                        <span
                          className="text-xs text-[var(--color-text-secondary)]"
                          data-testid={
                            colleagueSharingDisableBlockedByEnvDispatch
                              ? 'colleague-dispatch-env-locked-hint'
                              : undefined
                          }
                        >
                          {colleagueSharingDisableBlockedByEnvDispatch
                            ? t(
                                'settings:dalton.deploymentCredentials.colleagueDispatchEnvLockedDisableHint',
                              )
                            : colleagueSharingReady
                              ? t('settings:dalton.deploymentCredentials.draftSwitchPendingHint')
                              : t(
                                  'settings:dalton.deploymentCredentials.draftSwitchCollapsePendingHint',
                                )}
                        </span>
                        <div className="flex items-center gap-2">
                          <Button
                            type="button"
                            size="sm"
                            disabled={
                              saveMutation.isPending || colleagueSharingDisableBlockedByEnvDispatch
                            }
                            onClick={() => handleSaveCapDraft(DALTON_CAP_COLLEAGUE_SHARING_KEY)}
                            data-testid={`save-cap-${DALTON_CAP_COLLEAGUE_SHARING_KEY}-btn`}
                          >
                            {t('settings:dalton.deploymentCredentials.saveSwitchDraft')}
                          </Button>
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            disabled={saveMutation.isPending}
                            onClick={() => handleCancelCapDraft(DALTON_CAP_COLLEAGUE_SHARING_KEY)}
                            data-testid={`cancel-cap-${DALTON_CAP_COLLEAGUE_SHARING_KEY}-btn`}
                          >
                            {t('settings:dalton.deploymentCredentials.cancelSwitchDraft')}
                          </Button>
                        </div>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </div>
        </DaltonSettingsCard>
      )}

      {/* ── Batch 2 · Card E: External Plugin Marketplace & Mobile Push (`extensions_push`) ── */}
      {hasExtensionsPushSection && (
        <DaltonSettingsCard
          id="deployment-credentials-extensions-push"
          testId="extensions-push-card"
          title={t('settings:dalton.deploymentCredentials.cardETitle')}
          description={t('settings:dalton.deploymentCredentials.cardEDesc')}
        >
          <div className="space-y-4">
            {/* Collapsible group 1: plugin_marketplace */}
            {(marketplaceUrlField || marketplaceTokenField) && (
              <div
                className="rounded-md border border-[var(--color-border-muted)]"
                data-testid="plugin-marketplace-section"
              >
                <button
                  type="button"
                  onClick={() => setMarketplaceOpen((open) => !open)}
                  aria-expanded={marketplaceOpen}
                  data-testid="toggle-marketplace-section"
                  className="flex w-full items-center justify-between gap-2 px-3 py-2.5 text-left"
                >
                  <div className="flex items-center gap-2">
                    {marketplaceOpen ? (
                      <ChevronDown className="h-4 w-4 text-[var(--color-text-tertiary)]" />
                    ) : (
                      <ChevronRight className="h-4 w-4 text-[var(--color-text-tertiary)]" />
                    )}
                    <span className="text-xs font-medium text-[var(--color-text-primary)]">
                      {t('settings:dalton.deploymentCredentials.marketplaceGroupTitle')}
                    </span>
                  </div>
                  <DaltonStatusBadge
                    tone={SOURCE_TONE[marketplaceSource]}
                    dot
                    label={sourceBadgeLabel(
                      marketplaceSource,
                      t,
                      marketplaceLockedEnvKey,
                      PLUGIN_MARKETPLACE_URL_KEY,
                    )}
                    testId="plugin-marketplace-source-badge"
                  />
                </button>

                {marketplaceOpen && (
                  <div
                    className="space-y-3 border-t border-[var(--color-border-muted)] p-3"
                    data-testid="plugin-marketplace-body"
                  >
                    <p className="text-xs text-[var(--color-text-tertiary)]">
                      {t('settings:dalton.deploymentCredentials.marketplacePureHttpsHint')}
                    </p>

                    {marketplaceSource === 'env' && (
                      <EnvLockedHint
                        envKey={marketplaceLockedEnvKey}
                        testId="plugin-marketplace-env-locked-notice"
                      />
                    )}

                    {marketplaceUrlField?.value_error && (
                      <DaltonInlineNotice tone="warning" testId="marketplace-value-error-notice">
                        {t('settings:dalton.deploymentCredentials.errMarketplaceInvalidUrl')}
                      </DaltonInlineNotice>
                    )}

                    {renderStaleDraftBanner('plugin_marketplace')}

                    <div className="grid gap-3 sm:grid-cols-2">
                      <div className="space-y-1">
                        <div className="flex flex-wrap items-center justify-between gap-1.5">
                          <label
                            htmlFor={`${baseId}-mp-url`}
                            className="text-xs font-medium text-[var(--color-text-secondary)]"
                          >
                            {isZh
                              ? (marketplaceUrlField?.label_zh ?? '外部插件市场目录地址')
                              : (marketplaceUrlField?.label_en ?? 'Plugin Marketplace Catalog URL')}
                          </label>
                          <FieldStatusBadge
                            field={marketplaceUrlField}
                            testId={`field-status-${PLUGIN_MARKETPLACE_URL_KEY}`}
                          />
                        </div>
                        <Input
                          id={`${baseId}-mp-url`}
                          type="url"
                          value={getTextOrCurrentValue(
                            PLUGIN_MARKETPLACE_URL_KEY,
                            marketplaceUrlField,
                          )}
                          disabled={
                            marketplaceReadonly ||
                            probingTarget === 'plugin_marketplace' ||
                            saveMutation.isPending
                          }
                          onChange={(e) => setDraft(PLUGIN_MARKETPLACE_URL_KEY, e.target.value)}
                          placeholder="https://github.com/org/plugins"
                          autoComplete="off"
                          data-testid="input-PLUGIN_MARKETPLACE_URL"
                        />
                      </div>

                      <div className="space-y-1">
                        <div className="flex flex-wrap items-center justify-between gap-1.5">
                          <label
                            htmlFor={`${baseId}-mp-token`}
                            className="text-xs font-medium text-[var(--color-text-secondary)]"
                          >
                            {isZh
                              ? (marketplaceTokenField?.label_zh ?? '私有插件市场只读令牌')
                              : (marketplaceTokenField?.label_en ??
                                'Plugin Marketplace Read-Only Token')}
                          </label>
                          <FieldStatusBadge
                            field={marketplaceTokenField}
                            testId={`field-status-${PLUGIN_MARKETPLACE_TOKEN_KEY}`}
                          />
                        </div>
                        <Input
                          id={`${baseId}-mp-token`}
                          type="password"
                          value={getDraftValue(PLUGIN_MARKETPLACE_TOKEN_KEY)}
                          disabled={
                            marketplaceReadonly ||
                            marketplaceClearTokenOnRebind ||
                            probingTarget === 'plugin_marketplace' ||
                            saveMutation.isPending
                          }
                          onChange={(e) => setDraft(PLUGIN_MARKETPLACE_TOKEN_KEY, e.target.value)}
                          placeholder={resolveFieldPlaceholder(marketplaceTokenField, {
                            readonly: marketplaceReadonly,
                            secret: true,
                            emptyPlaceholder: t(
                              'settings:dalton.deploymentCredentials.secretEmptyPlaceholder',
                            ),
                            t,
                          })}
                          autoComplete="new-password"
                          data-testid="input-PLUGIN_MARKETPLACE_TOKEN"
                        />
                      </div>
                    </div>

                    {marketplaceUrlChangedWithSavedToken && (
                      <DaltonInlineNotice
                        tone="warning"
                        testId="marketplace-url-change-token-notice"
                      >
                        <div className="space-y-2">
                          <div>
                            {t('settings:dalton.deploymentCredentials.marketplaceUrlChangeNotice')}
                          </div>
                          <label className="inline-flex items-center gap-2 text-xs font-medium cursor-pointer">
                            <input
                              type="checkbox"
                              checked={marketplaceClearTokenOnRebind}
                              onChange={(e) =>
                                setMarketplaceClearTokenOnRebind(e.target.checked)
                              }
                              data-testid="marketplace-clear-token-checkbox"
                            />
                            <span>
                              {t(
                                'settings:dalton.deploymentCredentials.marketplaceClearTokenOption',
                              )}
                            </span>
                          </label>
                        </div>
                      </DaltonInlineNotice>
                    )}

                    <div className="flex flex-wrap items-center gap-2">
                      <Button
                        type="button"
                        size="sm"
                        disabled={
                          marketplaceReadonly ||
                          isGroupDraftStale('plugin_marketplace') ||
                          probingTarget === 'plugin_marketplace' ||
                          saveMutation.isPending ||
                          (!(PLUGIN_MARKETPLACE_URL_KEY in drafts) &&
                            !marketplaceTokenDraft &&
                            !marketplaceClearTokenOnRebind)
                        }
                        onClick={handleSaveMarketplace}
                        data-testid="save-plugin-marketplace-btn"
                      >
                        {t('settings:dalton.deploymentCredentials.saveGroup')}
                      </Button>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        disabled={
                          probingTarget !== null ||
                          saveMutation.isPending ||
                          (!marketplaceUrlField?.configured && !currentMarketplaceUrl)
                        }
                        onClick={() => {
                          void handleProbeMarketplace();
                        }}
                        data-testid="test-plugin-marketplace-btn"
                        className="gap-1.5"
                      >
                        {probingTarget === 'plugin_marketplace' ? (
                          <Loader
                            size={12}
                            label={t('settings:dalton.deploymentCredentials.testing')}
                          />
                        ) : (
                          <FlaskConical className="h-3.5 w-3.5" />
                        )}
                        <span>{t('settings:dalton.deploymentCredentials.testConnectivity')}</span>
                      </Button>
                      {marketplaceSource === 'saved' && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          disabled={
                            isGroupDraftStale('plugin_marketplace') ||
                            probingTarget === 'plugin_marketplace' ||
                            saveMutation.isPending
                          }
                          onClick={handleClearMarketplace}
                          data-testid="clear-plugin-marketplace-btn"
                        >
                          {t('settings:dalton.deploymentCredentials.clearGroup')}
                        </Button>
                      )}
                    </div>

                    {marketplaceProbe && (
                      <DaltonInlineNotice
                        tone={formatProbeMessage(marketplaceProbe, t).tone}
                        testId="plugin-marketplace-probe-result"
                      >
                        {formatProbeMessage(marketplaceProbe, t).text}
                      </DaltonInlineNotice>
                    )}
                    {marketplaceProbeError && (
                      <DaltonInlineNotice tone="error" testId="plugin-marketplace-probe-error">
                        {marketplaceProbeError}
                      </DaltonInlineNotice>
                    )}
                  </div>
                )}
              </div>
            )}

            {/* Collapsible group 2: apns (collapsed by default per §5.2.1) */}
            {(apnsKeyIdField || apnsTeamIdField || apnsPrivateKeyField || apnsBundleIdsField) && (
              <div
                className="rounded-md border border-[var(--color-border-muted)]"
                data-testid="apns-section"
              >
                <button
                  type="button"
                  onClick={() =>
                    setApnsOpen((open) => {
                      if (open) setApnsPrivateKeyRevealed(false);
                      return !open;
                    })
                  }
                  aria-expanded={apnsOpen}
                  data-testid="toggle-apns-section"
                  className="flex w-full items-center justify-between gap-2 px-3 py-2.5 text-left"
                >
                  <div className="flex items-center gap-2">
                    {apnsOpen ? (
                      <ChevronDown className="h-4 w-4 text-[var(--color-text-tertiary)]" />
                    ) : (
                      <ChevronRight className="h-4 w-4 text-[var(--color-text-tertiary)]" />
                    )}
                    <span className="text-xs font-medium text-[var(--color-text-primary)]">
                      {t('settings:dalton.deploymentCredentials.apnsGroupTitle')}
                    </span>
                  </div>
                  <DaltonStatusBadge
                    tone={SOURCE_TONE[apnsSource]}
                    dot
                    label={sourceBadgeLabel(apnsSource, t, apnsLockedEnvKey)}
                    testId="apns-source-badge"
                  />
                </button>

                {apnsOpen && (
                  <div
                    className="space-y-3 border-t border-[var(--color-border-muted)] p-3"
                    data-testid="apns-section-body"
                  >
                    <p className="text-xs text-[var(--color-text-tertiary)]">
                      {t('settings:dalton.deploymentCredentials.apnsGroupDesc')}
                    </p>

                    {apnsSource === 'env' && (
                      <EnvLockedHint
                        envKey={apnsLockedEnvKey}
                        testId="apns-env-locked-notice"
                      />
                    )}

                    {renderStaleDraftBanner('apns')}

                    <div className="grid gap-3 sm:grid-cols-2">
                      <div className="space-y-1">
                        <div className="flex flex-wrap items-center justify-between gap-1.5">
                          <label
                            htmlFor={`${baseId}-apns-key-id`}
                            className="text-xs font-medium text-[var(--color-text-secondary)]"
                          >
                            {isZh
                              ? (apnsKeyIdField?.label_zh ?? 'APNs 密钥标识（Key ID）')
                              : (apnsKeyIdField?.label_en ?? 'APNs Key ID')}
                          </label>
                          <FieldStatusBadge
                            field={apnsKeyIdField}
                            testId={`field-status-${APNS_KEY_ID_KEY}`}
                          />
                        </div>
                        <Input
                          id={`${baseId}-apns-key-id`}
                          type="text"
                          value={getTextOrCurrentValue(APNS_KEY_ID_KEY, apnsKeyIdField)}
                          disabled={apnsReadonly || saveMutation.isPending}
                          onChange={(e) => setDraft(APNS_KEY_ID_KEY, e.target.value)}
                          placeholder="AB12CD34EF"
                          autoComplete="off"
                          data-testid="input-APNS_KEY_ID"
                        />
                      </div>

                      <div className="space-y-1">
                        <div className="flex flex-wrap items-center justify-between gap-1.5">
                          <label
                            htmlFor={`${baseId}-apns-team-id`}
                            className="text-xs font-medium text-[var(--color-text-secondary)]"
                          >
                            {isZh
                              ? (apnsTeamIdField?.label_zh ?? 'Apple 开发者团队 ID（Team ID）')
                              : (apnsTeamIdField?.label_en ?? 'Apple Team ID')}
                          </label>
                          <FieldStatusBadge
                            field={apnsTeamIdField}
                            testId={`field-status-${APNS_TEAM_ID_KEY}`}
                          />
                        </div>
                        <Input
                          id={`${baseId}-apns-team-id`}
                          type="text"
                          value={getTextOrCurrentValue(APNS_TEAM_ID_KEY, apnsTeamIdField)}
                          disabled={apnsReadonly || saveMutation.isPending}
                          onChange={(e) => setDraft(APNS_TEAM_ID_KEY, e.target.value)}
                          placeholder="9876543210"
                          autoComplete="off"
                          data-testid="input-APNS_TEAM_ID"
                        />
                      </div>
                    </div>

                    <div className="space-y-1">
                      <div className="flex flex-wrap items-center justify-between gap-1.5">
                        <label
                          htmlFor={`${baseId}-apns-private-key`}
                          className="text-xs font-medium text-[var(--color-text-secondary)]"
                        >
                          {isZh
                            ? (apnsPrivateKeyField?.label_zh ?? 'APNs .p8 私钥（PEM）')
                            : (apnsPrivateKeyField?.label_en ?? 'APNs .p8 Private Key (PEM)')}
                        </label>
                        <div className="flex items-center gap-1.5">
                          {!apnsReadonly && (
                            <Button
                              type="button"
                              variant="ghost"
                              size="sm"
                              disabled={saveMutation.isPending}
                              onClick={() => setApnsPrivateKeyRevealed((v) => !v)}
                              aria-pressed={apnsPrivateKeyRevealed}
                              aria-label={
                                apnsPrivateKeyRevealed
                                  ? t('settings:dalton.deploymentCredentials.hideSecret')
                                  : t('settings:dalton.deploymentCredentials.showSecret')
                              }
                              data-testid="toggle-apns-private-key-visibility"
                              className="h-6 gap-1 px-1.5 text-xs text-[var(--color-text-tertiary)]"
                            >
                              {apnsPrivateKeyRevealed ? (
                                <EyeOff className="h-3.5 w-3.5" />
                              ) : (
                                <Eye className="h-3.5 w-3.5" />
                              )}
                              <span>
                                {apnsPrivateKeyRevealed
                                  ? t('settings:dalton.deploymentCredentials.hideSecret')
                                  : t('settings:dalton.deploymentCredentials.showSecret')}
                              </span>
                            </Button>
                          )}
                          <FieldStatusBadge
                            field={apnsPrivateKeyField}
                            testId={`field-status-${APNS_PRIVATE_KEY_KEY}`}
                          />
                        </div>
                      </div>
                      <Textarea
                        id={`${baseId}-apns-private-key`}
                        rows={4}
                        value={getDraftValue(APNS_PRIVATE_KEY_KEY)}
                        disabled={apnsReadonly || saveMutation.isPending}
                        onChange={(e) => setDraft(APNS_PRIVATE_KEY_KEY, e.target.value)}
                        placeholder={resolveFieldPlaceholder(apnsPrivateKeyField, {
                          readonly: apnsReadonly,
                          secret: true,
                          emptyPlaceholder:
                            '-----BEGIN PRIVATE KEY-----\n...\n-----END PRIVATE KEY-----',
                          t,
                        })}
                        autoComplete="off"
                        spellCheck={false}
                        style={apnsPrivateKeyRevealed ? undefined : MASKED_TEXTAREA_STYLE}
                        data-masked={apnsPrivateKeyRevealed ? 'false' : 'true'}
                        className="font-mono text-xs"
                        data-testid="input-APNS_PRIVATE_KEY"
                      />
                    </div>

                    <div className="space-y-1">
                      <div className="flex flex-wrap items-center justify-between gap-1.5">
                        <label
                          htmlFor={`${baseId}-apns-bundle-ids`}
                          className="text-xs font-medium text-[var(--color-text-secondary)]"
                        >
                          {isZh
                            ? (apnsBundleIdsField?.label_zh ?? '允许推送的客户端 Bundle ID 列表')
                            : (apnsBundleIdsField?.label_en ?? 'Allowed APNs Bundle IDs')}
                        </label>
                        <FieldStatusBadge
                          field={apnsBundleIdsField}
                          testId={`field-status-${APNS_BUNDLE_IDS_KEY}`}
                        />
                      </div>
                      <Input
                        id={`${baseId}-apns-bundle-ids`}
                        type="text"
                        value={getTextOrCurrentValue(APNS_BUNDLE_IDS_KEY, apnsBundleIdsField)}
                        disabled={apnsReadonly || saveMutation.isPending}
                        onChange={(e) => setDraft(APNS_BUNDLE_IDS_KEY, e.target.value)}
                        placeholder="com.example.app"
                        autoComplete="off"
                        data-testid="input-APNS_BUNDLE_IDS"
                      />
                    </div>

                    <div className="flex flex-wrap items-center gap-2">
                      <Button
                        type="button"
                        size="sm"
                        disabled={
                          apnsReadonly || isGroupDraftStale('apns') || saveMutation.isPending
                        }
                        onClick={handleSaveApns}
                        data-testid="save-apns-btn"
                      >
                        {t('settings:dalton.deploymentCredentials.saveGroup')}
                      </Button>
                      {apnsSource === 'saved' && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          disabled={isGroupDraftStale('apns') || saveMutation.isPending}
                          onClick={handleClearApns}
                          data-testid="clear-apns-btn"
                        >
                          {t('settings:dalton.deploymentCredentials.clearGroup')}
                        </Button>
                      )}
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>
        </DaltonSettingsCard>
      )}

      {/* ── Batch 3 · Card F: Channel Bots & Notification Delivery (`channels`, EVERFLOW only) ── */}
      {hasChannelsSection && (
        <DaltonSettingsCard
          id="deployment-credentials-channels"
          testId="channels-card"
          title={t('settings:dalton.deploymentCredentials.cardFTitle')}
          description={t('settings:dalton.deploymentCredentials.cardFDesc')}
        >
          <div className="space-y-5">
            {/* Sub-section 1: Channel capability tri-state toggles (4 fields) */}
            <div className="space-y-3" data-testid="channels-capabilities-section">
              <div>
                <div className="text-xs font-medium text-[var(--color-text-primary)]">
                  {t('settings:dalton.deploymentCredentials.channelsCapabilitiesTitle')}
                </div>
                <p className="text-xs text-[var(--color-text-tertiary)]">
                  {t('settings:dalton.deploymentCredentials.channelsCapabilitiesDesc')}
                </p>
              </div>
              <div className="divide-y divide-[var(--color-border-muted)]">
                {CHANNEL_CAPABILITY_TOGGLE_KEYS.map((key) => {
                  const isMasterGateway = key === DALTON_CAP_CHANNEL_GATEWAY_KEY;
                  if (!isMasterGateway && !channelGatewayReady) {
                    return null;
                  }
                  const fallbackLabel: Record<string, [string, string]> = {
                    [DALTON_CAP_CHANNEL_FEISHU_KEY]: ['飞书渠道', 'Feishu Channel'],
                    [DALTON_CAP_CHANNEL_DISCORD_KEY]: ['Discord 渠道', 'Discord Channel'],
                    [DALTON_CAP_CHANNEL_WEIXIN_KEY]: ['微信渠道', 'Weixin Channel'],
                  };
                  const field = isMasterGateway
                    ? findField(fields, key)
                    : resolveSubordinateField(
                        key,
                        'channels',
                        fallbackLabel[key]?.[0] ?? key,
                        fallbackLabel[key]?.[1] ?? key,
                        'boolean',
                        'gateway_hint',
                        3,
                      );
                  if (!field) return null;
                  const label = isZh ? field.label_zh : field.label_en;
                  const serverChecked = Boolean(field.effective_value);
                  const checked = key in capDrafts ? capDrafts[key] : serverChecked;
                  const feishuPrereqBlocked =
                    key === DALTON_CAP_CHANNEL_FEISHU_KEY &&
                    !checked &&
                    (!channelGatewayReady || !feishuAppCredentialsReady);
                  const prereqBlocked = feishuPrereqBlocked;
                  const disabled = field.readonly || prereqBlocked || saveMutation.isPending;

                  return (
                    <div
                      key={key}
                      className="settings-row is-inline py-3 first:pt-0 last:pb-0"
                      data-testid={`switch-row-${key}`}
                    >
                      <div className="settings-row-text">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="settings-row-label">{label}</span>
                          <DaltonStatusBadge
                            tone={SOURCE_TONE[field.source]}
                            label={sourceBadgeLabel(field.source, t)}
                            testId={`source-badge-${key}`}
                          />
                        </div>
                        {field.source === 'env' && (
                          <p className="settings-row-desc">
                            {t('settings:dalton.deploymentCredentials.envLockedHint')}
                          </p>
                        )}
                        {key === DALTON_CAP_CHANNEL_DISCORD_KEY && channelDiscordDraftEnabled && (
                          <p
                            className="settings-row-desc"
                            data-testid="channel-discord-draft-expand-hint"
                          >
                            {t('settings:dalton.deploymentCredentials.draftSwitchPendingHint')}
                          </p>
                        )}
                        {feishuPrereqBlocked && (
                          <p
                            className="settings-row-desc"
                            data-testid="channel-feishu-prereq-hint"
                          >
                            {t('settings:dalton.deploymentCredentials.channelFeishuPrereqHint')}
                          </p>
                        )}
                      </div>
                      <div className="settings-row-control flex items-center gap-2">
                        {field.source === 'saved' && (
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            disabled={saveMutation.isPending}
                            onClick={() => handleResetBoolean(field)}
                            data-testid={`reset-switch-${key}`}
                          >
                            {t('settings:dalton.deploymentCredentials.restoreDefault')}
                          </Button>
                        )}
                        <ToggleSwitch
                          id={`${baseId}-sw-${key}`}
                          checked={checked}
                          disabled={disabled}
                          ariaLabel={label}
                          onChange={() => setCapDraftToggle(key, !checked, serverChecked)}
                        />
                      </div>
                    </div>
                  );
                })}
              </div>

              {hasDirtyChannelCapDrafts && (
                <div
                  className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-[var(--color-border-muted)] bg-[var(--color-surface-subtle)] px-3 py-2"
                  data-testid="channels-switch-draft-notice"
                >
                  <span className="text-xs text-[var(--color-text-secondary)]">
                    {channelGatewayReady
                      ? t('settings:dalton.deploymentCredentials.draftSwitchPendingHint')
                      : t('settings:dalton.deploymentCredentials.draftSwitchCollapsePendingHint')}
                  </span>
                  <div className="flex items-center gap-2">
                    <Button
                      type="button"
                      size="sm"
                      disabled={saveMutation.isPending}
                      onClick={handleSaveChannelCapDrafts}
                      data-testid="save-channel-caps-btn"
                    >
                      {t('settings:dalton.deploymentCredentials.saveSwitchDraft')}
                    </Button>
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      disabled={saveMutation.isPending}
                      onClick={handleCancelChannelCapDrafts}
                      data-testid="cancel-channel-caps-btn"
                    >
                      {t('settings:dalton.deploymentCredentials.cancelSwitchDraft')}
                    </Button>
                  </div>
                </div>
              )}
            </div>

            {channelGatewayReady && (
              <>
                <hr className="border-[var(--color-border-muted)]" />

                {/* Sub-section 2: Pure backend immediate channel settings (3 fields) */}
                <div className="space-y-4" data-testid="channels-backend-runtime-section">
                  <div>
                    <div className="text-xs font-medium text-[var(--color-text-primary)]">
                      {t('settings:dalton.deploymentCredentials.channelsBackendRuntimeTitle')}
                    </div>
                    <p className="text-xs text-[var(--color-text-tertiary)]">
                      {t('settings:dalton.deploymentCredentials.channelsBackendRuntimeDesc')}
                    </p>
                  </div>

                  {effectiveNotifyViaGatewayField && (
                    <div
                      className="settings-row is-inline"
                      data-testid={`switch-row-${DALTON_NOTIFY_VIA_GATEWAY_KEY}`}
                    >
                      <div className="settings-row-text">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="settings-row-label">
                            {isZh
                              ? effectiveNotifyViaGatewayField.label_zh
                              : effectiveNotifyViaGatewayField.label_en}
                          </span>
                          <DaltonStatusBadge
                            tone={SOURCE_TONE[effectiveNotifyViaGatewayField.source]}
                            label={sourceBadgeLabel(effectiveNotifyViaGatewayField.source, t)}
                            testId={`source-badge-${DALTON_NOTIFY_VIA_GATEWAY_KEY}`}
                          />
                        </div>
                        {effectiveNotifyViaGatewayField.source === 'env' && (
                          <p className="settings-row-desc">
                            {t('settings:dalton.deploymentCredentials.envLockedHint')}
                          </p>
                        )}
                      </div>
                      <div className="settings-row-control flex items-center gap-2">
                        {effectiveNotifyViaGatewayField.source === 'saved' && (
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            disabled={saveMutation.isPending}
                            onClick={() => handleResetBoolean(effectiveNotifyViaGatewayField)}
                            data-testid={`reset-switch-${DALTON_NOTIFY_VIA_GATEWAY_KEY}`}
                          >
                            {t('settings:dalton.deploymentCredentials.restoreDefault')}
                          </Button>
                        )}
                        <ToggleSwitch
                          id={`${baseId}-sw-${DALTON_NOTIFY_VIA_GATEWAY_KEY}`}
                          checked={Boolean(effectiveNotifyViaGatewayField.effective_value)}
                          disabled={
                            effectiveNotifyViaGatewayField.readonly || saveMutation.isPending
                          }
                          ariaLabel={
                            isZh
                              ? effectiveNotifyViaGatewayField.label_zh
                              : effectiveNotifyViaGatewayField.label_en
                          }
                          onChange={() =>
                            handleToggleBoolean(
                              effectiveNotifyViaGatewayField,
                              !effectiveNotifyViaGatewayField.effective_value,
                            )
                          }
                        />
                      </div>
                    </div>
                  )}

                  <div className="grid gap-4 sm:grid-cols-2">
                    {effectiveFeishuSendCardTimeoutField && (
                      <div
                        className="space-y-1.5"
                        data-testid={`row-${FEISHU_SEND_CARD_TIMEOUT_S_KEY}`}
                      >
                        <div className="flex flex-wrap items-center justify-between gap-1.5">
                          <label
                            htmlFor={`${baseId}-${FEISHU_SEND_CARD_TIMEOUT_S_KEY}`}
                            className="text-xs font-medium text-[var(--color-text-secondary)]"
                          >
                            {isZh
                              ? effectiveFeishuSendCardTimeoutField.label_zh
                              : effectiveFeishuSendCardTimeoutField.label_en}
                          </label>
                          <DaltonStatusBadge
                            tone={SOURCE_TONE[effectiveFeishuSendCardTimeoutField.source]}
                            dot
                            label={sourceBadgeLabel(effectiveFeishuSendCardTimeoutField.source, t)}
                            testId={`source-badge-${FEISHU_SEND_CARD_TIMEOUT_S_KEY}`}
                          />
                        </div>
                        {effectiveFeishuSendCardTimeoutField.source === 'env' && (
                          <EnvLockedHint
                            testId={`env-locked-notice-${FEISHU_SEND_CARD_TIMEOUT_S_KEY}`}
                          />
                        )}
                        {renderStaleDraftBanner('feishu_send_card_timeout')}
                        <div className="flex flex-wrap items-center gap-2">
                          <Input
                            id={`${baseId}-${FEISHU_SEND_CARD_TIMEOUT_S_KEY}`}
                            type="text"
                            value={getTextOrCurrentValue(
                              FEISHU_SEND_CARD_TIMEOUT_S_KEY,
                              effectiveFeishuSendCardTimeoutField,
                            )}
                            disabled={
                              effectiveFeishuSendCardTimeoutField.readonly || saveMutation.isPending
                            }
                            onChange={(e) =>
                              setDraft(FEISHU_SEND_CARD_TIMEOUT_S_KEY, e.target.value)
                            }
                            placeholder="15"
                            autoComplete="off"
                            className="flex-1 min-w-[120px]"
                            data-testid={`input-${FEISHU_SEND_CARD_TIMEOUT_S_KEY}`}
                          />
                          <Button
                            type="button"
                            size="sm"
                            disabled={
                              effectiveFeishuSendCardTimeoutField.readonly ||
                              isGroupDraftStale('feishu_send_card_timeout') ||
                              saveMutation.isPending ||
                              !(FEISHU_SEND_CARD_TIMEOUT_S_KEY in drafts)
                            }
                            onClick={() =>
                              handleSaveSingleText(
                                FEISHU_SEND_CARD_TIMEOUT_S_KEY,
                                'feishu_send_card_timeout',
                                effectiveFeishuSendCardTimeoutField,
                              )
                            }
                            data-testid={`save-${FEISHU_SEND_CARD_TIMEOUT_S_KEY}-btn`}
                          >
                            {t('settings:dalton.deploymentCredentials.saveSetting')}
                          </Button>
                          {effectiveFeishuSendCardTimeoutField.source === 'saved' && (
                            <Button
                              type="button"
                              variant="ghost"
                              size="sm"
                              disabled={
                                isGroupDraftStale('feishu_send_card_timeout') ||
                                saveMutation.isPending
                              }
                              onClick={() =>
                                handleClearSingleKey(
                                  FEISHU_SEND_CARD_TIMEOUT_S_KEY,
                                  'feishu_send_card_timeout',
                                )
                              }
                              data-testid={`clear-${FEISHU_SEND_CARD_TIMEOUT_S_KEY}-btn`}
                            >
                              {t('settings:dalton.deploymentCredentials.restoreDefault')}
                            </Button>
                          )}
                        </div>
                        <p className="text-xs text-[var(--color-text-tertiary)]">
                          {t('settings:dalton.deploymentCredentials.feishuSendCardTimeoutHint')}
                        </p>
                      </div>
                    )}

                    {effectiveWeixinMaxAccountsField && (
                      <div
                        className="space-y-1.5"
                        data-testid={`row-${DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY}`}
                      >
                        <div className="flex flex-wrap items-center justify-between gap-1.5">
                          <label
                            htmlFor={`${baseId}-${DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY}`}
                            className="text-xs font-medium text-[var(--color-text-secondary)]"
                          >
                            {isZh
                              ? effectiveWeixinMaxAccountsField.label_zh
                              : effectiveWeixinMaxAccountsField.label_en}
                          </label>
                          <DaltonStatusBadge
                            tone={SOURCE_TONE[effectiveWeixinMaxAccountsField.source]}
                            dot
                            label={sourceBadgeLabel(effectiveWeixinMaxAccountsField.source, t)}
                            testId={`source-badge-${DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY}`}
                          />
                        </div>
                        {effectiveWeixinMaxAccountsField.source === 'env' && (
                          <EnvLockedHint
                            testId={`env-locked-notice-${DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY}`}
                          />
                        )}
                        {renderStaleDraftBanner('weixin_max_accounts')}
                        <div className="flex flex-wrap items-center gap-2">
                          <Input
                            id={`${baseId}-${DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY}`}
                            type="text"
                            value={getTextOrCurrentValue(
                              DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY,
                              effectiveWeixinMaxAccountsField,
                            )}
                            disabled={
                              effectiveWeixinMaxAccountsField.readonly || saveMutation.isPending
                            }
                            onChange={(e) =>
                              setDraft(DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY, e.target.value)
                            }
                            placeholder="50"
                            autoComplete="off"
                            className="flex-1 min-w-[120px]"
                            data-testid={`input-${DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY}`}
                          />
                          <Button
                            type="button"
                            size="sm"
                            disabled={
                              effectiveWeixinMaxAccountsField.readonly ||
                              isGroupDraftStale('weixin_max_accounts') ||
                              saveMutation.isPending ||
                              !(DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY in drafts)
                            }
                            onClick={() =>
                              handleSaveSingleText(
                                DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY,
                                'weixin_max_accounts',
                                effectiveWeixinMaxAccountsField,
                              )
                            }
                            data-testid={`save-${DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY}-btn`}
                          >
                            {t('settings:dalton.deploymentCredentials.saveSetting')}
                          </Button>
                          {effectiveWeixinMaxAccountsField.source === 'saved' && (
                            <Button
                              type="button"
                              variant="ghost"
                              size="sm"
                              disabled={
                                isGroupDraftStale('weixin_max_accounts') || saveMutation.isPending
                              }
                              onClick={() =>
                                handleClearSingleKey(
                                  DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY,
                                  'weixin_max_accounts',
                                )
                              }
                              data-testid={`clear-${DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS_KEY}-btn`}
                            >
                              {t('settings:dalton.deploymentCredentials.restoreDefault')}
                            </Button>
                          )}
                        </div>
                        <p className="text-xs text-[var(--color-text-tertiary)]">
                          {t('settings:dalton.deploymentCredentials.weixinMaxConcurrentAccountsHint')}
                        </p>
                      </div>
                    )}
                  </div>
                </div>

                {showDiscordBotSection && <hr className="border-[var(--color-border-muted)]" />}
              </>
            )}

            {/* Sub-section 3: Discord Bot credential group (`discord_bot`, 2 fields) */}
            {showDiscordBotSection && (
              <div className="space-y-3" data-testid="discord-bot-section">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <div className="text-xs font-medium text-[var(--color-text-primary)]">
                      {t('settings:dalton.deploymentCredentials.discordBotGroupTitle')}
                    </div>
                    <p className="text-xs text-[var(--color-text-tertiary)]">
                      {t('settings:dalton.deploymentCredentials.discordBotGroupDesc')}
                    </p>
                  </div>
                  <DaltonStatusBadge
                    tone={SOURCE_TONE[discordBotSource]}
                    dot
                    label={sourceBadgeLabel(discordBotSource, t)}
                    testId="discord-bot-source-badge"
                  />
                </div>

                {discordBotSource === 'env' && (
                  <EnvLockedHint testId="discord-bot-env-locked-notice" />
                )}

                {renderStaleDraftBanner('discord_bot')}

                <div className="grid gap-3 sm:grid-cols-2">
                  <div className="space-y-1">
                    <div className="flex flex-wrap items-center justify-between gap-1.5">
                      <label
                        htmlFor={`${baseId}-discord-bot-token`}
                        className="text-xs font-medium text-[var(--color-text-secondary)]"
                      >
                        {isZh
                          ? (discordBotTokenField?.label_zh ?? 'Discord 机器人令牌（Bot Token）')
                          : (discordBotTokenField?.label_en ?? 'Discord Bot Token')}
                      </label>
                      <FieldStatusBadge
                        field={discordBotTokenField}
                        testId={`field-status-${DALTON_DISCORD_BOT_TOKEN_KEY}`}
                      />
                    </div>
                    <Input
                      id={`${baseId}-discord-bot-token`}
                      type="password"
                      value={getDraftValue(DALTON_DISCORD_BOT_TOKEN_KEY)}
                      disabled={discordBotReadonly || discordBotProbing || saveMutation.isPending}
                      onChange={(e) => setDraft(DALTON_DISCORD_BOT_TOKEN_KEY, e.target.value)}
                      placeholder={resolveFieldPlaceholder(discordBotTokenField, {
                        readonly: discordBotReadonly,
                        secret: true,
                        emptyPlaceholder: t(
                          'settings:dalton.deploymentCredentials.secretEmptyPlaceholder',
                        ),
                        t,
                      })}
                      autoComplete="new-password"
                      data-testid="input-DALTON_DISCORD_BOT_TOKEN"
                    />
                  </div>
                  <div className="space-y-1">
                    <div className="flex flex-wrap items-center justify-between gap-1.5">
                      <label
                        htmlFor={`${baseId}-discord-app-id`}
                        className="text-xs font-medium text-[var(--color-text-secondary)]"
                      >
                        {isZh
                          ? (discordAppIdField?.label_zh ??
                            'Discord 应用 ID（Application ID，选填）')
                          : (discordAppIdField?.label_en ?? 'Discord Application ID (Optional)')}
                      </label>
                      <FieldStatusBadge
                        field={discordAppIdField}
                        testId={`field-status-${DALTON_DISCORD_APPLICATION_ID_KEY}`}
                      />
                    </div>
                    <Input
                      id={`${baseId}-discord-app-id`}
                      type="text"
                      value={getTextOrCurrentValue(
                        DALTON_DISCORD_APPLICATION_ID_KEY,
                        discordAppIdField,
                      )}
                      disabled={discordBotReadonly || discordBotProbing || saveMutation.isPending}
                      onChange={(e) =>
                        setDraft(DALTON_DISCORD_APPLICATION_ID_KEY, e.target.value)
                      }
                      placeholder={t(
                        'settings:dalton.deploymentCredentials.discordAppIdOptionalPlaceholder',
                      )}
                      autoComplete="off"
                      data-testid="input-DALTON_DISCORD_APPLICATION_ID"
                    />
                  </div>
                </div>

                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    type="button"
                    size="sm"
                    disabled={
                      discordBotReadonly ||
                      isGroupDraftStale('discord_bot') ||
                      discordBotProbing ||
                      saveMutation.isPending
                    }
                    onClick={handleSaveDiscordBot}
                    data-testid="save-discord-bot-btn"
                  >
                    {t('settings:dalton.deploymentCredentials.saveGroup')}
                  </Button>
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={probingTarget !== null || saveMutation.isPending}
                    onClick={() => {
                      void handleProbeDiscordBot();
                    }}
                    data-testid="test-discord-bot-btn"
                    className="gap-1.5"
                  >
                    {discordBotProbing ? (
                      <Loader
                        size={12}
                        label={t('settings:dalton.deploymentCredentials.testing')}
                      />
                    ) : (
                      <FlaskConical className="h-3.5 w-3.5" />
                    )}
                    <span>{t('settings:dalton.deploymentCredentials.testConnectivity')}</span>
                  </Button>
                  {discordBotSource === 'saved' && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      disabled={
                        isGroupDraftStale('discord_bot') ||
                        discordBotProbing ||
                        saveMutation.isPending
                      }
                      onClick={handleClearDiscordBot}
                      data-testid="clear-discord-bot-btn"
                    >
                      {t('settings:dalton.deploymentCredentials.clearGroup')}
                    </Button>
                  )}
                </div>

                {discordBotProbe && (
                  <DaltonInlineNotice
                    tone={formatProbeMessage(discordBotProbe, t).tone}
                    testId="discord-bot-probe-result"
                  >
                    {formatProbeMessage(discordBotProbe, t).text}
                  </DaltonInlineNotice>
                )}
                {discordBotProbeError && (
                  <DaltonInlineNotice tone="error" testId="discord-bot-probe-error">
                    {discordBotProbeError}
                  </DaltonInlineNotice>
                )}
              </div>
            )}

            {channelGatewayReady && (
              <>
                <hr className="border-[var(--color-border-muted)]" />

                {/* Sub-section 4: Gateway runtime settings & status feedback toggles (8 fields, gateway_hint) */}
                <div className="space-y-4" data-testid="channels-gateway-runtime-section">
                  <div>
                    <div className="text-xs font-medium text-[var(--color-text-primary)]">
                      {t('settings:dalton.deploymentCredentials.channelsGatewayRuntimeTitle')}
                    </div>
                    <p className="text-xs text-[var(--color-text-tertiary)]">
                      {t('settings:dalton.deploymentCredentials.channelsGatewayRuntimeDesc')}
                    </p>
                  </div>

                  {effectiveWebBaseUrlField && (
                    <div className="space-y-1.5" data-testid={`row-${WEB_BASE_URL_KEY}`}>
                      <div className="flex flex-wrap items-center justify-between gap-1.5">
                        <label
                          htmlFor={`${baseId}-${WEB_BASE_URL_KEY}`}
                          className="text-xs font-medium text-[var(--color-text-secondary)]"
                        >
                          {isZh
                            ? effectiveWebBaseUrlField.label_zh
                            : effectiveWebBaseUrlField.label_en}
                        </label>
                        <DaltonStatusBadge
                          tone={SOURCE_TONE[effectiveWebBaseUrlField.source]}
                          dot
                          label={sourceBadgeLabel(effectiveWebBaseUrlField.source, t)}
                          testId={`source-badge-${WEB_BASE_URL_KEY}`}
                        />
                      </div>
                      {effectiveWebBaseUrlField.source === 'env' && (
                        <EnvLockedHint testId={`env-locked-notice-${WEB_BASE_URL_KEY}`} />
                      )}
                      {renderStaleDraftBanner('web_base_url')}
                      <div className="flex flex-wrap items-center gap-2">
                        <Input
                          id={`${baseId}-${WEB_BASE_URL_KEY}`}
                          type="url"
                          value={getTextOrCurrentValue(WEB_BASE_URL_KEY, effectiveWebBaseUrlField)}
                          disabled={effectiveWebBaseUrlField.readonly || saveMutation.isPending}
                          onChange={(e) => setDraft(WEB_BASE_URL_KEY, e.target.value)}
                          placeholder="https://app.example.com"
                          autoComplete="off"
                          className="flex-1 min-w-[200px]"
                          data-testid={`input-${WEB_BASE_URL_KEY}`}
                        />
                        <Button
                          type="button"
                          size="sm"
                          disabled={
                            effectiveWebBaseUrlField.readonly ||
                            isGroupDraftStale('web_base_url') ||
                            saveMutation.isPending ||
                            !(WEB_BASE_URL_KEY in drafts)
                          }
                          onClick={() =>
                            handleSaveSingleText(
                              WEB_BASE_URL_KEY,
                              'web_base_url',
                              effectiveWebBaseUrlField,
                            )
                          }
                          data-testid={`save-${WEB_BASE_URL_KEY}-btn`}
                        >
                          {t('settings:dalton.deploymentCredentials.saveSetting')}
                        </Button>
                        {effectiveWebBaseUrlField.source === 'saved' && (
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            disabled={isGroupDraftStale('web_base_url') || saveMutation.isPending}
                            onClick={() => handleClearSingleKey(WEB_BASE_URL_KEY, 'web_base_url')}
                            data-testid={`clear-${WEB_BASE_URL_KEY}-btn`}
                          >
                            {t('settings:dalton.deploymentCredentials.restoreDefault')}
                          </Button>
                        )}
                      </div>
                      <p className="text-xs text-[var(--color-text-tertiary)]">
                        {t('settings:dalton.deploymentCredentials.webBaseUrlHint')}
                      </p>
                    </div>
                  )}

                  {(channelFeishuEffectiveEnabled ||
                    channelDiscordEffectiveEnabled ||
                    channelWeixinEffectiveEnabled) && (
                    <div className="space-y-2">
                      <div className="text-xs font-medium text-[var(--color-text-secondary)]">
                        {t('settings:dalton.deploymentCredentials.channelsGatewaySwitchesTitle')}
                      </div>
                      <div className="divide-y divide-[var(--color-border-muted)]">
                        {CHANNEL_GATEWAY_ADAPTER_TOGGLE_KEYS.map((key) => {
                          const enabledByDraft =
                            (key === DALTON_FEISHU_ENABLED_KEY && channelFeishuEffectiveEnabled) ||
                            (key === DALTON_DISCORD_ENABLED_KEY &&
                              channelDiscordEffectiveEnabled) ||
                            (key === DALTON_WEIXIN_ENABLED_KEY && channelWeixinEffectiveEnabled);
                          if (!enabledByDraft) return null;
                          const adapterFallback: Record<string, [string, string]> = {
                            [DALTON_FEISHU_ENABLED_KEY]: ['飞书渠道适配器', 'Feishu Channel Adapter'],
                            [DALTON_DISCORD_ENABLED_KEY]: [
                              'Discord 渠道适配器',
                              'Discord Channel Adapter',
                            ],
                            [DALTON_WEIXIN_ENABLED_KEY]: ['微信渠道适配器', 'Weixin Channel Adapter'],
                          };
                          const field = resolveSubordinateField(
                            key,
                            'channels',
                            adapterFallback[key]?.[0] ?? key,
                            adapterFallback[key]?.[1] ?? key,
                            'boolean',
                            'gateway_hint',
                            3,
                          );
                          const label = isZh ? field.label_zh : field.label_en;
                          const checked = Boolean(field.effective_value);
                          return (
                            <div
                              key={key}
                              className="settings-row is-inline py-3 first:pt-0 last:pb-0"
                              data-testid={`switch-row-${key}`}
                            >
                              <div className="settings-row-text">
                                <div className="flex flex-wrap items-center gap-2">
                                  <span className="settings-row-label">{label}</span>
                                  <DaltonStatusBadge
                                    tone={SOURCE_TONE[field.source]}
                                    label={sourceBadgeLabel(field.source, t)}
                                    testId={`source-badge-${key}`}
                                  />
                                </div>
                                {field.source === 'env' && (
                                  <p className="settings-row-desc">
                                    {t('settings:dalton.deploymentCredentials.envLockedHint')}
                                  </p>
                                )}
                              </div>
                              <div className="settings-row-control flex items-center gap-2">
                                {field.source === 'saved' && (
                                  <Button
                                    type="button"
                                    variant="ghost"
                                    size="sm"
                                    disabled={saveMutation.isPending}
                                    onClick={() => handleResetBoolean(field)}
                                    data-testid={`reset-switch-${key}`}
                                  >
                                    {t('settings:dalton.deploymentCredentials.restoreDefault')}
                                  </Button>
                                )}
                                <ToggleSwitch
                                  id={`${baseId}-sw-${key}`}
                                  checked={checked}
                                  disabled={field.readonly || saveMutation.isPending}
                                  ariaLabel={label}
                                  onChange={() => handleToggleBoolean(field, !checked)}
                                />
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  )}

                  <div className="space-y-2">
                    <div className="text-xs font-medium text-[var(--color-text-secondary)]">
                      {t('settings:dalton.deploymentCredentials.channelsStatusFeedbackTitle')}
                    </div>
                    <div className="divide-y divide-[var(--color-border-muted)]">
                      {CHANNEL_STATUS_FEEDBACK_TOGGLE_KEYS.map((key) => {
                        const enabledByDraft =
                          key === DALTON_STATUS_FEEDBACK_ENABLED_KEY ||
                          (key === DALTON_FEISHU_STATUS_FEEDBACK_ENABLED_KEY &&
                            channelFeishuEffectiveEnabled) ||
                          (key === DALTON_DISCORD_STATUS_FEEDBACK_ENABLED_KEY &&
                            channelDiscordEffectiveEnabled) ||
                          (key === DALTON_WEIXIN_STATUS_FEEDBACK_ENABLED_KEY &&
                            channelWeixinEffectiveEnabled);
                        if (!enabledByDraft) return null;
                        const fbFallback: Record<string, [string, string]> = {
                          [DALTON_STATUS_FEEDBACK_ENABLED_KEY]: [
                            '任务状态反馈总开关',
                            'Status Feedback Master Switch',
                          ],
                          [DALTON_FEISHU_STATUS_FEEDBACK_ENABLED_KEY]: [
                            '飞书任务状态反馈',
                            'Feishu Status Feedback',
                          ],
                          [DALTON_DISCORD_STATUS_FEEDBACK_ENABLED_KEY]: [
                            'Discord 任务状态反馈',
                            'Discord Status Feedback',
                          ],
                          [DALTON_WEIXIN_STATUS_FEEDBACK_ENABLED_KEY]: [
                            '微信任务状态反馈',
                            'Weixin Status Feedback',
                          ],
                        };
                        const field = resolveSubordinateField(
                          key,
                          'channels',
                          fbFallback[key]?.[0] ?? key,
                          fbFallback[key]?.[1] ?? key,
                          'boolean',
                          'gateway_hint',
                          3,
                        );
                        const label = isZh ? field.label_zh : field.label_en;
                        const checked = Boolean(field.effective_value);
                        return (
                          <div
                            key={key}
                            className="settings-row is-inline py-3 first:pt-0 last:pb-0"
                            data-testid={`switch-row-${key}`}
                          >
                            <div className="settings-row-text">
                              <div className="flex flex-wrap items-center gap-2">
                                <span className="settings-row-label">{label}</span>
                                <DaltonStatusBadge
                                  tone={SOURCE_TONE[field.source]}
                                  label={sourceBadgeLabel(field.source, t)}
                                  testId={`source-badge-${key}`}
                                />
                              </div>
                              {field.source === 'env' && (
                                <p className="settings-row-desc">
                                  {t('settings:dalton.deploymentCredentials.envLockedHint')}
                                </p>
                              )}
                            </div>
                            <div className="settings-row-control flex items-center gap-2">
                              {field.source === 'saved' && (
                                <Button
                                  type="button"
                                  variant="ghost"
                                  size="sm"
                                  disabled={saveMutation.isPending}
                                  onClick={() => handleResetBoolean(field)}
                                  data-testid={`reset-switch-${key}`}
                                >
                                  {t('settings:dalton.deploymentCredentials.restoreDefault')}
                                </Button>
                              )}
                              <ToggleSwitch
                                id={`${baseId}-sw-${key}`}
                                checked={checked}
                                disabled={field.readonly || saveMutation.isPending}
                                ariaLabel={label}
                                onChange={() => handleToggleBoolean(field, !checked)}
                              />
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  </div>
                </div>
              </>
            )}
          </div>
        </DaltonSettingsCard>
      )}

      {/* ── Batch 4 · Card G: Fallback LLMs, Vector Embeddings & Audio Transcription (`llm_embedding_asr`) ── */}
      {hasLlmEmbeddingAsrSection && (
        <DaltonSettingsCard
          id="deployment-credentials-llm-embedding-asr"
          testId="llm-embedding-asr-card"
          title={t('settings:dalton.deploymentCredentials.cardGTitle')}
          description={t('settings:dalton.deploymentCredentials.cardGDesc')}
        >
          <div className="space-y-4">
            {/* Sub-section 1: Dynamic deployment-level fallback LLM provider keys */}
            <div
              className="rounded-md border border-[var(--color-border-muted)]"
              data-testid="llm-fallback-section"
            >
              <button
                type="button"
                onClick={() => setLlmFallbackOpen((open) => !open)}
                aria-expanded={llmFallbackOpen}
                data-testid="toggle-llm-fallback-section"
                className="flex w-full items-center justify-between gap-2 px-3 py-2.5 text-left"
              >
                <div className="flex items-center gap-2">
                  {llmFallbackOpen ? (
                    <ChevronDown className="h-4 w-4 text-[var(--color-text-tertiary)]" />
                  ) : (
                    <ChevronRight className="h-4 w-4 text-[var(--color-text-tertiary)]" />
                  )}
                  <span className="text-xs font-medium text-[var(--color-text-primary)]">
                    {t('settings:dalton.deploymentCredentials.llmFallbackSectionTitle')}
                  </span>
                </div>
                <DaltonStatusBadge
                  tone={modelCatalogAvailable ? 'neutral' : 'warning'}
                  label={
                    modelCatalogAvailable
                      ? `${llmFallbackFields.length}`
                      : t('settings:dalton.deploymentCredentials.llmCatalogUnavailableBadge')
                  }
                  testId="llm-fallback-count-badge"
                />
              </button>

              {llmFallbackOpen && (
                <div
                  className="space-y-4 border-t border-[var(--color-border-muted)] p-3"
                  data-testid="llm-fallback-body"
                >
                  {!modelCatalogAvailable ? (
                    <DaltonInlineNotice tone="warning" testId="llm-catalog-unavailable-notice">
                      {t('settings:dalton.deploymentCredentials.llmCatalogUnavailableNotice')}
                    </DaltonInlineNotice>
                  ) : (
                    <>
                      <DaltonInlineNotice tone="info" testId="llm-fallback-desc-notice">
                        {t('settings:dalton.deploymentCredentials.llmFallbackSectionDesc')}
                      </DaltonInlineNotice>

                      {llmFallbackFields.length === 0 ? (
                        <p
                          className="text-xs text-[var(--color-text-tertiary)]"
                          data-testid="llm-fallback-empty-hint"
                        >
                          {t('settings:dalton.deploymentCredentials.llmFallbackEmptyHint')}
                        </p>
                      ) : (
                        <div className="space-y-3">
                      {llmFallbackFields.map((field) => {
                        const group = (field.credential_group ??
                          `${field.name.toLowerCase()}_llm`) as `${string}_llm`;
                        const target = (field.test_kind ?? group) as ProbeTarget;
                        const isProbing = probingTarget === target;
                        const probeRes = getProbeResult(target);
                        const probeErr = getProbeError(target);
                        return (
                          <div
                            key={field.name}
                            className="space-y-2 rounded-md border border-[var(--color-border-muted)] p-3"
                            data-testid={`llm-provider-row-${field.name}`}
                          >
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <label
                                htmlFor={`${baseId}-${field.name}`}
                                className="text-xs font-medium text-[var(--color-text-primary)]"
                              >
                                {isZh ? field.label_zh : field.label_en}
                              </label>
                              <div className="flex flex-wrap items-center gap-1.5">
                                <FieldStatusBadge
                                  field={field}
                                  testId={`field-status-${field.name}`}
                                />
                                <DaltonStatusBadge
                                  tone={SOURCE_TONE[field.source]}
                                  dot
                                  label={sourceBadgeLabel(
                                    field.source,
                                    t,
                                    field.locked_by_env_key,
                                    field.name,
                                  )}
                                  testId={`source-badge-${field.name}`}
                                />
                              </div>
                            </div>

                            {field.source === 'env' && (
                              <EnvLockedHint
                                envKey={field.locked_by_env_key}
                                testId={`env-locked-notice-${field.name}`}
                              />
                            )}

                            {renderStaleDraftBanner(group)}

                            <div className="flex flex-wrap items-center gap-2">
                              <Input
                                id={`${baseId}-${field.name}`}
                                type="password"
                                value={getDraftValue(field.name)}
                                disabled={field.readonly || isProbing || saveMutation.isPending}
                                onChange={(e) => setDraft(field.name, e.target.value)}
                                placeholder={resolveFieldPlaceholder(field, {
                                  readonly: field.readonly,
                                  secret: true,
                                  emptyPlaceholder: t(
                                    'settings:dalton.deploymentCredentials.secretEmptyPlaceholder',
                                  ),
                                  t,
                                })}
                                autoComplete="new-password"
                                className="flex-1 min-w-[200px]"
                                data-testid={`input-${field.name}`}
                              />
                              <Button
                                type="button"
                                size="sm"
                                disabled={
                                  field.readonly ||
                                  isGroupDraftStale(group) ||
                                  isProbing ||
                                  saveMutation.isPending ||
                                  !getDraftValue(field.name).trim()
                                }
                                onClick={() => handleSaveSingleSecret(field.name, group)}
                                data-testid={`save-${field.name}-btn`}
                              >
                                {t('settings:dalton.deploymentCredentials.saveKey')}
                              </Button>
                              <Button
                                type="button"
                                variant="outline"
                                size="sm"
                                disabled={
                                  probingTarget !== null ||
                                  saveMutation.isPending ||
                                  (!field.configured && !getDraftValue(field.name).trim())
                                }
                                onClick={() => {
                                  void handleRunSingleKeyProbe(target, field.name);
                                }}
                                data-testid={`test-${field.name}-btn`}
                                className="gap-1.5"
                              >
                                {isProbing ? (
                                  <Loader
                                    size={12}
                                    label={t('settings:dalton.deploymentCredentials.testing')}
                                  />
                                ) : (
                                  <FlaskConical className="h-3.5 w-3.5" />
                                )}
                                <span>
                                  {t('settings:dalton.deploymentCredentials.testConnectivity')}
                                </span>
                              </Button>
                              {field.source === 'saved' && (
                                <Button
                                  type="button"
                                  variant="ghost"
                                  size="sm"
                                  disabled={
                                    isGroupDraftStale(group) || isProbing || saveMutation.isPending
                                  }
                                  onClick={() => handleClearSingleKey(field.name, group)}
                                  data-testid={`clear-${field.name}-btn`}
                                >
                                  {t('settings:dalton.deploymentCredentials.clearKey')}
                                </Button>
                              )}
                            </div>

                            {probeRes && (
                              <DaltonInlineNotice
                                tone={formatProbeMessage(probeRes, t).tone}
                                testId={`${target}-probe-result`}
                              >
                                {formatProbeMessage(probeRes, t).text}
                              </DaltonInlineNotice>
                            )}
                            {probeErr && (
                              <DaltonInlineNotice tone="error" testId={`${target}-probe-error`}>
                                {probeErr}
                              </DaltonInlineNotice>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}
                    </>
                  )}
                </div>
              )}
            </div>

            {/* Sub-section 2: Conversation archive & vector embeddings */}
            {archiveCapField && (
              <div
                className="rounded-md border border-[var(--color-border-muted)]"
                data-testid="embedding-section"
              >
                <button
                  type="button"
                  onClick={() => setEmbeddingSectionOpen((open) => !open)}
                  aria-expanded={embeddingSectionOpen}
                  data-testid="toggle-embedding-section"
                  className="flex w-full items-center justify-between gap-2 px-3 py-2.5 text-left"
                >
                  <div className="flex items-center gap-2">
                    {embeddingSectionOpen ? (
                      <ChevronDown className="h-4 w-4 text-[var(--color-text-tertiary)]" />
                    ) : (
                      <ChevronRight className="h-4 w-4 text-[var(--color-text-tertiary)]" />
                    )}
                    <span className="text-xs font-medium text-[var(--color-text-primary)]">
                      {t('settings:dalton.deploymentCredentials.embeddingSectionTitle')}
                    </span>
                  </div>
                  <DaltonStatusBadge
                    tone={SOURCE_TONE[archiveCapField.source]}
                    dot
                    label={sourceBadgeLabel(archiveCapField.source, t)}
                    testId="embedding-section-source-badge"
                  />
                </button>

                {embeddingSectionOpen && (
                  <div
                    className="space-y-4 border-t border-[var(--color-border-muted)] p-3"
                    data-testid="embedding-section-body"
                  >
                    <p className="text-xs text-[var(--color-text-tertiary)]">
                      {t('settings:dalton.deploymentCredentials.embeddingSectionDesc')}
                    </p>

                    <div
                      className="settings-row is-inline"
                      data-testid={`switch-row-${DALTON_CAP_CONVERSATION_ARCHIVE_KEY}`}
                    >
                      <div className="settings-row-text">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="settings-row-label">
                            {isZh ? archiveCapField.label_zh : archiveCapField.label_en}
                          </span>
                          <DaltonStatusBadge
                            tone={SOURCE_TONE[archiveCapField.source]}
                            label={sourceBadgeLabel(archiveCapField.source, t)}
                            testId={`source-badge-${DALTON_CAP_CONVERSATION_ARCHIVE_KEY}`}
                          />
                        </div>
                        {archiveCapField.source === 'env' && (
                          <p className="settings-row-desc">
                            {t('settings:dalton.deploymentCredentials.envLockedHint')}
                          </p>
                        )}
                      </div>
                      <div className="settings-row-control flex items-center gap-2">
                        {archiveCapField.source === 'saved' && !archiveCapDraftDirty && (
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            disabled={saveMutation.isPending}
                            onClick={() => handleResetBoolean(archiveCapField)}
                            data-testid={`reset-switch-${DALTON_CAP_CONVERSATION_ARCHIVE_KEY}`}
                          >
                            {t('settings:dalton.deploymentCredentials.restoreDefault')}
                          </Button>
                        )}
                        <ToggleSwitch
                          id={`${baseId}-sw-${DALTON_CAP_CONVERSATION_ARCHIVE_KEY}`}
                          checked={archiveEffectiveEnabled}
                          disabled={archiveCapField.readonly || saveMutation.isPending}
                          ariaLabel={isZh ? archiveCapField.label_zh : archiveCapField.label_en}
                          onChange={() =>
                            setCapDraftToggle(
                              DALTON_CAP_CONVERSATION_ARCHIVE_KEY,
                              !archiveEffectiveEnabled,
                              archiveServerEnabled,
                            )
                          }
                        />
                      </div>
                    </div>

                    {archiveCapDraftDirty && (
                      <DaltonInlineNotice
                        tone="info"
                        testId="archive-switch-draft-notice"
                        action={
                          <div className="flex items-center gap-1.5">
                            <Button
                              type="button"
                              size="sm"
                              className="h-7 text-xs"
                              disabled={saveMutation.isPending}
                              onClick={() =>
                                handleSaveCapDraft(DALTON_CAP_CONVERSATION_ARCHIVE_KEY)
                              }
                              data-testid={`save-switch-draft-${DALTON_CAP_CONVERSATION_ARCHIVE_KEY}`}
                            >
                              {t('settings:dalton.deploymentCredentials.saveSwitchDraft')}
                            </Button>
                            <Button
                              type="button"
                              variant="outline"
                              size="sm"
                              className="h-7 text-xs"
                              disabled={saveMutation.isPending}
                              onClick={() =>
                                handleCancelCapDraft(DALTON_CAP_CONVERSATION_ARCHIVE_KEY)
                              }
                              data-testid={`cancel-switch-draft-${DALTON_CAP_CONVERSATION_ARCHIVE_KEY}`}
                            >
                              {t('settings:dalton.deploymentCredentials.cancelSwitchDraft')}
                            </Button>
                          </div>
                        }
                      >
                        {archiveEffectiveEnabled
                          ? t('settings:dalton.deploymentCredentials.draftSwitchPendingHint')
                          : t('settings:dalton.deploymentCredentials.draftSwitchCollapsePendingHint')}
                      </DaltonInlineNotice>
                    )}

                    {archiveEffectiveEnabled && (
                      <div className="space-y-4" data-testid="embedding-subordinate-fields">
                        <DaltonInlineNotice tone="warning" testId="embedding-dimensions-hint">
                          {t('settings:dalton.deploymentCredentials.embeddingDimensionsHint')}
                        </DaltonInlineNotice>

                        {embeddingSource === 'env' && (
                          <EnvLockedHint testId="embedding-env-locked-notice" />
                        )}

                        {renderStaleDraftBanner('embedding')}

                        <div className="grid gap-3 sm:grid-cols-2">
                          <div className="space-y-1">
                            <div className="flex flex-wrap items-center justify-between gap-1.5">
                              <label
                                htmlFor={`${baseId}-emb-provider`}
                                className="text-xs font-medium text-[var(--color-text-secondary)]"
                              >
                                {isZh
                                  ? (embeddingProviderField?.label_zh ?? '向量嵌入服务提供商')
                                  : (embeddingProviderField?.label_en ?? 'Embedding Provider')}
                              </label>
                              <FieldStatusBadge
                                field={embeddingProviderField}
                                testId={`field-status-${DALTON_EMBEDDING_PROVIDER_KEY}`}
                              />
                            </div>
                            <Select
                              id={`${baseId}-emb-provider`}
                              value={effectiveEmbeddingProvider}
                              disabled={
                                embeddingReadonly ||
                                probingTarget === 'embedding' ||
                                saveMutation.isPending
                              }
                              onChange={(e) =>
                                setDraft(DALTON_EMBEDDING_PROVIDER_KEY, e.target.value)
                              }
                              data-testid="select-DALTON_EMBEDDING_PROVIDER"
                            >
                              <option value="openai">
                                {t('settings:dalton.deploymentCredentials.embeddingProviderOpenai')}
                              </option>
                              <option value="gemini">
                                {t('settings:dalton.deploymentCredentials.embeddingProviderGemini')}
                              </option>
                            </Select>
                          </div>

                          <div className="space-y-1">
                            <div className="flex flex-wrap items-center justify-between gap-1.5">
                              <label
                                htmlFor={`${baseId}-emb-dims`}
                                className="text-xs font-medium text-[var(--color-text-secondary)]"
                              >
                                {isZh
                                  ? (embeddingDimensionsField?.label_zh ??
                                    '向量维度大小（1–4000）')
                                  : (embeddingDimensionsField?.label_en ??
                                    'Embedding Dimensions (1–4000)')}
                              </label>
                              <FieldStatusBadge
                                field={embeddingDimensionsField}
                                testId={`field-status-${DALTON_EMBEDDING_DIMENSIONS_KEY}`}
                              />
                            </div>
                            <Input
                              id={`${baseId}-emb-dims`}
                              type="text"
                              value={getTextOrCurrentValue(
                                DALTON_EMBEDDING_DIMENSIONS_KEY,
                                embeddingDimensionsField,
                              )}
                              disabled={
                                embeddingReadonly ||
                                probingTarget === 'embedding' ||
                                saveMutation.isPending
                              }
                              onChange={(e) =>
                                setDraft(DALTON_EMBEDDING_DIMENSIONS_KEY, e.target.value)
                              }
                              placeholder={t(
                                'settings:dalton.deploymentCredentials.embeddingDimensionsPlaceholder',
                              )}
                              autoComplete="off"
                              data-testid="input-DALTON_EMBEDDING_DIMENSIONS"
                            />
                          </div>

                          <div className="space-y-1">
                            <div className="flex flex-wrap items-center justify-between gap-1.5">
                              <label
                                htmlFor={`${baseId}-emb-model`}
                                className="text-xs font-medium text-[var(--color-text-secondary)]"
                              >
                                {isZh
                                  ? (embeddingModelField?.label_zh ?? '向量嵌入模型逻辑名称')
                                  : (embeddingModelField?.label_en ?? 'Embedding Model Name')}
                              </label>
                              <FieldStatusBadge
                                field={embeddingModelField}
                                testId={`field-status-${DALTON_EMBEDDING_MODEL_KEY}`}
                              />
                            </div>
                            <Input
                              id={`${baseId}-emb-model`}
                              type="text"
                              value={getTextOrCurrentValue(
                                DALTON_EMBEDDING_MODEL_KEY,
                                embeddingModelField,
                              )}
                              disabled={
                                embeddingReadonly ||
                                probingTarget === 'embedding' ||
                                saveMutation.isPending
                              }
                              onChange={(e) => setDraft(DALTON_EMBEDDING_MODEL_KEY, e.target.value)}
                              placeholder={t(
                                'settings:dalton.deploymentCredentials.embeddingModelPlaceholder',
                              )}
                              autoComplete="off"
                              data-testid="input-DALTON_EMBEDDING_MODEL"
                            />
                          </div>

                          <div className="space-y-1">
                            <div className="flex flex-wrap items-center justify-between gap-1.5">
                              <label
                                htmlFor={`${baseId}-emb-api-model`}
                                className="text-xs font-medium text-[var(--color-text-secondary)]"
                              >
                                {isZh
                                  ? (embeddingApiModelField?.label_zh ??
                                    '向量嵌入上游 API 模型覆盖名')
                                  : (embeddingApiModelField?.label_en ??
                                    'Embedding API Model Override')}
                              </label>
                              <FieldStatusBadge
                                field={embeddingApiModelField}
                                testId={`field-status-${DALTON_EMBEDDING_API_MODEL_KEY}`}
                              />
                            </div>
                            <Input
                              id={`${baseId}-emb-api-model`}
                              type="text"
                              value={getTextOrCurrentValue(
                                DALTON_EMBEDDING_API_MODEL_KEY,
                                embeddingApiModelField,
                              )}
                              disabled={
                                embeddingReadonly ||
                                probingTarget === 'embedding' ||
                                saveMutation.isPending
                              }
                              onChange={(e) =>
                                setDraft(DALTON_EMBEDDING_API_MODEL_KEY, e.target.value)
                              }
                              placeholder={t(
                                'settings:dalton.deploymentCredentials.embeddingApiModelPlaceholder',
                              )}
                              autoComplete="off"
                              data-testid="input-DALTON_EMBEDDING_API_MODEL"
                            />
                          </div>

                          <div className="space-y-1">
                            <div className="flex flex-wrap items-center justify-between gap-1.5">
                              <label
                                htmlFor={`${baseId}-emb-key`}
                                className="text-xs font-medium text-[var(--color-text-secondary)]"
                              >
                                {isZh
                                  ? (embeddingApiKeyField?.label_zh ?? '向量嵌入服务专用 API 密钥')
                                  : (embeddingApiKeyField?.label_en ??
                                    'Embedding Dedicated API Key')}
                              </label>
                              <FieldStatusBadge
                                field={embeddingApiKeyField}
                                testId={`field-status-${DALTON_EMBEDDING_API_KEY}`}
                              />
                            </div>
                            <Input
                              id={`${baseId}-emb-key`}
                              type="password"
                              value={getDraftValue(DALTON_EMBEDDING_API_KEY)}
                              disabled={
                                embeddingReadonly ||
                                probingTarget === 'embedding' ||
                                saveMutation.isPending
                              }
                              onChange={(e) => setDraft(DALTON_EMBEDDING_API_KEY, e.target.value)}
                              placeholder={resolveFieldPlaceholder(embeddingApiKeyField, {
                                readonly: embeddingReadonly,
                                secret: true,
                                emptyPlaceholder: t(
                                  'settings:dalton.deploymentCredentials.secretEmptyPlaceholder',
                                ),
                                t,
                              })}
                              autoComplete="new-password"
                              data-testid="input-DALTON_EMBEDDING_API_KEY"
                            />
                          </div>

                          <div className="space-y-1">
                            <div className="flex flex-wrap items-center justify-between gap-1.5">
                              <label
                                htmlFor={`${baseId}-emb-concurrency`}
                                className="text-xs font-medium text-[var(--color-text-secondary)]"
                              >
                                {isZh
                                  ? (embeddingConcurrencyField?.label_zh ??
                                    '向量嵌入单进程最大并发数（1–16）')
                                  : (embeddingConcurrencyField?.label_en ??
                                    'Embedding Max Concurrency (1–16)')}
                              </label>
                              <FieldStatusBadge
                                field={embeddingConcurrencyField}
                                testId={`field-status-${DALTON_EMBED_MAX_CONCURRENCY_KEY}`}
                              />
                            </div>
                            <Input
                              id={`${baseId}-emb-concurrency`}
                              type="text"
                              value={getTextOrCurrentValue(
                                DALTON_EMBED_MAX_CONCURRENCY_KEY,
                                embeddingConcurrencyField,
                              )}
                              disabled={
                                embeddingReadonly ||
                                probingTarget === 'embedding' ||
                                saveMutation.isPending
                              }
                              onChange={(e) =>
                                setDraft(DALTON_EMBED_MAX_CONCURRENCY_KEY, e.target.value)
                              }
                              placeholder={t(
                                'settings:dalton.deploymentCredentials.embeddingConcurrencyPlaceholder',
                              )}
                              autoComplete="off"
                              data-testid="input-DALTON_EMBED_MAX_CONCURRENCY"
                            />
                          </div>

                          <div className="space-y-1">
                            <div className="flex flex-wrap items-center justify-between gap-1.5">
                              <label
                                htmlFor={`${baseId}-emb-task-doc`}
                                className="text-xs font-medium text-[var(--color-text-secondary)]"
                              >
                                {isZh
                                  ? (embeddingTaskDocField?.label_zh ??
                                    '文档入库向量 task_type 参数')
                                  : (embeddingTaskDocField?.label_en ??
                                    'Embedding Document Task Type')}
                              </label>
                              <FieldStatusBadge
                                field={embeddingTaskDocField}
                                testId={`field-status-${DALTON_EMBEDDING_TASK_TYPE_DOC_KEY}`}
                              />
                            </div>
                            <Input
                              id={`${baseId}-emb-task-doc`}
                              type="text"
                              value={getTextOrCurrentValue(
                                DALTON_EMBEDDING_TASK_TYPE_DOC_KEY,
                                embeddingTaskDocField,
                              )}
                              disabled={
                                embeddingReadonly ||
                                probingTarget === 'embedding' ||
                                saveMutation.isPending
                              }
                              onChange={(e) =>
                                setDraft(DALTON_EMBEDDING_TASK_TYPE_DOC_KEY, e.target.value)
                              }
                              placeholder={t(
                                'settings:dalton.deploymentCredentials.embeddingTaskTypeDocPlaceholder',
                              )}
                              autoComplete="off"
                              data-testid="input-DALTON_EMBEDDING_TASK_TYPE_DOC"
                            />
                          </div>

                          <div className="space-y-1">
                            <div className="flex flex-wrap items-center justify-between gap-1.5">
                              <label
                                htmlFor={`${baseId}-emb-task-query`}
                                className="text-xs font-medium text-[var(--color-text-secondary)]"
                              >
                                {isZh
                                  ? (embeddingTaskQueryField?.label_zh ??
                                    '检索查询向量 task_type 参数')
                                  : (embeddingTaskQueryField?.label_en ??
                                    'Embedding Query Task Type')}
                              </label>
                              <FieldStatusBadge
                                field={embeddingTaskQueryField}
                                testId={`field-status-${DALTON_EMBEDDING_TASK_TYPE_QUERY_KEY}`}
                              />
                            </div>
                            <Input
                              id={`${baseId}-emb-task-query`}
                              type="text"
                              value={getTextOrCurrentValue(
                                DALTON_EMBEDDING_TASK_TYPE_QUERY_KEY,
                                embeddingTaskQueryField,
                              )}
                              disabled={
                                embeddingReadonly ||
                                probingTarget === 'embedding' ||
                                saveMutation.isPending
                              }
                              onChange={(e) =>
                                setDraft(DALTON_EMBEDDING_TASK_TYPE_QUERY_KEY, e.target.value)
                              }
                              placeholder={t(
                                'settings:dalton.deploymentCredentials.embeddingTaskTypeQueryPlaceholder',
                              )}
                              autoComplete="off"
                              data-testid="input-DALTON_EMBEDDING_TASK_TYPE_QUERY"
                            />
                          </div>
                        </div>

                        <div className="flex flex-wrap items-center gap-2">
                          <Button
                            type="button"
                            size="sm"
                            disabled={
                              embeddingReadonly ||
                              isGroupDraftStale('embedding') ||
                              probingTarget === 'embedding' ||
                              saveMutation.isPending ||
                              (!archiveCapDraftDirty &&
                                !EMBEDDING_FIELD_KEYS.some((k) => k in drafts))
                            }
                            onClick={handleSaveEmbedding}
                            data-testid="save-embedding-btn"
                          >
                            {archiveCapDraftDirty && archiveEffectiveEnabled
                              ? t('settings:dalton.deploymentCredentials.embeddingSaveWithCap')
                              : t('settings:dalton.deploymentCredentials.saveGroup')}
                          </Button>
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            disabled={probingTarget !== null || saveMutation.isPending}
                            onClick={() => {
                              void handleProbeEmbedding();
                            }}
                            data-testid="test-embedding-btn"
                            className="gap-1.5"
                          >
                            {probingTarget === 'embedding' ? (
                              <Loader
                                size={12}
                                label={t('settings:dalton.deploymentCredentials.testing')}
                              />
                            ) : (
                              <FlaskConical className="h-3.5 w-3.5" />
                            )}
                            <span>
                              {t('settings:dalton.deploymentCredentials.testConnectivity')}
                            </span>
                          </Button>
                          {embeddingSource === 'saved' && (
                            <Button
                              type="button"
                              variant="ghost"
                              size="sm"
                              disabled={
                                isGroupDraftStale('embedding') ||
                                probingTarget === 'embedding' ||
                                saveMutation.isPending
                              }
                              onClick={handleClearEmbedding}
                              data-testid="clear-embedding-btn"
                            >
                              {t('settings:dalton.deploymentCredentials.clearGroup')}
                            </Button>
                          )}
                        </div>

                        {getProbeResult('embedding') && (
                          <DaltonInlineNotice
                            tone={formatProbeMessage(getProbeResult('embedding')!, t).tone}
                            testId="embedding-probe-result"
                          >
                            {formatProbeMessage(getProbeResult('embedding')!, t).text}
                          </DaltonInlineNotice>
                        )}
                        {getProbeError('embedding') && (
                          <DaltonInlineNotice tone="error" testId="embedding-probe-error">
                            {getProbeError('embedding')}
                          </DaltonInlineNotice>
                        )}
                      </div>
                    )}
                  </div>
                )}
              </div>
            )}

            {/* Sub-section 3: Audio transcription & Whisper ASR */}
            {transcriptionCapField && (
              <div
                className="rounded-md border border-[var(--color-border-muted)]"
                data-testid="transcription-section"
              >
                <button
                  type="button"
                  onClick={() => setTranscriptionSectionOpen((open) => !open)}
                  aria-expanded={transcriptionSectionOpen}
                  data-testid="toggle-transcription-section"
                  className="flex w-full items-center justify-between gap-2 px-3 py-2.5 text-left"
                >
                  <div className="flex items-center gap-2">
                    {transcriptionSectionOpen ? (
                      <ChevronDown className="h-4 w-4 text-[var(--color-text-tertiary)]" />
                    ) : (
                      <ChevronRight className="h-4 w-4 text-[var(--color-text-tertiary)]" />
                    )}
                    <span className="text-xs font-medium text-[var(--color-text-primary)]">
                      {t('settings:dalton.deploymentCredentials.transcriptionSectionTitle')}
                    </span>
                  </div>
                  <DaltonStatusBadge
                    tone={SOURCE_TONE[transcriptionCapField.source]}
                    dot
                    label={sourceBadgeLabel(
                      transcriptionCapField.source,
                      t,
                      transcriptionCapField.locked_by_env_key,
                      DALTON_CAP_TRANSCRIPTION_KEY,
                    )}
                    testId="transcription-section-source-badge"
                  />
                </button>

                {transcriptionSectionOpen && (
                  <div
                    className="space-y-4 border-t border-[var(--color-border-muted)] p-3"
                    data-testid="transcription-section-body"
                  >
                    <p className="text-xs text-[var(--color-text-tertiary)]">
                      {t('settings:dalton.deploymentCredentials.transcriptionSectionDesc')}
                    </p>

                    <div
                      className="settings-row is-inline"
                      data-testid={`switch-row-${DALTON_CAP_TRANSCRIPTION_KEY}`}
                    >
                      <div className="settings-row-text">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="settings-row-label">
                            {isZh ? transcriptionCapField.label_zh : transcriptionCapField.label_en}
                          </span>
                          <DaltonStatusBadge
                            tone={SOURCE_TONE[transcriptionCapField.source]}
                            label={sourceBadgeLabel(
                              transcriptionCapField.source,
                              t,
                              transcriptionCapField.locked_by_env_key,
                              DALTON_CAP_TRANSCRIPTION_KEY,
                            )}
                            testId={`source-badge-${DALTON_CAP_TRANSCRIPTION_KEY}`}
                          />
                        </div>
                        {transcriptionCapField.source === 'env' && (
                          <p className="settings-row-desc">
                            {transcriptionCapField.locked_by_env_key
                              ? t('settings:dalton.deploymentCredentials.envLockedHintWithKey', {
                                  envKey: transcriptionCapField.locked_by_env_key,
                                })
                              : t('settings:dalton.deploymentCredentials.envLockedHint')}
                          </p>
                        )}
                      </div>
                      <div className="settings-row-control flex items-center gap-2">
                        {transcriptionCapField.source === 'saved' && !transcriptionCapDraftDirty && (
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            disabled={saveMutation.isPending}
                            onClick={() => handleResetBoolean(transcriptionCapField)}
                            data-testid={`reset-switch-${DALTON_CAP_TRANSCRIPTION_KEY}`}
                          >
                            {t('settings:dalton.deploymentCredentials.restoreDefault')}
                          </Button>
                        )}
                        <ToggleSwitch
                          id={`${baseId}-sw-${DALTON_CAP_TRANSCRIPTION_KEY}`}
                          checked={transcriptionEffectiveEnabled}
                          disabled={transcriptionCapField.readonly || saveMutation.isPending}
                          ariaLabel={
                            isZh ? transcriptionCapField.label_zh : transcriptionCapField.label_en
                          }
                          onChange={() =>
                            setCapDraftToggle(
                              DALTON_CAP_TRANSCRIPTION_KEY,
                              !transcriptionEffectiveEnabled,
                              transcriptionServerEnabled,
                            )
                          }
                        />
                      </div>
                    </div>

                    {transcriptionCapDraftDirty && (
                      <DaltonInlineNotice
                        tone="info"
                        testId="transcription-switch-draft-notice"
                        action={
                          <div className="flex items-center gap-1.5">
                            <Button
                              type="button"
                              size="sm"
                              className="h-7 text-xs"
                              disabled={saveMutation.isPending}
                              onClick={() => handleSaveCapDraft(DALTON_CAP_TRANSCRIPTION_KEY)}
                              data-testid={`save-switch-draft-${DALTON_CAP_TRANSCRIPTION_KEY}`}
                            >
                              {t('settings:dalton.deploymentCredentials.saveSwitchDraft')}
                            </Button>
                            <Button
                              type="button"
                              variant="outline"
                              size="sm"
                              className="h-7 text-xs"
                              disabled={saveMutation.isPending}
                              onClick={() => handleCancelCapDraft(DALTON_CAP_TRANSCRIPTION_KEY)}
                              data-testid={`cancel-switch-draft-${DALTON_CAP_TRANSCRIPTION_KEY}`}
                            >
                              {t('settings:dalton.deploymentCredentials.cancelSwitchDraft')}
                            </Button>
                          </div>
                        }
                      >
                        {transcriptionEffectiveEnabled
                          ? t('settings:dalton.deploymentCredentials.draftSwitchPendingHint')
                          : t('settings:dalton.deploymentCredentials.draftSwitchCollapsePendingHint')}
                      </DaltonInlineNotice>
                    )}

                    {transcriptionEffectiveEnabled && !whisperWorkerEligible && (
                      <DaltonInlineNotice tone="info" testId="transcription-non-whisper-hint">
                        {t('settings:dalton.deploymentCredentials.transcriptionNonWhisperHint')}
                      </DaltonInlineNotice>
                    )}

                    {transcriptionEffectiveEnabled && whisperWorkerEligible && (
                      <div className="space-y-4" data-testid="whisper-subordinate-fields">
                        <DaltonInlineNotice tone="info" testId="whisper-endpoint-hint">
                          {t('settings:dalton.deploymentCredentials.transcriptionWhisperHint')}
                        </DaltonInlineNotice>

                        {whisperSource === 'env' && (
                          <EnvLockedHint testId="whisper-env-locked-notice" />
                        )}

                        {renderStaleDraftBanner('whisper_asr')}

                        <div className="grid gap-3 sm:grid-cols-2">
                          <div className="space-y-1">
                            <div className="flex flex-wrap items-center justify-between gap-1.5">
                              <label
                                htmlFor={`${baseId}-whisper-key`}
                                className="text-xs font-medium text-[var(--color-text-secondary)]"
                              >
                                {isZh
                                  ? (whisperApiKeyField?.label_zh ??
                                    'Whisper 语音识别专用 API 密钥')
                                  : (whisperApiKeyField?.label_en ?? 'Whisper Dedicated API Key')}
                              </label>
                              <FieldStatusBadge
                                field={whisperApiKeyField}
                                testId={`field-status-${DALTON_WHISPER_API_KEY}`}
                              />
                            </div>
                            <Input
                              id={`${baseId}-whisper-key`}
                              type="password"
                              value={getDraftValue(DALTON_WHISPER_API_KEY)}
                              disabled={
                                whisperReadonly ||
                                probingTarget === 'whisper_asr' ||
                                saveMutation.isPending
                              }
                              onChange={(e) => setDraft(DALTON_WHISPER_API_KEY, e.target.value)}
                              placeholder={resolveFieldPlaceholder(whisperApiKeyField, {
                                readonly: whisperReadonly,
                                secret: true,
                                emptyPlaceholder: t(
                                  'settings:dalton.deploymentCredentials.secretEmptyPlaceholder',
                                ),
                                t,
                              })}
                              autoComplete="new-password"
                              data-testid="input-DALTON_WHISPER_API_KEY"
                            />
                          </div>

                          <div className="space-y-1">
                            <div className="flex flex-wrap items-center justify-between gap-1.5">
                              <label
                                htmlFor={`${baseId}-whisper-model`}
                                className="text-xs font-medium text-[var(--color-text-secondary)]"
                              >
                                {isZh
                                  ? (whisperModelField?.label_zh ?? 'Whisper 转写模型名称')
                                  : (whisperModelField?.label_en ?? 'Whisper Model Name')}
                              </label>
                              <FieldStatusBadge
                                field={whisperModelField}
                                testId={`field-status-${DALTON_WHISPER_MODEL_KEY}`}
                              />
                            </div>
                            <Input
                              id={`${baseId}-whisper-model`}
                              type="text"
                              value={getTextOrCurrentValue(
                                DALTON_WHISPER_MODEL_KEY,
                                whisperModelField,
                              )}
                              disabled={
                                whisperReadonly ||
                                probingTarget === 'whisper_asr' ||
                                saveMutation.isPending
                              }
                              onChange={(e) => setDraft(DALTON_WHISPER_MODEL_KEY, e.target.value)}
                              placeholder={t(
                                'settings:dalton.deploymentCredentials.whisperModelPlaceholder',
                              )}
                              autoComplete="off"
                              data-testid="input-DALTON_WHISPER_MODEL"
                            />
                          </div>

                          <div className="space-y-1">
                            <div className="flex flex-wrap items-center justify-between gap-1.5">
                              <label
                                htmlFor={`${baseId}-whisper-format`}
                                className="text-xs font-medium text-[var(--color-text-secondary)]"
                              >
                                {isZh
                                  ? (whisperResponseFormatField?.label_zh ?? 'Whisper 接口返回格式')
                                  : (whisperResponseFormatField?.label_en ??
                                    'Whisper Response Format')}
                              </label>
                              <FieldStatusBadge
                                field={whisperResponseFormatField}
                                testId={`field-status-${DALTON_WHISPER_RESPONSE_FORMAT_KEY}`}
                              />
                            </div>
                            <Input
                              id={`${baseId}-whisper-format`}
                              type="text"
                              value={getTextOrCurrentValue(
                                DALTON_WHISPER_RESPONSE_FORMAT_KEY,
                                whisperResponseFormatField,
                              )}
                              disabled={
                                whisperReadonly ||
                                probingTarget === 'whisper_asr' ||
                                saveMutation.isPending
                              }
                              onChange={(e) =>
                                setDraft(DALTON_WHISPER_RESPONSE_FORMAT_KEY, e.target.value)
                              }
                              placeholder={t(
                                'settings:dalton.deploymentCredentials.whisperResponseFormatPlaceholder',
                              )}
                              autoComplete="off"
                              data-testid="input-DALTON_WHISPER_RESPONSE_FORMAT"
                            />
                          </div>

                          <div
                            className="settings-row is-inline items-center rounded-md border border-[var(--color-border-muted)] px-3 py-2"
                            data-testid={`switch-row-${DALTON_WHISPER_ALLOW_NO_AUTH_KEY}`}
                          >
                            <div className="settings-row-text">
                              <span className="settings-row-label text-xs">
                                {isZh
                                  ? (whisperAllowNoAuthField?.label_zh ??
                                    '允许授信自建免鉴权 Whisper 端点')
                                  : (whisperAllowNoAuthField?.label_en ??
                                    'Allow Unauthenticated Self-Hosted Whisper Endpoint')}
                              </span>
                            </div>
                            <div className="settings-row-control">
                              <ToggleSwitch
                                id={`${baseId}-sw-${DALTON_WHISPER_ALLOW_NO_AUTH_KEY}`}
                                checked={effectiveWhisperAllowNoAuth}
                                disabled={
                                  whisperReadonly ||
                                  probingTarget === 'whisper_asr' ||
                                  saveMutation.isPending
                                }
                                ariaLabel={
                                  isZh
                                    ? (whisperAllowNoAuthField?.label_zh ??
                                      '允许授信自建免鉴权 Whisper 端点')
                                    : (whisperAllowNoAuthField?.label_en ??
                                      'Allow Unauthenticated Self-Hosted Whisper Endpoint')
                                }
                                onChange={() =>
                                  setDraft(
                                    DALTON_WHISPER_ALLOW_NO_AUTH_KEY,
                                    effectiveWhisperAllowNoAuth ? 'false' : 'true',
                                  )
                                }
                              />
                            </div>
                          </div>
                        </div>

                        <div className="flex flex-wrap items-center gap-2">
                          <Button
                            type="button"
                            size="sm"
                            disabled={
                              whisperReadonly ||
                              isGroupDraftStale('whisper_asr') ||
                              probingTarget === 'whisper_asr' ||
                              saveMutation.isPending ||
                              (!transcriptionCapDraftDirty &&
                                !WHISPER_FIELD_KEYS.some((k) => k in drafts))
                            }
                            onClick={handleSaveWhisper}
                            data-testid="save-whisper-asr-btn"
                          >
                            {transcriptionCapDraftDirty && transcriptionEffectiveEnabled
                              ? t('settings:dalton.deploymentCredentials.transcriptionSaveWithCap')
                              : t('settings:dalton.deploymentCredentials.saveGroup')}
                          </Button>
                          <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            disabled={probingTarget !== null || saveMutation.isPending}
                            onClick={() => {
                              void handleProbeWhisper();
                            }}
                            data-testid="test-whisper-asr-btn"
                            className="gap-1.5"
                          >
                            {probingTarget === 'whisper_asr' ? (
                              <Loader
                                size={12}
                                label={t('settings:dalton.deploymentCredentials.testing')}
                              />
                            ) : (
                              <FlaskConical className="h-3.5 w-3.5" />
                            )}
                            <span>
                              {t('settings:dalton.deploymentCredentials.testConnectivity')}
                            </span>
                          </Button>
                          {whisperSource === 'saved' && (
                            <Button
                              type="button"
                              variant="ghost"
                              size="sm"
                              disabled={
                                isGroupDraftStale('whisper_asr') ||
                                probingTarget === 'whisper_asr' ||
                                saveMutation.isPending
                              }
                              onClick={handleClearWhisper}
                              data-testid="clear-whisper-asr-btn"
                            >
                              {t('settings:dalton.deploymentCredentials.clearGroup')}
                            </Button>
                          )}
                        </div>

                        {getProbeResult('whisper_asr') && (
                          <DaltonInlineNotice
                            tone={formatProbeMessage(getProbeResult('whisper_asr')!, t).tone}
                            testId="whisper_asr-probe-result"
                          >
                            {formatProbeMessage(getProbeResult('whisper_asr')!, t).text}
                          </DaltonInlineNotice>
                        )}
                        {getProbeError('whisper_asr') && (
                          <DaltonInlineNotice tone="error" testId="whisper_asr-probe-error">
                            {getProbeError('whisper_asr')}
                          </DaltonInlineNotice>
                        )}
                      </div>
                    )}
                  </div>
                )}
              </div>
            )}
          </div>
        </DaltonSettingsCard>
      )}

      {/* Confirmation Dialog 1: Cloud sandbox key rotation with existing cloud computers */}
      <Dialog
        open={pendingCloudRotation !== null}
        onOpenChange={(open) => {
          if (!open) setPendingCloudRotation(null);
        }}
      >
        <DialogContent variant="centered" data-testid="cloud-key-rotation-dialog">
          <DialogHeader>
            <DialogTitle>
              {t('settings:dalton.deploymentCredentials.cloudRotationDialogTitle')}
            </DialogTitle>
            <DialogDescription>
              {t('settings:dalton.deploymentCredentials.cloudRotationDialogDesc', {
                count: pendingCloudRotation?.count ?? 0,
              })}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={() => setPendingCloudRotation(null)}
              data-testid="cancel-cloud-rotation-btn"
            >
              {t('common.cancel')}
            </Button>
            <Button
              type="button"
              disabled={saveMutation.isPending}
              onClick={() => {
                if (!pendingCloudRotation) return;
                const { payload } = pendingCloudRotation;
                setPendingCloudRotation(null);
                saveMutation.mutate(payload);
              }}
              data-testid="confirm-cloud-rotation-btn"
            >
              {t('settings:dalton.deploymentCredentials.cloudRotationConfirmBtn')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Confirmation Dialog 2: Plugin marketplace URL change with existing private token */}
      <Dialog
        open={pendingMarketplaceRebind !== null}
        onOpenChange={(open) => {
          if (!open) setPendingMarketplaceRebind(null);
        }}
      >
        <DialogContent variant="centered" data-testid="marketplace-rebind-dialog">
          <DialogHeader>
            <DialogTitle>
              {t('settings:dalton.deploymentCredentials.marketplaceRebindDialogTitle')}
            </DialogTitle>
            <DialogDescription>
              {pendingMarketplaceRebind?.clearingToken
                ? t('settings:dalton.deploymentCredentials.marketplaceRebindClearDesc', {
                    url: pendingMarketplaceRebind.targetUrl,
                  })
                : t('settings:dalton.deploymentCredentials.marketplaceRebindDesc', {
                    url: pendingMarketplaceRebind?.targetUrl ?? '',
                  })}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={() => setPendingMarketplaceRebind(null)}
              data-testid="cancel-marketplace-rebind-btn"
            >
              {t('common.cancel')}
            </Button>
            <Button
              type="button"
              disabled={saveMutation.isPending || probingTarget === 'plugin_marketplace'}
              onClick={() => {
                if (!pendingMarketplaceRebind) return;
                const action = pendingMarketplaceRebind;
                setPendingMarketplaceRebind(null);
                if (action.mode === 'save' && action.payload) {
                  saveMutation.mutate(action.payload);
                } else if (action.mode === 'probe' && action.probeValues) {
                  void executeProbe('plugin_marketplace', action.probeValues, {
                    expectedRevision: action.expectedRevision,
                    confirmUrlRebind: true,
                  });
                }
              }}
              data-testid="confirm-marketplace-rebind-btn"
            >
              {t('settings:dalton.deploymentCredentials.marketplaceRebindConfirmBtn')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Confirmation Dialog 3: Changing an already-saved Feishu App ID */}
      <Dialog
        open={pendingFeishuAppIdChange !== null}
        onOpenChange={(open) => {
          if (!open) setPendingFeishuAppIdChange(null);
        }}
      >
        <DialogContent variant="centered" data-testid="feishu-app-id-change-dialog">
          <DialogHeader>
            <DialogTitle>
              {t('settings:dalton.deploymentCredentials.feishuAppIdChangeDialogTitle')}
            </DialogTitle>
            <DialogDescription>
              {t('settings:dalton.deploymentCredentials.feishuAppIdChangeDialogDesc')}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              onClick={() => setPendingFeishuAppIdChange(null)}
              data-testid="cancel-feishu-app-id-change-btn"
            >
              {t('common.cancel')}
            </Button>
            <Button
              type="button"
              disabled={saveMutation.isPending}
              onClick={() => {
                if (!pendingFeishuAppIdChange) return;
                const { payload } = pendingFeishuAppIdChange;
                setPendingFeishuAppIdChange(null);
                saveMutation.mutate(payload);
              }}
              data-testid="confirm-feishu-app-id-change-btn"
            >
              {t('settings:dalton.deploymentCredentials.feishuAppIdChangeConfirmBtn')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
