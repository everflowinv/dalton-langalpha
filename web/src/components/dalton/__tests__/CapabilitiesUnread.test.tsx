import { afterEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen } from '@testing-library/react';
import { renderWithProviders } from '@/test/utils';
import { CapabilitiesUnread } from '../CapabilitiesUnread';

const h = vi.hoisted(() => ({
  status: 'failed' as 'ready' | 'loading' | 'cached' | 'failed' | 'upstream',
  retry: vi.fn(),
}));

vi.mock('@/hooks/useCapabilities', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/hooks/useCapabilities')>()),
  useCapabilities: () => ({ status: h.status, retry: h.retry }),
}));

afterEach(() => {
  h.status = 'failed';
  h.retry.mockReset();
});

describe('CapabilitiesUnread', () => {
  it('says the deployment settings could not be read and retries on click', () => {
    renderWithProviders(<CapabilitiesUnread ns="settings" />);
    expect(screen.getByTestId('capabilities-unread')).toHaveTextContent(
      /Couldn't read this deployment's settings|无法读取部署设置/,
    );
    fireEvent.click(screen.getByRole('button', { name: /Retry|重试/ }));
    expect(h.retry).toHaveBeenCalledTimes(1);
  });

  it.each(['ready', 'loading', 'cached', 'upstream'] as const)('renders nothing while capabilities are %s', (status) => {
    h.status = status;
    renderWithProviders(<CapabilitiesUnread ns="monitors" />);
    expect(screen.queryByTestId('capabilities-unread')).toBeNull();
  });
});
