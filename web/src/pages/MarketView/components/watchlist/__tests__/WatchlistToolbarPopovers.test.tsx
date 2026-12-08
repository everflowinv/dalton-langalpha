import { describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {
  DEFAULT_WATCHLIST_COLUMNS,
  type WatchlistCustomColumn,
  type WatchlistViewPreset,
} from '@/lib/dalton/watchlist';
import { WatchlistViewPresetsMenu } from '../WatchlistViewPresetsMenu';
import { WatchlistColumnPicker } from '../WatchlistColumnPicker';

const SAMPLE_VIEWS: WatchlistViewPreset[] = [
  {
    view_id: 'view-val',
    name: 'Valuation',
    is_default: false,
    columns: ['tier', 'price', 'pe_fy1'],
    view_state: { tier_filter: 'core', sort_field: 'pe_fy1', sort_dir: 'asc' },
  },
  {
    view_id: 'view-mom',
    name: 'Momentum',
    is_default: false,
    columns: ['tier', 'price', 'rsi_14d'],
    view_state: { tier_filter: 'all', sort_field: 'rsi_14d', sort_dir: 'desc' },
  },
];

const SAMPLE_CUSTOM_COL: WatchlistCustomColumn = {
  column_id: 'col-1',
  slug: 'beta_252d',
  label: 'Beta 252D',
  format_type: 'number',
  decimals: 2,
};

describe('WatchlistViewPresetsMenu popover', () => {
  it('portals outside an overflow-hidden parent, closes on outside click, and preserves select/update/create/delete actions', async () => {
    const user = userEvent.setup();
    const onSelectView = vi.fn();
    const onCreateView = vi.fn().mockResolvedValue(true);
    const onUpdateActiveView = vi.fn().mockResolvedValue(undefined);
    const onDeleteView = vi.fn().mockResolvedValue(undefined);

    render(
      <div>
        <div data-testid="clipped-panel" style={{ overflow: 'hidden' }}>
          <WatchlistViewPresetsMenu
            views={SAMPLE_VIEWS}
            activeViewId="view-val"
            onSelectView={onSelectView}
            onCreateView={onCreateView}
            onUpdateActiveView={onUpdateActiveView}
            onDeleteView={onDeleteView}
          />
        </div>
        <button type="button" data-testid="outside-target">
          Outside
        </button>
      </div>,
    );

    const clippedPanel = screen.getByTestId('clipped-panel');
    const trigger = screen.getByTestId('watchlist-presets-button');
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByRole('dialog')).toBeNull();

    // Opens in a portal outside the overflow-hidden container
    await user.click(trigger);
    const dialog = await screen.findByRole('dialog');
    expect(trigger.getAttribute('aria-expanded')).toBe('true');
    expect(dialog.getAttribute('data-slot')).toBe('popover');
    expect(dialog.className).toContain('max-w-[calc(100vw-16px)]');
    expect(clippedPanel.contains(dialog)).toBe(false);
    expect(within(dialog).getByTestId('watchlist-preset-item-view-val')).toBeTruthy();
    expect(within(dialog).getByTestId('watchlist-preset-item-view-mom')).toBeTruthy();

    // Update current active preset
    await user.click(within(dialog).getByRole('button', { name: /更新当前|Update/i }));
    expect(onUpdateActiveView).toHaveBeenCalledTimes(1);

    // Save new preset
    const nameInput = within(dialog).getByTestId('watchlist-preset-name-input') as HTMLInputElement;
    await user.type(nameInput, '  Earnings Watch  ');
    await user.click(within(dialog).getByTestId('watchlist-preset-save-btn'));
    await waitFor(() => {
      expect(onCreateView).toHaveBeenCalledWith('Earnings Watch');
    });
    expect(nameInput.value).toBe('');

    // Delete a preset without triggering selection
    await user.click(within(dialog).getByRole('button', { name: /删除预设 Momentum|Delete preset Momentum/i }));
    expect(onDeleteView).toHaveBeenCalledWith(SAMPLE_VIEWS[1]);
    expect(onSelectView).not.toHaveBeenCalled();

    // Click outside closes the popover
    await user.click(screen.getByTestId('outside-target'));
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull();
    });
    expect(trigger.getAttribute('aria-expanded')).toBe('false');

    // Re-open and select a preset -> calls onSelectView and closes
    await user.click(trigger);
    const reopened = await screen.findByRole('dialog');
    await user.click(within(reopened).getByTestId('watchlist-preset-item-view-mom'));
    expect(onSelectView).toHaveBeenCalledWith(SAMPLE_VIEWS[1]);
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull();
    });
  });
});

describe('WatchlistColumnPicker popover', () => {
  it('portals outside an overflow-hidden parent, closes on outside click, and preserves column toggle/reset/delete actions', async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const onDeleteCustomColumn = vi.fn();

    render(
      <div>
        <div data-testid="clipped-panel" style={{ overflow: 'hidden' }}>
          <WatchlistColumnPicker
            visibleColumns={['tier', 'price', 'custom:beta_252d']}
            onChange={onChange}
            customColumns={[SAMPLE_CUSTOM_COL]}
            onDeleteCustomColumn={onDeleteCustomColumn}
          />
        </div>
        <button type="button" data-testid="outside-target">
          Outside
        </button>
      </div>,
    );

    const clippedPanel = screen.getByTestId('clipped-panel');
    const trigger = screen.getByRole('button', { name: /列配置|Columns/i });
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByRole('dialog')).toBeNull();

    // Opens in a portal outside the overflow-hidden container
    await user.click(trigger);
    const dialog = await screen.findByRole('dialog');
    expect(trigger.getAttribute('aria-expanded')).toBe('true');
    expect(dialog.getAttribute('data-slot')).toBe('popover');
    expect(dialog.className).toContain('max-w-[calc(100vw-16px)]');
    expect(clippedPanel.contains(dialog)).toBe(false);
    expect(within(dialog).getByText('Beta 252D')).toBeTruthy();

    // Toggle a built-in column checkbox
    const checkboxes = within(dialog).getAllByRole('checkbox') as HTMLInputElement[];
    const firstUnchecked = checkboxes.find((cb) => !cb.checked);
    expect(firstUnchecked).toBeTruthy();
    await user.click(firstUnchecked!);
    expect(onChange).toHaveBeenCalledTimes(1);
    expect(onChange.mock.calls[0][0].length).toBe(4);

    // Reset columns
    await user.click(within(dialog).getByRole('button', { name: /恢复默认|Reset/i }));
    expect(onChange).toHaveBeenLastCalledWith([...DEFAULT_WATCHLIST_COLUMNS]);

    // Delete custom column
    await user.click(within(dialog).getByRole('button', { name: /Beta 252D/i }));
    expect(onDeleteCustomColumn).toHaveBeenCalledWith(SAMPLE_CUSTOM_COL);

    // Click outside closes the popover
    await user.click(screen.getByTestId('outside-target'));
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull();
    });
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
  });
});
