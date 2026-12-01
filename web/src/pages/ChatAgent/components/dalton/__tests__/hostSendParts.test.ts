import { describe, it, expect } from 'vitest';
import { hostSendParts } from '../../chatView/hostSendParts';

describe('hostSendParts — market-watch skill selection & deduplication', () => {
  it('defaults to upstream market-watch when no custom watchSkillName is passed', () => {
    const { contexts } = hostSendParts(true, [], []);
    expect(contexts).toHaveLength(1);
    expect(contexts[0]).toMatchObject({
      type: 'skills',
      name: 'market-watch',
      instruction: expect.stringContaining('watch_market'),
    });
  });

  it('sends dalton-market-watch when upstream research skills are hidden', () => {
    const { contexts } = hostSendParts(true, [], [], 'dalton-market-watch');
    expect(contexts).toHaveLength(1);
    expect(contexts[0]).toMatchObject({
      type: 'skills',
      name: 'dalton-market-watch',
      instruction: expect.stringContaining('watch_market'),
    });
  });

  it('deduplicates against active watchSkillName only and never drops dalton-market-watch for stale market-watch', () => {
    const withDaltonPill = hostSendParts(
      true,
      [{ type: 'skills', name: 'dalton-market-watch' }],
      [],
      'dalton-market-watch',
    );
    expect(withDaltonPill.contexts).toEqual([]);

    // A stale hidden `market-watch` entry in `present` must NOT suppress `dalton-market-watch`
    const withStaleUpstream = hostSendParts(
      true,
      [{ type: 'skills', name: 'market-watch' }],
      [],
      'dalton-market-watch',
    );
    expect(withStaleUpstream.contexts).toHaveLength(1);
    expect(withStaleUpstream.contexts[0]).toMatchObject({
      type: 'skills',
      name: 'dalton-market-watch',
      instruction: expect.stringContaining('watch_market'),
    });
  });

  it('emits no watch skill when watching is false', () => {
    expect(hostSendParts(false, [], [], 'dalton-market-watch').contexts).toEqual([]);
  });
});
