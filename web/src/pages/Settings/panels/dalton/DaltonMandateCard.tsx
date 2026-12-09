import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import {
  DaltonInlineNotice,
  DaltonLoadingRow,
  DaltonRefreshButton,
  DaltonSettingsCard,
} from '@/components/dalton/primitives';
import { parseDeploymentSettingsError } from '@/lib/dalton/deploymentCredentials';
import { queryKeys } from '@/lib/queryKeys';
import {
  fetchDaltonMandate,
  updateDaltonMemberMandate,
  updateDaltonTeamMandate,
  type DaltonMandateField,
  type DaltonMandateOverrides,
  type DaltonMandateResponse,
  type DaltonMandateUpdatePayload,
  type DaltonMandateValues,
} from '@/pages/Settings/utils/daltonApi';

export const MANDATE_FIELDS: readonly DaltonMandateField[] = [
  'long_hurdle_annual',
  'short_hurdle_annual',
  'min_total_return',
  'max_adverse_move_act_now',
  'max_entry_distance',
  'call_hurdle_annual',
  'anchor_stale_days',
  'anchor_stale_move',
];

const isDays = (field: DaltonMandateField) => field === 'anchor_stale_days';

/** Stored value -> what the person sees and types: a percentage, or days. */
export function mandateToInput(field: DaltonMandateField, value: number): string {
  if (isDays(field)) return String(Math.round(value));
  return String(Math.round(value * 10000) / 100);
}

/** Typed text -> stored value, or null when it is not a valid number in range. */
export function mandateFromInput(field: DaltonMandateField, raw: string): number | null {
  const text = raw.trim();
  if (!text) return null;
  const num = Number(text);
  if (!Number.isFinite(num)) return null;
  if (isDays(field)) {
    return Number.isInteger(num) && num >= 1 && num <= 365 ? num : null;
  }
  if (num < 0 || num > 100) return null;
  return Math.round(num * 100) / 10000;
}

type Inputs = Record<DaltonMandateField, string>;

/** An edit in progress: the revision it started from, the typed values and the fields the person changed. */
interface Draft {
  revision: number;
  values: Inputs;
  touched: DaltonMandateField[];
}

function toInputs(values: DaltonMandateValues): Inputs {
  return Object.fromEntries(
    MANDATE_FIELDS.map((f) => [f, mandateToInput(f, values[f])]),
  ) as Inputs;
}

interface Notice {
  tone: 'success' | 'warning' | 'error';
  text: string;
  testId: string;
  showRefresh?: boolean;
}

/**
 * Settings -> Coverage -> Odds hurdles. Admins edit the team set, other internal
 * members read it, and an external member edits their own set (unset = follow the
 * team). A save sends the saved set with only the fields the person changed
 * replaced, under the revision the edit started from, so a change made meanwhile
 * ends in a conflict instead of being overwritten.
 */
export function DaltonMandateCard() {
  const { t } = useTranslation('settings');
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState<Draft | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);

  const query = useQuery<DaltonMandateResponse>({
    queryKey: queryKeys.dalton.mandate(),
    queryFn: fetchDaltonMandate,
    retry: false,
  });
  const data = query.data;

  const isExternal = data?.viewer_tier === 'external';
  const canEdit = data?.viewer_tier === 'admin' || isExternal;
  const shown: DaltonMandateValues | undefined = data
    ? (isExternal && data.own ? data.own.effective : data.effective)
    : undefined;
  // The set this person edits, as saved: the team overrides, or an external member's own.
  const saved = (isExternal ? data?.own?.overrides : data?.overrides) ?? {};
  const ownIsSet = !!data?.own && Object.keys(data.own.overrides).length > 0;

  const saveMutation = useMutation({
    mutationFn: (payload: DaltonMandateUpdatePayload) =>
      isExternal && data
        ? updateDaltonMemberMandate(data.viewer_user_id, payload)
        : updateDaltonTeamMandate(payload),
    onSuccess: async () => {
      setDraft(null);
      setNotice({ tone: 'success', text: t('settings:dalton.mandate.saved'), testId: 'dalton-mandate-saved' });
      await queryClient.invalidateQueries({ queryKey: queryKeys.dalton.mandate() });
    },
    onError: (err) => {
      const parsed = parseDeploymentSettingsError(err);
      if (parsed.status === 409) {
        setNotice({
          tone: 'warning',
          text: t('settings:dalton.mandate.conflict'),
          testId: 'dalton-mandate-conflict',
          showRefresh: true,
        });
        return;
      }
      if (parsed.status === 403) {
        setNotice({ tone: 'warning', text: t('settings:dalton.mandate.forbidden'), testId: 'dalton-mandate-error' });
        return;
      }
      setNotice({ tone: 'error', text: t('settings:dalton.mandate.saveFailed'), testId: 'dalton-mandate-error' });
    },
  });

  const refresh = async () => {
    setDraft(null);
    setNotice(null);
    await query.refetch();
  };

  return (
    <DaltonSettingsCard
      id="dalton-mandate"
      testId="dalton-mandate-card"
      title={t('settings:dalton.mandateLabel')}
      description={t('settings:dalton.mandateDesc')}
      action={<DaltonRefreshButton onClick={() => void refresh()} busy={query.isFetching} testId="dalton-mandate-refresh" />}
    >
      {query.isLoading && <DaltonLoadingRow label={t('settings:dalton.mandate.loading')} />}
      {query.isError && (
        <DaltonInlineNotice tone="error" testId="dalton-mandate-load-error">
          {t('settings:dalton.mandate.loadFailed')}
        </DaltonInlineNotice>
      )}
      {data && shown && (
        <MandateBody
          data={data}
          shown={shown}
          saved={saved}
          canEdit={canEdit}
          isExternal={isExternal}
          ownIsSet={ownIsSet}
          draft={draft}
          setDraft={(next) => {
            setNotice(null);
            setDraft(next);
          }}
          saving={saveMutation.isPending}
          onSave={(payload) => saveMutation.mutate(payload)}
        />
      )}
      {notice && (
        <DaltonInlineNotice
          tone={notice.tone}
          testId={notice.testId}
          className="mt-3"
          action={
            notice.showRefresh ? (
              <Button type="button" size="sm" variant="ghost" onClick={() => void refresh()}>
                {t('settings:dalton.mandate.refresh')}
              </Button>
            ) : undefined
          }
        >
          {notice.text}
        </DaltonInlineNotice>
      )}
    </DaltonSettingsCard>
  );
}

interface BodyProps {
  data: DaltonMandateResponse;
  shown: DaltonMandateValues;
  saved: DaltonMandateOverrides;
  canEdit: boolean;
  isExternal: boolean;
  ownIsSet: boolean;
  draft: Draft | null;
  setDraft: (next: Draft | null) => void;
  saving: boolean;
  onSave: (payload: DaltonMandateUpdatePayload) => void;
}

function MandateBody({
  data,
  shown,
  saved,
  canEdit,
  isExternal,
  ownIsSet,
  draft,
  setDraft,
  saving,
  onSave,
}: BodyProps) {
  const { t } = useTranslation('settings');
  const values = draft?.values ?? toInputs(shown);
  const parsed = Object.fromEntries(
    MANDATE_FIELDS.map((f) => [f, mandateFromInput(f, values[f])]),
  ) as Record<DaltonMandateField, number | null>;
  const invalid = !!draft && draft.touched.some((f) => parsed[f] === null);

  const edit = (field: DaltonMandateField, text: string) => {
    setDraft({
      revision: draft?.revision ?? data.revision,
      values: { ...values, [field]: text },
      touched: draft?.touched.includes(field) ? draft.touched : [...(draft?.touched ?? []), field],
    });
  };

  const save = () => {
    if (!draft) return;
    const payload: DaltonMandateUpdatePayload = { expected_revision: draft.revision };
    for (const f of MANDATE_FIELDS) {
      payload[f] = draft.touched.includes(f) ? parsed[f] : (saved[f] ?? null);
    }
    onSave(payload);
  };

  const followTeam = () => {
    const payload: DaltonMandateUpdatePayload = { expected_revision: data.revision };
    for (const f of MANDATE_FIELDS) payload[f] = null;
    onSave(payload);
  };

  return (
    <div className="space-y-3">
      <p className="text-xs" style={{ color: 'var(--color-text-tertiary)' }} data-testid="dalton-mandate-scope">
        {isExternal
          ? ownIsSet
            ? t('settings:dalton.mandate.scopeOwn')
            : t('settings:dalton.mandate.scopeOwnFollowing')
          : canEdit
            ? t('settings:dalton.mandate.scopeTeam')
            : t('settings:dalton.mandate.scopeReadOnly')}
      </p>
      <div className="grid gap-2 sm:grid-cols-2">
        {MANDATE_FIELDS.map((f) => (
          <label key={f} className="flex items-center justify-between gap-3 text-sm">
            <span style={{ color: 'var(--color-text-secondary)' }}>{t(`settings:dalton.mandate.fields.${f}`)}</span>
            {canEdit ? (
              <span className="flex items-center gap-1">
                <Input
                  className="h-8 w-24 text-right"
                  inputMode="decimal"
                  value={values[f]}
                  aria-label={t(`settings:dalton.mandate.fields.${f}`)}
                  data-testid={`dalton-mandate-input-${f}`}
                  onChange={(e) => edit(f, e.target.value)}
                />
                <span className="text-xs w-4">{f === 'anchor_stale_days' ? t('settings:dalton.mandate.days') : '%'}</span>
              </span>
            ) : (
              <span data-testid={`dalton-mandate-value-${f}`}>
                {mandateToInput(f, shown[f])}
                {f === 'anchor_stale_days' ? ` ${t('settings:dalton.mandate.days')}` : '%'}
              </span>
            )}
          </label>
        ))}
      </div>
      <p className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
        {t('settings:dalton.mandate.snapshotNote')}
      </p>
      {canEdit && invalid && (
        <DaltonInlineNotice tone="error" testId="dalton-mandate-invalid">
          {t('settings:dalton.mandate.invalid')}
        </DaltonInlineNotice>
      )}
      {canEdit && (
        <div className="flex flex-wrap gap-2">
          <Button
            type="button"
            size="sm"
            disabled={saving || invalid || draft === null}
            onClick={save}
            data-testid="dalton-mandate-save"
          >
            {t('settings:dalton.mandate.save')}
          </Button>
          {isExternal && ownIsSet && (
            <Button
              type="button"
              size="sm"
              variant="ghost"
              disabled={saving}
              onClick={followTeam}
              data-testid="dalton-mandate-follow-team"
            >
              {t('settings:dalton.mandate.followTeam')}
            </Button>
          )}
        </div>
      )}
    </div>
  );
}
