import type { Automation } from '@/types/automation';

type NotifyRoutes = Record<string, string[] | null>;

/** The route entry a task resolves to:
 *  For custom tasks, uses `dalton_notify_route_targets` returned directly by
 *  the automations list endpoint (never the stale preference cache). For
 *  inherent categories, resolves via `automation:<id>` first, falling back to
 *  legacy exact name, lowercased name, `category:<cat>`, bare category. `null`
 *  means no route (personal targets only). */
export function resolveNotifyRouteEntry(
  automation: Pick<
    Automation,
    'name' | 'dalton_notify_category' | 'dalton_notify_route_targets'
  > & {
    automation_id?: string;
  },
  routes: NotifyRoutes,
): { list: string[]; source: 'task' | 'category' } | null {
  const category = automation.dalton_notify_category;
  if (!category) return null;
  if (category === 'custom') {
    if (Array.isArray(automation.dalton_notify_route_targets)) {
      return { list: automation.dalton_notify_route_targets, source: 'task' };
    }
    return { list: [], source: 'task' };
  }
  const name = automation.name.trim();
  const idKey = automation.automation_id ? `automation:${automation.automation_id}` : '';
  const candidates: Array<[string, 'task' | 'category']> = [
    ...(idKey ? ([[idKey, 'task']] as Array<[string, 'task' | 'category']>) : []),
    [name, 'task'],
    [name.toLowerCase(), 'task'],
    [`category:${category}`, 'category'],
    [category, 'category'],
  ];
  for (const [key, source] of candidates) {
    if (key && Array.isArray(routes[key])) {
      return { list: routes[key] as string[], source };
    }
  }
  return null;
}
