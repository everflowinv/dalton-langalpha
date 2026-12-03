import { useTranslation } from 'react-i18next';
import { useCachedSelectorModelContext } from '@/hooks/useModelName'; // DALTON-HOOK(subagent-actual-model)
import { resolveSelectorModelDisplay } from '@/lib/antigravitySeries'; // DALTON-HOOK(subagent-actual-model)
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
  // DALTON-HOOK(subagent-actual-model): reuse the composer model selector's naming helper
  // (Antigravity series + effort, catalog metadata, and server fallbackDisplayName).
  const { metadata, rawMetadata, seriesCatalog, customModels } = useCachedSelectorModelContext();
  const { name, seriesEffort, hasCatalogName } = resolveSelectorModelDisplay(model.id, {
    seriesCatalog,
    rawMetadata,
    metadata,
    customModels,
    fallbackDisplayName: model.displayName,
  });
  const provider = metadata?.[model.id]?.provider ?? (model.provider || undefined);
  const effort = effortLabelFor(t, model.effort ?? seriesEffort ?? null);
  return {
    provider,
    shown: nameBesideMark(name, provider).shown,
    effort,
    marked: !!(provider && llmProviderArt(provider)),
    spoken: effort ? t('chat.runModel.withEffort', { model: name, effort }) : name,
    hasCatalogName,
  };
}
