import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type Dispatch,
  type SetStateAction,
} from 'react';
import * as z from 'zod/mini';
import { useUser } from '@/hooks/useUser';
import type { QuoteMention } from '@/components/ui/chat-input.types';
import { draftContentKey, flushDrafts, readDraft, scheduleDraftSave } from '@/lib/composerDrafts';
import { storageUser } from '@/lib/userStorage';

/**
 * DALTON-HOOK(composer-drafts): where the copy of a send still awaiting its
 * verdict lives — the text, quote chips and attachment presence as they were
 * sent. It is a separate entry from the live draft (`lib/composerDrafts`):
 * whatever the user types, clears or autosaves afterwards never touches it, an
 * acceptance deletes only it, and a definite not-taken puts it back and then
 * removes it. A reload with it still present offers it above the input with
 * the "may already have gone through" notice, beside whatever draft the user
 * has typed since.
 */
export const INFLIGHT_STORAGE_PREFIX = 'dalton.chatInFlight.v1:';
/** Unresolved in-flight copies expire after 7 days; upstream's 14-day/50-draft TTL does not manage this prefix. */
export const INFLIGHT_COPY_TTL_MS = 7 * 24 * 60 * 60 * 1000;

const StoredQuoteOriginSchema = z.union([
  z.object({
    kind: z.literal('file'),
    path: z.string(),
    label: z.string(),
    // Null is what QuoteOrigin allows (a file quoted without lines read back);
    // rejecting it here would drop the whole stored copy on one such quote.
    lineStart: z.optional(z.nullable(z.number())),
    lineEnd: z.optional(z.nullable(z.number())),
    lineCount: z.number(),
  }),
  z.object({
    kind: z.literal('message'),
    speaker: z.string(),
    message: z.optional(z.string()),
  }),
]);

const StoredDraftQuoteSchema = z.object({
  kind: z.literal('quote'),
  token: z.string(),
  snippet: z.string(),
  reply: z.optional(z.string()),
  from: StoredQuoteOriginSchema,
});

/** A send still awaiting its verdict, as it went out (see INFLIGHT_STORAGE_PREFIX). */
export const StoredInFlightCopySchema = z.object({
  /** Which send this copy belongs to — a settle addresses its own copy alone. */
  id: z.string(),
  text: z.string(),
  savedAt: z.number(),
  quotes: z.optional(z.array(StoredDraftQuoteSchema)),
  hadAttachments: z.optional(z.boolean()),
});

export type StoredInFlightCopy = z.output<typeof StoredInFlightCopySchema>;

/** The rich parts of a send beyond its text, read at send time from the composer. */
export interface DraftParts {
  quotes?: QuoteMention[];
  hadAttachments?: boolean;
}

interface DraftStorageSync {
  restored: boolean;
  hadAttachments?: boolean;
  clearHeldText?: string;
  storeUser?: string | null;
}

interface DraftController {
  getDraftKey: () => string | undefined;
  getUserId: () => string;
  syncFromStorage: (change: DraftStorageSync) => void;
}

const activeControllers = new Set<DraftController>();

function notifyDraftControllers(
  draftKey: string | undefined,
  userId: string | undefined,
  change: DraftStorageSync,
  exclude: DraftController | null,
): void {
  if (!draftKey) return;
  const target = normalizeUserId(userId);
  for (const controller of activeControllers) {
    if (controller === exclude) continue;
    if (controller.getDraftKey() === draftKey && controller.getUserId() === target) {
      controller.syncFromStorage(change);
    }
  }
}

function normalizeUserId(userId?: string | null): string {
  const trimmed = typeof userId === 'string' ? userId.trim() : '';
  return trimmed || 'anon';
}

function getLocalStorage(): Storage | null {
  try {
    if (typeof window === 'undefined' || !window.localStorage) {
      return null;
    }
    return window.localStorage;
  } catch {
    return null;
  }
}

function safeRemoveItem(storage: Storage, key: string): void {
  try {
    storage.removeItem(key);
  } catch {
    // Ignore storage removal errors.
  }
}

// DALTON-HOOK(composer-drafts): the in-flight copies' own storage slot — see
// INFLIGHT_STORAGE_PREFIX. Deliberately narrow: only the send that wrote a
// copy (or its settle) touches it; the live draft's save/clear never does.
// A key may hold SEVERAL copies: each unresolved send keeps its own, so a
// banner offer, a put-back and a settle each address exactly one.

const parseInFlightCopies = (raw: string): StoredInFlightCopy[] | null => {
  try {
    const json: unknown = JSON.parse(raw);
    const parsed = z.array(StoredInFlightCopySchema).safeParse(json);
    if (!parsed.success) return null;
    if (parsed.data.some((c) => !Number.isFinite(c.savedAt))) return null;
    return parsed.data;
  } catch {
    return null;
  }
};

let nextCopySeq = 1;
function newInFlightCopyId(): string {
  return `${Date.now().toString(36)}-${nextCopySeq++}`;
}

function buildInFlightStorageKey(draftKey: string, userId?: string | null): string {
  return `${INFLIGHT_STORAGE_PREFIX}${normalizeUserId(userId)}:${draftKey}`;
}

/** Appends a copy for a send going out; returns the copy once verified in storage. */
export function appendInFlightCopy(
  draftKey: string | null | undefined,
  text: string,
  userId?: string | null,
  parts: DraftParts = {},
  now: number = Date.now(),
): StoredInFlightCopy | null {
  if (!draftKey || !text.trim()) return null;
  const copy: StoredInFlightCopy = {
    id: newInFlightCopyId(),
    text,
    savedAt: now,
    ...(parts.quotes?.length ? { quotes: parts.quotes } : {}),
    ...(parts.hadAttachments ? { hadAttachments: true } : {}),
  };
  const storage = getLocalStorage();
  if (!storage) return null;
  const storageKey = buildInFlightStorageKey(draftKey, userId);
  const existing = loadInFlightCopies(draftKey, userId);
  try {
    storage.setItem(storageKey, JSON.stringify([...existing, copy]));
  } catch {
    return null;
  }
  // Read back, so a send counts its words kept only once they are in storage.
  return loadInFlightCopies(draftKey, userId, now).some((c) => c.id === copy.id) ? copy : null;
}

/** Single cleanup entry for one `dalton.chatInFlight.v1:` key: drops expired (> 7 days) or malformed copies. */
function cleanInFlightStorageKey(
  storage: Storage,
  storageKey: string,
  now: number,
): { copies: StoredInFlightCopy[]; changed: boolean } {
  try {
    const raw = storage.getItem(storageKey);
    if (!raw) return { copies: [], changed: false };
    const parsed = parseInFlightCopies(raw);
    const fresh = (parsed ?? []).filter((c) => c.text.trim() && now - c.savedAt <= INFLIGHT_COPY_TTL_MS);
    if (!parsed || fresh.length !== parsed.length) {
      if (fresh.length > 0) storage.setItem(storageKey, JSON.stringify(fresh));
      else safeRemoveItem(storage, storageKey);
      return { copies: fresh, changed: true };
    }
    return { copies: fresh, changed: false };
  } catch {
    safeRemoveItem(storage, storageKey);
    return { copies: [], changed: true };
  }
}

export function loadInFlightCopies(
  draftKey: string | null | undefined,
  userId?: string | null,
  now: number = Date.now(),
): StoredInFlightCopy[] {
  if (!draftKey) return [];
  const storage = getLocalStorage();
  if (!storage) return [];
  return cleanInFlightStorageKey(storage, buildInFlightStorageKey(draftKey, userId), now).copies;
}

/** Scans `dalton.chatInFlight.v1:` entries and removes expired (> 7 days) or malformed copies. */
export function pruneExpiredInFlightCopies(now: number = Date.now()): number {
  const storage = getLocalStorage();
  if (!storage) return 0;
  let removed = 0;
  try {
    const keys: string[] = [];
    for (let i = 0; i < storage.length; i += 1) {
      const k = storage.key(i);
      if (k && k.startsWith(INFLIGHT_STORAGE_PREFIX)) {
        keys.push(k);
      }
    }
    for (const key of keys) {
      if (cleanInFlightStorageKey(storage, key, now).changed) {
        removed += 1;
      }
    }
  } catch {
    // Ignore storage enumeration errors.
  }
  return removed;
}

/** Removes one send's copy — its acceptance or its definite not-taken. */
function removeInFlightCopy(
  draftKey: string | null | undefined,
  copyId: string,
  userId?: string | null,
): void {
  if (!draftKey) return;
  const storage = getLocalStorage();
  if (!storage) return;
  const storageKey = buildInFlightStorageKey(draftKey, userId);
  const remaining = loadInFlightCopies(draftKey, userId).filter((c) => c.id !== copyId);
  if (remaining.length > 0) {
    try {
      storage.setItem(storageKey, JSON.stringify(remaining));
    } catch {
      // Ignore — the copy stays offered; the next settle or action retries.
    }
  } else {
    safeRemoveItem(storage, storageKey);
  }
}

/** Moves every unresolved copy with a send whose key changed under it (`new:*` → `thread:*`). */
function migrateInFlightCopies(
  fromKey: string | null | undefined,
  toKey: string | null | undefined,
  fromUser?: string | null,
  toUser?: string | null,
): void {
  if (!fromKey || !toKey || fromKey === toKey) return;
  const copies = loadInFlightCopies(fromKey, fromUser);
  if (copies.length === 0) return;
  const storage = getLocalStorage();
  if (!storage) return;
  const merged = [...loadInFlightCopies(toKey, toUser), ...copies];
  try {
    storage.setItem(buildInFlightStorageKey(toKey, toUser), JSON.stringify(merged));
  } catch {
    return;
  }
  safeRemoveItem(storage, buildInFlightStorageKey(fromKey, fromUser));
}

function isNewDraftKey(key?: string): boolean {
  return typeof key === 'string' && key.startsWith('new:') && key.length > 'new:'.length;
}

function isThreadDraftKey(key?: string): boolean {
  return (
    typeof key === 'string' &&
    key.startsWith('thread:') &&
    key.length > 'thread:'.length
  );
}

// --- Upstream `composerDrafts` bridge ---
// Upstream's store keeps the live box (`chat-input.useDraft`); this plugin
// reads, writes, or clears it only on send handoff, failure settle, give-back,
// or standalone clear, always flushing synchronously and verifying writes.

function readSharedDraft(draftKey: string): { text: string; quotes?: QuoteMention[] } | null {
  const draft = readDraft(draftKey);
  if (!draft || !draft.text.trim()) return null;
  const quotes = draft.mentions.filter((m): m is QuoteMention => m.kind === 'quote');
  return { text: draft.text, ...(quotes.length ? { quotes } : {}) };
}

function saveSharedDraft(draftKey: string, text: string, parts?: DraftParts): boolean {
  const prev = readDraft(draftKey);
  const mentions = prev?.mentions ?? [];
  const quotes = (parts?.quotes ?? []).filter(
    (q) => !mentions.some((m) => m.kind === 'quote' && m.token === q.token),
  );
  scheduleDraftSave(draftKey, {
    text,
    mentions: [...mentions, ...quotes],
    commands: prev?.commands ?? [],
    files: prev?.files ?? [],
  });
  flushDrafts();
  return readDraft(draftKey)?.text === text;
}

function clearSharedDraft(draftKey: string): void {
  scheduleDraftSave(draftKey, { text: '', mentions: [], commands: [], files: [] });
  flushDrafts();
}

/** Reuses upstream's 4-field content key to detect any edit to the draft since send. */
function draftSnapshot(draftKey: string): string | null {
  const draft = readDraft(draftKey);
  return draft ? draftContentKey(draft) : null;
}

export interface UseComposerDraftOptions {
  draftKey?: string;
  prefillMessage?: string;
  /**
   * The rich parts of the draft as it stands now, read at send time — so what
   * a restore brings back (quote chips, the attachments-lost hint) tracks the
   * send at the moment it went out.
   */
  getDraftParts?: () => DraftParts;
  /**
   * Re-seats a failed send's text and quote chips into the composer,
   * collision-safe against quotes added since. Called by the failure settle
   * only when no host giveBack took the send back (see markHostReturned).
   */
  onSendReturned?: (sentText: string, parts: DraftParts) => void;
}

export interface PendingSendHandle {
  /** Whether the send's copy is in storage (or there was no text to keep) — only then may the live draft go. */
  copyKept?: boolean;
  /** Fallback settle when the send's promise resolves (`true` counts as taken unless handed off). */
  finalizeSend: (succeeded: boolean) => void;
  /** The server took this send — deletes only this send's copy. */
  acceptSend: () => void;
  /** Parks the send for an automatic resend or cross-page handoff until `acceptSend` or `restoreSend`. */
  handOffToResend: () => void;
  /** The send was definitely not taken — seats the copy back (unless host took it) and removes it. */
  restoreSend: () => void;
  /** The host returned this send itself via `giveBack`; failure settle leaves the box to that restore. */
  markHostReturned: () => void;
}

interface InFlightSendState {
  draftKey?: string;
  userId: string;
  copyId?: string;
  sentText: string;
  settled: boolean;
  handedOff?: boolean;
  hostReturned?: boolean;
  cleared?: boolean;
  /** Its copy could not be stored, so the upstream draft stays held until the send settles. */
  holdsDraft?: boolean;
  /** Full upstream draft snapshot taken when `holdsDraft` is set, so late acceptance only clears an unchanged draft. */
  heldDraftSnapshot?: string | null;
  /** The storage account at send, whose upstream drafts this send may read, write and settle. */
  storeUser?: string | null;
  parts: DraftParts;
  priorLostNotice?: boolean;
  filesWithheld?: boolean;
}

export function settleSendResult(
  pending: PendingSendHandle,
  invoke: () => void | boolean | Promise<void | boolean>,
): void {
  let result: void | boolean | Promise<void | boolean>;
  try {
    result = invoke();
  } catch {
    pending.finalizeSend(false);
    return;
  }
  if (
    result &&
    typeof (result as Promise<void | boolean>).then === 'function'
  ) {
    (result as Promise<void | boolean>).then(
      (resolved) => pending.finalizeSend(resolved === true),
      () => pending.finalizeSend(false),
    );
    return;
  }
  pending.finalizeSend(result === true);
}

/** The box with `text` put back: into it when empty, else after what is typed, a blank line between, and never twice. */
function withGivenBack(typed: string, text: string): string {
  const kept = typed.trimEnd();
  if (!kept) return text;
  if (kept === text || kept.endsWith(`\n\n${text}`) || kept.startsWith(`${text}\n\n`)) return typed;
  return `${kept}\n\n${text}`;
}

/** Places `lead` ahead of `beside` without duplicating when already present at either end. */
function prependOnce(lead: string, beside: string): string {
  if (!lead.trim()) return beside;
  if (!beside.trim() || beside === lead || beside.startsWith(`${lead}\n\n`) || beside.endsWith(`\n\n${lead}`)) {
    return beside.trim() ? beside : lead;
  }
  return `${lead}\n\n${beside}`;
}

function mergeParts(sendParts: DraftParts, other: DraftParts): DraftParts {
  const otherQuotes = other.quotes ?? [];
  const quotes = [
    ...otherQuotes,
    ...(sendParts.quotes ?? []).filter((q) => !otherQuotes.some((p) => p.token === q.token)),
  ];
  return {
    quotes,
    hadAttachments: other.hadAttachments || sendParts.hadAttachments === true,
  };
}

export interface GiveBackOptions {
  parts?: DraftParts;
  /** Runs when the hand-back lands on the live box: re-seats mentions, files, slash commands and returns merged text. */
  onSeat?: () => string;
  /** The words as the send went out, so an awaiting copy kept for it goes once stored. */
  returnOf?: string;
}

export interface SubmitOptions {
  filesWithheld?: boolean;
  /** Called before the send goes, with whether its copy is stored (true when there is no text to keep). */
  onCopyKept?: (kept: boolean) => void;
}

export interface UseComposerDraftResult {
  message: string;
  setMessage: Dispatch<SetStateAction<string>>;
  /** Quotes a restored send carried, a fresh array per restore; seed them into the composer's mentions once. */
  restoredQuotes: QuoteMention[];
  /** A restored send had attachments that are not kept; the composer says to add them again. */
  restoredHadAttachments: boolean;
  /** Unresolved sends' copies offered above the box until put back or discarded. */
  inFlightCopies: StoredInFlightCopy[];
  /** Seats one offered copy back into the box, ahead of what is typed since, and removes it. */
  restoreInFlightCopy: (id: string) => void;
  /** Drops one offered copy: the user says it is gone, sent or unwanted. */
  discardInFlightCopy: (id: string) => void;
  clearCurrentDraft: () => void;
  submitWithDraft: (
    invoke: (
      onAccepted: () => void,
      onHandedOff: () => void,
      onRestore: () => void,
      onHostReturned: () => void,
    ) => void | boolean | Promise<void | boolean>,
    options?: SubmitOptions,
  ) => void;
  /** A send is out whose copy could not be stored; the box's stored draft stays as it was until it settles. */
  draftHeld: boolean;
  /** Hand text back to the composer beside what is typed, waiting for an open IME composition. */
  giveBack: (text: string, options?: GiveBackOptions) => void;
  onCompositionStart: () => void;
  onCompositionEnd: () => void;
}

/** An input rewrite from outside the user's typing, held while an IME composition is open. */
type ExternalWrite = (currentKey: string | undefined) => void;

/**
 * In-flight send protection plugin alongside upstream `lib/composerDrafts`:
 * - Keeps a per-send copy in `dalton.chatInFlight.v1:` until the server accepts it or a definite refusal puts it back.
 * - Drops the upstream draft only once the in-flight copy is verified in storage (holding the draft otherwise).
 * - Offers unresolved copies above the box after reload/crash, with restore or discard.
 * - Holds external rewrites (refusal restore, give-back, banner put-back) while an IME composition is open.
 * - Syncs cross-page settlements to any remounted composer for the originating draft key.
 */
export function useComposerDraft({
  draftKey,
  prefillMessage,
  getDraftParts,
  onSendReturned,
}: UseComposerDraftOptions): UseComposerDraftResult {
  const { user } = useUser({ enabled: Boolean(draftKey) });
  const userId = normalizeUserId(user?.user_id);

  const [message, setMessageState] = useState<string>(() => prefillMessage || '');
  const [inFlightCopies, setInFlightCopiesState] = useState<StoredInFlightCopy[]>(() => {
    if (prefillMessage || !draftKey) return [];
    return loadInFlightCopies(draftKey, userId);
  });
  const [heldSends, setHeldSends] = useState(0);
  // Copies of sends the host took back while the box showed another place (or
  // none), kept until the host hands the words back and they are stored.
  const awaitingHostRef = useRef(
    new Map<string, { draftKey: string; userId: string; storeUser: string | null; sentText: string }>(),
  );
  // The last `new:` place left for no place: a new chat's first send whose
  // thread is named only after the box let go of its draft.
  const lastNewKeyRef = useRef<string | undefined>(undefined);
  const [restoredQuotes, setRestoredQuotesState] = useState<QuoteMention[]>([]);
  const [restoredHadAttachments, setRestoredHadAttachmentsState] = useState<boolean>(false);

  const latestMessageRef = useRef<string>(message);
  const inFlightSendRef = useRef<InFlightSendState | null>(null);
  const activeDraftKeyRef = useRef<string | undefined>(draftKey);
  const activeUserIdRef = useRef<string>(userId);
  const prefillMessageRef = useRef<string | undefined>(prefillMessage);
  const hadPrefillRef = useRef<boolean>(Boolean(prefillMessage));
  const getDraftPartsRef = useRef<(() => DraftParts) | undefined>(getDraftParts);
  const onSendReturnedRef = useRef<((sentText: string, parts: DraftParts) => void) | undefined>(onSendReturned);
  const currentPartsRef = useRef<DraftParts>({});
  const rewroteBetweenRendersRef = useRef(false);
  const prevTargetRef = useRef<{ draftKey?: string; userId: string }>({
    draftKey,
    userId,
  });

  // IME composition hold: external rewrites wait for compositionend (or key switch / unmount cleanup).
  const composingRef = useRef(false);
  const pendingWritesRef = useRef<ExternalWrite[]>([]);
  const flushTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const unmountedRef = useRef(false);

  const boxHolds = useCallback(
    (key: string | undefined) => !unmountedRef.current && activeDraftKeyRef.current === key,
    [],
  );

  const runExternal = useCallback((write: ExternalWrite) => {
    // Behind writes still waiting, so they keep their order.
    if (composingRef.current || pendingWritesRef.current.length > 0) {
      pendingWritesRef.current.push(write);
      return;
    }
    write(activeDraftKeyRef.current);
  }, []);

  const flushPendingWrites = useCallback((currentKey: string | undefined) => {
    if (flushTimerRef.current !== null) {
      clearTimeout(flushTimerRef.current);
      flushTimerRef.current = null;
    }
    const writes = pendingWritesRef.current.splice(0);
    for (const write of writes) write(currentKey);
  }, []);

  // On the next task: after the input event that commits a composition,
  // whichever order the browser fires the two in.
  const scheduleFlush = useCallback(() => {
    if (flushTimerRef.current !== null || pendingWritesRef.current.length === 0) return;
    flushTimerRef.current = setTimeout(() => {
      flushTimerRef.current = null;
      if (!composingRef.current) flushPendingWrites(activeDraftKeyRef.current);
    }, 0);
  }, [flushPendingWrites]);

  const readOfferedCopies = useCallback((key: string | undefined, uid: string): StoredInFlightCopy[] => {
    if (prefillMessageRef.current || hadPrefillRef.current || !key) return [];
    const activeCopyId =
      inFlightSendRef.current &&
      !inFlightSendRef.current.settled &&
      inFlightSendRef.current.draftKey === key
        ? inFlightSendRef.current.copyId
        : undefined;
    return loadInFlightCopies(key, uid).filter(
      (c) => c.id !== activeCopyId && !awaitingHostRef.current.has(c.id),
    );
  }, []);

  const syncCurrentParts = useCallback((): DraftParts => {
    if (!rewroteBetweenRendersRef.current && getDraftPartsRef.current) {
      currentPartsRef.current = {
        quotes: getDraftPartsRef.current().quotes ?? [],
        hadAttachments: Boolean(currentPartsRef.current.hadAttachments),
      };
    }
    return currentPartsRef.current;
  }, []);

  /** Applies what a restore brought back; `null` resets on send or clear. */
  const applyRestored = useCallback(
    (record: { quotes?: QuoteMention[]; hadAttachments?: boolean } | null) => {
      if (record === null) {
        rewroteBetweenRendersRef.current = true;
        currentPartsRef.current = {};
        setRestoredQuotesState([]);
        setRestoredHadAttachmentsState(false);
        return;
      }
      const next = mergeParts(record, syncCurrentParts());
      rewroteBetweenRendersRef.current = true;
      currentPartsRef.current = next;
      setRestoredQuotesState(next.quotes ?? []);
      setRestoredHadAttachmentsState(Boolean(next.hadAttachments));
    },
    [syncCurrentParts],
  );

  const partsForSave = useCallback(
    (): DraftParts => mergeParts(syncCurrentParts(), getDraftPartsRef.current?.() ?? {}),
    [syncCurrentParts],
  );

  const mergePartsForSave = useCallback(
    (
      sendParts: DraftParts,
      { filesHandedBack = false, priorLostNotice = false }: { filesHandedBack?: boolean; priorLostNotice?: boolean } = {},
    ): DraftParts => {
      const next = mergeParts(sendParts, partsForSave());
      rewroteBetweenRendersRef.current = true;
      const sendNotice = filesHandedBack ? priorLostNotice : Boolean(sendParts.hadAttachments);
      currentPartsRef.current = {
        quotes: next.quotes,
        hadAttachments: Boolean(currentPartsRef.current.hadAttachments || sendNotice),
      };
      if (filesHandedBack && priorLostNotice) setRestoredHadAttachmentsState(true);
      return next;
    },
    [partsForSave],
  );

  useLayoutEffect(() => {
    activeDraftKeyRef.current = draftKey;
    activeUserIdRef.current = userId;
    prefillMessageRef.current = prefillMessage;
    if (prefillMessage) {
      hadPrefillRef.current = true;
    }
    getDraftPartsRef.current = getDraftParts;
    onSendReturnedRef.current = onSendReturned;
    rewroteBetweenRendersRef.current = false;
    if (getDraftParts) {
      currentPartsRef.current = {
        quotes: getDraftParts().quotes ?? [],
        hadAttachments: Boolean(currentPartsRef.current.hadAttachments),
      };
    }
  });

  const controllerRef = useRef<DraftController | null>(null);
  useLayoutEffect(() => {
    const controller: DraftController = {
      getDraftKey: () => activeDraftKeyRef.current,
      getUserId: () => activeUserIdRef.current,
      syncFromStorage: (change) => {
        const key = activeDraftKeyRef.current;
        const uid = activeUserIdRef.current;
        if (!key) return;
        if (change.storeUser !== undefined && storageUser() !== change.storeUser) return;
        setInFlightCopiesState(readOfferedCopies(key, uid));
        if (change.clearHeldText !== undefined) {
          runExternal((currentKey) => {
            if (currentKey !== key || unmountedRef.current) return;
            if (change.storeUser !== undefined && storageUser() !== change.storeUser) return;
            if (latestMessageRef.current !== change.clearHeldText) return;
            latestMessageRef.current = '';
            applyRestored(null);
            setMessageState('');
          });
          return;
        }
        if (!change.restored) return;
        runExternal((currentKey) => {
          if (currentKey !== key || unmountedRef.current) return;
          if (change.storeUser !== undefined && storageUser() !== change.storeUser) return;
          const saved = readSharedDraft(key);
          if (!saved || !saved.text.trim()) return;
          const current = latestMessageRef.current;
          const next =
            !current.trim() || saved.text === current || saved.text.startsWith(`${current}\n\n`) || saved.text.endsWith(`\n\n${current}`)
              ? saved.text
              : prependOnce(saved.text, current);
          latestMessageRef.current = next;
          applyRestored({ quotes: saved.quotes, hadAttachments: Boolean(change.hadAttachments) });
          setMessageState(next);
        });
      },
    };
    controllerRef.current = controller;
    activeControllers.add(controller);
    return () => {
      if (controllerRef.current === controller) controllerRef.current = null;
      activeControllers.delete(controller);
    };
  }, [applyRestored, readOfferedCopies, runExternal]);

  const setMessage: Dispatch<SetStateAction<string>> = useCallback((action) => {
    const next = typeof action === 'function' ? action(latestMessageRef.current) : action;
    latestMessageRef.current = next;
    setMessageState(next);
  }, []);

  const clearCurrentDraft = useCallback(() => {
    latestMessageRef.current = '';
    applyRestored(null);
    if (activeDraftKeyRef.current) {
      clearSharedDraft(activeDraftKeyRef.current);
    }
    setMessageState('');
  }, [applyRestored]);

  /** Seats one offered unresolved-send copy back into the box and removes it once stored. */
  const restoreInFlightCopy = useCallback(
    (id: string) => {
      const key = activeDraftKeyRef.current;
      const uid = activeUserIdRef.current;
      const restoreStoreUser = storageUser();
      runExternal((currentKey) => {
        if (currentKey !== key) return;
        if (storageUser() !== restoreStoreUser) return;
        const copy = key ? loadInFlightCopies(key, uid).find((c) => c.id === id) : undefined;
        if (!key || !copy) {
          if (key) removeInFlightCopy(key, id, uid);
          setInFlightCopiesState((prev) => prev.filter((c) => c.id !== id));
          return;
        }
        applyRestored(copy);
        let merged: string;
        const restore = onSendReturnedRef.current;
        if (restore) {
          restore(copy.text, { quotes: copy.quotes, hadAttachments: copy.hadAttachments });
          merged = latestMessageRef.current;
        } else {
          merged = prependOnce(copy.text, latestMessageRef.current);
          latestMessageRef.current = merged;
          setMessageState(merged);
        }
        // Seat into upstream's draft first, then drop the copy: a refused write
        // leaves the copy in storage for a reload to offer again.
        const stored =
          !merged.trim() ||
          saveSharedDraft(key, merged, mergePartsForSave({ quotes: copy.quotes, hadAttachments: copy.hadAttachments }));
        if (stored) {
          removeInFlightCopy(key, id, uid);
        }
        setInFlightCopiesState((prev) => prev.filter((c) => c.id !== id));
      });
    },
    [applyRestored, mergePartsForSave, runExternal],
  );

  const discardInFlightCopy = useCallback((id: string) => {
    removeInFlightCopy(activeDraftKeyRef.current, id, activeUserIdRef.current);
    setInFlightCopiesState((prev) => prev.filter((c) => c.id !== id));
  }, []);

  const beginSend = useCallback(
    ({ filesWithheld = false }: { filesWithheld?: boolean } = {}): PendingSendHandle => {
      const sentText = latestMessageRef.current;
      const parts = partsForSave();
      const inFlight: InFlightSendState = {
        draftKey: activeDraftKeyRef.current,
        userId: activeUserIdRef.current,
        sentText,
        settled: false,
        parts,
        priorLostNotice: Boolean(currentPartsRef.current.hadAttachments),
        filesWithheld,
      };
      inFlightSendRef.current = inFlight;

      // Persist and verify the in-flight copy BEFORE dropping the upstream draft.
      // If storage refuses the copy, keep the upstream draft held until settle.
      const stored =
        inFlight.draftKey && sentText.trim()
          ? appendInFlightCopy(inFlight.draftKey, sentText, inFlight.userId, parts)
          : null;
      inFlight.copyId = stored?.id ?? '';
      inFlight.holdsDraft = Boolean(inFlight.draftKey && sentText.trim()) && !stored;
      inFlight.heldDraftSnapshot =
        inFlight.holdsDraft && inFlight.draftKey ? draftSnapshot(inFlight.draftKey) : null;
      inFlight.storeUser = storageUser();
      const accountChanged = () => storageUser() !== inFlight.storeUser;
      if (inFlight.holdsDraft) setHeldSends((n) => n + 1);
      let released = false;
      const release = () => {
        if (released || !inFlight.holdsDraft) return;
        released = true;
        setHeldSends((n) => Math.max(0, n - 1));
      };
      if (inFlight.draftKey && !inFlight.holdsDraft) {
        clearSharedDraft(inFlight.draftKey);
      }
      latestMessageRef.current = '';
      applyRestored(null);
      setMessageState('');

      const settle = (succeeded: boolean, fromAcceptance = false, force = false) => {
        const acceptNow = () => {
          if (inFlight.cleared || accountChanged()) return;
          inFlight.cleared = true;
          if (inFlight.copyId) {
            removeInFlightCopy(inFlight.draftKey, inFlight.copyId, inFlight.userId);
            notifyDraftControllers(
              inFlight.draftKey,
              inFlight.userId,
              { restored: false, storeUser: inFlight.storeUser },
              controllerRef.current,
            );
          } else if (
            inFlight.holdsDraft &&
            inFlight.draftKey &&
            inFlight.heldDraftSnapshot !== null &&
            draftSnapshot(inFlight.draftKey) === inFlight.heldDraftSnapshot
          ) {
            // Copy could not be stored, so the upstream draft held this send;
            // drop it (and clear any box still showing that exact draft) only
            // when the stored draft still matches the exact send-time snapshot.
            const heldKey = inFlight.draftKey;
            clearSharedDraft(heldKey);
            if (boxHolds(heldKey) && latestMessageRef.current === inFlight.sentText) {
              runExternal((currentKey) => {
                if (currentKey !== heldKey || unmountedRef.current) return;
                if (accountChanged() || latestMessageRef.current !== inFlight.sentText) return;
                latestMessageRef.current = '';
                applyRestored(null);
                setMessageState('');
              });
            }
            notifyDraftControllers(
              heldKey,
              inFlight.userId,
              { restored: false, clearHeldText: inFlight.sentText, storeUser: inFlight.storeUser },
              controllerRef.current,
            );
          }
          setInFlightCopiesState((prev) => prev.filter((c) => c.id !== inFlight.copyId));
        };
        if (inFlight.settled) {
          if (fromAcceptance) acceptNow();
          return;
        }
        if (inFlight.handedOff && !fromAcceptance && !force) return;
        inFlight.settled = true;
        if (fromAcceptance || succeeded) acceptNow();
        if (inFlightSendRef.current === inFlight) inFlightSendRef.current = null;
        if (succeeded) {
          release();
          return;
        }
        if (!inFlight.draftKey) {
          release();
          return;
        }
        runExternal((currentKey) => {
          const sendDraftKey = inFlight.draftKey;
          const sendUserId = inFlight.userId;
          if (!sendDraftKey) {
            release();
            return;
          }
          const dropOffer = () => setInFlightCopiesState((prev) => prev.filter((c) => c.id !== inFlight.copyId));
          if (accountChanged()) {
            dropOffer();
            release();
            return;
          }
          const boxGone = !boxHolds(sendDraftKey);
          if (inFlight.hostReturned && (currentKey !== sendDraftKey || boxGone)) {
            if (inFlight.copyId) {
              awaitingHostRef.current.set(inFlight.copyId, {
                draftKey: sendDraftKey,
                userId: sendUserId,
                storeUser: inFlight.storeUser ?? null,
                sentText,
              });
            }
            dropOffer();
            release();
            return;
          }
          const boxOnSendKey = currentKey === sendDraftKey && !boxGone;
          const seatsBox = boxOnSendKey && !inFlight.hostReturned;
          if (seatsBox) {
            applyRestored({ quotes: inFlight.parts.quotes, hadAttachments: inFlight.parts.hadAttachments });
          }
          const savedRecord = boxOnSendKey ? null : readSharedDraft(sendDraftKey);
          let merged = prependOnce(sentText, boxOnSendKey ? latestMessageRef.current : (savedRecord?.text ?? ''));
          const restore = seatsBox ? onSendReturnedRef.current : undefined;
          if (restore) {
            restore(sentText, inFlight.parts);
            merged = latestMessageRef.current;
          } else if (seatsBox) {
            latestMessageRef.current = merged;
            setMessageState(merged);
          }
          let stored = true;
          if (merged.trim()) {
            const nextParts = boxOnSendKey
              ? mergePartsForSave(inFlight.parts, {
                  filesHandedBack: Boolean(inFlight.hostReturned),
                  priorLostNotice: Boolean(inFlight.priorLostNotice || inFlight.filesWithheld),
                })
              : mergeParts(inFlight.parts, { quotes: savedRecord?.quotes ?? [] });
            stored = saveSharedDraft(sendDraftKey, merged, nextParts);
          }
          release();
          if (inFlight.copyId && stored) {
            removeInFlightCopy(sendDraftKey, inFlight.copyId, sendUserId);
          }
          dropOffer();
          notifyDraftControllers(
            sendDraftKey,
            sendUserId,
            { restored: stored, hadAttachments: Boolean(inFlight.parts.hadAttachments), storeUser: inFlight.storeUser },
            controllerRef.current,
          );
        });
      };

      return {
        copyKept: !inFlight.holdsDraft,
        finalizeSend(succeeded: boolean) {
          settle(succeeded);
        },
        acceptSend() {
          settle(true, true);
        },
        handOffToResend() {
          if (inFlight.settled) return;
          inFlight.handedOff = true;
        },
        restoreSend() {
          settle(false, false, true);
        },
        markHostReturned() {
          inFlight.hostReturned = true;
        },
      };
    },
    [applyRestored, mergePartsForSave, partsForSave, runExternal, boxHolds],
  );

  const submitWithDraft = useCallback(
    (
      invoke: (
        onAccepted: () => void,
        onHandedOff: () => void,
        onRestore: () => void,
        onHostReturned: () => void,
      ) => void | boolean | Promise<void | boolean>,
      options: SubmitOptions = {},
    ) => {
      const pending = beginSend({ filesWithheld: options.filesWithheld });
      options.onCopyKept?.(pending.copyKept !== false);
      let result: void | boolean | Promise<void | boolean>;
      try {
        result = invoke(pending.acceptSend, pending.handOffToResend, pending.restoreSend, pending.markHostReturned);
      } catch {
        pending.finalizeSend(false);
        return;
      }
      settleSendResult(pending, () => result);
    },
    [beginSend],
  );

  const giveBack = useCallback(
    (text: string, options?: GiveBackOptions) => {
      if (!text && !options?.onSeat) return;
      const key = activeDraftKeyRef.current;
      const merge = (prev: string, handedBack: string) =>
        handedBack ? withGivenBack(prev, handedBack) : prev;
      const returned = options?.returnOf ?? text;
      const giveBackStoreUser = storageUser();
      const dropAwaiting = (stored: boolean) => {
        if (!stored || !key) return;
        for (const [id, waiting] of awaitingHostRef.current) {
          if (waiting.draftKey !== key || waiting.sentText !== returned) continue;
          if (waiting.storeUser !== storageUser()) continue;
          awaitingHostRef.current.delete(id);
          removeInFlightCopy(key, id, waiting.userId);
        }
      };
      runExternal((currentKey) => {
        if (storageUser() !== giveBackStoreUser) return;
        const handBackParts = options?.parts ?? {};
        if (currentKey !== key || !boxHolds(key)) {
          if (!key) return;
          const savedRecord = readSharedDraft(key);
          const next = merge(savedRecord?.text ?? '', text);
          if (next.trim()) {
            const parts = mergeParts(handBackParts, { quotes: savedRecord?.quotes ?? [] });
            dropAwaiting(saveSharedDraft(key, next, parts));
          }
          return;
        }
        const seatedText = options?.onSeat ? options.onSeat() : text;
        if (seatedText) {
          setMessage((prev) => merge(prev, seatedText));
        }
        if (key && seatedText && awaitingHostRef.current.size > 0) {
          setTimeout(() => {
            flushDrafts();
            dropAwaiting((readDraft(key)?.text ?? '').includes(seatedText.trim()));
          }, 0);
        }
      });
    },
    [runExternal, setMessage, boxHolds],
  );

  const onCompositionStart = useCallback(() => {
    composingRef.current = true;
  }, []);
  const onCompositionEnd = useCallback(() => {
    composingRef.current = false;
    scheduleFlush();
  }, [scheduleFlush]);

  // Unmounted, no composition will end: held writes run at once against the last key.
  useEffect(() => {
    unmountedRef.current = false;
    return () => {
      composingRef.current = false;
      unmountedRef.current = true;
      flushPendingWrites(activeDraftKeyRef.current);
    };
  }, [flushPendingWrites]);

  // Sweep expired (> 7 days) in-flight copies once when mounted with a draftKey.
  const hasDraftKey = Boolean(draftKey);
  useEffect(() => {
    if (hasDraftKey) {
      pruneExpiredInFlightCopies();
    }
  }, [hasDraftKey]);

  // Follow key/user changes: refresh offered copies and migrate an active send's
  // copy when a new chat's key (`new:*`) resolves to a thread (`thread:*`).
  useEffect(() => {
    const prev = prevTargetRef.current;
    const draftKeyChanged = prev.draftKey !== draftKey;
    const userIdChanged = prev.userId !== userId;

    if (draftKeyChanged || userIdChanged) {
      prevTargetRef.current = { draftKey, userId };
      setInFlightCopiesState(readOfferedCopies(draftKey, userId));

      const inFlight = inFlightSendRef.current;
      // A new chat's box may let go of its place before the thread is named
      // (`new:<ws>`, then none, then `thread:<id>`): remember the last `new:` key across the gap.
      const fromNew = isNewDraftKey(prev.draftKey)
        ? prev.draftKey
        : prev.draftKey === undefined
          ? lastNewKeyRef.current
          : undefined;
      if (draftKeyChanged) lastNewKeyRef.current = draftKey === undefined ? fromNew : undefined;
      if (
        draftKeyChanged &&
        fromNew &&
        inFlight &&
        !inFlight.settled &&
        inFlight.draftKey === fromNew &&
        isThreadDraftKey(draftKey) &&
        storageUser() === inFlight.storeUser
      ) {
        migrateInFlightCopies(fromNew, draftKey, inFlight.userId, inFlight.userId);
        inFlight.draftKey = draftKey;
      }
    }

    return () => {
      if (activeDraftKeyRef.current !== draftKey) flushPendingWrites(draftKey);
    };
  }, [draftKey, userId, flushPendingWrites, readOfferedCopies]);

  return {
    message,
    setMessage,
    restoredQuotes,
    restoredHadAttachments,
    inFlightCopies,
    restoreInFlightCopy,
    discardInFlightCopy,
    clearCurrentDraft,
    submitWithDraft,
    giveBack,
    onCompositionStart,
    onCompositionEnd,
    draftHeld: heldSends > 0,
  };
}
