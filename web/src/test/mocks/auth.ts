// DALTON-HOOK(test-isolation): an `@/contexts/AuthContext` mock for tests that render without an AuthProvider.
import type * as AuthModule from '@/contexts/AuthContext';

/**
 * The real module, with `useAuth()` answering as the signed-in local user
 * instead of throwing for a missing provider.
 *
 *   vi.mock('@/contexts/AuthContext', (importOriginal) => localAuthMock(importOriginal));
 */
export async function localAuthMock(
  importOriginal: <T = unknown>() => Promise<T>,
): Promise<typeof AuthModule> {
  const actual = await importOriginal<typeof AuthModule>();
  return { ...actual, useAuth: () => actual._localDevValue };
}
