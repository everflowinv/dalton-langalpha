import { useEffect, useId, useRef, useState } from 'react';
import { FlaskConical, Plus, Trash2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Loader } from '@/components/ui/loader';
import {
  DaltonInlineNotice,
  DaltonStatusBadge,
  type DaltonStatusTone,
} from '@/components/dalton/primitives';
import {
  parseDeploymentSettingsError,
  testDeploymentCredentials,
  type CredentialSource,
  type DeploymentCredentialProbeResponse,
  type DeploymentSettingField,
  type FirecrawlKeyPoolItem,
  type ParsedDeploymentSettingsError,
} from '@/lib/dalton/deploymentCredentials';

const DEFAULT_MAX_WEB_SLOTS = 16;

interface EditablePoolRow {
  rowId: string;
  keepSlot: number | null;
  draftValue: string;
}

interface SlotProbeOutcome {
  revision: number;
  snapshotSeq: number;
  result?: DeploymentCredentialProbeResponse;
  errorText?: string;
}

export interface FirecrawlKeyPoolFieldProps {
  field: DeploymentSettingField;
  revision: number;
  snapshotSeq: number;
  poolSaveSuccessSeq: number;
  busy: boolean;
  onSavePool: (items: FirecrawlKeyPoolItem[] | null, expectedRevision: number) => void;
  formatProbeVerdict: (
    result: DeploymentCredentialProbeResponse,
  ) => { tone: 'success' | 'error' | 'warning'; text: string };
  formatProbeError: (parsed: ParsedDeploymentSettingsError) => string;
}

const SOURCE_TONE: Record<CredentialSource, DaltonStatusTone> = {
  env: 'accent',
  saved: 'success',
  vault_readonly: 'warning',
  vault_error: 'danger',
  unset: 'neutral',
};

function slotEnvName(slotIndexOneBased: number): string {
  return slotIndexOneBased === 1
    ? 'FIRECRAWL_API_KEY'
    : `FIRECRAWL_API_KEY_${slotIndexOneBased}`;
}

function buildRowsFromField(
  field: DeploymentSettingField,
  revision: number,
  seq: number,
): EditablePoolRow[] {
  const slots = field.slots ?? [];
  if (slots.length > 0) {
    return slots.map((s) => ({
      rowId: `saved-${s.slot}-r${revision}-s${seq}`,
      keepSlot: s.slot,
      draftValue: '',
    }));
  }
  return [
    {
      rowId: `empty-1-r${revision}-s${seq}`,
      keepSlot: null,
      draftValue: '',
    },
  ];
}

/** Ordered Firecrawl API key pool control (`secret_list`, web limit 16 slots, env >16 read-only). */
export function FirecrawlKeyPoolField({
  field,
  revision,
  snapshotSeq,
  poolSaveSuccessSeq,
  busy,
  onSavePool,
  formatProbeVerdict,
  formatProbeError,
}: FirecrawlKeyPoolFieldProps) {
  const { t, i18n } = useTranslation();
  const baseId = useId();
  const isZh = i18n.language.startsWith('zh');
  const maxWebSlots = field.max_web_slots ?? DEFAULT_MAX_WEB_SLOTS;
  const isEnvLocked = field.source === 'env';

  const rowCounterRef = useRef(0);
  const [rows, setRows] = useState<EditablePoolRow[]>(() =>
    buildRowsFromField(field, revision, snapshotSeq),
  );
  const [dirtyBaseRevision, setDirtyBaseRevision] = useState<number | null>(null);
  const [probingSlotKey, setProbingSlotKey] = useState<string | null>(null);
  const [probeOutcomes, setProbeOutcomes] = useState<Record<string, SlotProbeOutcome>>({});
  const probeEpochRef = useRef<Record<string, number>>({});
  const probeAbortRef = useRef<Record<string, AbortController>>({});
  const lastSyncSeqRef = useRef(snapshotSeq);
  const lastPoolSaveSeqRef = useRef(poolSaveSuccessSeq);

  const abortAllSlotProbes = () => {
    for (const [k, ctrl] of Object.entries(probeAbortRef.current)) {
      probeEpochRef.current[k] = (probeEpochRef.current[k] ?? 0) + 1;
      ctrl.abort();
      delete probeAbortRef.current[k];
    }
    setProbingSlotKey(null);
    setProbeOutcomes({});
  };

  useEffect(() => {
    return () => {
      for (const ctrl of Object.values(probeAbortRef.current)) {
        ctrl.abort();
      }
    };
  }, []);

  useEffect(() => {
    if (lastPoolSaveSeqRef.current === poolSaveSuccessSeq) return;
    lastPoolSaveSeqRef.current = poolSaveSuccessSeq;
    setDirtyBaseRevision(null);
  }, [poolSaveSuccessSeq]);

  // Re-sync rows when a fresh snapshot arrives and there are no pending local edits (or when server is env-locked).
  useEffect(() => {
    if (lastSyncSeqRef.current === snapshotSeq) return;
    lastSyncSeqRef.current = snapshotSeq;
    abortAllSlotProbes();
    if (dirtyBaseRevision === null || isEnvLocked) {
      setRows(buildRowsFromField(field, revision, snapshotSeq));
      setDirtyBaseRevision(null);
    }
  }, [snapshotSeq, revision, field, dirtyBaseRevision, isEnvLocked]);

  const clearSlotProbe = (slotKey: string) => {
    probeEpochRef.current[slotKey] = (probeEpochRef.current[slotKey] ?? 0) + 1;
    const ctrl = probeAbortRef.current[slotKey];
    if (ctrl) {
      delete probeAbortRef.current[slotKey];
      ctrl.abort();
    }
    setProbingSlotKey((cur) => (cur === slotKey ? null : cur));
    setProbeOutcomes((prev) => {
      if (!prev[slotKey]) return prev;
      const next = { ...prev };
      delete next[slotKey];
      return next;
    });
  };

  const markDirty = () => {
    setDirtyBaseRevision((prev) => (prev === null ? revision : prev));
  };

  const isStaleDraft = dirtyBaseRevision !== null && dirtyBaseRevision !== revision;

  const handleDiscardDraft = () => {
    abortAllSlotProbes();
    setRows(buildRowsFromField(field, revision, snapshotSeq));
    setDirtyBaseRevision(null);
  };

  const handleRebaseDraft = () => {
    abortAllSlotProbes();
    setDirtyBaseRevision(revision);
  };

  const handleDraftChange = (rowId: string, value: string) => {
    markDirty();
    clearSlotProbe(rowId);
    setRows((prev) =>
      prev.map((row) => (row.rowId === rowId ? { ...row, draftValue: value } : row)),
    );
  };

  const handleAddSlot = () => {
    if (rows.length >= maxWebSlots) return;
    markDirty();
    rowCounterRef.current += 1;
    setRows((prev) => [
      ...prev,
      {
        rowId: `added-${rowCounterRef.current}`,
        keepSlot: null,
        draftValue: '',
      },
    ]);
  };

  const handleRemoveSlot = (rowId: string) => {
    markDirty();
    clearSlotProbe(rowId);
    setRows((prev) => {
      const remaining = prev.filter((row) => row.rowId !== rowId);
      if (remaining.length === 0) {
        rowCounterRef.current += 1;
        return [
          {
            rowId: `empty-${rowCounterRef.current}`,
            keepSlot: null,
            draftValue: '',
          },
        ];
      }
      return remaining;
    });
  };

  const buildPoolPayload = (): FirecrawlKeyPoolItem[] => {
    const items: FirecrawlKeyPoolItem[] = [];
    for (const row of rows) {
      const trimmed = row.draftValue.trim();
      if (trimmed) {
        items.push({ value: trimmed });
      } else if (row.keepSlot !== null) {
        items.push({ keep_slot: row.keepSlot });
      }
    }
    return items;
  };

  const handleSave = () => {
    const items = buildPoolPayload();
    const targetRev = dirtyBaseRevision ?? revision;
    onSavePool(items, targetRev);
  };

  const handleClearAll = () => {
    abortAllSlotProbes();
    const targetRev = dirtyBaseRevision ?? revision;
    onSavePool(null, targetRev);
  };

  const handleProbeSlot = async (
    slotKey: string,
    opts: { savedSlot: number | null; draftValue?: string },
  ) => {
    const reqRev = dirtyBaseRevision ?? revision;
    const reqSeq = snapshotSeq;
    const runEpoch = (probeEpochRef.current[slotKey] ?? 0) + 1;
    probeEpochRef.current[slotKey] = runEpoch;
    probeAbortRef.current[slotKey]?.abort();
    const ctrl = new AbortController();
    probeAbortRef.current[slotKey] = ctrl;

    setProbingSlotKey(slotKey);
    setProbeOutcomes((prev) => {
      if (!prev[slotKey]) return prev;
      const next = { ...prev };
      delete next[slotKey];
      return next;
    });

    const isCurrent = () =>
      probeEpochRef.current[slotKey] === runEpoch && lastSyncSeqRef.current === reqSeq;

    try {
      const trimmedDraft = (opts.draftValue ?? '').trim();
      const res = trimmedDraft
        ? await testDeploymentCredentials(
            'firecrawl_keys',
            { FIRECRAWL_API_KEY: trimmedDraft },
            { expectedRevision: reqRev, signal: ctrl.signal },
          )
        : await testDeploymentCredentials(
            'firecrawl_keys',
            {},
            {
              expectedRevision: reqRev,
              slot: opts.savedSlot ?? 1,
              signal: ctrl.signal,
            },
          );
      if (!isCurrent()) return;
      setProbeOutcomes((prev) => ({
        ...prev,
        [slotKey]: { revision: reqRev, snapshotSeq: reqSeq, result: res },
      }));
    } catch (err) {
      if (!isCurrent()) return;
      const parsed = parseDeploymentSettingsError(err);
      setProbeOutcomes((prev) => ({
        ...prev,
        [slotKey]: {
          revision: reqRev,
          snapshotSeq: reqSeq,
          errorText: formatProbeError(parsed),
        },
      }));
    } finally {
      if (probeAbortRef.current[slotKey] === ctrl) {
        delete probeAbortRef.current[slotKey];
      }
      if (probeEpochRef.current[slotKey] === runEpoch) {
        setProbingSlotKey((cur) => (cur === slotKey ? null : cur));
      }
    }
  };

  const envSlots = field.slots ?? [];
  const envSlotCount = field.slot_count ?? envSlots.length;
  const envExceedsWebLimit = Boolean(field.env_exceeds_web_limit) || envSlotCount > maxWebSlots;

  const sourceBadgeText =
    field.source === 'env'
      ? t('settings:dalton.deploymentCredentials.sourceEnv')
      : field.source === 'saved'
        ? t('settings:dalton.deploymentCredentials.sourceSaved')
        : t('settings:dalton.deploymentCredentials.sourceUnset');

  const canSaveEditable =
    !isEnvLocked &&
    !isStaleDraft &&
    !busy &&
    probingSlotKey === null &&
    (dirtyBaseRevision !== null || buildPoolPayload().length > 0);

  return (
    <div className="space-y-3" data-testid="firecrawl-key-pool-section">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div className="text-xs font-medium text-[var(--color-text-primary)]">
            {isZh ? field.label_zh : field.label_en}
          </div>
          <p className="text-xs text-[var(--color-text-tertiary)]">
            {t('settings:dalton.deploymentCredentials.firecrawlPoolDesc', {
              max: maxWebSlots,
            })}
          </p>
        </div>
        <DaltonStatusBadge
          tone={SOURCE_TONE[field.source]}
          dot
          label={sourceBadgeText}
          testId="firecrawl-pool-source-badge"
        />
      </div>

      {isEnvLocked && (
        <DaltonInlineNotice tone="info" testId="firecrawl-env-locked-notice">
          {t('settings:dalton.deploymentCredentials.envLockedHint')}
        </DaltonInlineNotice>
      )}

      {field.pool_warning === 'env_backup_without_primary' && (
        <DaltonInlineNotice tone="warning" testId="firecrawl-backup-without-primary-notice">
          {t('settings:dalton.deploymentCredentials.firecrawlBackupWithoutPrimary')}
        </DaltonInlineNotice>
      )}

      {isEnvLocked && envExceedsWebLimit && (
        <DaltonInlineNotice tone="info" testId="firecrawl-env-exceeds-limit-notice">
          {t('settings:dalton.deploymentCredentials.firecrawlEnvExceedsLimit', {
            count: envSlotCount,
            max: maxWebSlots,
          })}
        </DaltonInlineNotice>
      )}

      {!isEnvLocked && isStaleDraft && (
        <DaltonInlineNotice tone="warning" testId="firecrawl_keys-stale-draft-notice">
          <div className="space-y-2">
            <div>
              {t('settings:dalton.deploymentCredentials.staleDraftNotice', {
                current: revision,
                base: dirtyBaseRevision,
              })}
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="h-7 text-xs"
                data-testid="firecrawl_keys-discard-draft-btn"
                onClick={handleDiscardDraft}
              >
                {t('settings:dalton.deploymentCredentials.discardDraft')}
              </Button>
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="h-7 text-xs"
                data-testid="firecrawl_keys-rebase-draft-btn"
                onClick={handleRebaseDraft}
              >
                {t('settings:dalton.deploymentCredentials.confirmDraftRebase', {
                  revision,
                })}
              </Button>
            </div>
          </div>
        </DaltonInlineNotice>
      )}

      {isEnvLocked ? (
        <div className="space-y-2.5" data-testid="firecrawl-env-slots-list">
          {envSlots.map((slotInfo) => {
            const slotKey = `env-slot-${slotInfo.slot}`;
            const outcome =
              probeOutcomes[slotKey]?.snapshotSeq === snapshotSeq
                ? probeOutcomes[slotKey]
                : undefined;
            const isSlotProbing = probingSlotKey === slotKey;
            return (
              <div
                key={slotInfo.key}
                className="space-y-1.5 rounded-md border border-[var(--color-border-muted)] bg-[var(--color-bg-elevated)]/40 p-2.5"
                data-testid={`firecrawl-env-slot-row-${slotInfo.slot}`}
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-mono text-xs font-medium text-[var(--color-text-secondary)]">
                    #{slotInfo.slot} ({slotInfo.key})
                  </span>
                  <DaltonStatusBadge
                    tone="accent"
                    label={`${t('settings:dalton.deploymentCredentials.fieldConfigured')} · ${t('settings:dalton.deploymentCredentials.sourceShortEnv')}`}
                    testId={`firecrawl-slot-badge-${slotInfo.slot}`}
                  />
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <Input
                    type="password"
                    value=""
                    disabled
                    readOnly
                    placeholder="••••••••"
                    className="flex-1 min-w-[180px]"
                    data-testid={`firecrawl-env-slot-input-${slotInfo.slot}`}
                  />
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={probingSlotKey !== null || busy}
                    onClick={() => {
                      void handleProbeSlot(slotKey, { savedSlot: slotInfo.slot });
                    }}
                    data-testid={`firecrawl-test-slot-${slotInfo.slot}`}
                    className="gap-1.5 shrink-0"
                  >
                    {isSlotProbing ? (
                      <Loader
                        size={12}
                        label={t('settings:dalton.deploymentCredentials.testing')}
                      />
                    ) : (
                      <FlaskConical className="h-3.5 w-3.5" />
                    )}
                    <span>{t('settings:dalton.deploymentCredentials.testConnectivity')}</span>
                  </Button>
                </div>
                {outcome?.result && (
                  <DaltonInlineNotice
                    tone={formatProbeVerdict(outcome.result).tone}
                    testId={`firecrawl-slot-probe-result-${slotInfo.slot}`}
                  >
                    {formatProbeVerdict(outcome.result).text}
                  </DaltonInlineNotice>
                )}
                {outcome?.errorText && (
                  <DaltonInlineNotice
                    tone="error"
                    testId={`firecrawl-slot-probe-error-${slotInfo.slot}`}
                  >
                    {outcome.errorText}
                  </DaltonInlineNotice>
                )}
              </div>
            );
          })}
        </div>
      ) : (
        <div className="space-y-2.5" data-testid="firecrawl-editable-slots-list">
          {rows.map((row, idx) => {
            const displaySlot = idx + 1;
            const envLabel = slotEnvName(displaySlot);
            const outcome =
              probeOutcomes[row.rowId]?.snapshotSeq === snapshotSeq
                ? probeOutcomes[row.rowId]
                : undefined;
            const isSlotProbing = probingSlotKey === row.rowId;
            const canProbeRow = Boolean(row.draftValue.trim() || row.keepSlot !== null);
            return (
              <div
                key={row.rowId}
                className="space-y-1.5 rounded-md border border-[var(--color-border-muted)] bg-[var(--color-bg-elevated)]/40 p-2.5"
                data-testid={`firecrawl-slot-row-${displaySlot}`}
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <label
                    htmlFor={`${baseId}-fc-slot-${displaySlot}`}
                    className="font-mono text-xs font-medium text-[var(--color-text-secondary)]"
                  >
                    #{displaySlot} ({envLabel})
                  </label>
                  <DaltonStatusBadge
                    tone={row.keepSlot !== null ? 'success' : 'neutral'}
                    label={
                      row.keepSlot !== null
                        ? `${t('settings:dalton.deploymentCredentials.fieldConfigured')} · ${t('settings:dalton.deploymentCredentials.sourceShortSaved')}`
                        : t('settings:dalton.deploymentCredentials.fieldUnset')
                    }
                    testId={`firecrawl-slot-badge-${displaySlot}`}
                  />
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <Input
                    id={`${baseId}-fc-slot-${displaySlot}`}
                    type="password"
                    value={row.draftValue}
                    disabled={busy || isSlotProbing}
                    onChange={(e) => handleDraftChange(row.rowId, e.target.value)}
                    placeholder={
                      row.keepSlot !== null
                        ? t('settings:dalton.deploymentCredentials.secretSavedPlaceholder')
                        : t('settings:dalton.deploymentCredentials.secretEmptyPlaceholder')
                    }
                    autoComplete="new-password"
                    className="flex-1 min-w-[180px]"
                    data-testid={`firecrawl-slot-input-${displaySlot}`}
                  />
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    disabled={!canProbeRow || probingSlotKey !== null || busy || isStaleDraft}
                    onClick={() => {
                      void handleProbeSlot(row.rowId, {
                        savedSlot: row.keepSlot,
                        draftValue: row.draftValue,
                      });
                    }}
                    data-testid={`firecrawl-test-slot-${displaySlot}`}
                    className="gap-1.5 shrink-0"
                  >
                    {isSlotProbing ? (
                      <Loader
                        size={12}
                        label={t('settings:dalton.deploymentCredentials.testing')}
                      />
                    ) : (
                      <FlaskConical className="h-3.5 w-3.5" />
                    )}
                    <span>{t('settings:dalton.deploymentCredentials.testConnectivity')}</span>
                  </Button>
                  {(rows.length > 1 || row.keepSlot !== null) && (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      disabled={busy || isSlotProbing}
                      onClick={() => handleRemoveSlot(row.rowId)}
                      data-testid={`firecrawl-remove-slot-${displaySlot}`}
                      aria-label={t('settings:dalton.deploymentCredentials.firecrawlRemoveSlot', {
                        slot: displaySlot,
                      })}
                      className="shrink-0 px-2 text-xs"
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </Button>
                  )}
                </div>
                {outcome?.result && (
                  <DaltonInlineNotice
                    tone={formatProbeVerdict(outcome.result).tone}
                    testId={`firecrawl-slot-probe-result-${displaySlot}`}
                  >
                    {formatProbeVerdict(outcome.result).text}
                  </DaltonInlineNotice>
                )}
                {outcome?.errorText && (
                  <DaltonInlineNotice
                    tone="error"
                    testId={`firecrawl-slot-probe-error-${displaySlot}`}
                  >
                    {outcome.errorText}
                  </DaltonInlineNotice>
                )}
              </div>
            );
          })}

          <div className="flex flex-wrap items-center gap-2 pt-1">
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={rows.length >= maxWebSlots || busy || probingSlotKey !== null}
              onClick={handleAddSlot}
              data-testid="firecrawl-add-slot-btn"
              className="gap-1.5"
            >
              <Plus className="h-3.5 w-3.5" />
              <span>
                {t('settings:dalton.deploymentCredentials.firecrawlAddSlot')} ({rows.length}/
                {maxWebSlots})
              </span>
            </Button>
            <Button
              type="button"
              size="sm"
              disabled={!canSaveEditable}
              onClick={handleSave}
              data-testid="firecrawl-save-pool-btn"
            >
              {t('settings:dalton.deploymentCredentials.firecrawlSavePool')}
            </Button>
            {field.source === 'saved' && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                disabled={busy || probingSlotKey !== null || isStaleDraft}
                onClick={handleClearAll}
                data-testid="firecrawl-clear-all-btn"
              >
                {t('settings:dalton.deploymentCredentials.firecrawlClearAll')}
              </Button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
