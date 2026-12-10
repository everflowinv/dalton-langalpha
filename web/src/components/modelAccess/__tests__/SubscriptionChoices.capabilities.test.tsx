import { afterEach, describe, expect, it, vi } from 'vitest';
import { screen } from '@testing-library/react';
import { renderWithProviders } from '@/test/utils';

const oauthStatusSpy = vi.fn();

vi.mock('@/hooks/useConfiguredProviders', () => ({
  useOAuthStatus: (provider: string, options?: { enabled?: boolean }) => {
    oauthStatusSpy(provider, options);
    return {
      data: options?.enabled === false
        ? undefined
        : { connected: false, state: 'disconnected', can_sign_in: true },
      isError: false,
    };
  },
}));

const capability = vi.hoisted(() => ({ state: 'on' as 'on' | 'off' | 'unknown' }));

vi.mock('@/hooks/useCapabilities', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useCapabilities')>();
  return {
    ...actual,
    useCapabilities: () => ({ capabilityState: () => capability.state }),
  };
});

afterEach(() => {
  oauthStatusSpy.mockReset();
  capability.state = 'on';
});

async function renderChoices() {
  const { SubscriptionChoices } = await import('../SubscriptionChoices');
  renderWithProviders(
    <SubscriptionChoices
      planGroups={[]}
      configured={new Set()}
      onPickSignIn={vi.fn()}
      onPickPlan={vi.fn()}
    />,
  );
}

describe('SubscriptionChoices capability gating', () => {
  it('lists subscription sign-ins when native_oauth_sync is on, whatever the profile', async () => {
    capability.state = 'on';
    await renderChoices();
    expect(screen.getByText('ChatGPT')).toBeInTheDocument();
    expect(screen.getByText('Claude')).toBeInTheDocument();
    expect(oauthStatusSpy).toHaveBeenCalledWith('claude-oauth', { enabled: true });
  });

  it('hides all subscription OAuth sign-ins when native_oauth_sync is off', async () => {
    capability.state = 'off';
    await renderChoices();
    expect(screen.queryByText('ChatGPT')).toBeNull();
    expect(screen.queryByText('Claude')).toBeNull();
    expect(screen.queryByText('Google Antigravity')).toBeNull();
    expect(screen.queryByText('Muse Code')).toBeNull();
    expect(screen.queryByText('Grok (SuperGrok)')).toBeNull();
    expect(oauthStatusSpy).toHaveBeenCalledWith('claude-oauth', { enabled: false });
  });

  it('lists no sign-in and queries nothing while capabilities are unknown', async () => {
    capability.state = 'unknown';
    await renderChoices();
    expect(screen.queryByText('ChatGPT')).toBeNull();
    expect(oauthStatusSpy).toHaveBeenCalledWith('claude-oauth', { enabled: false });
  });
});
