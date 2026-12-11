import { useCallback } from 'react';
import { useComposerDraft as useUpstreamComposerDraft } from '@/components/ui/chat-input.useDraft';
import { flushDrafts, readDraft } from '@/lib/composerDrafts';
import { useComposerDraft } from '../chatDrafts';

const EMPTY_LIST: never[] = [];
const NOOP = () => {};

export function readComposerDraftText(draftKey: string): string {
  return readDraft(draftKey)?.text ?? '';
}

export function resetComposerDraftStorage(): void {
  flushDrafts();
  localStorage.clear();
  window.dispatchEvent(new StorageEvent('storage', { key: null }));
}

/** Wires Dalton's in-flight plugin beside upstream's draft hook, matching ChatInput. */
export function useWiredComposerDraft(draftKey: string) {
  const sends = useComposerDraft({ draftKey });
  const { setMessage, submitWithDraft: rawSubmit } = sends;
  const fill = useCallback((d: { text: string }) => {
    setMessage(d.text);
  }, [setMessage]);
  const { dropDraft } = useUpstreamComposerDraft({
    draftKey,
    text: sends.message,
    mentions: EMPTY_LIST,
    commands: EMPTY_LIST,
    files: EMPTY_LIST,
    fill,
    restoreFiles: NOOP,
    forgetFiles: NOOP,
    holdSave: sends.draftHeld,
  });
  const submitWithDraft: typeof sends.submitWithDraft = useCallback(
    (invoke, options) =>
      rawSubmit(invoke, {
        ...options,
        onCopyKept: (kept) => {
          if (kept) dropDraft();
          options?.onCopyKept?.(kept);
        },
      }),
    [rawSubmit, dropDraft],
  );
  return { ...sends, submitWithDraft };
}
