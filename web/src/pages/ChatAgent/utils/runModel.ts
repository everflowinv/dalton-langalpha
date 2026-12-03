import type { RunModel } from '@/types/chat';

/** A model as the wire carries it (`{id, provider, effort?}`) on a subagent
 *  run or a hand-off, or undefined for anything else. A run from before the
 *  server sent it has none, and an effort that is not a string is dropped
 *  rather than the model. */
export function parseRunModel(value: unknown): RunModel | undefined {
  if (!value || typeof value !== 'object') return undefined;
  // DALTON-HOOK(subagent-actual-model): preserve server-derived display_name on admission model.
  const { id, provider, effort, display_name, displayName: camelDisplay } = value as {
    id?: unknown;
    provider?: unknown;
    effort?: unknown;
    display_name?: unknown;
    displayName?: unknown;
  };
  if (typeof id !== 'string' || !id || typeof provider !== 'string' || !provider) return undefined;
  const rawDisplay = display_name ?? camelDisplay;
  const displayName = typeof rawDisplay === 'string' && rawDisplay.trim() ? rawDisplay.trim() : undefined;
  return {
    id,
    provider,
    ...(typeof effort === 'string' && effort ? { effort } : {}),
    ...(displayName ? { displayName } : {}),
  };
}

// DALTON-HOOK(subagent-actual-model): parse confirmed final executed model from wire payloads.
// Provider is optional (omitted / undefined when absent, never '').
export function parseFinalModel(value: unknown, fallbackKey?: unknown): RunModel | undefined {
  const key = typeof fallbackKey === 'string' && fallbackKey.trim() ? fallbackKey.trim() : undefined;
  if (typeof value === 'string') {
    const id = value.trim();
    return id ? { id } : key ? { id: key } : undefined;
  }
  if (value && typeof value === 'object') {
    const raw = value as {
      id?: unknown;
      provider?: unknown;
      effort?: unknown;
      display_name?: unknown;
      displayName?: unknown;
    };
    const id = typeof raw.id === 'string' && raw.id.trim() ? raw.id.trim() : key;
    if (!id) return undefined;
    const provider = typeof raw.provider === 'string' && raw.provider.trim() ? raw.provider.trim() : undefined;
    const effort = typeof raw.effort === 'string' && raw.effort.trim() ? raw.effort.trim() : undefined;
    const rawDisplay = raw.display_name ?? raw.displayName;
    const displayName = typeof rawDisplay === 'string' && rawDisplay.trim() ? rawDisplay.trim() : undefined;
    return {
      id,
      ...(provider ? { provider } : {}),
      ...(effort ? { effort } : {}),
      ...(displayName ? { displayName } : {}),
    };
  }
  return key ? { id: key } : undefined;
}

// DALTON-HOOK(subagent-actual-model): single model-selection helper shared across all subagent surfaces.
// Prefers confirmed finalModel; falls back to upstream admission model when finalModel was not recorded.
export function resolveSubagentModelValue(
  finalModel: RunModel | string | null | undefined,
  fallbackModel?: RunModel | null,
): RunModel | undefined {
  const parsed = parseFinalModel(finalModel);
  if (parsed) {
    const sameFallback = fallbackModel && fallbackModel.id === parsed.id ? fallbackModel : undefined;
    const provider = parsed.provider || sameFallback?.provider || undefined;
    const effort = parsed.effort || sameFallback?.effort || undefined;
    const displayName = parsed.displayName || sameFallback?.displayName || undefined;
    return {
      id: parsed.id,
      ...(provider ? { provider } : {}),
      ...(effort ? { effort } : {}),
      ...(displayName ? { displayName } : {}),
    };
  }
  if (!fallbackModel) return undefined;
  const provider = fallbackModel.provider?.trim() || undefined;
  return {
    id: fallbackModel.id,
    ...(provider ? { provider } : {}),
    ...(fallbackModel.effort ? { effort: fallbackModel.effort } : {}),
    ...(fallbackModel.displayName ? { displayName: fallbackModel.displayName } : {}),
  };
}

// DALTON-HOOK(subagent-actual-model): shared run/telemetry display-model selector reused across all subagent surfaces.
// Prefers confirmed finalModel (or an explicit fallback such as workflow child drill-in), falling back to upstream
// admission model when finalModel was not recorded (e.g. live runs or Claude Code CLI subagents).
export function resolveSubagentDisplayModel(
  source: { finalModel?: RunModel | string | null; model?: RunModel | null } | null | undefined,
  extraFinalModel?: RunModel | string | null,
): RunModel | undefined {
  return resolveSubagentModelValue(
    source?.finalModel ?? extraFinalModel,
    source?.model,
  );
}
