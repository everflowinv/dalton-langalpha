/**
 * Unit tests for subagent final-model display across SubagentStatusBar,
 * ToolCallDetailView (DetailPanel), WorkflowRunCard / WorkflowChildRow,
 * SubagentRow (describeMember), and run-fact wire parsing (lane 155).
 */
import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { render, screen, within, fireEvent } from '@testing-library/react';
import '@testing-library/jest-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { queryKeys } from '@/lib/queryKeys';
import type { ModelsResponse } from '@/api/model';
import type { RunModel } from '@/types/chat';
import { ChatInputModelMenu } from '@/components/ui/chat-input.modelMenu';
import { buildSeriesCatalog, resolveSelectorModelDisplay } from '@/lib/antigravitySeries';
import { RouteLeaveGuardContext } from '../../contexts/RouteLeaveGuardContext';

vi.mock('../Markdown', () => ({
  default: ({ content }: { content: string }) => <span>{content}</span>,
  CodeBlock: ({ code }: { code: string }) => <pre>{code}</pre>,
}));

vi.mock('@/hooks/useIsMobile', () => ({ useIsMobile: () => false }));

import SubagentStatusBar from '../SubagentStatusBar';
import StatusPanel from '../StatusPanel';
import ToolCallDetailView from '../ToolCallDetailView';
import WorkflowRunCard from '../WorkflowRunCard';
import {
  applyWorkflowLifecycle,
  createWorkflowRunState,
  type WorkflowRunState,
} from '../../session/subagents/workflowRunState';
import { putTaskRun, taskRunFromWire, type TaskRunIndex } from '../../session/subagents/taskRuns';
import { parseRunModel, resolveSubagentDisplayModel, resolveSubagentModelValue } from '../../utils/runModel';
import { describeMember } from '../messageList/subagentRun/model';
import { SubagentRow } from '../messageList/subagentRun/SubagentRow';
import { taskRoster } from '../chatView/delegatedWork';
import { ComposerTray } from '../chatView/ComposerTray';
import { ThreadCommandsContext } from '../commands/threadCommandsContext';
import { ThreadStatusContext, threadWork, type ThreadStatus } from '../chatView/threadStatus';
import type { TrayContents } from '../chatView/useTrayContents';

function makeQueryClientWithCatalog(): QueryClient {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const modelsResp: Partial<ModelsResponse> = {
    model_metadata: {
      'claude-sonnet-4-6-team': {
        display_name: 'Team Sonnet 4.6',
        provider: 'anthropic',
      },
      'gpt-5.4-fallback': {
        display_name: 'GPT-5.4 Fallback',
        provider: 'openai',
      },
      'claude-opus-5-5-code': {
        display_name: 'Claude Opus 5.5',
        provider: 'claude-code',
      },
    } as ModelsResponse['model_metadata'],
    provider_catalog: [],
  };
  qc.setQueryData(queryKeys.models.all, modelsResp);
  return qc;
}

function renderWithCatalog(ui: React.ReactElement) {
  const qc = makeQueryClientWithCatalog();
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe('SubagentStatusBar — model display via upstream ModelAvatar / ModelName', () => {
  const baseAgent = {
    name: 'Task-k7Xm2p',
    type: 'research',
    description: 'Analyze semiconductor cycle',
    status: 'completed',
    messages: [],
  };

  it('shows the catalog display name and effort when model is present', () => {
    renderWithCatalog(
      <SubagentStatusBar
        agent={baseAgent}
        model={{ id: 'gpt-5.4-fallback', provider: 'openai', effort: 'high' }}
      />,
    );
    const label = screen.getByTestId('subagent-bar-model');
    expect(within(label).getByText('5.4 Fallback')).toBeInTheDocument();
    expect(within(label).getByText('High')).toBeInTheDocument();
    expect(label).toHaveAttribute('title', expect.stringContaining('GPT-5.4 Fallback'));
    expect(label).not.toHaveTextContent('gpt-5.4-fallback');
  });

  it('uses runtime displayName for hidden models absent from frontend catalog', () => {
    renderWithCatalog(
      <SubagentStatusBar
        agent={baseAgent}
        model={{
          id: 'internal-hidden-v2',
          provider: 'openai',
          displayName: 'Team Hidden Model',
        }}
      />,
    );
    const label = screen.getByTestId('subagent-bar-model');
    expect(label).toHaveTextContent('Team Hidden Model');
    expect(label).not.toHaveTextContent('internal-hidden-v2');
  });

  it('falls back to selector naming for retired historical models with only id and provider', () => {
    renderWithCatalog(
      <SubagentStatusBar
        agent={baseAgent}
        model={{ id: 'grok-4.6-oauth', provider: 'xai-oauth' }}
      />,
    );
    const label = screen.getByTestId('subagent-bar-model');
    expect(within(label).getByText('4.6')).toBeInTheDocument();
    expect(label).toHaveAttribute('title', 'Grok 4.6');
    expect(label).not.toHaveTextContent('grok-4.6-oauth');
  });

  it('renders no model label and keeps robot avatar when model is absent (old record or cancelled before call)', () => {
    renderWithCatalog(<SubagentStatusBar agent={baseAgent} />);
    expect(screen.queryByTestId('subagent-bar-model')).toBeNull();
    expect(screen.getByRole('img')).toHaveClass('subagent-avatar-glyph');
  });
});

describe('ToolCallDetailView (DetailPanel) — final model label via RunModelPart', () => {
  function makeTaskProcess(subagentModel?: RunModel) {
    return {
      toolName: 'Task',
      toolCall: {
        id: 'call-1',
        name: 'Task',
        args: { subagent_type: 'research', description: 'Check 10-K notes' },
      },
      toolCallResult: { content: 'Background subagent deployed' },
      isComplete: true,
      _subagentStatus: 'completed',
      ...(subagentModel ? { _subagentModel: subagentModel } : {}),
    };
  }

  it('shows the catalog display name and effort when _subagentModel is present', () => {
    renderWithCatalog(
      <ToolCallDetailView
        toolCallProcess={makeTaskProcess({
          id: 'claude-sonnet-4-6-team',
          provider: 'anthropic',
          effort: 'medium',
        })}
      />,
    );
    const label = screen.getByTestId('run-model');
    expect(label).toHaveTextContent('Team Sonnet 4.6');
    expect(label).toHaveTextContent('Medium');
    expect(label).not.toHaveTextContent('claude-sonnet-4-6-team');
  });

  it('renders no model label when _subagentModel is absent (old record)', () => {
    renderWithCatalog(<ToolCallDetailView toolCallProcess={makeTaskProcess()} />);
    expect(screen.queryByTestId('run-model')).toBeNull();
  });
});

describe('WorkflowRunCard & workflowRunState — child final_model label', () => {
  it('reduces child_done final_model on completion and cancellation, leaving null when cancelled before call', () => {
    let state = applyWorkflowLifecycle(createWorkflowRunState(), {
      phase: 'child_started',
      seq: 0,
      label: 'Model builder',
      subagent_type: 'general-purpose',
    });
    expect(state.children[0].finalModel).toBeUndefined();

    // Cancelled after answering on model B
    state = applyWorkflowLifecycle(state, {
      phase: 'child_done',
      seq: 0,
      status: 'cancelled',
      duration_s: 12.5,
      final_model: { id: 'gpt-5.4-fallback', provider: 'openai', effort: 'high' },
    });
    expect(state.children[0].finalModel).toEqual({
      id: 'gpt-5.4-fallback',
      provider: 'openai',
      effort: 'high',
    });

    // Cancelled before any model call occurred
    state = applyWorkflowLifecycle(state, {
      phase: 'child_started',
      seq: 1,
      label: 'Queued child',
      subagent_type: 'research',
    });
    state = applyWorkflowLifecycle(state, {
      phase: 'child_done',
      seq: 1,
      status: 'cancelled',
      duration_s: 0.2,
      final_model: null,
    });
    expect(state.children[1].finalModel).toBeNull();
  });

  it('shows catalog display name + effort on workflow child rows with finalModel and omits on old/no-call rows', () => {
    const run: WorkflowRunState = {
      ...createWorkflowRunState({ name: 'deep-research', description: 'Deep research run' }),
      status: 'completed',
      children: [
        {
          seq: 0,
          label: 'With final model',
          subagentType: 'research',
          phase: null,
          childTaskId: 'c1',
          status: 'ok',
          durationS: 8.2,
          error: null,
          tokensUsed: 1200,
          finalModel: { id: 'gpt-5.4-fallback', provider: 'openai', effort: 'high' },
        },
        {
          seq: 1,
          label: 'Old record without model',
          subagentType: 'research',
          phase: null,
          childTaskId: 'c2',
          status: 'ok',
          durationS: 5.0,
          error: null,
          tokensUsed: 900,
          finalModel: null,
        },
      ],
    };

    renderWithCatalog(<WorkflowRunCard subagentId="task:wf1" workflowRun={run} />);
    const labels = screen.getAllByTestId('run-model');
    expect(labels).toHaveLength(1);
    expect(within(labels[0]).getByText('5.4 Fallback')).toBeInTheDocument();
    expect(within(labels[0]).getByText('High')).toBeInTheDocument();
    expect(labels[0]).toHaveAttribute('title', expect.stringContaining('GPT-5.4 Fallback'));
    expect(labels[0]).not.toHaveTextContent('gpt-5.4-fallback');
  });
});

describe('resolveSubagentModelValue, taskRunFromWire & describeMember', () => {
  it('omits provider (undefined, never empty string) when provider is absent', () => {
    const resolved = resolveSubagentModelValue({ id: 'gpt-5.4-fallback' });
    expect(resolved).toEqual({ id: 'gpt-5.4-fallback' });
    expect(resolved?.provider).toBeUndefined();
  });

  it('parses final_model without overwriting admission model in putTaskRun', () => {
    const initial = taskRunFromWire({
      started_ms: 1_000,
      model: { id: 'claude-sonnet-4-6-team', provider: 'anthropic' },
    });
    let index: TaskRunIndex = new Map();
    index = putTaskRun(index, 'run-1', { taskId: 'task:t1', ...initial });
    expect(index.get('run-1')?.finalModel).toBeUndefined();

    const finalPatch = taskRunFromWire({
      finished_ms: 5_000,
      final_model: { id: 'gpt-5.4-fallback', provider: 'openai', display_name: 'GPT-5.4 Fallback' },
      final_model_key: 'gpt-5.4-fallback',
    });
    index = putTaskRun(index, 'run-1', { taskId: 'task:t1', ...finalPatch });
    expect(index.get('run-1')?.model).toEqual({ id: 'claude-sonnet-4-6-team', provider: 'anthropic' });
    expect(index.get('run-1')?.finalModel).toEqual({
      id: 'gpt-5.4-fallback',
      provider: 'openai',
      displayName: 'GPT-5.4 Fallback',
    });
  });

  it('describeMember falls back to admission model when finalModel is absent and prefers finalModel when answered', () => {
    const t = ((k: string) => k) as unknown as (key: string) => string;
    const member = {
      subagentId: 'tc-1',
      task: {
        subagentId: 'tc-1',
        description: 'Research task',
        prompt: 'Research task',
        type: 'research',
        action: 'init',
        status: 'completed',
      },
    };
    const admissionOnly = describeMember(
      member,
      {
        toolCalls: 1,
        tokenUsage: { input: 10, output: 5, total: 15 },
        model: { id: 'claude-sonnet-4-6-team', provider: 'anthropic' },
      },
      { pausing: false, t },
    );
    expect(admissionOnly?.model).toEqual({ id: 'claude-sonnet-4-6-team', provider: 'anthropic' });

    const switchedAfterFallback = describeMember(
      member,
      {
        toolCalls: 1,
        tokenUsage: { input: 10, output: 5, total: 15 },
        model: { id: 'claude-sonnet-4-6-team', provider: 'anthropic' },
        finalModel: { id: 'gpt-5.4-fallback' },
      },
      { pausing: false, t },
    );
    expect(switchedAfterFallback?.model).toEqual({ id: 'gpt-5.4-fallback' });
    expect(switchedAfterFallback?.model?.provider).toBeUndefined();
  });

  it('taskRoster prefers finalModel on settled tasks, falls back to admission model when finalModel is absent, and uses admission model while running', () => {
    const admission = { id: 'claude-sonnet-4-6-team', provider: 'anthropic' };
    const fallback = { id: 'gpt-5.4-fallback', provider: 'openai', effort: 'high' };
    const rows = taskRoster({
      cards: {},
      history: {
        'task:live': { description: 'Running', status: 'running', messages: [], lastActivityMs: 300 },
        'task:switched': { description: 'Switched', status: 'completed', messages: [], lastActivityMs: 200 },
        'task:admissionOnly': { description: 'Admission only', status: 'completed', messages: [], lastActivityMs: 100 },
      },
      messages: [],
      turnStarts: [],
      workRunning: true,
      runsOf: (id) => {
        if (id === 'task:live') return [{ taskId: id, startedAtMs: 300, model: admission }];
        if (id === 'task:switched') return [{ taskId: id, startedAtMs: 200, finishedAtMs: 250, model: admission, finalModel: fallback }];
        if (id === 'task:admissionOnly') return [{ taskId: id, startedAtMs: 100, finishedAtMs: 110, model: admission }];
        return [];
      },
    });
    const byId = Object.fromEntries(rows.map((r) => [r.id, r.model]));
    expect(byId['task:live']).toEqual(admission);
    expect(byId['task:switched']).toEqual(fallback);
    expect(byId['task:admissionOnly']).toEqual(admission);
  });

  it('displays admission model on all four surfaces for a completed subagent without final_model (e.g. Claude Code)', () => {
    const admission: RunModel = {
      id: 'claude-opus-5-5-code',
      provider: 'claude-code',
      effort: 'high',
    };
    const completedRun = {
      taskId: 'task:cc1',
      startedAtMs: 1_000,
      finishedAtMs: 5_000,
      model: admission,
    };

    // 1. Main chat inline (describeMember -> SubagentRow)
    const t = ((k: string) => k) as unknown as (key: string) => string;
    const inlineView = describeMember(
      {
        subagentId: 'task:cc1',
        task: {
          subagentId: 'task:cc1',
          description: 'Audit filings',
          prompt: 'Audit filings',
          type: 'research',
          action: 'init',
          status: 'completed',
        },
      },
      {
        toolCalls: 2,
        tokenUsage: { input: 100, output: 50, total: 150 },
        startedAtMs: 1_000,
        finishedAtMs: 5_000,
        model: admission,
      },
      { pausing: false, t },
    );
    expect(inlineView?.model).toEqual(admission);
    const inlineRender = renderWithCatalog(<SubagentRow view={inlineView!} now={6_000} />);
    const inlineModel = within(inlineRender.container).getByTestId('run-model');
    expect(within(inlineModel).getByText('Opus 5.5')).toBeInTheDocument();
    expect(within(inlineModel).getByText('High')).toBeInTheDocument();
    inlineRender.unmount();

    // 2. Subagent status bar (resolveSubagentDisplayModel -> SubagentStatusBar)
    const statusBarModel = resolveSubagentDisplayModel(completedRun);
    expect(statusBarModel).toEqual(admission);
    const barRender = renderWithCatalog(
      <SubagentStatusBar
        agent={{
          name: 'Task-cc1',
          type: 'research',
          description: 'Audit filings',
          status: 'completed',
          messages: [],
        }}
        model={statusBarModel}
      />,
    );
    const barModel = within(barRender.container).getByTestId('subagent-bar-model');
    expect(within(barModel).getByText('Opus 5.5')).toBeInTheDocument();
    expect(within(barModel).getByText('High')).toBeInTheDocument();
    barRender.unmount();

    // Build shared roster + ThreadStatus for Status panel and Tray
    const rows = taskRoster({
      cards: {},
      history: {
        'task:cc1': { description: 'Audit filings', type: 'research', status: 'completed', messages: [], lastActivityMs: 5_000 },
        'task:cc2': { description: 'Check comps', type: 'research', status: 'completed', messages: [], lastActivityMs: 4_000 },
      },
      messages: [],
      turnStarts: [],
      workRunning: false,
      runsOf: (id) => (id === 'task:cc1' || id === 'task:cc2' ? [{ ...completedRun, taskId: id }] : []),
    });
    expect(rows.map((r) => r.model)).toEqual([admission, admission]);

    const contents: TrayContents = {
      plan: null,
      watch: null,
      wakeups: null,
      commands: null,
      tasks: { rows, unnamedRunning: false },
      analysts: null,
      reportBack: null,
    };
    const status: ThreadStatus = {
      contents,
      work: threadWork(contents, false),
      latestPlan: null,
      allWakeups: null,
      focus: null,
      from: { threadId: 't-1', workspaceId: 'w-1' },
      threadId: 't-1',
      onOpenTask: vi.fn(),
      onOpenCommand: vi.fn(),
      onJumpToLatest: vi.fn(),
      onOpenStatus: vi.fn(),
    };

    const wrapStatus = (ui: React.ReactElement) => {
      const qc = makeQueryClientWithCatalog();
      return render(
        <QueryClientProvider client={qc}>
          <MemoryRouter initialEntries={['/chat/t/t-1']}>
            <RouteLeaveGuardContext value={(go) => go()}>
              <ThreadCommandsContext value="t-1">
                <ThreadStatusContext value={status}>{ui}</ThreadStatusContext>
              </ThreadCommandsContext>
            </RouteLeaveGuardContext>
          </MemoryRouter>
        </QueryClientProvider>,
      );
    };

    // 3. Status panel (Done section -> TaskRow -> RunModelPart)
    const panelRender = wrapStatus(<StatusPanel />);
    const panelModels = within(panelRender.container).getAllByTestId('run-model');
    expect(panelModels).toHaveLength(2);
    expect(within(panelModels[0]).getByText('Opus 5.5')).toBeInTheDocument();
    expect(within(panelModels[0]).getByText('High')).toBeInTheDocument();
    panelRender.unmount();

    // 4. Tray (TasksChip popover -> TaskRow -> RunModelPart)
    const trayRender = wrapStatus(
      <ComposerTray phase="open" trayRef={{ current: null }} dockRef={{ current: null }} onSettled={() => undefined} />,
    );
    fireEvent.click(within(trayRender.container).getByRole('button', { name: /2/ }));
    const trayModels = screen.getAllByTestId('run-model');
    expect(trayModels).toHaveLength(2);
    expect(within(trayModels[0]).getByText('Opus 5.5')).toBeInTheDocument();
    expect(within(trayModels[0]).getByText('High')).toBeInTheDocument();
    trayRender.unmount();
  });

  it('displays models carrying displayName even when absent from frontend catalog, prefers catalog name, and falls back to selector naming for retired records', () => {
    const t = ((k: string) => k) as unknown as (key: string) => string;

    // 1. parseRunModel preserves wire display_name on admission model
    expect(
      parseRunModel({
        id: 'gemini-4-hydrogen-high-oauth',
        provider: 'antigravity-oauth',
        effort: 'high',
        display_name: 'Gemini 4 Hydrogen',
      }),
    ).toEqual({
      id: 'gemini-4-hydrogen-high-oauth',
      provider: 'antigravity-oauth',
      effort: 'high',
      displayName: 'Gemini 4 Hydrogen',
    });

    // 2. Antigravity variant absent from frontend catalog shows via RunModel.displayName
    const agView = describeMember(
      {
        subagentId: 'task:ag1',
        task: {
          subagentId: 'task:ag1',
          description: 'Sany Heavy check',
          prompt: 'Sany Heavy check',
          type: 'general-purpose',
          action: 'init',
          status: 'completed',
        },
      },
      {
        toolCalls: 1,
        tokenUsage: { input: 50, output: 20, total: 70 },
        startedAtMs: 1_000,
        finishedAtMs: 3_000,
        finalModel: {
          id: 'gemini-4-hydrogen-high-oauth',
          provider: 'antigravity-oauth',
          effort: 'high',
          displayName: 'Gemini 4 Hydrogen',
        },
      },
      { pausing: false, t },
    );
    const agRender = renderWithCatalog(<SubagentRow view={agView!} now={4_000} />);
    const agLabel = within(agRender.container).getByTestId('run-model');
    // Antigravity wears its own mark, so the Gemini word stays in the name.
    expect(within(agLabel).getByText('Gemini 4 Hydrogen')).toBeInTheDocument();
    expect(within(agLabel).getByText('High')).toBeInTheDocument();
    expect(agLabel).toHaveAttribute('title', expect.stringContaining('Gemini 4 Hydrogen'));
    agRender.unmount();

    // 3. Muse model absent from frontend catalog shows full displayName + effort
    const museView = describeMember(
      {
        subagentId: 'task:muse1',
        task: {
          subagentId: 'task:muse1',
          description: 'Muse research',
          prompt: 'Muse research',
          type: 'research',
          action: 'init',
          status: 'completed',
        },
      },
      {
        toolCalls: 1,
        tokenUsage: { input: 50, output: 20, total: 70 },
        startedAtMs: 1_000,
        finishedAtMs: 3_000,
        finalModel: {
          id: 'muse-spark-1.3-oauth',
          provider: 'muse-oauth',
          effort: 'high',
          displayName: 'Muse Spark 1.3',
        },
      },
      { pausing: false, t },
    );
    const museRender = renderWithCatalog(<SubagentRow view={museView!} now={4_000} />);
    const museLabel = within(museRender.container).getByTestId('run-model');
    // Muse now wears Meta's mark, so the brand word beside it drops (as Claude/Grok do) and the title keeps the full name.
    expect(within(museLabel).getByText('Spark 1.3')).toBeInTheDocument();
    expect(museLabel.getAttribute('title')).toContain('Muse Spark 1.3');
    expect(within(museLabel).getByText('High')).toBeInTheDocument();
    museRender.unmount();

    // 4. When both frontend catalog display_name and RunModel.displayName exist, catalog name wins
    const prefView = describeMember(
      {
        subagentId: 'task:pref1',
        task: {
          subagentId: 'task:pref1',
          description: 'Catalog preference',
          prompt: 'Catalog preference',
          type: 'research',
          action: 'init',
          status: 'completed',
        },
      },
      {
        toolCalls: 1,
        tokenUsage: { input: 10, output: 5, total: 15 },
        startedAtMs: 1_000,
        finishedAtMs: 2_000,
        finalModel: {
          id: 'gpt-5.4-fallback',
          provider: 'openai',
          displayName: 'Stale Wire Name',
        },
      },
      { pausing: false, t },
    );
    const prefRender = renderWithCatalog(<SubagentRow view={prefView!} now={3_000} />);
    const prefLabel = within(prefRender.container).getByTestId('run-model');
    expect(prefLabel).toHaveAttribute('title', 'GPT-5.4 Fallback');
    expect(prefLabel).not.toHaveTextContent('Stale Wire Name');
    prefRender.unmount();

    // 5. Retired historical record carrying only model ID + provider (absent from catalog, no displayName)
    //    falls back to selector naming instead of hiding the badge
    const retiredView = describeMember(
      {
        subagentId: 'task:retired1',
        task: {
          subagentId: 'task:retired1',
          description: 'Retired Grok check',
          prompt: 'Retired Grok check',
          type: 'research',
          action: 'init',
          status: 'completed',
        },
      },
      {
        toolCalls: 1,
        tokenUsage: { input: 10, output: 5, total: 15 },
        startedAtMs: 1_000,
        finishedAtMs: 2_000,
        finalModel: { id: 'grok-4.6-oauth', provider: 'xai-oauth' },
      },
      { pausing: false, t },
    );
    const retiredRender = renderWithCatalog(<SubagentRow view={retiredView!} now={3_000} />);
    const retiredLabel = within(retiredRender.container).getByTestId('run-model');
    expect(within(retiredLabel).getByText('4.6')).toBeInTheDocument();
    expect(retiredLabel).toHaveAttribute('title', 'Grok 4.6');
    expect(retiredLabel).not.toHaveTextContent('grok-4.6-oauth');
    retiredRender.unmount();
  });

  it('renders identical model text in the composer model selector and subagent rows for Antigravity, Muse, and Grok', () => {
    const t = ((k: string) => k) as unknown as (key: string) => string;

    const antigravitySeries = [
      {
        series_id: 'antigravity-oauth:gemini-4-hydrogen',
        series_prefix: 'gemini-4-hydrogen',
        provider: 'antigravity-oauth',
        display_name: 'Gemini 4 Hydrogen',
        qualified_display_name: 'Gemini 4 Hydrogen (Antigravity)',
        default_effort: 'high',
        default_model: 'gemini-4-hydrogen-high-oauth',
        efforts: ['low', 'medium', 'high', 'xhigh'],
        variants: {
          low: 'gemini-4-hydrogen-low-oauth',
          medium: 'gemini-4-hydrogen-medium-oauth',
          high: 'gemini-4-hydrogen-high-oauth',
          xhigh: 'gemini-4-hydrogen-xhigh-oauth',
        },
      },
    ];
    const catalogMeta: ModelsResponse['model_metadata'] = {
      'gemini-4-hydrogen-high-oauth': {
        provider: 'antigravity-oauth',
        model_id: 'gemini-4-hydrogen-high',
        reasoning_efforts: ['high'],
        reasoning_effort_default: 'high',
      },
      'muse-wonder-1.0-oauth': {
        provider: 'muse-oauth',
        model_id: 'muse-wonder-1.0',
        reasoning_efforts: ['low', 'medium', 'high'],
        reasoning_effort_default: 'high',
      },
      'grok-4.7-oauth': {
        provider: 'xai-oauth',
        model_id: 'grok-4.7',
        display_name: 'Grok 4.7',
        reasoning_efforts: ['low', 'medium', 'high'],
        reasoning_effort_default: 'high',
      },
    };
    const seriesCatalog = buildSeriesCatalog(antigravitySeries);

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(queryKeys.models.all, {
      model_metadata: catalogMeta,
      antigravity_series: antigravitySeries,
      provider_catalog: [],
    } satisfies Partial<ModelsResponse>);

    const visibleText = (el: HTMLElement): string => {
      const clone = el.cloneNode(true) as HTMLElement;
      clone.querySelectorAll('.sr-only').forEach((n) => n.remove());
      return (clone.textContent ?? '').replace(/\s+/g, ' ').trim();
    };

    const cases: Array<{ id: string; provider: string; effort: string; expectedFull: string }> = [
      {
        id: 'gemini-4-hydrogen-high-oauth',
        provider: 'antigravity-oauth',
        effort: 'high',
        expectedFull: 'Gemini 4 Hydrogen',
      },
      {
        id: 'muse-wonder-1.0-oauth',
        provider: 'muse-oauth',
        effort: 'high',
        expectedFull: 'Muse Wonder 1.0',
      },
      {
        id: 'grok-4.7-oauth',
        provider: 'xai-oauth',
        effort: 'high',
        expectedFull: 'Grok 4.7',
      },
    ];

    for (const c of cases) {
      const resolved = resolveSelectorModelDisplay(c.id, {
        seriesCatalog,
        rawMetadata: catalogMeta,
        metadata: catalogMeta,
        customModels: [],
      });
      expect(resolved.name).toBe(c.expectedFull);

      // Composer model selector pill
      const selectorRender = render(
        <QueryClientProvider client={qc}>
          <MemoryRouter>
            <ChatInputModelMenu
              selectedModel={c.id}
              displayName={resolved.name}
              metadata={catalogMeta}
              payers={{}}
              groups={[]}
              favorites={[]}
              recent={[]}
              rowStatus={() => ({})}
              onToggleFavorite={() => undefined}
              onSelectModel={() => undefined}
              dropdownDirection="up"
              container={null}
              tuning={{
                reasoningEffort: resolved.seriesEffort ?? c.effort,
                defaultEffort: c.effort,
                onReasoningEffortChange: () => undefined,
                fastMode: null,
                onFastModeChange: () => undefined,
                reasoningEfforts: resolved.seriesEffort ? ['low', 'medium', 'high', 'xhigh'] : undefined,
              }}
            />
          </MemoryRouter>
        </QueryClientProvider>,
      );
      const pill = selectorRender.container.querySelector('[data-pill="model"]') as HTMLElement;
      const selectorVisible = visibleText(pill);
      selectorRender.unmount();

      // Subagent row (even without backend displayName on the wire, frontend selector rule matches)
      const view = describeMember(
        {
          subagentId: `task:${c.id}`,
          task: {
            subagentId: `task:${c.id}`,
            description: `Run on ${c.id}`,
            prompt: `Run on ${c.id}`,
            type: 'general-purpose',
            action: 'init',
            status: 'completed',
          },
        },
        {
          toolCalls: 1,
          tokenUsage: { input: 20, output: 10, total: 30 },
          startedAtMs: 1_000,
          finishedAtMs: 2_000,
          finalModel: { id: c.id, provider: c.provider, effort: c.effort },
        },
        { pausing: false, t },
      );
      const rowRender = render(
        <QueryClientProvider client={qc}>
          <SubagentRow view={view!} now={3_000} />
        </QueryClientProvider>,
      );
      const rowModel = within(rowRender.container).getByTestId('run-model');
      const rowVisible = visibleText(rowModel);
      expect(rowVisible).toBe(selectorVisible);
      expect(rowModel).toHaveAttribute('title', expect.stringContaining(c.expectedFull));
      rowRender.unmount();
    }
  });
});
