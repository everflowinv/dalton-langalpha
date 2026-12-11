import { describe, expect, it } from 'vitest';
import { canStopDaltonShare } from '../headerUnshare';

describe('canStopDaltonShare', () => {
  it('returns true for active upstream shares and public monitors', () => {
    expect(
      canStopDaltonShare({ shared: true, activeShare: null, existingSharedDoc: null }),
    ).toBe(true);
    expect(
      canStopDaltonShare({
        shared: false,
        activeShare: { visibility: 'public' },
        existingSharedDoc: null,
      }),
    ).toBe(true);
  });

  it('returns true for non-HTML shared documents with members or company visibility', () => {
    expect(
      canStopDaltonShare({
        shared: false,
        activeShare: { visibility: 'company' },
        existingSharedDoc: { visibility: 'company' },
      }),
    ).toBe(true);
    expect(
      canStopDaltonShare({
        shared: false,
        activeShare: { visibility: 'members' },
        existingSharedDoc: { visibility: 'members' },
      }),
    ).toBe(true);
  });

  it('returns false for HTML company/members monitors and own shared documents when artifact.shared is false', () => {
    expect(
      canStopDaltonShare({
        shared: false,
        activeShare: { visibility: 'company' },
        existingSharedDoc: null,
      }),
    ).toBe(false);
    expect(
      canStopDaltonShare({
        shared: false,
        activeShare: { visibility: 'own' },
        existingSharedDoc: { visibility: 'own' },
      }),
    ).toBe(false);
  });
});
