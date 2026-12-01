/**
 * Unit tests for subagent actual-model display badges across SubagentStatusBar,
 * ToolCallDetailView (DetailPanel), WorkflowRunCard / WorkflowChildRow, and
 * run-fact wire parsing (lane 155).
 */
import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { queryKeys } from '@/lib/queryKeys';
import type { AvailableModelsResponse } from '@/api/model';

vi.mock('../Markdown', () => ({
  default: ({ content }: { content: string }) => <span>{content}</span>,
  CodeBlock: ({ code }: { code: string }) => <pre>{code}</pre>,
}));

vi.mock('@/hooks/useIsMobile', () => ({ useIsMobile: () => false }));

import SubagentStatusBar from '../SubagentStatusBar';
import ToolCallDetailView from '../ToolCallDetailView';
import WorkflowRunCard from '../WorkflowRunCard';
import {
  applyWorkflowLifecycle,
  createWorkflowRunState,
  type WorkflowRunState,
} from '../../session/subagents/workflowRunState';
import { putTaskRun, taskRunFromWire, type TaskRunIndex } from '../../session/subagents/taskRuns';

function makeQueryClientWithCatalog(): QueryClient {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const modelsResp: Partial<AvailableModelsResponse> = {
    model_metadata: {
      'claude-sonnet-4-6-team': {
        display_name: 'Team Sonnet 4.6',
        provider: 'anthropic',
      },
      'gpt-5.4-fallback': {
        display_name: 'GPT-5.4 Fallback',
        provider: 'openai',
      },
    } as AvailableModelsResponse['model_metadata'],
    provider_catalog: [],
  };
  qc.setQueryData(queryKeys.models.all, modelsResp);
  return qc;
}

function renderWithCatalog(ui: React.ReactElement) {
  const qc = makeQueryClientWithCatalog();
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe('SubagentStatusBar — actual model badge', () => {
  const baseAgent = {
    name: 'Task-k7Xm2p',
    type: 'research',
    description: 'Analyze semiconductor cycle',
    status: 'completed',
    messages: [],
  };

  it('shows the catalog display name when model info is present', () => {
    renderWithCatalog(
      <SubagentStatusBar
        agent={{
          ...baseAgent,
          model: { id: 'claude-sonnet-4-6-team', provider: 'anthropic' },
          actualModel: 'gpt-5.4-fallback',
        }}
      />,
    );
    const badge = screen.getByTestId('subagent-model-badge');
    expect(badge).toHaveTextContent('GPT-5.4 Fallback');
    expect(badge).not.toHaveTextContent('gpt-5.4-fallback');
  });

  it('renders no model badge and no placeholder when model info is absent (old record)', () => {
    renderWithCatalog(<SubagentStatusBar agent={baseAgent} />);
    expect(screen.queryByTestId('subagent-model-badge')).toBeNull();
  });
});

describe('ToolCallDetailView (DetailPanel) — actual model badge', () => {
  function makeTaskProcess(subagentModel?: { id: string; provider: string } | string) {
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

  it('shows the catalog display name when _subagentModel is present', () => {
    renderWithCatalog(
      <ToolCallDetailView toolCallProcess={makeTaskProcess('claude-sonnet-4-6-team')} />,
    );
    const badge = screen.getByTestId('subagent-model-badge');
    expect(badge).toHaveTextContent('Team Sonnet 4.6');
    expect(badge).not.toHaveTextContent('claude-sonnet-4-6-team');
  });

  it('renders no model badge when _subagentModel is absent (old record)', () => {
    renderWithCatalog(<ToolCallDetailView toolCallProcess={makeTaskProcess()} />);
    expect(screen.queryByTestId('subagent-model-badge')).toBeNull();
  });
});

describe('WorkflowRunCard & workflowRunState — child actual model badge', () => {
  it('reduces child_started and child_done actual_model keeping the final model after fallback', () => {
    let state = applyWorkflowLifecycle(createWorkflowRunState(), {
      phase: 'child_started',
      seq: 0,
      label: 'Model builder',
      subagent_type: 'general-purpose',
      actual_model: 'claude-sonnet-4-6-team',
    });
    expect(state.children[0].actualModel).toBe('claude-sonnet-4-6-team');

    state = applyWorkflowLifecycle(state, {
      phase: 'child_done',
      seq: 0,
      status: 'ok',
      duration_s: 12.5,
      actual_model: 'gpt-5.4-fallback',
    });
    expect(state.children[0].actualModel).toBe('gpt-5.4-fallback');
  });

  it('shows catalog display name on workflow child rows with actualModel and omits on old rows', () => {
    const run: WorkflowRunState = {
      ...createWorkflowRunState({ name: 'deep-research', description: 'Deep research run' }),
      status: 'completed',
      children: [
        {
          seq: 0,
          label: 'With actual model',
          subagentType: 'research',
          phase: null,
          childTaskId: 'c1',
          status: 'ok',
          durationS: 8.2,
          error: null,
          tokensUsed: 1200,
          actualModel: 'gpt-5.4-fallback',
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
          actualModel: null,
        },
      ],
    };

    renderWithCatalog(<WorkflowRunCard subagentId="task:wf1" workflowRun={run} />);
    const badges = screen.getAllByTestId('subagent-model-badge');
    expect(badges).toHaveLength(1);
    expect(badges[0]).toHaveTextContent('GPT-5.4 Fallback');
    expect(badges[0]).not.toHaveTextContent('gpt-5.4-fallback');
  });
});

describe('taskRunFromWire & putTaskRun — actual_model passthrough', () => {
  it('parses actual_model and updates an existing run when run_end reports a fallback model', () => {
    const initial = taskRunFromWire({
      started_ms: 1_000,
      model: { id: 'claude-sonnet-4-6-team', provider: 'anthropic' },
      actual_model: 'claude-sonnet-4-6-team',
    });
    let index: TaskRunIndex = new Map();
    index = putTaskRun(index, 'run-1', { taskId: 'task:t1', ...initial });
    expect(index.get('run-1')?.actualModel).toBe('claude-sonnet-4-6-team');

    const finalPatch = taskRunFromWire({
      finished_ms: 5_000,
      model: { id: 'gpt-5.4-fallback', provider: 'openai' },
      actual_model: 'gpt-5.4-fallback',
    });
    index = putTaskRun(index, 'run-1', { taskId: 'task:t1', ...finalPatch });
    expect(index.get('run-1')?.model).toEqual({ id: 'gpt-5.4-fallback', provider: 'openai' });
    expect(index.get('run-1')?.actualModel).toBe('gpt-5.4-fallback');
  });
});
