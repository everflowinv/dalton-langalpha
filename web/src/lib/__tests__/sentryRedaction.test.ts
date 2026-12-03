// @vitest-environment node
import { describe, expect, it } from 'vitest';
import { redactCapabilities, redactEvent } from '../sentry';

describe('redactCapabilities: a path that is its own credential leaves without it', () => {
  it.each([
    ['https://app.example/s/SHARE123', 'https://app.example/s/[redacted]'],
    ['/a/SHARE123/files', '/a/[redacted]/files'],
    ['/api/v1/public/shared/SHARE123/files/read?path=x', '/api/v1/public/shared/[redacted]/files/read?path=x'],
    ['https://api.example/api/v1/wsfiles/g/GRANT1/data/a.csv', 'https://api.example/api/v1/wsfiles/g/[redacted]/data/a.csv'],
    ['/api/v1/artifacts/g/GRANT2/v/3/index.html', '/api/v1/artifacts/g/[redacted]/v/3/index.html'],
    ['/api/v1/workspaces/w1/share-links/CODE9', '/api/v1/workspaces/w1/share-links/[redacted]'],
    // DALTON-HOOK(mcp-gateway): MCP OAuth consent API req_id and consent page query scrubbing
    ['/api/v1/oauth/mcp/consent/REQ_SECRET_1', '/api/v1/oauth/mcp/consent/[redacted]'],
    ['https://app.example/api/v1/oauth/mcp/consent/REQ_SECRET_2?foo=1', 'https://app.example/api/v1/oauth/mcp/consent/[redacted]?foo=1'],
    ['https://app.example/oauth/mcp/consent?req_id=REQ_SECRET_3', 'https://app.example/oauth/mcp/consent?[redacted]'],
    ['https://app.example/oauth/mcp/consent/?%72eq_id=REQ_SECRET_4', 'https://app.example/oauth/mcp/consent/?[redacted]'],
    ['GET /api/v1/wsfiles/g/GRANT1/x failed', 'GET /api/v1/wsfiles/g/[redacted]/x failed'],
    ['Failed to load https://app.example/s/SHARE123 (404)', 'Failed to load https://app.example/s/[redacted] (404)'],
    ['from /s/A1 to "/a/B2/files"', 'from /s/[redacted] to "/a/[redacted]/files"'],
  ])('%s', (input, expected) => {
    expect(redactCapabilities(input)).toBe(expected);
  });

  it('leaves an ordinary path alone', () => {
    expect(redactCapabilities('/chat/t/abc/assets/s/x')).toBe('/chat/t/abc/assets/s/x');
    expect(redactCapabilities('/api/v1/threads/abc/feedback')).toBe('/api/v1/threads/abc/feedback');
  });
});

describe('redactEvent: an event leaves with no capability in it', () => {
  it('redacts the error text, the message, the address and the crumbs', () => {
    const out = redactEvent({
      message: 'Failed to load /api/v1/wsfiles/g/GRANT1/a.csv',
      exception: { values: [{ value: 'fetch https://app.example/s/SHARE123 failed' }] },
      request: { url: 'https://app.example/a/SHARE9' },
      breadcrumbs: [{ category: 'console', message: 'x' }, { category: 'fetch', data: { url: '/share-links/CODE1' } }],
    });
    expect(JSON.stringify(out)).not.toMatch(/GRANT1|SHARE123|SHARE9|CODE1/);
    expect(out.breadcrumbs).toHaveLength(1);
  });
});

it('keeps the punctuation around a redacted link', () => {
  expect(redactCapabilities('(see https://app.example/s/SHARE1)')).toBe('(see https://app.example/s/[redacted])');
});
