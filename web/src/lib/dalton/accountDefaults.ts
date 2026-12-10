import type { QueryClient } from '@tanstack/react-query';
import { queryKeys } from '@/lib/queryKeys';
import { ownerOfToolCall } from '@/pages/ChatAgent/session/toolCallOwner';
import { toolNameOf } from '@/pages/ChatAgent/session/subagents/subagentStatus';

/** The tool that writes the account defaults once the user confirms its card. */
const ACCOUNT_DEFAULTS_TOOL = 'switch_thread_model';

type Bubble = { id?: unknown; toolCallProcesses?: unknown };

/**
 * A `switch_thread_model` result may have changed the account defaults, so
 * the preferences row is read again and a new chat already open starts on the
 * new default model. The call is read off whichever bubble made it: an
 * approved card's result arrives in the resumed run, under a later bubble.
 * Returns whether it was that tool's result.
 */
export function refreshAfterAccountDefaultsWrite(
  queryClient: QueryClient | undefined,
  messages: readonly object[],
  toolCallId: string,
): boolean {
  const bubbles = messages as readonly Bubble[];
  const ownerId = ownerOfToolCall(bubbles, toolCallId);
  const owner = ownerId === null ? undefined : bubbles.find((m) => m.id === ownerId);
  const processes = (owner?.toolCallProcesses ?? {}) as Record<string, Record<string, unknown>>;
  if (toolNameOf(processes, toolCallId) !== ACCOUNT_DEFAULTS_TOOL) return false;
  void queryClient?.invalidateQueries({ queryKey: queryKeys.user.preferences() });
  return true;
}
