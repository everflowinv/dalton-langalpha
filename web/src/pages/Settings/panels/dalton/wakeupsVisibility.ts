import type { FeatureState } from '@/types/api';
import type { DaltonSettingVisibilityContext } from './DaltonCosSharingCard';

export const WAKEUPS_FEATURE = 'wakeups';

/** The wakeups flag when the person may switch it themselves: listed (on for
 *  the deployment), on a gate a person sets, and not set by the organization. */
export function settableWakeups(features: readonly FeatureState[] | undefined): FeatureState | null {
  const wakeups = features?.find((f) => f.key === WAKEUPS_FEATURE);
  if (wakeups == null || wakeups.set_by_organization) return null;
  return wakeups.gate === 'opt_in' || wakeups.gate === 'opt_out' ? wakeups : null;
}

/** Settings search shows the wakeups switch exactly when the switch is drawn. */
export function canShowDaltonWakeupsSetting(ctx?: DaltonSettingVisibilityContext | null): boolean {
  return ctx?.wakeupsSettable === true;
}
