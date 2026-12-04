import { api, ApiError } from '@/api/client';
import type { DaltonProfile } from '@/config/brand';

export type CredentialSource = 'env' | 'saved' | 'unset';

export type DeploymentFieldInputKind =
  | 'secret'
  | 'secret_list'
  | 'text'
  | 'url'
  | 'boolean'
  | 'boolean_one'
  | 'select'
  | 'textarea';

export type DeploymentRestartKind =
  | 'none'
  | 'next_turn'
  | 'new_sandbox'
  | 'rebuild_edge'
  | 'sandbox_hint'
  | 'gateway_hint'
  | 'transcription_hint';

export type CloudSandboxProvider = 'daytona' | 'e2b';
export type SandboxProviderOption = 'docker' | CloudSandboxProvider;
export type EmbeddingProviderOption = 'openai' | 'gemini';
export type SearchProviderRouteStatus = 'primary' | 'selectable' | 'standby';

export type DeploymentFieldOwner =
  | { kind: 'platform'; predicate?: string }
  | { kind: 'capability'; capabilities: string[]; predicate?: string }
  | { kind: 'plugin'; plugins: string[] }
  | { kind: 'web_provider'; provider: string }
  | { kind: 'llm_provider'; provider: string };

export interface SearchProviderRouteInfo {
  display_name: string;
  primary: boolean;
  selectable: boolean;
  status: SearchProviderRouteStatus;
}

export interface SearchRoutingStatus {
  configured_search_api: string;
  primary_provider: string | null;
  primary_display_name: string | null;
  providers: Record<string, SearchProviderRouteInfo>;
}

export interface FirecrawlPoolSlotInfo {
  slot: number;
  key: string;
  configured: boolean;
  revision?: number;
}

export type FirecrawlKeyPoolItem =
  | { keep_slot: number; source_revision: number }
  | { value: string };

export interface DeploymentSettingField {
  name: string;
  section: string;
  label_zh: string;
  label_en: string;
  secret: boolean;
  credential_group: string | null;
  pair_with: string | null;
  input_kind: DeploymentFieldInputKind;
  requires_restart: DeploymentRestartKind | string;
  test_kind: string | null;
  batch: number;
  owner?: DeploymentFieldOwner;
  owner_enabled?: boolean;
  configured: boolean;
  source: CredentialSource;
  readonly: boolean;
  updated_at: string | null;
  value?: string | null;
  effective_value?: boolean;
  locked_by_env_key?: string | null;
  value_error?: string | null;
  slot_count?: number;
  slots?: FirecrawlPoolSlotInfo[];
  max_web_slots?: number;
  env_exceeds_web_limit?: boolean;
  pool_warning?: string | null;
}

export interface DeploymentSettingsResponse {
  profile: DaltonProfile;
  revision: number;
  applied_revision?: number;
  pending_apply?: boolean;
  encryption_configured: boolean;
  fields: DeploymentSettingField[];
  redirect_uris: {
    google: string;
    feishu: string;
  };
  feishu_events_url: string;
  google_redirect_uri_eligible: boolean;
  google_redirect_uri_reason: string | null;
  required_cloud_providers?: CloudSandboxProvider[];
  existing_cloud_computer_counts?: Partial<Record<CloudSandboxProvider, number>>;
  search_routing?: SearchRoutingStatus;
  channel_subordinate_switch_states?: Record<string, boolean>;
  model_catalog_available?: boolean;
  whisper_worker_eligible?: boolean;
}

export interface DeploymentSettingsKeyPoolsPayload {
  firecrawl_keys?: FirecrawlKeyPoolItem[] | null;
}

export interface DeploymentSettingsUpdatePayload {
  expected_revision: number;
  values: Record<string, string | boolean | null>;
  key_pools?: DeploymentSettingsKeyPoolsPayload;
  confirm_url_rebind?: boolean;
  confirm_cloud_key_rotation?: boolean;
}

export interface DeploymentSettingsUpdateResponse {
  revision: number;
  changed: string[];
  pending_apply: boolean;
  warnings: string[];
}

export type StaticProbeTarget =
  | 'google_oauth'
  | 'feishu_app'
  | 'fmp'
  | 'tavily'
  | 'serper'
  | 'exa'
  | 'bocha'
  | 'parallel'
  | 'firecrawl_keys'
  | 'daytona'
  | 'e2b'
  | 'plugin_marketplace'
  | 'discord_bot'
  | 'embedding'
  | 'whisper_asr';

export type ProbeTarget = StaticProbeTarget | `${string}_llm`;

export type ProbeVerdict =
  | 'valid'
  | 'invalid_credentials'
  | 'network_error'
  | 'rate_limited'
  | 'format_invalid';

export interface DeploymentCredentialProbeResponse {
  ok: boolean;
  network_reachable: boolean;
  credentials_valid: boolean | null;
  verdict: ProbeVerdict;
  detail_code: string;
}

export interface DeploymentValidationErrorItem {
  setting_name: string;
  reason: string;
  provider?: string;
}

export interface ParsedDeploymentSettingsError {
  status: number | null;
  code: string | null;
  currentRevision?: number;
  settingName?: string;
  affectedComputers?: number;
  reasons: string[];
  errors: DeploymentValidationErrorItem[];
  isTimeout: boolean;
  isNetworkError: boolean;
}

export interface TestDeploymentCredentialsOptions {
  timeoutMs?: number;
  signal?: AbortSignal;
  expectedRevision?: number;
  slot?: number;
  confirmUrlRebind?: boolean;
  capabilityDrafts?: Record<string, boolean>;
}

export const DEPLOYMENT_SETTINGS_ENDPOINT = '/api/v1/dalton/deployment-settings';
export const ADMIN_INTEGRATIONS_HELP_URL = '/help/get-started/admin-integrations/';
/** End-to-end browser timeout for credential probes (exceeds the backend 10s total probe budget). */
export const PROBE_REQUEST_TIMEOUT_MS = 12_000;

export async function fetchDeploymentSettings(): Promise<DeploymentSettingsResponse> {
  const { data } = await api.get<DeploymentSettingsResponse>(DEPLOYMENT_SETTINGS_ENDPOINT);
  return data;
}

export async function updateDeploymentSettings(
  payload: DeploymentSettingsUpdatePayload,
): Promise<DeploymentSettingsUpdateResponse> {
  const { data } = await api.put<DeploymentSettingsUpdateResponse>(
    DEPLOYMENT_SETTINGS_ENDPOINT,
    payload,
  );
  return data;
}

export async function testDeploymentCredentials(
  target: ProbeTarget,
  values: Record<string, string | null> = {},
  options: TestDeploymentCredentialsOptions = {},
): Promise<DeploymentCredentialProbeResponse> {
  const timeoutMs = options.timeoutMs ?? PROBE_REQUEST_TIMEOUT_MS;
  const ctrl = new AbortController();
  const callerSignal = options.signal;
  let timedOut = false;

  const onCallerAbort = () => ctrl.abort();
  if (callerSignal?.aborted) {
    ctrl.abort();
  } else {
    callerSignal?.addEventListener('abort', onCallerAbort, { once: true });
  }

  if (ctrl.signal.aborted) {
    callerSignal?.removeEventListener('abort', onCallerAbort);
    throw new ApiError('canceled', 'ERR_CANCELED');
  }

  let timer: ReturnType<typeof setTimeout> | undefined;

  // Enforce a single end-to-end budget from click across token lookup, HTTP send, 401 refresh, and replay.
  const abortPromise = new Promise<never>((_resolve, reject) => {
    ctrl.signal.addEventListener(
      'abort',
      () => {
        reject(
          timedOut
            ? new ApiError(`timeout of ${timeoutMs}ms exceeded`, 'ECONNABORTED')
            : new ApiError('canceled', 'ERR_CANCELED'),
        );
      },
      { once: true },
    );
  });

  if (timeoutMs > 0) {
    timer = setTimeout(() => {
      timedOut = true;
      ctrl.abort();
    }, timeoutMs);
  }

  const requestBody: Record<string, unknown> = { target, values };
  if (options.capabilityDrafts && Object.keys(options.capabilityDrafts).length > 0) {
    requestBody.capability_drafts = options.capabilityDrafts;
  }
  if (options.expectedRevision !== undefined) {
    requestBody.expected_revision = options.expectedRevision;
  }
  if (options.slot !== undefined) {
    requestBody.slot = options.slot;
  }
  if (options.confirmUrlRebind) {
    requestBody.confirm_url_rebind = true;
  }

  // Share the abort controller so `api.post` cancels active HTTP sends and suppresses late 401 replays.
  const requestPromise = api.post<DeploymentCredentialProbeResponse>(
    `${DEPLOYMENT_SETTINGS_ENDPOINT}/test`,
    requestBody,
    {
      timeout: timeoutMs,
      signal: ctrl.signal,
    },
  );
  // Absorb late rejections from an abandoned auth refresh once the total deadline has settled the caller.
  requestPromise.catch(() => undefined);

  try {
    const { data } = await Promise.race([requestPromise, abortPromise]);
    return data;
  } catch (err) {
    if (timedOut) {
      throw new ApiError(`timeout of ${timeoutMs}ms exceeded`, 'ECONNABORTED');
    }
    throw err;
  } finally {
    if (timer !== undefined) clearTimeout(timer);
    callerSignal?.removeEventListener('abort', onCallerAbort);
  }
}

/** Extract structured error codes from a failed deployment settings API call without leaking input values. */
export function parseDeploymentSettingsError(err: unknown): ParsedDeploymentSettingsError {
  if (!(err instanceof ApiError)) {
    return {
      status: null,
      code: null,
      reasons: [],
      errors: [],
      isTimeout: false,
      isNetworkError: false,
    };
  }
  const isTimeout = err.code === 'ECONNABORTED';
  const isNetworkError = err.code === 'ERR_NETWORK';
  if (!err.response) {
    return {
      status: null,
      code: null,
      reasons: [],
      errors: [],
      isTimeout,
      isNetworkError,
    };
  }
  const { status, data } = err.response;
  const body = (data && typeof data === 'object' ? data : {}) as Record<string, unknown>;
  const detail =
    body.detail && typeof body.detail === 'object'
      ? (body.detail as Record<string, unknown>)
      : null;

  const code =
    (typeof body.code === 'string' && body.code) ||
    (detail && typeof detail.code === 'string' && detail.code) ||
    null;

  const currentRevision =
    typeof body.current_revision === 'number' ? body.current_revision : undefined;
  const settingName = typeof body.setting_name === 'string' ? body.setting_name : undefined;
  const affectedComputers =
    typeof body.affected_computers === 'number' ? body.affected_computers : undefined;

  const rawErrors = Array.isArray(body.errors) ? body.errors : [];
  const reasons: string[] = [];
  const errors: DeploymentValidationErrorItem[] = [];
  for (const item of rawErrors) {
    if (item && typeof item === 'object') {
      const rec = item as Record<string, unknown>;
      if (typeof rec.reason === 'string') {
        const reason = String(rec.reason);
        reasons.push(reason);
        errors.push({
          setting_name: typeof rec.setting_name === 'string' ? rec.setting_name : '_body',
          reason,
          ...(typeof rec.provider === 'string' ? { provider: rec.provider } : {}),
        });
      }
    }
  }

  return {
    status,
    code,
    currentRevision,
    settingName,
    affectedComputers,
    reasons,
    errors,
    isTimeout,
    isNetworkError,
  };
}

// ── Research Data Source External Access ─────────────────────────────────────

export interface ResearchSourceAccessItem {
  source_id: string;
  server_name: string;
  label_zh: string;
  label_en: string;
  description_zh: string;
  description_en: string;
  default_external_readable: boolean;
  external_readable: boolean;
  overridden: boolean;
  enabled: boolean;
  is_extra_plugin: boolean;
  prefixes: string[];
}

export interface ResearchSourceAccessResponse {
  revision: number;
  encryption_configured: boolean;
  sources: ResearchSourceAccessItem[];
}

export interface ResearchSourceAccessUpdatePayload {
  expected_revision?: number | null;
  overrides: Record<string, boolean | null>;
}

export interface ResearchSourceAccessUpdateResponse {
  revision: number;
  changed: string[];
  sources: ResearchSourceAccessItem[];
}

export const RESEARCH_SOURCE_ACCESS_ENDPOINT = `${DEPLOYMENT_SETTINGS_ENDPOINT}/research-sources`;

export async function fetchResearchSourceAccess(): Promise<ResearchSourceAccessResponse> {
  const { data } = await api.get<ResearchSourceAccessResponse>(RESEARCH_SOURCE_ACCESS_ENDPOINT);
  return data;
}

export async function updateResearchSourceAccess(
  payload: ResearchSourceAccessUpdatePayload,
): Promise<ResearchSourceAccessUpdateResponse> {
  const { data } = await api.put<ResearchSourceAccessUpdateResponse>(
    RESEARCH_SOURCE_ACCESS_ENDPOINT,
    payload,
  );
  return data;
}
