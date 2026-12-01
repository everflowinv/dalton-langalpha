import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { createTestQueryClient } from '@/test/utils';
import type { CoverageUnitEntry, SectorMember } from '@/lib/dalton/coverage';
import { queryKeys } from '@/lib/queryKeys';
import { getNavPrefs, reloadNavPrefs, resetNavPrefs } from '../../../utils/navPrefs';
import { CoverageTreeSection } from '../CoverageTreeSection';
import {
  buildUnitsResponse,
  COMPANY_WS,
  DELEG_SECTOR_UNIT_ID,
  INERT_SECTOR_UNIT_ID,
  renderWithRouterProbe,
  SECTOR_UNIT_ID,
  SECTOR_WS,
  STANDALONE_BOUND_UNIT_ID,
  STANDALONE_BOUND_WS,
  STANDALONE_UNIT_ID,
} from './coverageFixtures';

// 用例都走缓存种子（setQueryData）；无数据/刷新失败用例由它兜底拒绝，不触网。
vi.mock('@/api/client', () => ({
  api: {
    get: vi.fn(() => Promise.reject(new Error('no network in tests'))),
  },
}));

function seed(data: ReturnType<typeof buildUnitsResponse> | { enabled: false }) {
  const queryClient = createTestQueryClient();
  queryClient.setQueryData(queryKeys.dalton.coverageUnits(), data);
  return queryClient;
}

beforeEach(() => {
  localStorage.clear();
  resetNavPrefs();
});

describe('CoverageTreeSection', () => {
  it('renders nothing when the sector layer flag is off', () => {
    const queryClient = seed({ enabled: false });
    renderWithRouterProbe(
      <CoverageTreeSection currentWorkspaceId={null} />,
      queryClient,
    );
    expect(screen.queryByTestId('coverage-tree-section')).toBeNull();
  });

  it('renders nothing when the listing has no units', () => {
    const queryClient = seed(buildUnitsResponse({ units: [], unclassified: [] }));
    renderWithRouterProbe(
      <CoverageTreeSection currentWorkspaceId={null} />,
      queryClient,
    );
    expect(screen.queryByTestId('coverage-tree-section')).toBeNull();
  });

  it('renders nothing while the query has no data', () => {
    const queryClient = createTestQueryClient(); // nothing seeded → query idle
    renderWithRouterProbe(
      <CoverageTreeSection currentWorkspaceId={null} />,
      queryClient,
    );
    expect(screen.queryByTestId('coverage-tree-section')).toBeNull();
  });

  it('drops the whole section when a refresh fails after a success', async () => {
    const queryClient = seed(buildUnitsResponse());
    renderWithRouterProbe(
      <CoverageTreeSection currentWorkspaceId={null} />,
      queryClient,
    );
    expect(screen.getByTestId('coverage-tree-section')).toBeInTheDocument();

    // 刷新失败（api mock 拒绝）→ isError → 不显示旧数据
    await act(async () => {
      await queryClient.refetchQueries({ queryKey: queryKeys.dalton.coverageUnits() });
    });
    await waitFor(() => {
      expect(screen.queryByTestId('coverage-tree-section')).toBeNull();
    });
  });

  it('lists only readable units: a delegatable-only colleague sector never appears', () => {
    const queryClient = seed(buildUnitsResponse());
    renderWithRouterProbe(
      <CoverageTreeSection currentWorkspaceId={null} />,
      queryClient,
    );

    expect(screen.getByTestId(`coverage-tree-sector-${SECTOR_UNIT_ID}`)).toBeInTheDocument();
    expect(screen.queryByTestId(`coverage-tree-sector-${DELEG_SECTOR_UNIT_ID}`)).toBeNull();
    expect(screen.queryByText('Colleague Energy')).toBeNull();
  });

  it('expands a sector into its member companies', () => {
    const queryClient = seed(buildUnitsResponse());
    renderWithRouterProbe(
      <CoverageTreeSection currentWorkspaceId={null} />,
      queryClient,
    );

    // 行业行在列，成员默认收起（当前不在该行业里 → 不自动展开）
    expect(screen.queryByText('Example Corp')).toBeNull();

    const toggle = screen.getByTestId(`coverage-tree-sector-toggle-${SECTOR_UNIT_ID}`);
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    fireEvent.click(toggle);

    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByText('Example Corp')).toBeInTheDocument();
    expect(screen.getByText('Uncovered Packaging Co')).toBeInTheDocument();
    expect(screen.getByText('EXAMPLE')).toBeInTheDocument();
  });

  it('greys members without a workspace and separates "not yet" from "no access"', () => {
    const queryClient = seed(buildUnitsResponse());
    const { currentUrl } = renderWithRouterProbe(
      <CoverageTreeSection currentWorkspaceId={null} />,
      queryClient,
    );

    fireEvent.click(screen.getByTestId(`coverage-tree-sector-toggle-${SECTOR_UNIT_ID}`));

    // 有工作区的成员：行点击进入该工作区（nav-panel-row 的 pointer 行）
    fireEvent.click(screen.getByTestId('coverage-tree-member-M1'));
    expect(currentUrl()).toBe(`/chat/${COMPANY_WS}`);

    // 从未建工作区（workspace_created false）→ tooltip"未建工作区"，
    // 行尾不再有文字标注
    const uncovered = screen.getByTestId('coverage-tree-member-M2');
    expect(uncovered).toHaveAttribute('title', 'No workspace');
    expect(uncovered).toHaveClass('coverage-row-inert');
    expect(uncovered).not.toHaveAttribute('role', 'button');
    expect(uncovered.textContent).not.toContain('No workspace');
    fireEvent.click(uncovered);
    expect(currentUrl()).toBe(`/chat/${COMPANY_WS}`);

    // 已建工作区但查看者不可读（workspace_created true、workspace_id 被
    // 后端过滤）→ tooltip"无法访问"
    const hidden = screen.getByTestId('coverage-tree-member-M3');
    expect(hidden).toHaveAttribute('title', 'No access');
    expect(hidden).toHaveClass('coverage-row-inert');
    expect(hidden).not.toHaveAttribute('role', 'button');
  });

  it('renders a sector with neither workspace nor members as an inert row', () => {
    const queryClient = seed(buildUnitsResponse());
    renderWithRouterProbe(
      <CoverageTreeSection currentWorkspaceId={null} />,
      queryClient,
    );

    const inert = screen.getByTestId(`coverage-tree-sector-${INERT_SECTOR_UNIT_ID}`);
    expect(inert).toHaveAttribute('title', 'No workspace');
    // 不复用 nav-panel-row：无 hover 底色、无 pointer
    // workspace-row metrics kept, interaction removed
    expect(inert).toHaveClass('nav-panel-row', 'coverage-row-inert');
    expect(inert).not.toHaveAttribute('role', 'button');
    expect(inert.querySelector('span')?.style.color).toBe('var(--color-text-quaternary)');
    expect(inert.textContent).toContain('0');
  });

  it('enters a sector workspace by row click and a bound standalone company row', () => {
    const queryClient = seed(buildUnitsResponse());
    const { currentUrl } = renderWithRouterProbe(
      <CoverageTreeSection currentWorkspaceId={null} />,
      queryClient,
    );

    // 行业绑定了可读工作区：点行进入（点箭头只展开，不导航）
    fireEvent.click(screen.getByTestId(`coverage-tree-sector-${SECTOR_UNIT_ID}`));
    expect(currentUrl()).toBe(`/chat/${SECTOR_WS}`);

    // 已绑定工作区的独立公司行可进入；未绑定的置灰
    fireEvent.click(screen.getByTestId(`coverage-tree-standalone-${STANDALONE_BOUND_UNIT_ID}`));
    // keyboard parity with the workspace rows' handle: focusable button, Enter activates
    const boundRow = screen.getByTestId(`coverage-tree-standalone-${STANDALONE_BOUND_UNIT_ID}`);
    expect(boundRow).toHaveAttribute('role', 'button');
    expect(boundRow).toHaveAttribute('tabIndex', '0');
    fireEvent.keyDown(boundRow, { key: 'Enter' });
    expect(currentUrl()).toBe(`/chat/${STANDALONE_BOUND_WS}`);
    // Enter on the sector's own collapse chevron is the chevron's: the row must
    // not claim it and navigate into the sector workspace.
    const chevron = screen.getByTestId(`coverage-tree-sector-toggle-${SECTOR_UNIT_ID}`);
    fireEvent.keyDown(chevron, { key: 'Enter' });
    expect(currentUrl()).toBe(`/chat/${STANDALONE_BOUND_WS}`);

    const unbound = screen.getByTestId(`coverage-tree-standalone-${STANDALONE_UNIT_ID}`);
    expect(unbound).toHaveAttribute('title', 'No workspace');
    expect(unbound).toHaveClass('coverage-row-inert');
    expect(unbound).not.toHaveAttribute('role', 'button');
  });

  it('auto-expands the sector holding the current workspace and highlights the row', () => {
    const queryClient = seed(buildUnitsResponse());
    renderWithRouterProbe(
      <CoverageTreeSection currentWorkspaceId={COMPANY_WS} />,
      queryClient,
    );

    // 不点任何东西：当前工作区所在的行业已自动展开，成员行标记 data-active，
    // 当前项与工作区行同款（无底色块，只有 data-active 标记）
    const member = screen.getByTestId('coverage-tree-member-M1');
    expect(member).toHaveAttribute('data-active', 'true');
    expect(member.className).not.toContain('bg-foreground/10');
    expect(screen.getByTestId(`coverage-tree-sector-${SECTOR_UNIT_ID}`)).not.toHaveAttribute('data-active');
  });

  it('persists the collapsed state across mounts', () => {
    const queryClient = seed(buildUnitsResponse());
    const first = renderWithRouterProbe(
      <CoverageTreeSection currentWorkspaceId={null} />,
      queryClient,
    );

    const toggle = screen.getByTestId('coverage-tree-toggle');
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(localStorage.getItem('sidebar.coverageTree.collapsed')).toBe('true');
    first.unmount();

    // 重新挂载读到持久化的折叠状态
    renderWithRouterProbe(<CoverageTreeSection currentWorkspaceId={null} />, queryClient);
    expect(screen.getByTestId('coverage-tree-toggle')).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByTestId('coverage-tree-body')).toBeNull();
  });

  it('links the unclassified row to the settings coverage card, unclassified tab', () => {
    const queryClient = seed(buildUnitsResponse());
    const { currentUrl } = renderWithRouterProbe(
      <CoverageTreeSection currentWorkspaceId={null} />,
      queryClient,
    );

    const row = screen.getByTestId('coverage-tree-unclassified');
    expect(row.textContent).toContain('1');
    fireEvent.click(row);
    expect(currentUrl()).toBe('/settings?tab=coverage#dalton-coverage-unclassified');
  });

  it('sorts coverage sectors and sibling members by name and by recent activity', () => {
    const sectors: CoverageUnitEntry[] = [
      {
        unit_id: 'sec-gamma',
        kind: 'sector',
        slug: 'gamma',
        display_name: 'Gamma Sector',
        owner_user_id: 'u1',
        workspace_id: 'ws-sec-gamma',
        readable: true,
        delegatable: true,
        auto_tracked: false,
        members: [],
      },
      {
        unit_id: 'sec-alpha',
        kind: 'sector',
        slug: 'alpha',
        display_name: 'Alpha Sector',
        owner_user_id: 'u1',
        workspace_id: 'ws-sec-alpha',
        readable: true,
        delegatable: true,
        auto_tracked: false,
        members: [
          {
            member_id: 'm-z',
            name: 'Zeta Corp',
            ticker: 'ZETA',
            company_unit_id: 'co-z',
            workspace_created: true,
            workspace_id: 'ws-m-z',
            scope: '',
            reason: '',
            valid_until: null,
          },
          {
            member_id: 'm-a',
            name: 'Acme Corp',
            ticker: 'ACME',
            company_unit_id: 'co-a',
            workspace_created: true,
            workspace_id: 'ws-m-a',
            scope: '',
            reason: '',
            valid_until: null,
          },
          {
            member_id: 'm-b',
            name: 'Beta Corp',
            ticker: 'BETA',
            company_unit_id: 'co-b',
            workspace_created: true,
            workspace_id: 'ws-m-b',
            scope: '',
            reason: '',
            valid_until: null,
          },
        ],
      },
      {
        unit_id: 'sec-beta',
        kind: 'sector',
        slug: 'beta',
        display_name: 'Beta Sector',
        owner_user_id: 'u1',
        workspace_id: 'ws-sec-beta',
        readable: true,
        delegatable: true,
        auto_tracked: false,
        members: [],
      },
    ];

    const queryClient = seed(buildUnitsResponse({ units: sectors, unclassified: [] }));
    queryClient.setQueryData(
      queryKeys.workspaces.list({ limit: 20, offset: 0, sortBy: 'custom', includeHome: true }),
      {
        workspaces: [
          { workspace_id: 'ws-sec-gamma', name: 'Gamma', is_home: false, last_activity_at: '2026-12-01T12:00:00Z' },
          { workspace_id: 'ws-sec-beta', name: 'Beta', is_home: false, last_activity_at: '2026-12-01T10:00:00Z' },
          { workspace_id: 'ws-sec-alpha', name: 'Alpha', is_home: false, last_activity_at: '2026-12-01T08:00:00Z' },
          { workspace_id: 'ws-m-b', name: 'Beta Corp', is_home: false, last_activity_at: '2026-12-01T11:00:00Z' },
          { workspace_id: 'ws-m-z', name: 'Zeta Corp', is_home: false, last_activity_at: '2026-12-01T09:00:00Z' },
          { workspace_id: 'ws-m-a', name: 'Acme Corp', is_home: false, last_activity_at: '2026-12-01T07:00:00Z' },
        ],
        total: 6,
      },
    );

    renderWithRouterProbe(<CoverageTreeSection currentWorkspaceId={null} />, queryClient);

    const sectorIdsInDom = () =>
      screen
        .getAllByTestId(/^coverage-tree-sector-sec-/)
        .map((el) => el.getAttribute('data-testid')?.replace('coverage-tree-sector-', ''));

    // Default order is by name
    expect(sectorIdsInDom()).toEqual(['sec-alpha', 'sec-beta', 'sec-gamma']);

    // Expand Alpha Sector: sibling members are also sorted by name
    fireEvent.click(screen.getByTestId('coverage-tree-sector-toggle-sec-alpha'));
    const memberIdsInDom = () =>
      within(screen.getByTestId('coverage-tree-members-sec-alpha'))
        .getAllByTestId(/^coverage-tree-member-/)
        .map((el) => el.getAttribute('data-testid')?.replace('coverage-tree-member-', ''));
    expect(memberIdsInDom()).toEqual(['m-a', 'm-b', 'm-z']);

    // Switch coverage order to Activity (no Custom option)
    fireEvent.click(screen.getByTestId('coverage-display-options-trigger'));
    const popover = screen.getByTestId('coverage-display-options-popover');
    expect(within(popover).queryByRole('button', { name: 'Custom' })).toBeNull();
    fireEvent.click(within(popover).getByRole('button', { name: 'Activity' }));

    // Gamma (12:00) > Alpha (member Beta Corp 11:00) > Beta (10:00)
    expect(sectorIdsInDom()).toEqual(['sec-gamma', 'sec-alpha', 'sec-beta']);
    // Members inside Alpha: Beta Corp (11:00) > Zeta Corp (09:00) > Acme Corp (07:00)
    expect(memberIdsInDom()).toEqual(['m-b', 'm-z', 'm-a']);

    // Switch back to Name
    fireEvent.click(within(popover).getByRole('button', { name: 'Name' }));
    expect(sectorIdsInDom()).toEqual(['sec-alpha', 'sec-beta', 'sec-gamma']);
    expect(memberIdsInDom()).toEqual(['m-a', 'm-b', 'm-z']);
  });

  it('limits top-level coverage sectors to 5 or 10 with Show more while keeping expanded members unlimited', () => {
    const members: SectorMember[] = Array.from({ length: 7 }, (_, i) => ({
      member_id: `m-${i + 1}`,
      name: `Member ${String(i + 1).padStart(2, '0')}`,
      ticker: `M${i + 1}`,
      company_unit_id: `co-m-${i + 1}`,
      workspace_created: true,
      workspace_id: `ws-m-${i + 1}`,
      scope: '',
      reason: '',
      valid_until: null,
    }));
    const sectors: CoverageUnitEntry[] = Array.from({ length: 12 }, (_, i) => ({
      unit_id: `sec-${String(i + 1).padStart(2, '0')}`,
      kind: 'sector',
      slug: `sector-${String(i + 1).padStart(2, '0')}`,
      display_name: `Sector ${String(i + 1).padStart(2, '0')}`,
      owner_user_id: 'u1',
      workspace_id: `ws-sec-${i + 1}`,
      readable: true,
      delegatable: true,
      auto_tracked: false,
      members: i === 0 ? members : [],
    }));

    const queryClient = seed(buildUnitsResponse({ units: sectors, unclassified: [] }));
    renderWithRouterProbe(<CoverageTreeSection currentWorkspaceId={null} />, queryClient);

    const visibleSectorCount = () => screen.getAllByTestId(/^coverage-tree-sector-sec-/).length;

    // Default: all 12 sectors shown, no Show more
    expect(visibleSectorCount()).toBe(12);
    expect(screen.queryByTestId('coverage-tree-show-more')).toBeNull();

    // Limit to 5 top-level sectors
    fireEvent.click(screen.getByTestId('coverage-display-options-trigger'));
    const popover = screen.getByTestId('coverage-display-options-popover');
    fireEvent.click(within(popover).getByRole('button', { name: '5' }));
    fireEvent.keyDown(popover, { key: 'Escape' });

    expect(visibleSectorCount()).toBe(5);
    expect(screen.getByTestId('coverage-tree-show-more')).toBeInTheDocument();

    // Expanding Sector 01 still renders all 7 members (limit applies only to top-level nodes)
    fireEvent.click(screen.getByTestId('coverage-tree-sector-toggle-sec-01'));
    expect(within(screen.getByTestId('coverage-tree-members-sec-01')).getAllByTestId(/^coverage-tree-member-/)).toHaveLength(7);

    // Click Show more reveals all 12 sectors
    fireEvent.click(screen.getByTestId('coverage-tree-show-more'));
    expect(visibleSectorCount()).toBe(12);
    expect(screen.queryByTestId('coverage-tree-show-more')).toBeNull();

    // Switching limit to 10 applies immediately (resets session Show more override)
    fireEvent.click(screen.getByTestId('coverage-display-options-trigger'));
    const reopened = screen.getByTestId('coverage-display-options-popover');
    fireEvent.click(within(reopened).getByRole('button', { name: '10' }));
    expect(visibleSectorCount()).toBe(10);
    expect(screen.getByTestId('coverage-tree-show-more')).toBeInTheDocument();

    // Switching back to All shows all 12
    fireEvent.click(within(reopened).getByRole('button', { name: 'All' }));
    expect(visibleSectorCount()).toBe(12);
    expect(screen.queryByTestId('coverage-tree-show-more')).toBeNull();
  });

  it('sorts standalone companies and limits displayed count with Show more', () => {
    const companies: CoverageUnitEntry[] = Array.from({ length: 12 }, (_, i) => ({
      unit_id: `co-${String(i + 1).padStart(2, '0')}`,
      kind: 'company',
      slug: `company-${String(i + 1).padStart(2, '0')}`,
      display_name: `Company ${String(i + 1).padStart(2, '0')}`,
      owner_user_id: 'u1',
      workspace_id: `ws-co-${String(i + 1).padStart(2, '0')}`,
      readable: true,
      delegatable: true,
      auto_tracked: false,
      ticker: `C${i + 1}`,
    }));

    const queryClient = seed(buildUnitsResponse({ units: companies, unclassified: [] }));
    // Give Company 12 the most recent activity, Company 07 second most recent
    queryClient.setQueryData(
      queryKeys.workspaces.list({ limit: 20, offset: 0, sortBy: 'custom', includeHome: true }),
      {
        workspaces: [
          { workspace_id: 'ws-co-12', name: 'Company 12', is_home: false, last_activity_at: '2026-12-01T15:00:00Z' },
          { workspace_id: 'ws-co-07', name: 'Company 07', is_home: false, last_activity_at: '2026-12-01T14:00:00Z' },
          { workspace_id: 'ws-co-01', name: 'Company 01', is_home: false, last_activity_at: '2026-12-01T13:00:00Z' },
        ],
        total: 3,
      },
    );

    renderWithRouterProbe(<CoverageTreeSection currentWorkspaceId={null} />, queryClient);

    const standaloneIdsInDom = () =>
      screen
        .getAllByTestId(/^coverage-tree-standalone-co-/)
        .map((el) => el.getAttribute('data-testid')?.replace('coverage-tree-standalone-', ''));

    // Default: all 12 in alphabetical order
    expect(standaloneIdsInDom()).toHaveLength(12);
    expect(standaloneIdsInDom()[0]).toBe('co-01');
    expect(screen.queryByTestId('coverage-standalone-show-more')).toBeNull();

    // Open standalone display options: switch to Activity and limit to 5
    fireEvent.click(screen.getByTestId('standalone-display-options-trigger'));
    const popover = screen.getByTestId('standalone-display-options-popover');
    expect(within(popover).queryByRole('button', { name: 'Custom' })).toBeNull();
    fireEvent.click(within(popover).getByRole('button', { name: 'Activity' }));
    fireEvent.click(within(popover).getByRole('button', { name: '5' }));
    fireEvent.keyDown(popover, { key: 'Escape' });

    expect(standaloneIdsInDom()).toHaveLength(5);
    expect(standaloneIdsInDom().slice(0, 3)).toEqual(['co-12', 'co-07', 'co-01']);
    expect(screen.getByTestId('coverage-standalone-show-more')).toBeInTheDocument();

    // Click Show more shows all 12
    fireEvent.click(screen.getByTestId('coverage-standalone-show-more'));
    expect(standaloneIdsInDom()).toHaveLength(12);
    expect(screen.queryByTestId('coverage-standalone-show-more')).toBeNull();

    // Select 10 re-applies truncation
    fireEvent.click(screen.getByTestId('standalone-display-options-trigger'));
    fireEvent.click(within(screen.getByTestId('standalone-display-options-popover')).getByRole('button', { name: '10' }));
    expect(standaloneIdsInDom()).toHaveLength(10);
    expect(screen.getByTestId('coverage-standalone-show-more')).toBeInTheDocument();
  });

  it('persists coverage and standalone display options in localStorage across reload and remount', () => {
    const sectors: CoverageUnitEntry[] = Array.from({ length: 7 }, (_, i) => ({
      unit_id: `sec-${i + 1}`,
      kind: 'sector',
      slug: `sec-${i + 1}`,
      display_name: `Sector ${i + 1}`,
      owner_user_id: 'u1',
      workspace_id: `ws-sec-${i + 1}`,
      readable: true,
      delegatable: true,
      auto_tracked: false,
      members: [],
    }));
    const companies: CoverageUnitEntry[] = Array.from({ length: 11 }, (_, i) => ({
      unit_id: `co-${String(i + 1).padStart(2, '0')}`,
      kind: 'company',
      slug: `co-${String(i + 1).padStart(2, '0')}`,
      display_name: `Company ${String(i + 1).padStart(2, '0')}`,
      owner_user_id: 'u1',
      workspace_id: `ws-co-${String(i + 1).padStart(2, '0')}`,
      readable: true,
      delegatable: true,
      auto_tracked: false,
      ticker: `C${i + 1}`,
    }));

    const queryClient = seed(buildUnitsResponse({ units: [...sectors, ...companies], unclassified: [] }));
    queryClient.setQueryData(
      queryKeys.workspaces.list({ limit: 20, offset: 0, sortBy: 'custom', includeHome: true }),
      {
        workspaces: [
          { workspace_id: 'ws-sec-7', name: 'Sector 7', is_home: false, last_activity_at: '2026-12-01T18:00:00Z' },
          { workspace_id: 'ws-co-11', name: 'Company 11', is_home: false, last_activity_at: '2026-12-01T18:00:00Z' },
        ],
        total: 2,
      },
    );

    const first = renderWithRouterProbe(<CoverageTreeSection currentWorkspaceId={null} />, queryClient);

    fireEvent.click(screen.getByTestId('coverage-display-options-trigger'));
    const covPopover = screen.getByTestId('coverage-display-options-popover');
    fireEvent.click(within(covPopover).getByRole('button', { name: 'Activity' }));
    fireEvent.click(within(covPopover).getByRole('button', { name: '5' }));

    fireEvent.click(screen.getByTestId('standalone-display-options-trigger'));
    const coPopover = screen.getByTestId('standalone-display-options-popover');
    fireEvent.click(within(coPopover).getByRole('button', { name: 'Activity' }));
    fireEvent.click(within(coPopover).getByRole('button', { name: '10' }));

    const stored = JSON.parse(localStorage.getItem('nav.display') ?? '{}');
    expect(stored).toMatchObject({
      coverageOrderBy: 'activity',
      coverageLimit: 5,
      standaloneOrderBy: 'activity',
      standaloneLimit: 10,
    });

    // Unmount and simulate browser refresh reloading prefs from localStorage
    first.unmount();
    act(() => {
      reloadNavPrefs();
    });

    renderWithRouterProbe(<CoverageTreeSection currentWorkspaceId={null} />, queryClient);

    const sectorRows = screen.getAllByTestId(/^coverage-tree-sector-sec-/);
    expect(sectorRows).toHaveLength(5);
    expect(sectorRows[0]).toHaveAttribute('data-testid', 'coverage-tree-sector-sec-7');
    expect(screen.getByTestId('coverage-tree-show-more')).toBeInTheDocument();

    const companyRows = screen.getAllByTestId(/^coverage-tree-standalone-co-/);
    expect(companyRows).toHaveLength(10);
    expect(companyRows[0]).toHaveAttribute('data-testid', 'coverage-tree-standalone-co-11');
    expect(screen.getByTestId('coverage-standalone-show-more')).toBeInTheDocument();
  });

  it('handles legacy nav.display payload without coverage or standalone keys', () => {
    localStorage.setItem(
      'nav.display',
      JSON.stringify({
        workspaceLimit: 5,
        threadPageSize: 20,
        orderBy: 'activity',
      }),
    );
    act(() => {
      reloadNavPrefs();
    });

    const sectors: CoverageUnitEntry[] = Array.from({ length: 7 }, (_, i) => ({
      unit_id: `sec-${i + 1}`,
      kind: 'sector',
      slug: `sec-${i + 1}`,
      display_name: `Sector ${i + 1}`,
      owner_user_id: 'u1',
      workspace_id: `ws-sec-${i + 1}`,
      readable: true,
      delegatable: true,
      auto_tracked: false,
      members: [],
    }));
    const companies: CoverageUnitEntry[] = Array.from({ length: 7 }, (_, i) => ({
      unit_id: `co-${i + 1}`,
      kind: 'company',
      slug: `co-${i + 1}`,
      display_name: `Company ${i + 1}`,
      owner_user_id: 'u1',
      workspace_id: `ws-co-${i + 1}`,
      readable: true,
      delegatable: true,
      auto_tracked: false,
      ticker: `C${i + 1}`,
    }));

    const queryClient = seed(buildUnitsResponse({ units: [...sectors, ...companies], unclassified: [] }));
    renderWithRouterProbe(<CoverageTreeSection currentWorkspaceId={null} />, queryClient);

    // Defaults apply: all 7 sectors and all 7 standalone companies shown, existing workspace prefs preserved
    expect(screen.getAllByTestId(/^coverage-tree-sector-sec-/)).toHaveLength(7);
    expect(screen.getAllByTestId(/^coverage-tree-standalone-co-/)).toHaveLength(7);
    expect(screen.queryByTestId('coverage-tree-show-more')).toBeNull();
    expect(screen.queryByTestId('coverage-standalone-show-more')).toBeNull();
    expect(getNavPrefs()).toMatchObject({
      workspaceLimit: 5,
      threadPageSize: 20,
      orderBy: 'activity',
      coverageLimit: 'all',
      coverageOrderBy: 'name',
      standaloneLimit: 'all',
      standaloneOrderBy: 'name',
    });
  });
});
