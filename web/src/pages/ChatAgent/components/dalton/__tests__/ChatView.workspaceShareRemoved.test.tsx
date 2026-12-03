import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import '@testing-library/jest-dom';
import { screen } from '@testing-library/react';
import { createTestQueryClient, renderWithProviders } from '@/test/utils';
import { queryKeys } from '@/lib/queryKeys';

const h = vi.hoisted(() => ({
  isMobile: false,
}));

vi.mock('@/hooks/useIsMobile', () => ({
  useIsMobile: () => h.isMobile,
}));
vi.mock('@/lib/framer', async () => (await import('../../__tests__/chatViewHarness')).framerMock());
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'en-US', resolvedLanguage: 'en-US' } }),
}));
vi.mock('@/lib/supabase', () => ({ supabase: null }));
vi.mock('@/hooks/useUser', () => ({ useUser: () => ({ user: { user_id: 'u-own' } }) }));
vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ theme: 'light', setTheme: () => {} }),
}));
vi.mock('../../Markdown', async () => (await import('../../__tests__/chatViewHarness')).markdownMock());
vi.mock('../../../../../components/ui/chat-input', async () => (await import('../../__tests__/chatViewHarness')).chatInputMock());
vi.mock('../../../hooks/useChatMessages', async (importOriginal) =>
  (await import('../../__tests__/chatViewHarness')).chatMessagesMock(await importOriginal()));
vi.mock('../../../hooks/useWorkspaceFiles', async () => (await import('../../__tests__/chatViewHarness')).workspaceFilesMock());
vi.mock('../../../hooks/useNavigationData', async (importOriginal) =>
  (await import('../../__tests__/chatViewHarness')).navigationDataMock(await importOriginal()));
vi.mock('../../../utils/api', async (importOriginal) => (await import('../../__tests__/chatViewHarness')).apiMock(await importOriginal()));

import { THREAD_ID, WORKSPACE_ID, resetChatState } from '../../__tests__/chatViewHarness';
import ChatView from '../../ChatView';

beforeAll(() => {
  if (!Element.prototype.scrollTo) {
    Element.prototype.scrollTo = (() => {}) as typeof Element.prototype.scrollTo;
  }
  if (!Element.prototype.scrollIntoView) {
    Element.prototype.scrollIntoView = (() => {}) as typeof Element.prototype.scrollIntoView;
  }
});

beforeEach(() => {
  resetChatState();
  h.isMobile = false;
});

function renderRealChatView() {
  const queryClient = createTestQueryClient();
  queryClient.setQueryData(queryKeys.dalton.capabilities(), {
    profile: 'everflow',
    capabilities: ['colleague_sharing', 'conversation_archive'],
    ticker_logos: false,
  });
  return renderWithProviders(
    <ChatView
      workspaceId={WORKSPACE_ID}
      threadId={THREAD_ID}
      onBack={vi.fn()}
      workspaceName="Harness WS"
    />,
    { queryClient },
  );
}

describe('ChatView top bar — workspace sharing entry removed', () => {
  it('does not render WorkspaceSharingModal on desktop while keeping thread share entry', () => {
    h.isMobile = false;
    renderRealChatView();

    expect(screen.queryByTestId('workspace-sharing-control')).toBeNull();
    expect(screen.queryByTestId('workspace-sharing-button')).toBeNull();
    expect(screen.getByRole('button', { name: 'share.shareConversation' })).toBeInTheDocument();
  });

  it('does not render WorkspaceSharingModal on mobile while keeping thread share entry', () => {
    h.isMobile = true;
    renderRealChatView();

    expect(screen.queryByTestId('workspace-sharing-control')).toBeNull();
    expect(screen.queryByTestId('workspace-sharing-button')).toBeNull();
    expect(screen.getByRole('button', { name: 'share.shareConversation' })).toBeInTheDocument();
  });
});
