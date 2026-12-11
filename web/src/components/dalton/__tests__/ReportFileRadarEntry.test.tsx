import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import i18n from '@/i18n';
import { ApiError } from '@/api/client';
import { renderWithProviders } from '@/test/utils';
import {
  mutateWatchlist,
  previewWatchlistMutation,
  type WatchlistMutateResponse,
  type WatchlistPreviewResponse,
} from '@/lib/dalton/watchlist';
import { ReportFileRadarEntry } from '../ReportFileRadarEntry';

vi.mock('@/lib/dalton/watchlist', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/dalton/watchlist')>();
  return {
    ...actual,
    previewWatchlistMutation: vi.fn<typeof actual.previewWatchlistMutation>(),
    mutateWatchlist: vi.fn<typeof actual.mutateWatchlist>(),
  };
});

const previewMock = vi.mocked(previewWatchlistMutation);
const mutateMock = vi.mocked(mutateWatchlist);

function makePreviewResponse(
  overrides: Partial<WatchlistPreviewResponse> = {},
): WatchlistPreviewResponse {
  return {
    ok: true,
    action: null,
    raw_action: 'add',
    snapshot_id: null,
    requires_confirmation: false,
    target_tickers: [],
    target_tier: 'radar',
    not_found: [],
    affected_tickers: [],
    affected_workspaces: [],
    task_summary: {},
    ...overrides,
  };
}

function makeMutateResponse(
  overrides: Partial<WatchlistMutateResponse> = {},
): WatchlistMutateResponse {
  return {
    ok: true,
    added_tickers: [],
    updated: [],
    not_found: [],
    ...overrides,
  };
}

const REPORT =
  '# Weekly Notes\n\nTencent 0700.HK, Microsoft (MSFT), Meta (META), Nvidia (NVDA), Apple (AAPL), and $FAKE stood out.\n';

const BATCH_REPORT =
  '# Batch Notes\n\nNames: (NVDA), (AAPL), (PLTR), (NET), (DDOG), (SNOW), and (GHOST).\n';

const EN_BATCH_REPORT =
  '# En Notes\n\n0700.HK, (MSFT), (META), $FAKE, (NVDA), (AAPL), (PLTR), (NET), (DDOG), (SNOW).\n';

describe('ReportFileRadarEntry', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh-CN');
    previewMock.mockReset();
    mutateMock.mockReset();
  });

  it('renders nothing for text with no extracted tickers', () => {
    const { container } = renderWithProviders(
      <ReportFileRadarEntry content="No stock symbols here." />,
    );
    expect(container.innerHTML).toBe('');
    expect(previewMock).not.toHaveBeenCalled();
  });

  it('renders addable (checked), Core/Watch/Radar existing tiers (disabled), and unrecognized (disabled)', async () => {
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        target_tickers: ['0700.HK', 'MSFT', 'META', 'NVDA', 'AAPL'],
        not_found: ['FAKE'],
        affected_tickers: [
          { ticker: '0700.HK', name: 'Tencent Holdings Limited', old_tier: 'radar', new_tier: 'radar' },
          { ticker: 'MSFT', name: 'Microsoft Corporation', old_tier: 'core', new_tier: 'radar' },
          { ticker: 'META', name: 'Meta Platforms Inc', old_tier: 'watch', new_tier: 'radar' },
          { ticker: 'NVDA', name: 'NVIDIA Corporation Long Display Name', old_tier: null, new_tier: 'radar' },
          { ticker: 'AAPL', name: 'Apple Inc', old_tier: null, new_tier: 'radar' },
        ],
      }),
    );

    renderWithProviders(<ReportFileRadarEntry content={REPORT} />);

    const trigger = screen.getByRole('button', { name: '加入 Radar（6）' });
    expect(trigger).toHaveAttribute('aria-expanded', 'false');
    expect(previewMock).not.toHaveBeenCalled();

    fireEvent.click(trigger);

    const popover = await screen.findByTestId('report-file-radar-popover');
    await waitFor(() =>
      expect(within(popover).getByTestId('report-file-radar-list')).toBeInTheDocument(),
    );

    expect(previewMock).toHaveBeenCalledTimes(1);
    expect(previewMock).toHaveBeenCalledWith({
      action: 'add',
      tickers: ['0700.HK', 'FAKE', 'MSFT', 'META', 'NVDA', 'AAPL'],
      tier: 'radar',
    });

    const nvdaBox = within(popover).getByRole('checkbox', { name: /NVDA/ });
    const aaplBox = within(popover).getByRole('checkbox', { name: /AAPL/ });
    const tencentBox = within(popover).getByRole('checkbox', { name: /0700\.HK/ });
    const msftBox = within(popover).getByRole('checkbox', { name: /MSFT/ });
    const metaBox = within(popover).getByRole('checkbox', { name: /META/ });
    const fakeBox = within(popover).getByRole('checkbox', { name: /FAKE/ });

    // Only tickers absent from watchlist are addable and checked by default
    expect(nvdaBox).toBeEnabled();
    expect(nvdaBox).toBeChecked();
    expect(aaplBox).toBeEnabled();
    expect(aaplBox).toBeChecked();

    // Existing Core / Watch / Radar tiers are all disabled and unchecked
    expect(tencentBox).toBeDisabled();
    expect(tencentBox).not.toBeChecked();
    expect(within(popover).getByText('已在 Radar')).toBeInTheDocument();

    expect(msftBox).toBeDisabled();
    expect(msftBox).not.toBeChecked();
    expect(within(popover).getByText('已在核心档')).toBeInTheDocument();

    expect(metaBox).toBeDisabled();
    expect(metaBox).not.toBeChecked();
    expect(within(popover).getByText('已在跟踪档')).toBeInTheDocument();

    expect(fakeBox).toBeDisabled();
    expect(fakeBox).not.toBeChecked();
    expect(within(popover).getByText('未识别')).toBeInTheDocument();

    // Company name wraps instead of truncating
    const companyName = within(popover).getByText('NVIDIA Corporation Long Display Name');
    expect(companyName.className).toContain('break-words');
    expect(companyName.className).not.toContain('truncate');

    expect(within(popover).getByRole('button', { name: '加入 Radar（2）' })).toBeEnabled();
  });

  it('supports select all / deselect all and disables submit when 0 are selected', async () => {
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        target_tickers: ['0700.HK', 'MSFT', 'META', 'NVDA', 'AAPL'],
        not_found: ['FAKE'],
        affected_tickers: [
          { ticker: '0700.HK', old_tier: 'radar', new_tier: 'radar' },
          { ticker: 'MSFT', old_tier: 'core', new_tier: 'radar' },
          { ticker: 'META', old_tier: 'watch', new_tier: 'radar' },
          { ticker: 'NVDA', old_tier: null, new_tier: 'radar' },
          { ticker: 'AAPL', old_tier: null, new_tier: 'radar' },
        ],
      }),
    );

    renderWithProviders(<ReportFileRadarEntry content={REPORT} />);
    fireEvent.click(screen.getByRole('button', { name: '加入 Radar（6）' }));

    const popover = await screen.findByTestId('report-file-radar-popover');
    await waitFor(() =>
      expect(within(popover).getByTestId('report-file-radar-list')).toBeInTheDocument(),
    );

    // Initially all 2 addable are checked -> Deselect all
    fireEvent.click(within(popover).getByRole('button', { name: '全不选' }));
    expect(within(popover).getByRole('checkbox', { name: /NVDA/ })).not.toBeChecked();
    expect(within(popover).getByRole('checkbox', { name: /AAPL/ })).not.toBeChecked();
    expect(within(popover).getByRole('button', { name: '加入 Radar（0）' })).toBeDisabled();

    // Click Select all -> only addable tickers are checked
    fireEvent.click(within(popover).getByRole('button', { name: '全选' }));
    expect(within(popover).getByRole('checkbox', { name: /NVDA/ })).toBeChecked();
    expect(within(popover).getByRole('checkbox', { name: /AAPL/ })).toBeChecked();
    expect(within(popover).getByRole('checkbox', { name: /0700\.HK/ })).not.toBeChecked();
    expect(within(popover).getByRole('checkbox', { name: /MSFT/ })).not.toBeChecked();
    expect(within(popover).getByRole('checkbox', { name: /META/ })).not.toBeChecked();
    expect(within(popover).getByRole('checkbox', { name: /FAKE/ })).not.toBeChecked();
    expect(within(popover).getByRole('button', { name: '加入 Radar（2）' })).toBeEnabled();
  });

  it('keeps the entry visible on preview failure, shows failure reason and Retry, and recovers on retry', async () => {
    previewMock.mockRejectedValueOnce(new Error('Upstream timeout'));
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        target_tickers: ['NVDA'],
        not_found: ['0700.HK', 'FAKE', 'MSFT', 'META', 'AAPL'],
        affected_tickers: [{ ticker: 'NVDA', old_tier: null, new_tier: 'radar' }],
      }),
    );

    renderWithProviders(<ReportFileRadarEntry content={REPORT} />);
    const trigger = screen.getByRole('button', { name: '加入 Radar（6）' });
    fireEvent.click(trigger);

    const errorBox = await screen.findByTestId('report-file-radar-preview-error');
    expect(errorBox).toHaveTextContent('预览失败：Upstream timeout');
    expect(screen.getByRole('button', { name: '加入 Radar（6）' })).toBeInTheDocument();

    fireEvent.click(within(errorBox).getByRole('button', { name: '重试' }));
    await waitFor(() => expect(screen.getByTestId('report-file-radar-list')).toBeInTheDocument());
    expect(previewMock).toHaveBeenCalledTimes(2);
    expect(screen.getByRole('checkbox', { name: /NVDA/ })).toBeChecked();
  });

  it('keeps the entry visible when 0 tickers are addable and disables submit', async () => {
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        target_tickers: ['0700.HK', 'MSFT', 'META'],
        not_found: ['FAKE', 'NVDA', 'AAPL'],
        affected_tickers: [
          { ticker: '0700.HK', old_tier: 'radar', new_tier: 'radar' },
          { ticker: 'MSFT', old_tier: 'core', new_tier: 'radar' },
          { ticker: 'META', old_tier: 'watch', new_tier: 'radar' },
        ],
      }),
    );

    renderWithProviders(<ReportFileRadarEntry content={REPORT} />);
    fireEvent.click(screen.getByRole('button', { name: '加入 Radar（6）' }));

    const popover = await screen.findByTestId('report-file-radar-popover');
    await waitFor(() =>
      expect(within(popover).getByTestId('report-file-radar-list')).toBeInTheDocument(),
    );

    expect(screen.getByRole('button', { name: '加入 Radar（6）' })).toBeInTheDocument();
    expect(within(popover).getByRole('button', { name: '全选' })).toBeDisabled();
    expect(within(popover).getByRole('button', { name: '加入 Radar（0）' })).toBeDisabled();
  });

  it('submits only checked tickers and renders the server outcome inside the popover', async () => {
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        target_tickers: ['0700.HK', 'MSFT', 'META', 'NVDA', 'AAPL'],
        not_found: ['FAKE'],
        affected_tickers: [
          { ticker: '0700.HK', old_tier: 'radar', new_tier: 'radar' },
          { ticker: 'MSFT', old_tier: 'core', new_tier: 'radar' },
          { ticker: 'META', old_tier: 'watch', new_tier: 'radar' },
          { ticker: 'NVDA', old_tier: null, new_tier: 'radar' },
          { ticker: 'AAPL', old_tier: null, new_tier: 'radar' },
        ],
      }),
    );
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        target_tickers: ['NVDA'],
        not_found: [],
        affected_tickers: [{ ticker: 'NVDA', old_tier: null, new_tier: 'radar' }],
      }),
    );
    mutateMock.mockResolvedValueOnce(
      makeMutateResponse({
        added_tickers: ['NVDA'],
        not_found: [],
      }),
    );

    renderWithProviders(<ReportFileRadarEntry content={REPORT} />);
    fireEvent.click(screen.getByRole('button', { name: '加入 Radar（6）' }));

    const popover = await screen.findByTestId('report-file-radar-popover');
    await waitFor(() =>
      expect(within(popover).getByTestId('report-file-radar-list')).toBeInTheDocument(),
    );

    // Uncheck AAPL so only NVDA remains checked
    fireEvent.click(within(popover).getByRole('checkbox', { name: /AAPL/ }));
    expect(within(popover).getByRole('checkbox', { name: /AAPL/ })).not.toBeChecked();

    fireEvent.click(within(popover).getByRole('button', { name: '加入 Radar（1）' }));

    await waitFor(() => expect(mutateMock).toHaveBeenCalledTimes(1));
    expect(previewMock).toHaveBeenLastCalledWith({
      action: 'add',
      tickers: ['NVDA'],
      tier: 'radar',
    });
    expect(mutateMock).toHaveBeenCalledWith({
      action: 'add',
      tickers: ['NVDA'],
      tier: 'radar',
    });

    const result = await within(popover).findByTestId('report-file-radar-result');
    expect(result).toHaveTextContent('已加入本人雷达档：NVDA');
    expect(within(popover).getByRole('checkbox', { name: /NVDA/ })).toBeDisabled();
    expect(within(popover).getByRole('checkbox', { name: /NVDA/ })).not.toBeChecked();
  });

  it('uses fresh preview on reopen instead of letting local addedTickers override server tier', async () => {
    const simpleReport = '# Note\n\nNvidia (NVDA) only.\n';
    // First open: NVDA is addable
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        target_tickers: ['NVDA'],
        affected_tickers: [{ ticker: 'NVDA', old_tier: null, new_tier: 'radar' }],
      }),
    );
    // Submit preview & mutate: NVDA added to Radar
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        target_tickers: ['NVDA'],
        affected_tickers: [{ ticker: 'NVDA', old_tier: null, new_tier: 'radar' }],
      }),
    );
    mutateMock.mockResolvedValueOnce(makeMutateResponse({ added_tickers: ['NVDA'] }));
    // Second open after user moved NVDA to Watch in another tab
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        target_tickers: ['NVDA'],
        affected_tickers: [{ ticker: 'NVDA', old_tier: 'watch', new_tier: 'radar' }],
      }),
    );

    renderWithProviders(<ReportFileRadarEntry content={simpleReport} />);
    const trigger = screen.getByRole('button', { name: '加入 Radar（1）' });

    fireEvent.click(trigger);
    let popover = await screen.findByTestId('report-file-radar-popover');
    await waitFor(() =>
      expect(within(popover).getByTestId('report-file-radar-list')).toBeInTheDocument(),
    );

    fireEvent.click(within(popover).getByRole('button', { name: '加入 Radar（1）' }));
    await within(popover).findByTestId('report-file-radar-result');
    expect(within(popover).getByText('已在 Radar')).toBeInTheDocument();

    // Close and reopen: fresh preview says Watch, must show 已在跟踪档 (not stale 已在 Radar)
    fireEvent.click(trigger);
    await waitFor(() =>
      expect(screen.queryByTestId('report-file-radar-popover')).not.toBeInTheDocument(),
    );
    fireEvent.click(trigger);

    popover = await screen.findByTestId('report-file-radar-popover');
    await waitFor(() =>
      expect(within(popover).getByText('已在跟踪档')).toBeInTheDocument(),
    );
    expect(within(popover).queryByText('已在 Radar')).not.toBeInTheDocument();
  });

  it('automatically re-previews with loading state when content changes while popover is open', async () => {
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        target_tickers: ['NVDA'],
        affected_tickers: [{ ticker: 'NVDA', old_tier: null, new_tier: 'radar' }],
      }),
    );

    let resolveNextPreview!: (res: WatchlistPreviewResponse) => void;
    previewMock.mockImplementationOnce(
      () =>
        new Promise<WatchlistPreviewResponse>((resolve) => {
          resolveNextPreview = resolve;
        }),
    );

    const { rerender } = renderWithProviders(
      <ReportFileRadarEntry content="# v1\n\nNvidia (NVDA)\n" />,
    );
    fireEvent.click(screen.getByRole('button', { name: '加入 Radar（1）' }));

    const popover = await screen.findByTestId('report-file-radar-popover');
    await waitFor(() =>
      expect(within(popover).getByRole('checkbox', { name: /NVDA/ })).toBeChecked(),
    );

    // File rewritten in place while popover stays open
    rerender(<ReportFileRadarEntry content="# v2\n\nTesla (TSLA)\n" />);

    expect(within(popover).getByTestId('report-file-radar-loading')).toBeInTheDocument();
    expect(previewMock).toHaveBeenLastCalledWith({
      action: 'add',
      tickers: ['TSLA'],
      tier: 'radar',
    });

    resolveNextPreview(
      makePreviewResponse({
        target_tickers: ['TSLA'],
        affected_tickers: [{ ticker: 'TSLA', old_tier: null, new_tier: 'radar' }],
      }),
    );

    await waitFor(() =>
      expect(within(popover).getByRole('checkbox', { name: /TSLA/ })).toBeChecked(),
    );
  });

  it('triggers confirmation for >5 tickers, disables primary submit while confirming, and reports preview not_found partial success', async () => {
    const validSix = ['NVDA', 'AAPL', 'PLTR', 'NET', 'DDOG', 'SNOW'];
    const allSeven = [...validSix, 'GHOST'];
    // Open preview: all 7 initially shown addable
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        target_tickers: allSeven,
        not_found: [],
        affected_tickers: allSeven.map((ticker) => ({ ticker, old_tier: null, new_tier: 'radar' })),
      }),
    );
    // Submit preview: >5 targets triggers confirmation, and GHOST is reported not_found in the snapshot
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        requires_confirmation: true,
        snapshot_id: 'snap-batch-6',
        target_tickers: validSix,
        not_found: ['GHOST'],
        affected_tickers: validSix.map((ticker) => ({ ticker, old_tier: null, new_tier: 'radar' })),
        card_description: '将 6 只标的加入个人观察名单（分档：雷达 (Radar)）。',
      }),
    );
    // Confirmed execution echoes snapshot's not_found alongside added_tickers
    mutateMock.mockResolvedValueOnce(
      makeMutateResponse({
        added_tickers: validSix,
        not_found: ['GHOST'],
      }),
    );

    renderWithProviders(<ReportFileRadarEntry content={BATCH_REPORT} />);
    fireEvent.click(screen.getByRole('button', { name: '加入 Radar（7）' }));

    const popover = await screen.findByTestId('report-file-radar-popover');
    await waitFor(() =>
      expect(within(popover).getByTestId('report-file-radar-list')).toBeInTheDocument(),
    );

    const submitBtn = within(popover).getByRole('button', { name: '加入 Radar（7）' });
    fireEvent.click(submitBtn);

    const confirmBox = await within(popover).findByTestId('report-file-radar-confirm');
    expect(confirmBox).toHaveTextContent('确认将 6 只标的加入本人 Radar？');
    expect(within(confirmBox).getByRole('button', { name: '取消' })).toHaveFocus();
    // Primary submit button and checkboxes are disabled while confirm bar is open
    expect(submitBtn).toBeDisabled();
    expect(within(popover).getByRole('checkbox', { name: /NVDA/ })).toBeDisabled();
    expect(mutateMock).not.toHaveBeenCalled();

    fireEvent.click(within(confirmBox).getByRole('button', { name: '确认加入雷达' }));

    await waitFor(() => expect(mutateMock).toHaveBeenCalledTimes(1));
    expect(mutateMock).toHaveBeenCalledWith({
      action: 'add',
      snapshot_id: 'snap-batch-6',
    });

    const result = await within(popover).findByTestId('report-file-radar-result');
    expect(result).toHaveTextContent(
      '已加入本人雷达档：NVDA, AAPL, PLTR, NET, DDOG, SNOW；未找到：GHOST',
    );
  });

  it('renders English copy through list, secondary confirmation, and 409 conflict without hardcoded Chinese', async () => {
    await i18n.changeLanguage('en-US');
    const validSix = ['NVDA', 'AAPL', 'PLTR', 'NET', 'DDOG', 'SNOW'];

    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        target_tickers: ['0700.HK', 'MSFT', 'META', ...validSix],
        not_found: ['FAKE'],
        affected_tickers: [
          { ticker: '0700.HK', old_tier: 'radar', new_tier: 'radar' },
          { ticker: 'MSFT', old_tier: 'core', new_tier: 'radar' },
          { ticker: 'META', old_tier: 'watch', new_tier: 'radar' },
          ...validSix.map((ticker) => ({ ticker, old_tier: null, new_tier: 'radar' as const })),
        ],
      }),
    );
    // Submit preview returns backend Chinese card_description, which must NOT leak into en-US UI
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        requires_confirmation: true,
        snapshot_id: 'snap-en-6',
        target_tickers: validSix,
        not_found: [],
        affected_tickers: validSix.map((ticker) => ({ ticker, old_tier: null, new_tier: 'radar' })),
        card_description: '确认批量添加 6 只标的到观察名单（分档：雷达 (Radar)）。',
      }),
    );
    // Confirm returns 409 with Chinese backend detail.message, which must map to localized en-US message
    mutateMock.mockRejectedValueOnce(
      new ApiError('Request failed with status code 409', 'ERR_BAD_REQUEST', {
        status: 409,
        statusText: 'Conflict',
        headers: {},
        data: { detail: { code: 'scope_changed', message: '情况已变化，请重新发起' } },
      }),
    );

    renderWithProviders(<ReportFileRadarEntry content={EN_BATCH_REPORT} />);
    const trigger = screen.getByRole('button', { name: 'Add to Radar (10)' });
    fireEvent.click(trigger);

    const popover = await screen.findByTestId('report-file-radar-popover');
    await waitFor(() =>
      expect(within(popover).getByTestId('report-file-radar-list')).toBeInTheDocument(),
    );

    expect(popover.textContent).not.toMatch(/[\u4e00-\u9fff]/);
    expect(within(popover).getByText('In Radar')).toBeInTheDocument();
    expect(within(popover).getByText('In Core')).toBeInTheDocument();
    expect(within(popover).getByText('In Watch')).toBeInTheDocument();
    expect(within(popover).getByText('Unrecognized')).toBeInTheDocument();
    expect(within(popover).getByRole('button', { name: 'Deselect all' })).toBeInTheDocument();

    const submitBtn = within(popover).getByRole('button', { name: 'Add to Radar (6)' });
    expect(submitBtn).toBeEnabled();
    fireEvent.click(submitBtn);

    const confirmBox = await within(popover).findByTestId('report-file-radar-confirm');
    expect(confirmBox).toHaveTextContent('Add 6 tickers to your Radar?');
    expect(popover.textContent).not.toMatch(/[\u4e00-\u9fff]/);
    expect(submitBtn).toBeDisabled();

    fireEvent.click(within(confirmBox).getByRole('button', { name: 'Confirm add to Radar' }));

    const errorBanner = await within(popover).findByTestId('report-file-radar-submit-error');
    expect(errorBanner).toHaveTextContent(
      'Your watchlist just changed. Please review and confirm again.',
    );
    expect(popover.textContent).not.toMatch(/[\u4e00-\u9fff]/);
    // After 409, stale confirmation clears and primary submit button is usable again
    expect(within(popover).queryByTestId('report-file-radar-confirm')).not.toBeInTheDocument();
    expect(submitBtn).toBeEnabled();
  });

  it('drops tickers that moved onto the watchlist before submit, updates their rows, and only submits net-new tickers', async () => {
    // Open preview: NVDA and AAPL both appear net-new
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        target_tickers: ['NVDA', 'AAPL'],
        affected_tickers: [
          { ticker: 'NVDA', old_tier: null, new_tier: 'radar' },
          { ticker: 'AAPL', old_tier: null, new_tier: 'radar' },
        ],
      }),
    );
    // Submit preview: user added NVDA to Core in another tab -> backend flags requires_confirmation
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        action: 'watchlist_set_tier',
        requires_confirmation: true,
        snapshot_id: 'snap-stale-with-core',
        target_tickers: ['NVDA', 'AAPL'],
        affected_tickers: [
          { ticker: 'NVDA', old_tier: 'core', new_tier: 'radar' },
          { ticker: 'AAPL', old_tier: null, new_tier: 'radar' },
        ],
      }),
    );
    // Re-preview with ONLY net-new AAPL
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        requires_confirmation: false,
        snapshot_id: null,
        target_tickers: ['AAPL'],
        affected_tickers: [{ ticker: 'AAPL', old_tier: null, new_tier: 'radar' }],
      }),
    );
    mutateMock.mockResolvedValueOnce(
      makeMutateResponse({
        added_tickers: ['AAPL'],
      }),
    );

    renderWithProviders(<ReportFileRadarEntry content="Nvidia (NVDA) and Apple (AAPL)." />);
    fireEvent.click(screen.getByRole('button', { name: '加入 Radar（2）' }));

    const popover = await screen.findByTestId('report-file-radar-popover');
    await waitFor(() =>
      expect(within(popover).getByTestId('report-file-radar-list')).toBeInTheDocument(),
    );

    fireEvent.click(within(popover).getByRole('button', { name: '加入 Radar（2）' }));

    await waitFor(() => expect(mutateMock).toHaveBeenCalledTimes(1));
    // Re-preview and mutate ONLY include AAPL — never NVDA or the stale snapshot
    expect(previewMock).toHaveBeenLastCalledWith({
      action: 'add',
      tickers: ['AAPL'],
      tier: 'radar',
    });
    expect(mutateMock).toHaveBeenCalledWith({
      action: 'add',
      tickers: ['AAPL'],
      tier: 'radar',
    });

    // NVDA row updated to In Core (disabled & unchecked), AAPL updated to In Radar
    expect(within(popover).getByText('已在核心档')).toBeInTheDocument();
    expect(within(popover).getByRole('checkbox', { name: /NVDA/ })).toBeDisabled();
    expect(within(popover).getByRole('checkbox', { name: /NVDA/ })).not.toBeChecked();
    expect(within(popover).getByText('已在 Radar')).toBeInTheDocument();
    expect(await within(popover).findByTestId('report-file-radar-result')).toHaveTextContent(
      '已加入本人雷达档：AAPL；已在观察名单中已跳过：NVDA',
    );
  });

  it('skips write and shows outcome when submit preview reveals all checked tickers are already in the watchlist', async () => {
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        target_tickers: ['NVDA'],
        affected_tickers: [{ ticker: 'NVDA', old_tier: null, new_tier: 'radar' }],
      }),
    );
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        action: 'watchlist_set_tier',
        requires_confirmation: true,
        snapshot_id: 'snap-core-only',
        target_tickers: ['NVDA'],
        affected_tickers: [{ ticker: 'NVDA', old_tier: 'core', new_tier: 'radar' }],
      }),
    );

    renderWithProviders(<ReportFileRadarEntry content="Nvidia (NVDA)." />);
    fireEvent.click(screen.getByRole('button', { name: '加入 Radar（1）' }));

    const popover = await screen.findByTestId('report-file-radar-popover');
    await waitFor(() =>
      expect(within(popover).getByRole('checkbox', { name: /NVDA/ })).toBeChecked(),
    );

    fireEvent.click(within(popover).getByRole('button', { name: '加入 Radar（1）' }));

    const result = await within(popover).findByTestId('report-file-radar-result');
    expect(result).toHaveTextContent('已在观察名单中，已跳过：NVDA');
    expect(mutateMock).not.toHaveBeenCalled();
    expect(within(popover).queryByTestId('report-file-radar-confirm')).not.toBeInTheDocument();
    expect(within(popover).getByText('已在核心档')).toBeInTheDocument();
    expect(within(popover).getByRole('checkbox', { name: /NVDA/ })).toBeDisabled();
    expect(within(popover).getByRole('checkbox', { name: /NVDA/ })).not.toBeChecked();
  });

  it('preserves preview not_found across re-preview confirmation after skipping an existing ticker', async () => {
    const eightTickers = ['NVDA', 'GHOST', 'AAPL', 'PLTR', 'NET', 'DDOG', 'SNOW', 'AMD'];
    const sixNetNew = ['AAPL', 'PLTR', 'NET', 'DDOG', 'SNOW', 'AMD'];
    const eightReport =
      '# Notes\n\n(NVDA) (GHOST) (AAPL) (PLTR) (NET) (DDOG) (SNOW) (AMD)\n';

    // Open preview: all 8 appear addable
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        target_tickers: eightTickers,
        affected_tickers: eightTickers.map((ticker) => ({
          ticker,
          old_tier: null,
          new_tier: 'radar',
        })),
      }),
    );
    // Submit preview 1: NVDA moved to Core, GHOST is not_found, 6 remain net-new
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        action: 'watchlist_set_tier',
        requires_confirmation: true,
        snapshot_id: 'snap-mixed-stale',
        target_tickers: ['NVDA', ...sixNetNew],
        not_found: ['GHOST'],
        affected_tickers: [
          { ticker: 'NVDA', old_tier: 'core', new_tier: 'radar' },
          ...sixNetNew.map((ticker) => ({
            ticker,
            old_tier: null,
            new_tier: 'radar' as const,
          })),
        ],
      }),
    );
    // Re-preview 2 with ONLY the 6 net-new tickers -> requires_confirmation with new snapshot
    previewMock.mockResolvedValueOnce(
      makePreviewResponse({
        action: 'watchlist_batch_add',
        requires_confirmation: true,
        snapshot_id: 'snap-net-new-6',
        target_tickers: sixNetNew,
        not_found: [],
        affected_tickers: sixNetNew.map((ticker) => ({
          ticker,
          old_tier: null,
          new_tier: 'radar' as const,
        })),
      }),
    );
    // Confirm mutate returns only the 6 added tickers (snapshot only had the 6)
    mutateMock.mockResolvedValueOnce(
      makeMutateResponse({
        added_tickers: sixNetNew,
        not_found: [],
      }),
    );

    renderWithProviders(<ReportFileRadarEntry content={eightReport} />);
    fireEvent.click(screen.getByRole('button', { name: '加入 Radar（8）' }));

    const popover = await screen.findByTestId('report-file-radar-popover');
    await waitFor(() =>
      expect(within(popover).getByTestId('report-file-radar-list')).toBeInTheDocument(),
    );

    fireEvent.click(within(popover).getByRole('button', { name: '加入 Radar（8）' }));

    const confirmBox = await within(popover).findByTestId('report-file-radar-confirm');
    expect(confirmBox).toHaveTextContent('确认将 6 只标的加入本人 Radar？');
    expect(within(popover).getByText('已在核心档')).toBeInTheDocument();

    fireEvent.click(within(confirmBox).getByRole('button', { name: '确认加入雷达' }));

    await waitFor(() => expect(mutateMock).toHaveBeenCalledTimes(1));
    expect(mutateMock).toHaveBeenCalledWith({
      action: 'add',
      snapshot_id: 'snap-net-new-6',
    });

    const result = await within(popover).findByTestId('report-file-radar-result');
    expect(result).toHaveTextContent(
      '已加入本人雷达档：AAPL, PLTR, NET, DDOG, SNOW, AMD；未找到：GHOST；已在观察名单中已跳过：NVDA',
    );
  });
});
