import { useTranslation } from 'react-i18next';
import { useFeatures, useSetFeatureOverride } from '@/hooks/useFeatures';
import { SettingsGroup, ToggleRow } from '../../components/SettingsLayout';
import { useSettingCopy } from '../../components/useSettingCopy';
import { SETTINGS } from '../../sections';
import { useSaveFailureToast } from '../usePreferenceWrite';
import { settableWakeups, WAKEUPS_FEATURE } from './wakeupsVisibility';

/** The wakeups opt-in, through the same per-user override the Experiments
 *  page writes. Shown only while the person may set it themselves. */
export function DaltonWakeupsToggle() {
  const { t } = useTranslation();
  const copy = useSettingCopy();
  const reportFailure = useSaveFailureToast();
  const { data: features } = useFeatures();
  const setFeatureOverride = useSetFeatureOverride();
  const wakeups = settableWakeups(features);
  if (wakeups == null) return null;

  return (
    <SettingsGroup title={t('settings:dalton.wakeupsGroup')}>
      <ToggleRow
        {...copy(SETTINGS.wakeups)}
        checked={wakeups.enabled}
        onChange={() => {
          void reportFailure(
            setFeatureOverride.mutateAsync({ key: WAKEUPS_FEATURE, enabled: !wakeups.enabled }),
          );
        }}
      />
    </SettingsGroup>
  );
}
