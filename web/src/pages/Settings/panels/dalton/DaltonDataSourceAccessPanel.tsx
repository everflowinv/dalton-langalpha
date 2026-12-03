import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { ToggleSwitch } from '@/components/ui/switch';
import {
  DaltonInlineNotice,
  DaltonLoadingRow,
  DaltonRefreshButton,
  DaltonSettingsCard,
  DaltonStatusBadge,
} from '@/components/dalton/primitives';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import {
  fetchResearchSourceAccess,
  parseDeploymentSettingsError,
  updateResearchSourceAccess,
  type ResearchSourceAccessItem,
  type ResearchSourceAccessResponse,
} from '@/lib/dalton/deploymentCredentials';
import { queryKeys } from '@/lib/queryKeys';

function localizedLabel(item: ResearchSourceAccessItem, isZh: boolean): string {
  return (isZh ? item.label_zh : item.label_en) || item.source_id;
}

function localizedDescription(item: ResearchSourceAccessItem, isZh: boolean): string {
  return (isZh ? item.description_zh : item.description_en) || '';
}

export function DaltonDataSourceAccessPanel() {
  const { t, i18n } = useTranslation(['settings', 'common']);
  const queryClient = useQueryClient();
  const identity = useCallerIdentity();
  const isAdmin = identity.status === 'ready' && identity.tier === 'admin';
  const isZh = (i18n.resolvedLanguage || i18n.language || '').toLowerCase().startsWith('zh');

  const [pendingSourceId, setPendingSourceId] = useState<string | null>(null);
  const [feedback, setFeedback] = useState<{
    tone: 'success' | 'warning' | 'error';
    text: string;
  } | null>(null);

  const query = useQuery<ResearchSourceAccessResponse>({
    queryKey: queryKeys.dalton.researchSourceAccess(),
    queryFn: fetchResearchSourceAccess,
    enabled: isAdmin,
    staleTime: 15_000,
  });

  const mutation = useMutation({
    mutationFn: async (vars: {
      sourceId: string;
      nextValue: boolean | null;
      expectedRevision: number;
    }) => {
      setPendingSourceId(vars.sourceId);
      setFeedback(null);
      return updateResearchSourceAccess({
        expected_revision: vars.expectedRevision,
        overrides: { [vars.sourceId]: vars.nextValue },
      });
    },
    onSuccess: (res) => {
      queryClient.setQueryData<ResearchSourceAccessResponse>(
        queryKeys.dalton.researchSourceAccess(),
        (prev) => ({
          revision: res.revision,
          encryption_configured: prev?.encryption_configured ?? true,
          sources: res.sources,
        }),
      );
      setFeedback({
        tone: 'success',
        text: t('settings:dalton.dataSourceAccess.savedNotice'),
      });
    },
    onError: (err) => {
      const parsed = parseDeploymentSettingsError(err);
      if (parsed.status === 409 && parsed.code === 'revision_conflict') {
        void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.researchSourceAccess() });
        setFeedback({
          tone: 'warning',
          text: t('settings:dalton.dataSourceAccess.conflictNotice'),
        });
        return;
      }
      if (parsed.status === 503 && parsed.code === 'encryption_not_configured') {
        setFeedback({
          tone: 'warning',
          text: t('settings:dalton.dataSourceAccess.encryptionMissing'),
        });
        return;
      }
      if (parsed.status === 403) {
        setFeedback({
          tone: 'warning',
          text: t('settings:adminRequiredDesc'),
        });
        return;
      }
      setFeedback({
        tone: 'error',
        text: t('settings:dalton.dataSourceAccess.saveError'),
      });
    },
    onSettled: () => {
      setPendingSourceId(null);
    },
  });

  if (identity.status === 'loading') {
    return (
      <div id="dalton-data-source-access" className="space-y-6">
        <DaltonSettingsCard title={t('settings:section.dataSourceAccess')}>
          <DaltonLoadingRow label={t('common.loading', { defaultValue: 'Loading...' })} />
        </DaltonSettingsCard>
      </div>
    );
  }

  if (!isAdmin) {
    return (
      <div id="dalton-data-source-access" className="space-y-6">
        <DaltonSettingsCard title={t('settings:section.dataSourceAccess')}>
          <DaltonInlineNotice tone="info" testId="data-source-access-admin-only">
            {t('settings:dalton.dataSourceAccess.adminOnlyNotice')}
          </DaltonInlineNotice>
        </DaltonSettingsCard>
      </div>
    );
  }

  if (query.isPending) {
    return (
      <div id="dalton-data-source-access" className="space-y-6">
        <DaltonSettingsCard title={t('settings:section.dataSourceAccess')}>
          <DaltonLoadingRow label={t('common.loading', { defaultValue: 'Loading...' })} />
        </DaltonSettingsCard>
      </div>
    );
  }

  if (!query.data) {
    return (
      <div id="dalton-data-source-access" className="space-y-6">
        <DaltonSettingsCard
          title={t('settings:section.dataSourceAccess')}
          action={
            <DaltonRefreshButton
              onClick={() => {
                void query.refetch();
              }}
              busy={query.isFetching}
            />
          }
        >
          <DaltonInlineNotice tone="error" testId="data-source-access-load-error">
            {t('settings:dalton.dataSourceAccess.loadError')}
          </DaltonInlineNotice>
        </DaltonSettingsCard>
      </div>
    );
  }

  const { revision, encryption_configured: encryptionReady, sources } = query.data;

  const handleToggle = (item: ResearchSourceAccessItem) => {
    if (!encryptionReady || mutation.isPending) return;
    mutation.mutate({
      sourceId: item.source_id,
      nextValue: !item.external_readable,
      expectedRevision: revision,
    });
  };

  const handleReset = (item: ResearchSourceAccessItem) => {
    if (!encryptionReady || mutation.isPending) return;
    mutation.mutate({
      sourceId: item.source_id,
      nextValue: null,
      expectedRevision: revision,
    });
  };

  return (
    <div id="dalton-data-source-access" className="space-y-6">
      <DaltonSettingsCard
        title={t('settings:dalton.dataSourceAccess.cardTitle')}
        description={t('settings:dalton.dataSourceAccess.cardDesc')}
        action={
          <DaltonRefreshButton
            onClick={() => {
              setFeedback(null);
              void query.refetch();
            }}
            busy={query.isFetching}
          />
        }
      >
        <div className="space-y-4">
          <DaltonInlineNotice tone="info" testId="data-source-access-policy-note">
            {t('settings:dalton.dataSourceAccess.policyNote')}
          </DaltonInlineNotice>

          {!encryptionReady && (
            <DaltonInlineNotice tone="warning" testId="data-source-access-encryption-missing">
              {t('settings:dalton.dataSourceAccess.encryptionMissing')}
            </DaltonInlineNotice>
          )}

          {feedback && (
            <DaltonInlineNotice tone={feedback.tone} testId="data-source-access-feedback">
              {feedback.text}
            </DaltonInlineNotice>
          )}

          {sources.length === 0 ? (
            <p
              className="py-4 text-sm text-[var(--color-text-secondary)]"
              data-testid="data-source-access-empty"
            >
              {t('settings:dalton.dataSourceAccess.emptyList')}
            </p>
          ) : (
            <div className="divide-y divide-[var(--color-border-muted)]" data-testid="data-source-access-list">
              {sources.map((item) => {
                const label = localizedLabel(item, isZh);
                const desc = localizedDescription(item, isZh);
                const switchId = `data-source-access-switch-${item.source_id}`;
                const descId = desc ? `data-source-access-desc-${item.source_id}` : undefined;
                const isRowBusy = pendingSourceId === item.source_id;
                const defaultLabel = item.default_external_readable
                  ? t('settings:dalton.dataSourceAccess.defaultOpen')
                  : t('settings:dalton.dataSourceAccess.defaultTeamOnly');

                return (
                  <div
                    key={item.source_id}
                    className="flex flex-col gap-3 py-3.5 sm:flex-row sm:items-center sm:justify-between"
                    data-testid={`data-source-row-${item.source_id}`}
                  >
                    <div className="min-w-0 flex-1 space-y-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <label
                          htmlFor={switchId}
                          className="text-sm font-medium text-[var(--color-text-primary)]"
                        >
                          {label}
                        </label>
                        <code className="rounded bg-[var(--color-bg-elevated)] px-1.5 py-0.5 text-[11px] text-[var(--color-text-secondary)]">
                          {item.source_id}
                        </code>
                        {item.is_extra_plugin && (
                          <DaltonStatusBadge
                            tone="accent"
                            label={t('settings:dalton.dataSourceAccess.pluginBadge')}
                            testId={`data-source-plugin-badge-${item.source_id}`}
                          />
                        )}
                        <DaltonStatusBadge
                          tone={item.overridden ? 'success' : 'neutral'}
                          label={
                            item.overridden
                              ? t('settings:dalton.dataSourceAccess.sourceAdminOverride')
                              : defaultLabel
                          }
                          testId={`data-source-origin-badge-${item.source_id}`}
                        />
                      </div>
                      {desc && (
                        <p id={descId} className="text-xs text-[var(--color-text-secondary)]">
                          {desc}
                        </p>
                      )}
                    </div>

                    <div className="flex shrink-0 items-center gap-3">
                      {item.overridden && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          disabled={!encryptionReady || mutation.isPending}
                          onClick={() => handleReset(item)}
                          data-testid={`data-source-reset-${item.source_id}`}
                        >
                          {t('settings:dalton.dataSourceAccess.resetDefault')}
                        </Button>
                      )}
                      <div className="flex items-center gap-2">
                        <span className="text-xs text-[var(--color-text-secondary)]">
                          {t('settings:dalton.dataSourceAccess.toggleLabel')}
                        </span>
                        <ToggleSwitch
                          id={switchId}
                          checked={item.external_readable}
                          onChange={() => handleToggle(item)}
                          disabled={!encryptionReady || mutation.isPending}
                          ariaLabel={`${label} — ${t('settings:dalton.dataSourceAccess.toggleLabel')}`}
                          ariaDescribedBy={descId}
                          ariaBusy={isRowBusy}
                          testId={`data-source-toggle-${item.source_id}`}
                        />
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </DaltonSettingsCard>
    </div>
  );
}

export default DaltonDataSourceAccessPanel;
