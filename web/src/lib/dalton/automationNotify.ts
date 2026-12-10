import type { Automation } from '@/types/automation';

/**
 * True when the API returned non-empty Dalton notify route targets for this automation.
 */
export function hasDaltonNotifyRouteTargets(
  automation?: Pick<Automation, 'dalton_notify_route_targets'> | null,
): boolean {
  const targets = automation?.dalton_notify_route_targets;
  return (
    Array.isArray(targets) &&
    targets.some((target) => typeof target === 'string' && target.trim().length > 0)
  );
}

/**
 * True when an automation's notifications are managed via Dalton notify settings:
 * the server classified it into a built-in notify category (`dalton_notify_category`
 * other than `custom`), or it is a custom task with active Dalton notify routes.
 */
export function isDaltonNotifyManagedTask(
  automation?: Pick<Automation, 'dalton_notify_category' | 'dalton_notify_route_targets'> | null,
): boolean {
  const category = automation?.dalton_notify_category;
  return (!!category && category !== 'custom') || hasDaltonNotifyRouteTargets(automation);
}
