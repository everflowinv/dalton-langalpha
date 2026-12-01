import { useCallback } from 'react';
import type { ProvenanceRecord, SubagentTaskRecord } from '@/types/chat';
import type { ToolCallLike } from '../../utils/fileRefResolver';
import type { SubagentModelInput } from '../taskStatusUi'; // DALTON-HOOK(subagent-actual-model)
import type { ToolCallProcessRecord } from '../ToolCallDetailView';

/**
 * A message as the transcript's readers read it, and no more: this lookup,
 * the file panel's transcript store, and the write log the store collects. A
 * tool call is typed as the write log reads it; the detail view reads the
 * rest, so the lookup hands the record on as that view's type.
 */
export interface TranscriptMessage {
  id?: string;
  toolCallProcesses?: Record<string, ToolCallLike>;
  subagentTasks?: Record<string, Pick<SubagentTaskRecord, 'status'>>;
  provenanceRecords?: Record<string, ProvenanceRecord>;
}

// A spawn's record with its task's outcome (and actual model) on it, one copy
// per record, status, and model key: a reader comparing reads then sees a change
// only when there is one.
const withTaskStatus = new WeakMap<
  ToolCallProcessRecord,
  { status: string | null; modelKey: string; proc: ToolCallProcessRecord }
>();

function modelCacheKey(model: SubagentModelInput): string { // DALTON-HOOK(subagent-actual-model)
  if (!model) return '';
  if (typeof model === 'string') return model;
  return `${model.id}|${model.provider}|${model.effort ?? ''}`;
}

/**
 * A tool call's record as a transcript holds it now, so a surface that shows
 * one reads the live record rather than a copy taken at click time. Newest
 * first, so a regenerated turn's copy of a call wins over the one it replaced.
 *
 * A spawn's record settles as soon as the task is dispatched, long before the
 * task it started does; the outcome the detail view reports lives on the
 * message's task record and rides along as `_subagentStatus`.
 */
function findToolCallProcess(
  messages: readonly TranscriptMessage[],
  toolCallId: string,
  resolveSubagentModel?: (toolCallId: string) => SubagentModelInput, // DALTON-HOOK(subagent-actual-model)
): ToolCallProcessRecord | undefined {
  for (let i = messages.length - 1; i >= 0; i--) {
    const msg = messages[i];
    const proc = msg.toolCallProcesses?.[toolCallId] as ToolCallProcessRecord | undefined;
    if (!proc) continue;
    const task = msg.subagentTasks?.[toolCallId];
    if (!task) return proc;
    const status = task.status || null;
    const subagentModel = resolveSubagentModel?.(toolCallId) ?? null;
    const modelKey = modelCacheKey(subagentModel);
    const kept = withTaskStatus.get(proc);
    if (kept && kept.status === status && kept.modelKey === modelKey) return kept.proc;
    const next: ToolCallProcessRecord = {
      ...proc,
      _subagentStatus: status,
      ...(subagentModel ? { _subagentModel: subagentModel } : {}),
    };
    withTaskStatus.set(proc, { status, modelKey, proc: next });
    return next;
  }
  return undefined;
}

export function findInTranscripts(
  messages: readonly TranscriptMessage[],
  subagentTranscripts: readonly (readonly TranscriptMessage[])[],
  toolCallId: string,
  resolveSubagentModel?: (toolCallId: string) => SubagentModelInput, // DALTON-HOOK(subagent-actual-model)
): ToolCallProcessRecord | undefined {
  const own = findToolCallProcess(messages, toolCallId, resolveSubagentModel);
  if (own) return own;
  for (const transcript of subagentTranscripts) {
    const proc = findToolCallProcess(transcript, toolCallId, resolveSubagentModel);
    if (proc) return proc;
  }
  return undefined;
}

export const NO_TRANSCRIPTS: readonly (readonly TranscriptMessage[])[] = [];

/**
 * The accessor a detail surface reads a tool call through. It is remade per
 * transcript change and read at render, so the surface shows a call's result
 * as it lands without holding a copy; a copy taken at click time would show a
 * running call forever, because the stream handlers replace a record rather
 * than mutate it. The main transcript is searched first, then each subagent's
 * own messages, so a row clicked inside a subagent transcript resolves too.
 */
export function useToolCallLookup(
  messages: readonly TranscriptMessage[],
  subagentTranscripts: readonly (readonly TranscriptMessage[])[] = NO_TRANSCRIPTS,
  resolveSubagentModel?: (toolCallId: string) => SubagentModelInput, // DALTON-HOOK(subagent-actual-model)
): (toolCallId: string) => ToolCallProcessRecord | undefined {
  return useCallback(
    (toolCallId: string) => findInTranscripts(messages, subagentTranscripts, toolCallId, resolveSubagentModel),
    [messages, subagentTranscripts, resolveSubagentModel],
  );
}
