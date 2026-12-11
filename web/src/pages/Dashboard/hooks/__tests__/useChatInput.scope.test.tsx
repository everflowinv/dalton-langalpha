/**
 * The dashboard composer sends to Home while its scope is the Chief of Staff, the
 * default, and to the picked workspace otherwise. Only the Home send carries
 * Home's route state, which is what names Home to the chat view before the
 * row loads.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { NavigateOptions, To } from 'react-router'; // DALTON-HOOK(composer-drafts)
import { act } from '@testing-library/react';

import { createTestQueryClient, renderHookWithProviders } from '@/test/utils'; // DALTON-HOOK(composer-drafts)
import { queryKeys } from '@/lib/queryKeys'; // DALTON-HOOK(composer-drafts)
import { draftKeys, flushDrafts } from '@/lib/composerDrafts'; // DALTON-HOOK(composer-drafts)
import { loadInFlightCopies, useComposerDraft } from '@/lib/dalton/chatDrafts'; // DALTON-HOOK(composer-drafts)
import { takeCrossPageSend } from '@/lib/dalton/crossPageSend'; // DALTON-HOOK(composer-drafts)

const api = vi.hoisted(() => ({
  getHomeWorkspace: vi.fn(async () => ({ workspace_id: 'home-1', status: 'running', is_home: true })),
}));
vi.mock('@/pages/ChatAgent/utils/api/workspaces', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  getHomeWorkspace: api.getHomeWorkspace,
}));
vi.mock('@/hooks/useWorkspaces', () => ({
  useWorkspaces: () => ({ data: { workspaces: [{ workspace_id: 'ws-1', name: 'Research', status: 'active' }], total: 1 } }),
}));
// DALTON-HOOK(composer-drafts): typed navigate stub matching react-router's NavigateFunction signature
const navCalls = vi.hoisted(() => [] as Array<{ to: To | number; options?: NavigateOptions }>);
const navigate = vi.hoisted(() => (to: To | number, options?: NavigateOptions) => {
  navCalls.push({ to, options });
});
vi.mock('react-router', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useNavigate: () => navigate,
}));

import { useChatInput } from '../useChatInput';

afterEach(() => {
  navCalls.length = 0; // DALTON-HOOK(composer-drafts)
  // DALTON-HOOK(composer-drafts): reset draft storage between tests
  flushDrafts();
  localStorage.clear();
  window.dispatchEvent(new StorageEvent('storage', { key: null }));
});

const sentState = () => navCalls[0]?.options?.state as Record<string, unknown>; // DALTON-HOOK(composer-drafts)

describe('useChatInput', () => {
  it('sends to Home under the Chief of Staff', async () => {
    const { result } = renderHookWithProviders(() => useChatInput());
    expect(result.current.scope).toBe('all');

    await act(() => result.current.handleSend('hello'));
    expect(sentState()).toMatchObject({ workspaceId: 'home-1' });
    expect(sentState()).not.toHaveProperty('workspaceStatus');
  });

  it('sends to the picked workspace under its scope', async () => {
    const { result } = renderHookWithProviders(() => useChatInput());
    act(() => result.current.setScope('workspace'));

    await act(() => result.current.handleSend('hello'));
    expect(sentState().workspaceId).toBe('ws-1');
  });

  // DALTON-HOOK(composer-drafts): cross-page send parks its in-flight copy until target page confirms
  it('hands off the in-flight copy across navigation and keeps it until onAccepted fires', async () => {
    const queryClient = createTestQueryClient();
    queryClient.setQueryData(queryKeys.user.me(), { user_id: 'u-1' });
    const draftKey = draftKeys.dashboard;

    const { result, unmount } = renderHookWithProviders(
      () => ({
        input: useChatInput(),
        draft: useComposerDraft({ draftKey, liveDraftStore: 'composerDrafts' }),
      }),
      { queryClient },
    );

    let handedOffCalls = 0;
    act(() => {
      result.current.draft.setMessage('keep until target confirms');
    });

    await act(async () => {
      result.current.draft.submitWithDraft((onAccepted, onHandedOff, onNotTaken) =>
        result.current.input.handleSend('keep until target confirms', [], [], {
          onAccepted,
          onHandedOff: () => {
            handedOffCalls += 1;
            onHandedOff();
          },
          onNotTaken,
        }),
      );
      await Promise.resolve();
    });

    expect(handedOffCalls).toBe(1);
    const token = sentState().inFlightSendToken;
    expect(typeof token).toBe('string');
    expect((token as string).length).toBeGreaterThan(0);

    // Dashboard unmounts on navigation; copy must remain until target confirms.
    unmount();
    expect(loadInFlightCopies(draftKey, 'u-1').map((c) => c.text)).toEqual(['keep until target confirms']);

    const callbacks = takeCrossPageSend(token as string);
    expect(callbacks).toBeDefined();
    callbacks?.onAccepted?.();
    expect(loadInFlightCopies(draftKey, 'u-1')).toEqual([]);
  });
});
