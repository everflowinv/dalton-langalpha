import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen } from '@testing-library/react';
import { renderWithProviders } from '@/test/utils';
import type { FeatureState } from '@/types/api';

const h = vi.hoisted(() => ({
  features: [] as FeatureState[],
  mutateAsync: vi.fn(async (_args: { key: string; enabled: boolean | null }) => [] as FeatureState[]),
}));

vi.mock('@/hooks/useFeatures', () => ({
  useFeatures: () => ({ data: h.features, isLoading: false }),
  useSetFeatureOverride: () => ({ mutateAsync: h.mutateAsync }),
}));

vi.mock('@/hooks/useAppearance', () => ({
  useAppearance: () => ({
    cardStyle: 'balanced' as const,
    theme: 'dark' as const,
    pickStyle: vi.fn(async () => undefined),
    pickTheme: vi.fn(async () => undefined),
  }),
}));

vi.mock('../usePreferenceWrite', () => ({
  useSaveFailureToast: () => (p: Promise<unknown>) => p,
}));

import { AppearancePanel } from '../AppearancePanel';

const pageTabsFeature = (overrides: Partial<FeatureState> = {}): FeatureState => ({
  key: 'page_tabs',
  label: 'Page tabs',
  description: '',
  enabled: true,
  gate: 'opt_out',
  min_tier: null,
  user_override: null,
  set_by_organization: false,
  ...overrides,
});

describe('AppearancePanel page_tabs toggle', () => {
  beforeEach(() => {
    h.mutateAsync.mockReset();
    h.mutateAsync.mockResolvedValue([]);
    h.features = [pageTabsFeature({ enabled: true })];
  });

  it('shows the Top page tabs switch in General > Display and toggles page_tabs via feature override API', () => {
    renderWithProviders(<AppearancePanel />);
    const toggle = screen.getByRole('switch', { name: /top page tabs|顶部页面标签/i });
    expect(toggle).toHaveAttribute('aria-checked', 'true');

    fireEvent.click(toggle);
    expect(h.mutateAsync).toHaveBeenCalledWith({ key: 'page_tabs', enabled: false });
  });

  it('hides the switch when page_tabs is locked by the organization', () => {
    h.features = [pageTabsFeature({ set_by_organization: true })];
    renderWithProviders(<AppearancePanel />);
    expect(screen.queryByRole('switch', { name: /top page tabs|顶部页面标签/i })).toBeNull();
  });
});
