import { useTranslation } from 'react-i18next';
import { getModelDisplayName } from '@/components/ui/chat-input.helpers';
import { useModelMetadata } from '@/hooks/useModelName';
import { effortLabelFor } from '@/lib/effortLabels';
import { llmProviderArt, nameBesideMark } from '@/lib/providerArt';
import type { RunModel } from '@/types/chat';

/** How a run's model reads wherever it is named: its display name, the mark
 *  the model menu draws for it (the catalog's own provider, so a Claude Code
 *  row's is Claude Code's, not the API's, else the run's), the name without
 *  the brand word that mark stands for, its effort, and all of it as a screen
 *  reader hears it. */
export function useRunModelLook(model: RunModel): {
  // DALTON-HOOK(subagent-actual-model): provider may be omitted on final_model; expose whether a catalog display name exists.
  provider: string | undefined;
  shown: string;
  effort: string | null;
  marked: boolean;
  spoken: string;
  hasCatalogName: boolean;
} {
  const { t } = useTranslation();
  const metadata = useModelMetadata();
  // DALTON-HOOK(subagent-actual-model): prefer runtime-known catalog displayName (covers hidden models
  // absent from GET /api/v1/models), then live catalog metadata; fall back to getModelDisplayName when allowed.
  const catalogName = model.displayName?.trim() || metadata?.[model.id]?.display_name?.trim() || '';
  const name = catalogName || getModelDisplayName(model.id, metadata);
  const provider = metadata?.[model.id]?.provider ?? (model.provider || undefined);
  const effort = effortLabelFor(t, model.effort ?? null);
  return {
    provider,
    shown: nameBesideMark(name, provider).shown,
    effort,
    marked: !!(provider && llmProviderArt(provider)),
    spoken: effort ? t('chat.runModel.withEffort', { model: name, effort }) : name,
    hasCatalogName: !!catalogName,
  };
}
