import { describe, expect, it, vi } from 'vitest';
import { QueryClient } from '@tanstack/react-query';
import { refreshAfterAccountDefaultsWrite } from '../accountDefaults';
import { queryKeys } from '@/lib/queryKeys';

// An approved card's result arrives in the resumed run, under a later bubble than its call.
const MESSAGES = [
  { id: 'a1', toolCallProcesses: { 'call-1': { toolName: 'switch_thread_model' }, 'call-2': { toolName: 'ExecuteCode' } } },
  { id: 'u1' },
  { id: 'a2', toolCallProcesses: {} },
];

describe('refreshAfterAccountDefaultsWrite', () => {
  it('marks the cached preferences stale when a switch_thread_model result arrives', () => {
    const qc = new QueryClient();
    qc.setQueryData(queryKeys.user.preferences(), { model_preference: { preferred_model: 'old' } });
    const invalidate = vi.spyOn(qc, 'invalidateQueries');

    expect(refreshAfterAccountDefaultsWrite(qc, MESSAGES, 'call-1')).toBe(true);
    expect(invalidate).toHaveBeenCalledWith({ queryKey: queryKeys.user.preferences() });
    expect(qc.getQueryState(queryKeys.user.preferences())?.isInvalidated).toBe(true);
  });

  it('leaves the cache alone for another tool or an unknown call', () => {
    const qc = new QueryClient();
    const invalidate = vi.spyOn(qc, 'invalidateQueries');

    expect(refreshAfterAccountDefaultsWrite(qc, MESSAGES, 'call-2')).toBe(false);
    expect(refreshAfterAccountDefaultsWrite(qc, MESSAGES, 'call-9')).toBe(false);
    expect(invalidate).not.toHaveBeenCalled();
  });
});
