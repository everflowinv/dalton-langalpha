import { afterEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import i18n from '@/i18n';
import type {
  ResearchSourceAccessItem,
  ResearchSourceAccessResponse,
  fetchResearchSourceAccess,
  updateResearchSourceAccess,
} from '@/lib/dalton/deploymentCredentials';

const mocks = vi.hoisted(() => ({
  tier: 'admin' as 'admin' | 'internal' | 'external' | null,
  status: 'ready' as 'ready' | 'loading',
  fetchMock: vi.fn<typeof fetchResearchSourceAccess>(),
  updateMock: vi.fn<typeof updateResearchSourceAccess>(),
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => ({
    tier: mocks.tier,
    status: mocks.status,
    authMode: 'local' as const,
    isPlatform: false,
    isKnown: mocks.tier !== null,
    isConfirming: false,
    isMultiUserAuth: true,
    isSingleUserOss: false,
    isAdmin: mocks.tier === 'admin',
    isInternal: mocks.tier === 'admin' || mocks.tier === 'internal',
    isExternal: mocks.tier === 'external',
  }),
}));

vi.mock('@/lib/dalton/deploymentCredentials', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/dalton/deploymentCredentials')>();
  return {
    ...actual,
    fetchResearchSourceAccess: (...args: Parameters<typeof actual.fetchResearchSourceAccess>) =>
      mocks.fetchMock(...args),
    updateResearchSourceAccess: (...args: Parameters<typeof actual.updateResearchSourceAccess>) =>
      mocks.updateMock(...args),
  };
});

import { DaltonDataSourceAccessPanel } from '../DaltonDataSourceAccessPanel';

const SAMPLE_SOURCES: ResearchSourceAccessItem[] = [
  {
    source_id: 'company-wiki',
    server_name: 'dalton_company_wiki',
    label_zh: '公司资料库',
    label_en: 'Company Wiki',
    description_zh: '团队沉淀的公司与行业研究笔记。',
    description_en: 'Team-curated company and sector research notes.',
    default_external_readable: false,
    external_readable: false,
    overridden: false,
    enabled: true,
    is_extra_plugin: false,
    prefixes: ['wiki'],
  },
  {
    source_id: 'alphaengine',
    server_name: 'dalton_alphaengine',
    label_zh: '卖方研报与业绩会（AlphaEngine）',
    label_en: 'Sell-Side Research (AlphaEngine)',
    description_zh: '卖方研究报告与业绩会转写。',
    description_en: 'Sell-side reports and earnings transcripts.',
    default_external_readable: true,
    external_readable: true,
    overridden: false,
    enabled: true,
    is_extra_plugin: false,
    prefixes: [],
  },
  {
    source_id: 'acme-notes',
    server_name: 'dalton_acme_notes',
    label_zh: 'Acme 内部纪要',
    label_en: 'acme-notes',
    description_zh: '第三方插件研究数据源',
    description_en: 'Third-party Acme notes connector.',
    default_external_readable: false,
    external_readable: false,
    overridden: false,
    enabled: true,
    is_extra_plugin: true,
    prefixes: ['acme'],
  },
];

function renderPanel() {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <DaltonDataSourceAccessPanel />
    </QueryClientProvider>,
  );
}

describe('DaltonDataSourceAccessPanel', () => {
  afterEach(async () => {
    vi.clearAllMocks();
    mocks.tier = 'admin';
    mocks.status = 'ready';
    await i18n.changeLanguage('zh-CN');
  });

  it('lists all loaded research sources including third-party plugin with default off and toggles override', async () => {
    await i18n.changeLanguage('zh-CN');
    const initial: ResearchSourceAccessResponse = {
      revision: 5,
      encryption_configured: true,
      sources: SAMPLE_SOURCES,
    };
    mocks.fetchMock.mockResolvedValue(initial);
    const updatedSources = SAMPLE_SOURCES.map((s) =>
      s.source_id === 'acme-notes' ? { ...s, external_readable: true, overridden: true } : s,
    );
    mocks.updateMock.mockResolvedValue({
      revision: 6,
      changed: ['acme-notes'],
      sources: updatedSources,
    });

    renderPanel();

    await waitFor(() => {
      expect(screen.getByTestId('data-source-row-company-wiki')).toBeInTheDocument();
    });
    expect(screen.getByTestId('data-source-row-alphaengine')).toBeInTheDocument();
    expect(screen.getByTestId('data-source-row-acme-notes')).toBeInTheDocument();
    expect(screen.getByTestId('data-source-plugin-badge-acme-notes')).toBeInTheDocument();

    const acmeToggle = screen.getByTestId('data-source-toggle-acme-notes');
    expect(acmeToggle).toHaveAttribute('aria-checked', 'false');
    expect(screen.getByTestId('data-source-toggle-alphaengine')).toHaveAttribute('aria-checked', 'true');

    fireEvent.click(acmeToggle);

    await waitFor(() => {
      expect(mocks.updateMock).toHaveBeenCalledWith({
        expected_revision: 5,
        overrides: { 'acme-notes': true },
      });
    });

    await waitFor(() => {
      expect(screen.getByTestId('data-source-toggle-acme-notes')).toHaveAttribute('aria-checked', 'true');
      expect(screen.getByTestId('data-source-reset-acme-notes')).toBeInTheDocument();
      expect(screen.getByTestId('data-source-access-feedback')).toBeInTheDocument();
    });
  });

  it('blocks non-admin members from fetching or modifying data source access settings', async () => {
    for (const tier of ['internal', 'external'] as const) {
      mocks.tier = tier;
      const { unmount } = renderPanel();
      expect(screen.getByTestId('data-source-access-admin-only')).toBeInTheDocument();
      expect(mocks.fetchMock).not.toHaveBeenCalled();
      expect(mocks.updateMock).not.toHaveBeenCalled();
      unmount();
    }
  });
});
