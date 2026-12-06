import { useContext, useEffect, useMemo } from 'react';
import { QueryClient, QueryClientContext, useQuery } from '@tanstack/react-query';
import { api } from '@/api/client';
import {
  BRAND_NAME,
  DALTON_PROFILE,
  isCoreProfileBuild,
  type DaltonProfile,
} from '@/config/brand';
import { setRuntimeBrandName, syncDocumentTitle } from '@/config/publicConfig';
import { queryKeys } from '@/lib/queryKeys';

/**
 * Capability identifiers published by `GET /api/v1/dalton/capabilities`
 * (mirrors `src/dalton/capabilities.py:CapabilityId`).
 */
export const CAPABILITY_IDS = [
  'researchdata_bridge',
  'alphaengine',
  'guidepoint',
  'company_wiki',
  'sales_notes',
  'tmtb',
  'funda_ai',
  'bbg',
  'feishu_docs',
  'channel_gateway',
  'channel_feishu',
  'channel_discord',
  'channel_weixin',
  'data_jobs',
  'conversation_archive',
  'native_oauth_sync',
  'transcription',
  'colleague_sharing',
  'fund_automations',
  'problem_reports',
  'estimates',
  'cn_hk',
  'community_sources',
  // DALTON-HOOK(personal-integrations): personal Google & Feishu calendar/mail capabilities
  'google_calendar',
  'feishu_calendar',
  'feishu_mail',
  'google_gmail',
  // DALTON-HOOK(standalone-core): gate upstream langalpha-research bundle & onboarding
  'upstream_research_skills',
  // DALTON-HOOK(mcp-gateway): remote MCP gateway (OAuth 2.1 + /mcp, default off in both profiles)
  'mcp_gateway',
] as const;

export type CapabilityId = (typeof CAPABILITY_IDS)[number];

export const PERSONAL_INTEGRATION_CAPABILITIES: readonly CapabilityId[] = [
  'google_calendar',
  'feishu_calendar',
  'feishu_mail',
  'google_gmail',
];

/**
 * Everflow build default capability set (all optional capabilities except
 * opt-in `transcription`, `problem_reports`, `upstream_research_skills`, and `mcp_gateway`).
 * Used on first paint in Everflow builds so existing Everflow views render
 * immediately with zero flicker or extra wait.
 */
export const EVERFLOW_DEFAULT_CAPABILITIES: readonly CapabilityId[] = [
  'researchdata_bridge',
  'alphaengine',
  'guidepoint',
  'company_wiki',
  'sales_notes',
  'tmtb',
  'funda_ai',
  'bbg',
  'feishu_docs',
  'channel_gateway',
  'channel_feishu',
  'channel_discord',
  'channel_weixin',
  'data_jobs',
  'conversation_archive',
  'native_oauth_sync',
  'colleague_sharing',
  'fund_automations',
  'estimates',
  'cn_hk',
  'community_sources',
  // DALTON-HOOK(personal-integrations): enabled by default in Everflow builds
  'google_calendar',
  'feishu_calendar',
  'feishu_mail',
  'google_gmail',
];

/**
 * Core build default capability set (`company_wiki` and `upstream_research_skills`
 * are enabled by default in Standalone Core; optional Everflow capabilities remain
 * disabled until `/api/v1/dalton/capabilities` confirms otherwise).
 */
export const CORE_DEFAULT_CAPABILITIES: readonly CapabilityId[] = [
  'company_wiki',
  // DALTON-HOOK(standalone-core): enabled by default in Standalone Core
  'upstream_research_skills',
];

export const EVERFLOW_DEFAULT_CAPABILITY_SET: ReadonlySet<CapabilityId> = new Set(
  EVERFLOW_DEFAULT_CAPABILITIES,
);
export const CORE_DEFAULT_CAPABILITY_SET: ReadonlySet<CapabilityId> = new Set(
  CORE_DEFAULT_CAPABILITIES,
);

export function getBuildDefaultCapabilitySet(): ReadonlySet<CapabilityId> {
  return isCoreProfileBuild ? CORE_DEFAULT_CAPABILITY_SET : EVERFLOW_DEFAULT_CAPABILITY_SET;
}

export type CapabilityRequirement = CapabilityId | readonly CapabilityId[] | null | undefined;

/**
 * Evaluate whether `capabilities` satisfies a single capability or an OR-list
 * of capabilities (any one enabled satisfies an array requirement).
 */
export function hasRequiredCapability(
  capabilities: ReadonlySet<CapabilityId> | null | undefined,
  required: CapabilityRequirement,
): boolean {
  if (!required) return true;
  const active = capabilities ?? getBuildDefaultCapabilitySet();
  if (typeof required === 'string') {
    return active.has(required);
  }
  if (required.length === 0) return true;
  return required.some((cap) => active.has(cap));
}

export interface CapabilitiesApiResponse {
  profile: DaltonProfile;
  capabilities: CapabilityId[];
  fingerprint?: string;
  brand_name?: string;
  brand?: {
    name?: string;
  };
  ticker_logos?: boolean;
  market_enabled?: boolean;
  /** Whether file and chart comments are on (`dalton.artifact_publishing`). */
  artifact_comments?: boolean;
  /** Whether completed-run delivery failures can be dismissed on the server. */
  delivery_dismiss_supported?: boolean;
}

export async function fetchDaltonCapabilities(): Promise<CapabilitiesApiResponse> {
  const { data } = await api.get<CapabilitiesApiResponse>('/api/v1/dalton/capabilities');
  return data;
}

export interface UseCapabilitiesResult {
  profile: DaltonProfile;
  capabilities: ReadonlySet<CapabilityId>;
  hasCapability: (required: CapabilityRequirement) => boolean;
  brandName: string;
  fingerprint: string | null;
  /** Whether `/api/v1/market-data/logos/{symbol}` is backed by Ginlix Data. */
  tickerLogosEnabled: boolean;
  /** Whether the market / watchlist surface (`/market`) is enabled for this deployment. */
  marketEnabled?: boolean;
  /** Whether file and chart comments are on for this deployment (`dalton.artifact_publishing`). */
  artifactCommentsEnabled: boolean;
  /** Whether the server supports dismissing completed runs whose delivery failed. */
  deliveryDismissSupported?: boolean;
  /**
   * True only during initial load of a Core profile build so Core UI can render
   * a lightweight placeholder while avoiding any flash of proprietary cards.
   * Always false on first paint in Everflow builds.
   */
  isLoading: boolean;
  isLoaded: boolean;
  isCoreBuild: boolean;
  isEverflowBuild: boolean;
}

const FALLBACK_QUERY_CLIENT = new QueryClient({
  defaultOptions: {
    queries: {
      enabled: false,
      retry: false,
    },
  },
});

export function useCapabilities(options: { enabled?: boolean } = {}): UseCapabilitiesResult {
  const { enabled = true } = options;
  const contextClient = useContext(QueryClientContext);
  const queryEnabled = enabled && contextClient !== undefined;

  const query = useQuery<CapabilitiesApiResponse>(
    {
      queryKey: queryKeys.dalton.capabilities(),
      queryFn: fetchDaltonCapabilities,
      enabled: queryEnabled,
      staleTime: 60_000,
      refetchOnWindowFocus: true,
      retry: 1,
    },
    contextClient ?? FALLBACK_QUERY_CLIENT,
  );

  const capabilities = useMemo<ReadonlySet<CapabilityId>>(() => {
    if (query.data?.capabilities) {
      return new Set(query.data.capabilities);
    }
    return getBuildDefaultCapabilitySet();
  }, [query.data?.capabilities]);

  const profile: DaltonProfile = query.data?.profile ?? DALTON_PROFILE;
  const serverBrandName =
    query.data?.brand_name?.trim() ||
    query.data?.brand?.name?.trim() ||
    '';
  const brandName = serverBrandName || BRAND_NAME;

  const isLoading = isCoreProfileBuild && queryEnabled && query.isPending;
  const isLoaded = query.data !== undefined;

  useEffect(() => {
    if (!isLoaded || !serverBrandName) return;
    setRuntimeBrandName(serverBrandName);
    syncDocumentTitle(serverBrandName);
  }, [isLoaded, serverBrandName]);
  const tickerLogosEnabled = isLoaded
    ? query.data.ticker_logos === true
    : !isCoreProfileBuild;
  const marketEnabled = isLoaded ? query.data.market_enabled !== false : true;
  // Off until the deployment says so in a Core build; Everflow ships it on.
  const artifactCommentsEnabled = isLoaded
    ? query.data.artifact_comments !== false
    : !isCoreProfileBuild;
  // Only offer delivery-failure dismiss when the server confirms support (or Everflow default).
  const deliveryDismissSupported = isLoaded
    ? query.data.delivery_dismiss_supported === true
    : !isCoreProfileBuild;

  const hasCapability = useMemo(
    () => (required: CapabilityRequirement) => hasRequiredCapability(capabilities, required),
    [capabilities],
  );

  return {
    profile,
    capabilities,
    hasCapability,
    brandName,
    fingerprint: query.data?.fingerprint ?? null,
    tickerLogosEnabled,
    marketEnabled,
    artifactCommentsEnabled,
    deliveryDismissSupported,
    isLoading,
    isLoaded,
    isCoreBuild: isCoreProfileBuild,
    isEverflowBuild: !isCoreProfileBuild,
  };
}
