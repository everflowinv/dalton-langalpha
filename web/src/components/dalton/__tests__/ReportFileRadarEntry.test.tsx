import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ReportFileRadarEntry } from '../ReportFileRadarEntry';

const mocks = vi.hoisted(() => ({
  previewMock: vi.fn(),
}));

vi.mock('@/lib/dalton/watchlist', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/dalton/watchlist')>();
  return {
    ...actual,
    previewWatchlistMutation: (...args: unknown[]) => mocks.previewMock(...args),
  };
});

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (_key: string, opts?: { defaultValue?: string } | string) =>
      typeof opts === 'string' ? opts : opts?.defaultValue ?? _key,
  }),
}));

function renderWithClient(ui: React.ReactElement) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

const REPORT = '# Notes\n\nNvidia (NVDA) and Tencent 0700.HK lead; $FAKE trails.\n';

describe('ReportFileRadarEntry', () => {
  beforeEach(() => {
    mocks.previewMock.mockReset();
  });

  it('counts local candidates without asking the server until opened', async () => {
    mocks.previewMock.mockResolvedValueOnce({
      ok: true,
      requires_confirmation: false,
      snapshot_id: null,
      target_tickers: ['0700.HK', 'NVDA'],
      not_found: ['FAKE'],
    });

    renderWithClient(<ReportFileRadarEntry content={REPORT} />);

    const entry = screen.getByRole('button', { name: /加入 Radar（3）/ });
    expect(entry.getAttribute('aria-expanded')).toBe('false');
    expect(mocks.previewMock).not.toHaveBeenCalled();

    fireEvent.click(entry);
    await waitFor(() => expect(screen.getByRole('button', { name: /NVDA/ })).toBeTruthy());
    expect(mocks.previewMock).toHaveBeenCalledTimes(1);
    expect(mocks.previewMock).toHaveBeenCalledWith({
      action: 'add',
      tickers: ['0700.HK', 'FAKE', 'NVDA'],
      tier: 'radar',
    });
    expect(screen.queryByRole('button', { name: /FAKE/ })).toBeNull();
  });

  it('goes away when the preview fails once opened', async () => {
    mocks.previewMock.mockRejectedValueOnce(new Error('Request failed with status code 404'));
    const { container } = renderWithClient(<ReportFileRadarEntry content={REPORT} />);
    fireEvent.click(screen.getByRole('button', { name: /加入 Radar（3）/ }));
    await waitFor(() => expect(container.innerHTML).toBe(''));
  });

  it('offers a rewritten file again after the preview rejected the old list', async () => {
    mocks.previewMock.mockRejectedValueOnce(new Error('Request failed with status code 404'));
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { container, rerender } = render(
      <QueryClientProvider client={qc}><ReportFileRadarEntry content={REPORT} /></QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole('button', { name: /加入 Radar（3）/ }));
    await waitFor(() => expect(container.innerHTML).toBe(''));
    rerender(
      <QueryClientProvider client={qc}><ReportFileRadarEntry content={`${REPORT}\nApple (AAPL) joins.\n`} /></QueryClientProvider>,
    );
    const entry = screen.getByRole('button', { name: /加入 Radar（4）/ });
    expect(entry.getAttribute('aria-expanded')).toBe('false');
    expect(mocks.previewMock).toHaveBeenCalledTimes(1);
  });

  it('renders nothing for text with no candidate', () => {
    const { container } = renderWithClient(<ReportFileRadarEntry content="No tickers here." />);
    expect(container.innerHTML).toBe('');
    expect(mocks.previewMock).not.toHaveBeenCalled();
  });
});
