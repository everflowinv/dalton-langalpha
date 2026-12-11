import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { act } from '@testing-library/react';
import { renderHookWithProviders, createTestQueryClient } from '@/test/utils';
import { queryKeys } from '@/lib/queryKeys';
import { draftKeys, flushDrafts, readDraft } from '@/lib/composerDrafts';
import { loadInFlightCopies, useComposerDraft } from '../chatDrafts';
import {
  navigateWithCrossPageSend,
  parkCrossPageSend,
  takeCrossPageSend,
  takeCrossPageSendRunner,
  type CrossPageSendCallbacks,
} from '../crossPageSend';

function resetStorage() {
  flushDrafts();
  localStorage.clear();
  window.dispatchEvent(new StorageEvent('storage', { key: null }));
}

function makeRecorder(): { calls: number; cb: NonNullable<CrossPageSendCallbacks['onAccepted']> } {
  const rec = {
    calls: 0,
    cb: () => {
      rec.calls += 1;
    },
  };
  return rec;
}

describe('crossPageSend', () => {
  beforeEach(() => {
    resetStorage();
  });

  afterEach(() => {
    resetStorage();
  });

  it('parks callbacks under a string token and removes the entry on take', () => {
    const accepted = makeRecorder();
    const notTaken = makeRecorder();

    const token = parkCrossPageSend({ onAccepted: accepted.cb, onNotTaken: notTaken.cb });
    expect(typeof token).toBe('string');
    expect(token.length).toBeGreaterThan(0);

    const taken = takeCrossPageSend(token);
    expect(taken).toEqual({ onAccepted: accepted.cb, onNotTaken: notTaken.cb });
    expect(takeCrossPageSend(token)).toBeUndefined();
  });

  it('isolates concurrent tokens and handles missing or unknown tokens safely', () => {
    const first: CrossPageSendCallbacks = {
      onAccepted: makeRecorder().cb,
      onNotTaken: makeRecorder().cb,
    };
    const second: CrossPageSendCallbacks = {
      onAccepted: makeRecorder().cb,
      onNotTaken: makeRecorder().cb,
    };

    const t1 = parkCrossPageSend(first);
    const t2 = parkCrossPageSend(second);
    expect(t1).not.toBe(t2);

    expect(takeCrossPageSend(undefined)).toBeUndefined();
    expect(takeCrossPageSend(null)).toBeUndefined();
    expect(takeCrossPageSend('')).toBeUndefined();
    expect(takeCrossPageSend('nonexistent-token')).toBeUndefined();

    expect(takeCrossPageSend(t2)).toEqual(second);
    expect(takeCrossPageSend(t1)).toEqual(first);
  });

  it('cancels handoff, removes the token, and restores the draft when navigate throws synchronously', () => {
    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.user.me(), { user_id: 'u-1' });
    const draftKey = draftKeys.dashboard;

    const { result } = renderHookWithProviders(
      () => useComposerDraft({ draftKey, liveDraftStore: 'composerDrafts' }),
      { queryClient },
    );

    let capturedToken: string | undefined;
    const failingNavigate = (_to: string, opts?: { state?: unknown }) => {
      capturedToken = (opts?.state as { inFlightSendToken?: string } | undefined)?.inFlightSendToken;
      throw new Error('DataCloneError');
    };

    act(() => {
      result.current.setMessage('must survive navigate failure');
    });
    act(() => {
      result.current.submitWithDraft((onAccepted, onHandedOff, onNotTaken) => {
        try {
          navigateWithCrossPageSend(
            { onAccepted, onHandedOff, onNotTaken },
            failingNavigate,
            '/chat/t/__default__',
            { workspaceId: 'ws-1' },
          );
          return true;
        } catch {
          return false;
        }
      });
    });

    expect(typeof capturedToken).toBe('string');
    expect(takeCrossPageSend(capturedToken)).toBeUndefined();
    expect(result.current.message).toBe('must survive navigate failure');
    expect(loadInFlightCopies(draftKey, 'u-1')).toHaveLength(0);
  });

  it('settles fallback outcomes on the target page without preempting automatic retry', async () => {
    // 1) false return -> onNotTaken
    const acc1 = makeRecorder();
    const rej1 = makeRecorder();
    const run1 = takeCrossPageSendRunner(parkCrossPageSend({ onAccepted: acc1.cb, onNotTaken: rej1.cb }));
    await run1(async () => false);
    expect(acc1.calls).toBe(0);
    expect(rej1.calls).toBe(1);

    // 2) true return without onAccepted and without retry handoff -> fallback onAccepted
    const acc2 = makeRecorder();
    const rej2 = makeRecorder();
    const run2 = takeCrossPageSendRunner(parkCrossPageSend({ onAccepted: acc2.cb, onNotTaken: rej2.cb }));
    await run2(async () => true);
    expect(acc2.calls).toBe(1);
    expect(rej2.calls).toBe(0);

    // 3) true return WITH onHandedOff (scheduled retry) -> waits for retry's own callback
    const acc3 = makeRecorder();
    const rej3 = makeRecorder();
    const run3 = takeCrossPageSendRunner(parkCrossPageSend({ onAccepted: acc3.cb, onNotTaken: rej3.cb }));
    let retryAccepted: (() => void) | undefined;
    await run3(async ({ onAccepted, onHandedOff }) => {
      onHandedOff?.();
      retryAccepted = onAccepted;
      return true;
    });
    expect(acc3.calls).toBe(0);
    expect(rej3.calls).toBe(0);
    retryAccepted?.();
    expect(acc3.calls).toBe(1);

    // 4) rejected promise -> onNotTaken
    const acc4 = makeRecorder();
    const rej4 = makeRecorder();
    const run4 = takeCrossPageSendRunner(parkCrossPageSend({ onAccepted: acc4.cb, onNotTaken: rej4.cb }));
    await run4(async () => {
      throw new Error('network down');
    });
    expect(acc4.calls).toBe(0);
    expect(rej4.calls).toBe(1);
  });

  it('still deletes the in-flight copy when onAccepted fires after useComposerDraft unmounts', () => {
    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.user.me(), { user_id: 'u-1' });
    const draftKey = draftKeys.dashboard;

    const { result, unmount } = renderHookWithProviders(
      () => useComposerDraft({ draftKey, liveDraftStore: 'composerDrafts' }),
      { queryClient },
    );

    let token = '';
    act(() => {
      result.current.setMessage('cross-page draft awaiting confirmation');
    });
    act(() => {
      result.current.submitWithDraft((onAccepted, onHandedOff, onNotTaken) => {
        onHandedOff();
        token = parkCrossPageSend({ onAccepted, onNotTaken });
        return true;
      });
    });

    // Simulate navigating away from the source page before target page confirms.
    unmount();

    expect(loadInFlightCopies(draftKey, 'u-1')).toHaveLength(1);
    expect(loadInFlightCopies(draftKey, 'u-1')[0]?.text).toBe('cross-page draft awaiting confirmation');

    const parked = takeCrossPageSend(token);
    expect(parked).toBeDefined();
    parked?.onAccepted?.();

    expect(loadInFlightCopies(draftKey, 'u-1')).toHaveLength(0);
  });

  it('restores the text into upstream draft storage and drops the copy when onNotTaken fires after unmount', () => {
    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.user.me(), { user_id: 'u-1' });
    const draftKey = draftKeys.dashboard;

    const { result, unmount } = renderHookWithProviders(
      () => useComposerDraft({ draftKey, liveDraftStore: 'composerDrafts' }),
      { queryClient },
    );

    let token = '';
    act(() => {
      result.current.setMessage('cross-page draft rejected on target');
    });
    act(() => {
      result.current.submitWithDraft((onAccepted, onHandedOff, onNotTaken) => {
        onHandedOff();
        token = parkCrossPageSend({ onAccepted, onNotTaken });
        return true;
      });
    });

    unmount();
    expect(loadInFlightCopies(draftKey, 'u-1')).toHaveLength(1);

    const parked = takeCrossPageSend(token);
    parked?.onNotTaken?.();

    expect(loadInFlightCopies(draftKey, 'u-1')).toHaveLength(0);
    expect(readDraft(draftKey)?.text).toBe('cross-page draft rejected on target');
  });

  it('refreshes a remounted source composer when the parked send is rejected or accepted', () => {
    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.user.me(), { user_id: 'u-1' });
    const draftKey = draftKeys.dashboard;

    // Case 1: send -> unmount -> remount source composer -> rejected -> new composer shows restored draft and clears banner
    const first = renderHookWithProviders(
      () => useComposerDraft({ draftKey, liveDraftStore: 'composerDrafts' }),
      { queryClient },
    );
    let rejectToken = '';
    act(() => {
      first.result.current.setMessage('restored into remounted composer');
    });
    act(() => {
      first.result.current.submitWithDraft((onAccepted, onHandedOff, onNotTaken) => {
        onHandedOff();
        rejectToken = parkCrossPageSend({ onAccepted, onNotTaken });
        return true;
      });
    });
    first.unmount();

    const remountedAfterReject = renderHookWithProviders(
      () => useComposerDraft({ draftKey, liveDraftStore: 'composerDrafts' }),
      { queryClient },
    );
    expect(remountedAfterReject.result.current.inFlightCopies.map((c) => c.text)).toEqual([
      'restored into remounted composer',
    ]);
    expect(remountedAfterReject.result.current.message).toBe('');

    act(() => {
      takeCrossPageSend(rejectToken)?.onNotTaken?.();
    });
    expect(remountedAfterReject.result.current.message).toBe('restored into remounted composer');
    expect(remountedAfterReject.result.current.inFlightCopies).toEqual([]);
    remountedAfterReject.unmount();

    resetStorage();

    // Case 2: send -> unmount -> remount source composer -> accepted -> banner clears while box stays empty
    const second = renderHookWithProviders(
      () => useComposerDraft({ draftKey, liveDraftStore: 'composerDrafts' }),
      { queryClient },
    );
    let acceptToken = '';
    act(() => {
      second.result.current.setMessage('accepted after source remount');
    });
    act(() => {
      second.result.current.submitWithDraft((onAccepted, onHandedOff, onNotTaken) => {
        onHandedOff();
        acceptToken = parkCrossPageSend({ onAccepted, onNotTaken });
        return true;
      });
    });
    second.unmount();

    const remountedAfterAccept = renderHookWithProviders(
      () => useComposerDraft({ draftKey, liveDraftStore: 'composerDrafts' }),
      { queryClient },
    );
    expect(remountedAfterAccept.result.current.inFlightCopies.map((c) => c.text)).toEqual([
      'accepted after source remount',
    ]);

    act(() => {
      takeCrossPageSend(acceptToken)?.onAccepted?.();
    });
    expect(remountedAfterAccept.result.current.inFlightCopies).toEqual([]);
    expect(remountedAfterAccept.result.current.message).toBe('');
    remountedAfterAccept.unmount();
  });
});
