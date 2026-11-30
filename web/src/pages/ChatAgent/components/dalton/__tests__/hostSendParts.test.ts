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

  it('deduplicates against both /market-watch and /dalton-market-watch pills in present', () => {
    const withDaltonPill = hostSendParts(
      true,
      [{ type: 'skills', name: 'dalton-market-watch' }],
      [],
      'dalton-market-watch',
    );
    expect(withDaltonPill.contexts).toEqual([]);

    const withUpstreamPill = hostSendParts(
      true,
      [{ type: 'skills', name: 'market-watch' }],
      [],
      'dalton-market-watch',
    );
    expect(withUpstreamPill.contexts).toEqual([]);
  });

  it('emits no watch skill when watching is false', () => {
    expect(hostSendParts(false, [], [], 'dalton-market-watch').contexts).toEqual([]);
  });
});
