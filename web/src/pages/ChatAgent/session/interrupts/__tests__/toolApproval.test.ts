// @vitest-environment node
/**
 * An interrupt whose action request names a direct MCP tool (`mcp__*`) is a
 * tool approval: both projections must write a `toolApprovals` card that
 * carries the tool and its exact arguments. An interrupt no branch matches
 * gets no card and arms nothing, so it can never hold the composer shut.
 */
import { describe, it, expect, vi } from 'vitest';
import type { AssistantMessage, ChatMessage } from '@/types/chat';

import { projectLiveInterrupt } from '../fromLiveEvent';
import { createPauseSlot } from '../pauseSlot';
import { projectHistoryInterrupt, type HistoryInterruptContext } from '../fromHistoryEvent';
import { createApprovalEvidence } from '../claims';
// DALTON-HOOK(notify-routes): test Dalton conversational notify approval cards and decisions.
import { createAnswerBoard } from '../answerBoard';
import { buildToolApprovalState, isToolApprovalRequest, toolApprovalCards } from '../toolApprovalCard';
import type { StreamRuntime, HistoryRuntime } from '../../runtime';
import type { SSEEvent, StreamProcessorRefs, PairState } from '../../types';

type Ref<T> = { current: T };
const ref = <T,>(current: T): Ref<T> => ({ current });

const INTERRUPT_ID = 'b4ed0001';
const ARGS = {
  acc_id: '12345678',
  code: 'US.AAPL',
  side: 'BUY',
  order_type: 'LIMIT',
  qty: '1',
  price: '100',
  time_in_force: 'DAY',
};

function toolEvent(extra: Partial<SSEEvent> = {}): SSEEvent {
  return {
    type: 'interrupt',
    thread_id: 't-1',
    interrupt_id: INTERRUPT_ID,
    action_requests: [
      {
        name: 'mcp__moomoo__trading_order_place',
        args: ARGS,
        description: JSON.stringify({ tool: 'mcp__moomoo__trading_order_place', arguments: ARGS }, null, 2),
      },
    ],
    role: 'assistant',
    finish_reason: 'interrupt',
    ...extra,
  } as unknown as SSEEvent;
}

/** One interrupt stopping two orders, which is how a two-order turn arrives. */
function batchedToolEvent(): SSEEvent {
  const second = { ...ARGS, code: 'US.MSFT' };
  return {
    ...(toolEvent() as unknown as Record<string, unknown>),
    action_requests: [
      { name: 'mcp__moomoo__trading_order_place', args: ARGS },
      { name: 'mcp__moomoo__trading_order_place', args: second },
    ],
  } as unknown as SSEEvent;
}

/** A SubmitPlan review, which threads paused before the agent stopped raising it still hold. */
function unmatchedEvent(): SSEEvent {
  return {
    type: 'interrupt',
    interrupt_id: 'plan-1',
    action_requests: [{ name: 'SubmitPlan', description: '# The plan' }],
  } as unknown as SSEEvent;
}

const bubble = (id: string): ChatMessage =>
  ({ id, role: 'assistant', content: '', contentSegments: [] }) as unknown as ChatMessage;

describe('live projection', () => {
  function build(messages: ChatMessage[]) {
    let current = messages;
    const setMessages = ((updater: (prev: ChatMessage[]) => ChatMessage[]) => {
      current = updater(current);
    }) as StreamRuntime['setMessages'];
    const ids = ref(new Set<string>());
    const show = vi.fn();
    // DALTON-HOOK(notify-routes): expose answerBoard from build() for notify confirmation card tests
    const board = createAnswerBoard({ pendingIds: ids, sessionEpoch: ref(0), setMessages });
    const rt = {
      setMessages,
      pause: createPauseSlot(show, board),
      currentRunIdRef: ref<string | null>('run-1'),
      renderedInterruptIdsRef: ref(new Set<string>()),
    } as unknown as StreamRuntime;
    const refs = { contentOrderCounterRef: ref(0) } as unknown as StreamProcessorRefs;
    return { rt, refs, ids, board, show, read: () => current };
  }

  it('renders a tool approval card with the exact arguments', () => {
    const { rt, refs, ids, show, read } = build([bubble('a-1')]);
    projectLiveInterrupt(rt, toolEvent(), 'a-1', refs);

    const msg = read()[0] as AssistantMessage;
    expect(msg.contentSegments).toEqual([{ type: 'tool_approval', proposalId: INTERRUPT_ID, order: 1 }]);
    const card = msg.toolApprovals?.[INTERRUPT_ID];
    expect(card).toMatchObject({
      status: 'pending',
      toolName: 'mcp__moomoo__trading_order_place',
      server: 'moomoo',
      tool: 'trading_order_place',
      interruptId: INTERRUPT_ID,
    });
    // Unmasked: the card is where the user reads what is actually sent.
    expect(card?.args).toEqual(ARGS);
    expect(msg.isStreaming).toBe(false);

    expect(ids.current.has(INTERRUPT_ID)).toBe(true);
    // The run that raised it, which a later reattach is compared against.
    expect(show).toHaveBeenCalledWith({
      type: 'tool_approval',
      interruptId: INTERRUPT_ID,
      assistantMessageId: 'a-1',
      proposalId: INTERRUPT_ID,
      runId: 'run-1',
    });
    expect(rt.pause.current()?.runId).toBe('run-1');
  });

  it('renders one card per stopped call when an interrupt batches them', () => {
    // Rendering only the first left the second order invisible, and the resume
    // one decision short of what the server demands.
    const { rt, refs, read } = build([bubble('a-1')]);
    projectLiveInterrupt(rt, batchedToolEvent(), 'a-1', refs);

    const msg = read()[0] as AssistantMessage;
    expect(msg.contentSegments).toHaveLength(2);
    const cards = Object.values(msg.toolApprovals || {});
    expect(cards).toHaveLength(2);
    expect(cards.map((c) => c.actionIndex)).toEqual([0, 1]);
    expect(cards.every((c) => c.actionCount === 2)).toBe(true);
    expect(cards.map((c) => c.args.code)).toEqual(['US.AAPL', 'US.MSFT']);
  });

  it('draws no card and arms nothing for an interrupt no branch matches', () => {
    const { rt, refs, ids, show, read } = build([bubble('a-1')]);
    projectLiveInterrupt(rt, unmatchedEvent(), 'a-1', refs);
    const msg = read()[0] as AssistantMessage;
    expect(msg.contentSegments).toEqual([]);
    expect(msg.toolApprovals).toBeUndefined();
    expect(show).not.toHaveBeenCalled();
    expect(ids.current.size).toBe(0);
  });

  it('suppresses the duplicate card on a re-raise but keeps it answerable', () => {
    const { rt, refs, ids, read } = build([bubble('a-1'), bubble('a-2')]);
    projectLiveInterrupt(rt, toolEvent(), 'a-1', refs);
    ids.current.clear();
    projectLiveInterrupt(rt, toolEvent(), 'a-2', refs);
    const [first, second] = read() as AssistantMessage[];
    expect(first.contentSegments).toHaveLength(1);
    expect(second.contentSegments).toHaveLength(0);
    expect(ids.current.has(INTERRUPT_ID)).toBe(true);
  });

  it('puts a settled card back to pending when the same interrupt is re-raised', () => {
    // The click settles the card optimistically, so after a refused resume the
    // card reads "Approved" while the backend still holds the call. The
    // re-raise is the only signal that arrives, and the suppression leaves the
    // fresh bubble with no segment, so the recovery has to land on the
    // original card or the turn hangs with nothing left to answer it.
    const { rt, refs, read } = build([bubble('a-1')]);
    projectLiveInterrupt(rt, batchedToolEvent(), 'a-1', refs);

    const ids = Object.keys((read()[0] as AssistantMessage).toolApprovals || {});
    let current = read();
    current = current.map((m) => ({
      ...(m as AssistantMessage),
      toolApprovals: Object.fromEntries(
        Object.entries((m as AssistantMessage).toolApprovals || {}).map(([id, card]) => [
          id,
          { ...card, status: id === ids[0] ? 'approved' : 'rejected', reason: null },
        ]),
      ),
    })) as unknown as ChatMessage[];

    const second = build([...current, bubble('a-2')]);
    second.rt.renderedInterruptIdsRef.current.add(INTERRUPT_ID);
    projectLiveInterrupt(second.rt, batchedToolEvent(), 'a-2', second.refs);

    const [first, fresh] = second.read() as AssistantMessage[];
    expect(ids.map((id) => first.toolApprovals?.[id]?.status)).toEqual(['pending', 'pending']);
    // No twin card, and nothing unrenderable left on the fresh bubble.
    expect(first.contentSegments).toHaveLength(2);
    expect(fresh.contentSegments || []).toHaveLength(0);
    expect(fresh.toolApprovals).toBeUndefined();
    // Tracked again, so the retried decision is not dropped.
    expect(second.ids.current.has(INTERRUPT_ID)).toBe(true);
  });

  // DALTON-HOOK(notify-routes): live projection renders and answers all three Dalton notify action types.
  it('renders and answers Dalton notify confirmation cards across all three action types', () => {
    const cases = [
      {
        type: 'dalton_notify_set_route',
        name: '设置定时任务推送',
        args: { 任务: 'NVDA Earnings Monitor', 推送到: ['Market Alert（群）', '张三（个人）'] },
        confirm_token: 'tok-set-route-123',
        click: { approved: true as const },
        expectedDecision: { type: 'approve', confirm_token: 'tok-set-route-123' },
      },
      {
        type: 'dalton_notify_add_personal_target',
        name: '添加个人推送目标',
        args: { 目标: 'ou_personal_1', 名称: '张三' },
        confirm_token: 'tok-add-personal-456',
        click: { approved: false as const, message: '换一个账号' },
        expectedDecision: { type: 'reject', message: '换一个账号' },
      },
      {
        type: 'dalton_notify_test',
        name: '发送推送测试',
        args: { 任务: 'NVDA Earnings Monitor', 推送到: ['Market Alert（群）'] },
        confirm_token: 'tok-test-789',
        click: { approved: true as const },
        expectedDecision: { type: 'approve', confirm_token: 'tok-test-789' },
      },
      {
        type: 'dalton_report_delivery_set',
        name: '确认报告投递配置',
        args: { 任务: 'Chao Daily Filing', 报告目标: ['Research Group 1'] },
        confirm_token: 'tok-report-delivery-999',
        click: { approved: true as const },
        expectedDecision: { type: 'approve', confirm_token: 'tok-report-delivery-999' },
      },
      // DALTON-HOOK(card-push): card push from a chat shows sender, targets and a plain-text preview.
      {
        type: 'dalton_card_push',
        name: '推送卡片',
        args: {
          发送方: 'Sender Example',
          目标: ['Research Group 1（群）', '本人私信'],
          卡片张数: 1,
          '卡片 1 预览': 'Daily / line 1',
        },
        confirm_token: 'tok-card-push-1',
        click: { approved: true as const },
        expectedDecision: { type: 'approve', confirm_token: 'tok-card-push-1' },
      },
    ];

    for (const item of cases) {
      const intId = `int-${item.type}`;
      const { rt, refs, ids, board, read } = build([bubble('a-1')]);
      projectLiveInterrupt(
        rt,
        {
          type: 'interrupt',
          thread_id: 't-1',
          interrupt_id: intId,
          action_requests: [
            {
              type: item.type,
              name: item.name,
              args: item.args,
              confirm_token: item.confirm_token,
            },
          ],
          role: 'assistant',
          finish_reason: 'interrupt',
        } as unknown as SSEEvent,
        'a-1',
        refs,
      );

      const msg = read()[0] as AssistantMessage;
      expect(msg.contentSegments).toEqual([{ type: 'tool_approval', proposalId: intId, order: 1 }]);
      expect(msg.toolApprovals?.[intId]).toMatchObject({
        status: 'pending',
        toolName: item.name,
        server: '',
        tool: item.name,
        args: item.args,
        confirmToken: item.confirm_token,
      });
      expect(ids.current.has(intId)).toBe(true);

      const entry = board.decideToolCall(intId, intId, { index: 0, count: 1 }, item.click);
      expect(entry).toEqual({ decisions: [item.expectedDecision] });
      const payload = board.answer(intId, entry!);
      expect(payload).toEqual({ [intId]: { decisions: [item.expectedDecision] } });
      expect((read()[0] as AssistantMessage).toolApprovals?.[intId]?.status).toBe(
        item.click.approved ? 'approved' : 'rejected',
      );
    }
  });
});

describe('history projection', () => {
  function build(messages: ChatMessage[]) {
    let current = messages;
    const rt = {
      setMessages: ((updater: (prev: ChatMessage[]) => ChatMessage[]) => {
        current = updater(current);
      }) as HistoryRuntime['setMessages'],
      renderedInterruptIdsRef: ref(new Set<string>()),
    } as unknown as HistoryRuntime;
    const pairState: PairState = { contentOrderCounter: 0, reasoningId: null, toolCallId: null, steeringBatches: 0 };
    const ctx: HistoryInterruptContext = {
      currentActivePairIndex: 0,
      assistantMessagesByPair: new Map([[0, 'a-1']]),
      pairStateByPair: new Map([[0, pairState]]),
      pendingHistoryInterrupts: [],
      evidence: createApprovalEvidence(),
    };
    return { rt, ctx, read: () => current };
  }

  it('rebuilds the same card and queues a tool_approval entry', () => {
    const { rt, ctx, read } = build([bubble('a-1')]);
    projectHistoryInterrupt(rt, toolEvent({ turn_index: 0 }), ctx);

    const msg = read()[0] as AssistantMessage;
    expect(msg.contentSegments).toEqual([{ type: 'tool_approval', proposalId: INTERRUPT_ID, order: 1 }]);
    expect(msg.toolApprovals?.[INTERRUPT_ID]).toMatchObject({
      status: 'pending',
      server: 'moomoo',
      tool: 'trading_order_place',
      args: ARGS,
    });
    expect(ctx.pendingHistoryInterrupts).toEqual([
      {
        type: 'tool_approval',
        assistantMessageId: 'a-1',
        proposalId: INTERRUPT_ID,
        interruptId: INTERRUPT_ID,
        target: { kind: 'position', index: 0 },
      },
    ]);
  });


  it('queues one pending entry per stopped call in a batched interrupt', () => {
    // The resolver settles a card per queued entry, so a batch that queued one
    // entry left its other cards pending with live controls after a reload.
    const { rt, ctx, read } = build([bubble('a-1')]);
    projectHistoryInterrupt(rt, batchedToolEvent(), ctx);

    const msg = read()[0] as AssistantMessage;
    expect(msg.contentSegments).toHaveLength(2);
    expect(Object.keys(msg.toolApprovals || {})).toHaveLength(2);
    expect(ctx.pendingHistoryInterrupts.filter((p) => p.type === 'tool_approval')).toHaveLength(2);
  });
  it('settles the card from a claim recorded by a still-running resume', () => {
    const { rt, ctx, read } = build([bubble('a-1')]);
    ctx.evidence.claims.set(INTERRUPT_ID, { answer: null, content: '', batched: false });
    projectHistoryInterrupt(rt, toolEvent(), ctx);

    const msg = read()[0] as AssistantMessage;
    expect(msg.toolApprovals?.[INTERRUPT_ID]?.status).toBe('rejected');
    expect(ctx.pendingHistoryInterrupts).toHaveLength(0);
  });

  it('draws no card and queues nothing for an interrupt no branch matches', () => {
    const { rt, ctx, read } = build([bubble('a-1')]);
    projectHistoryInterrupt(rt, unmatchedEvent(), ctx);
    const msg = read()[0] as AssistantMessage;
    expect(msg.contentSegments).toEqual([]);
    expect(ctx.pendingHistoryInterrupts).toEqual([]);
  });

  // DALTON-HOOK(notify-routes): history replay restores and re-arms all three Dalton notify action types.
  it('replays Dalton notify confirmation cards, restores pending on re-raise, and answers via answerBoard', () => {
    const cases = [
      {
        type: 'dalton_notify_set_route',
        name: '设置定时任务推送',
        args: { 任务: 'NVDA Earnings Monitor', 推送到: ['Market Alert（群）'] },
      },
      {
        type: 'dalton_notify_add_personal_target',
        name: '添加个人推送目标',
        args: { 目标: 'ou_personal_1', 名称: '张三' },
      },
      {
        type: 'dalton_notify_test',
        name: '发送推送测试',
        args: { 任务: 'NVDA Earnings Monitor', 推送到: ['Market Alert（群）'] },
      },
    ];

    for (const item of cases) {
      const intId = `hist-${item.type}`;
      const { rt, ctx, read } = build([bubble('a-1')]);
      const ev = {
        type: 'interrupt',
        turn_index: 0,
        interrupt_id: intId,
        action_requests: [{ type: item.type, name: item.name, args: item.args }],
      } as unknown as SSEEvent;

      projectHistoryInterrupt(rt, ev, ctx);

      const msg = read()[0] as AssistantMessage;
      expect(msg.toolApprovals?.[intId]).toMatchObject({
        status: 'pending',
        tool: item.name,
        args: item.args,
      });
      expect(ctx.pendingHistoryInterrupts).toEqual([
        {
          type: 'tool_approval',
          assistantMessageId: 'a-1',
          proposalId: intId,
          interruptId: intId,
          target: { kind: 'attempt', attemptId: item.type, index: 0 },
        },
      ]);

      // Simulate a settled card followed by a re-raise in history replay: must restore to pending.
      rt.setMessages((prev) =>
        prev.map((m) => ({
          ...(m as AssistantMessage),
          toolApprovals: {
            ...(m as AssistantMessage).toolApprovals,
            [intId]: { ...(m as AssistantMessage).toolApprovals![intId], status: 'approved' as const },
          },
        })) as unknown as ChatMessage[],
      );
      ctx.pendingHistoryInterrupts.length = 0;
      projectHistoryInterrupt(rt, ev, ctx);
      expect((read()[0] as AssistantMessage).toolApprovals?.[intId]?.status).toBe('pending');
      expect(ctx.pendingHistoryInterrupts).toHaveLength(1);

      const pendingIds = ref(new Set<string>());
      const board = createAnswerBoard({
        pendingIds,
        sessionEpoch: ref(0),
        setMessages: rt.setMessages,
      });
      board.track(ctx.pendingHistoryInterrupts.map((info) => info.interruptId));
      const entry = board.decideToolCall(intId, intId, { index: 0, count: 1 }, { approved: true });
      expect(board.answer(intId, entry!)).toEqual({
        [intId]: { decisions: [{ type: 'approve' }] },
      });
    }
  });
});

// DALTON-HOOK(notify-routes): unit test for toolApprovalCard helpers across the three Dalton notify types.
describe('toolApprovalCard Dalton notify whitelist', () => {
  it('recognizes all three Dalton notify action types and builds title and args state', () => {
    const requests = [
      {
        type: 'dalton_notify_set_route',
        name: '设置定时任务推送',
        args: { 任务: 'NVDA Earnings Monitor', 推送到: ['Market Alert（群）'] },
      },
      {
        type: 'dalton_notify_add_personal_target',
        name: '添加个人推送目标',
        args: { 目标: 'ou_personal_1', 名称: '张三' },
      },
      {
        type: 'dalton_notify_test',
        name: '发送推送测试',
        args: { 任务: 'NVDA Earnings Monitor', 推送到: ['Market Alert（群）'] },
      },
    ];

    for (const req of requests) {
      expect(isToolApprovalRequest(req)).toBe(true);
      const state = buildToolApprovalState(req, 'int-notify', 0, 1);
      expect(state).toMatchObject({
        toolName: req.name,
        server: '',
        tool: req.name,
        args: req.args,
        interruptId: 'int-notify',
        status: 'pending',
      });
      const cards = toolApprovalCards([req], 'int-notify', 'fallback-notify');
      expect(cards).toHaveLength(1);
      expect(cards[0].target).toEqual({ kind: 'attempt', attemptId: req.type, index: 0 });
      expect(cards[0].state.tool).toBe(req.name);
      expect(cards[0].state.args).toEqual(req.args);
    }
  });

  it('attaches confirm_token on approve for the three Dalton notify cards and keeps other approval cards unchanged', () => {
    const daltonRequests = [
      {
        type: 'dalton_notify_set_route',
        name: '设置定时任务推送',
        args: { 任务: 'Morning Macro Digest' },
        confirm_token: 'sha256-set-route',
      },
      {
        type: 'dalton_notify_add_personal_target',
        name: '添加个人推送目标',
        args: { 目标: 'feishu:user:ou_zhang' },
        confirm_token: 'sha256-add-personal',
      },
      {
        type: 'dalton_notify_test',
        name: '发送推送测试',
        args: { 任务: 'Morning Macro Digest' },
        confirm_token: 'sha256-test',
      },
    ];

    for (const req of daltonRequests) {
      const intId = `int-token-${req.type}`;
      const cards = toolApprovalCards([req], intId, intId);
      expect(cards[0].state.confirmToken).toBe(req.confirm_token);

      const board = createAnswerBoard({
        pendingIds: ref(new Set([intId])),
        sessionEpoch: ref(0),
        setMessages: () => {},
      });
      const entry = board.decideToolCall(intId, intId, { index: 0, count: 1 }, { approved: true });
      expect(entry).toEqual({
        decisions: [{ type: 'approve', confirm_token: req.confirm_token }],
      });
    }

    // Non-Dalton tool approval card: decision shape is strictly { type: 'approve' } without confirm_token.
    const otherIntId = 'int-other-mcp';
    const otherCards = toolApprovalCards(
      [
        {
          type: 'tool_call',
          name: 'mcp__moomoo__trading_order_place',
          args: { symbol: 'NVDA', qty: 10 },
          confirm_token: 'should-not-be-kept',
        },
      ],
      otherIntId,
      otherIntId,
    );
    expect(otherCards[0].state.confirmToken).toBeUndefined();

    const otherBoard = createAnswerBoard({
      pendingIds: ref(new Set([otherIntId])),
      sessionEpoch: ref(0),
      setMessages: () => {},
    });
    const otherEntry = otherBoard.decideToolCall(
      otherIntId,
      otherIntId,
      { index: 0, count: 1 },
      { approved: true },
    );
    expect(otherEntry).toEqual({
      decisions: [{ type: 'approve' }],
    });
    expect('confirm_token' in otherEntry!.decisions[0]).toBe(false);
  });

  // DALTON-HOOK(personal-integrations): verify L2 second confirmation and Google MCP <request_key> elicitation serialization
  it('serializes personal integration L2 confirmation receipt and Google MCP elicitation responses (accept/decline/cancel)', () => {
    const l2IntId = 'int-cal-l2';
    const l2Req = {
      type: 'dalton_calendar_create_event',
      name: 'dalton_calendar',
      approval_id: 'appr-cal-1',
      confirm_token: 'ctok-cal-1',
      payload_sha256: 'sha256-cal-payload',
      requires_second_confirm: true,
      risk_level: 'L2',
      args: { provider: 'google', summary: 'External Sync', external_attendees: ['bob@ext.com'] },
    };
    const l2Cards = toolApprovalCards([l2Req], l2IntId, l2IntId);
    expect(l2Cards[0].state.confirmToken).toBe('ctok-cal-1');
    expect(l2Cards[0].state.requiresSecondConfirm).toBe(true);
    expect(l2Cards[0].state.payloadSha256).toBe('sha256-cal-payload');

    const l2Board = createAnswerBoard({
      pendingIds: ref(new Set([l2IntId])),
      sessionEpoch: ref(0),
      setMessages: () => {},
    });
    const l2Entry = l2Board.decideToolCall(
      l2IntId,
      l2IntId,
      { index: 0, count: 1 },
      {
        approved: true,
        secondConfirmAcknowledged: true,
        confirmedPayloadSha256: 'sha256-cal-payload',
      },
      'appr-cal-1',
    );
    expect(l2Entry?.decisions[0]).toEqual({
      type: 'approve',
      confirm_token: 'ctok-cal-1',
      second_confirm_acknowledged: true,
      confirmed_payload_sha256: 'sha256-cal-payload',
    });

    // Google MCP elicitation accept, decline, and cancel keyed by <request_key>
    const elicIntId = 'int-google-elic';
    const elicReq = {
      type: 'dalton_google_mcp_elicitation',
      name: 'dalton_calendar',
      approval_id: 'appr-elic-1',
      confirm_token: 'ctok-elic-1',
      input_requests: {
        approval_choice: {
          method: 'elicitation/create',
          params: {
            mode: 'form',
            message: 'Allow creating event?',
            requestedSchema: {
              type: 'object',
              properties: {
                approval_choice: { enum: ['ALLOW_ONCE', 'DENY_ONCE'] },
              },
            },
          },
        },
      },
    };
    const elicCards = toolApprovalCards([elicReq], elicIntId, elicIntId);
    expect(elicCards[0].state.inputRequests).toEqual(elicReq.input_requests);

    const acceptBoard = createAnswerBoard({
      pendingIds: ref(new Set([elicIntId])),
      sessionEpoch: ref(0),
      setMessages: () => {},
    });
    const acceptEntry = acceptBoard.decideToolCall(
      elicIntId,
      elicIntId,
      { index: 0, count: 1 },
      {
        approved: true,
        elicitationResponses: {
          approval_choice: { action: 'accept', content: { approval_choice: 'ALLOW_ONCE' } },
        },
      },
      'appr-elic-1',
    );
    expect(acceptEntry?.decisions[0]).toEqual({
      type: 'approve',
      confirm_token: 'ctok-elic-1',
      elicitation_responses: {
        approval_choice: { action: 'accept', content: { approval_choice: 'ALLOW_ONCE' } },
      },
    });

    for (const action of ['decline', 'cancel'] as const) {
      const decBoard = createAnswerBoard({
        pendingIds: ref(new Set([elicIntId])),
        sessionEpoch: ref(0),
        setMessages: () => {},
      });
      const decEntry = decBoard.decideToolCall(
        elicIntId,
        elicIntId,
        { index: 0, count: 1 },
        {
          approved: false,
          elicitationResponses: { approval_choice: { action } },
        },
        'appr-elic-1',
      );
      expect(decEntry?.decisions[0]).toEqual({
        type: 'reject',
        elicitation_responses: { approval_choice: { action } },
      });
    }
  });

  // DALTON-HOOK(company-tasks-cos): verify dalton_company_task_write cards across all 5 actions & confirm_token echo
  it('renders dalton_company_task_write cards across create/update/pause/resume/delete and echoes confirm_token', () => {
    const cases = [
      {
        action: 'create',
        name: '新建公司公共任务',
        args: {
          任务名称: '每日财报追踪',
          执行工作区: '每日财报追踪（新建公司专属工作区）',
          调度规则: 'Cron: 0 9 * * 1-5（Asia/Shanghai）',
          推送开关: '开启',
          推送目标: 'feishu:chat:oc_team_1',
          执行指令: '总结当日重点财报',
        },
        confirm_token: 'sha256-company-task-create',
      },
      {
        action: 'update',
        name: '修改公司公共任务',
        args: {
          任务名称: '每日财报追踪',
          基准版本: 'v3',
          'Cron 表达式': '0 9 * * 1-5 → 30 8 * * 1-5',
          推送开关: '开启 → 关闭',
        },
        confirm_token: 'sha256-company-task-update',
      },
      {
        action: 'pause',
        name: '暂停公司公共任务',
        args: { 任务名称: '每日财报追踪', 当前调度: 'Cron: 0 9 * * 1-5（Asia/Shanghai）', 基准版本: 'v3' },
        confirm_token: 'sha256-company-task-pause',
      },
      {
        action: 'resume',
        name: '恢复公司公共任务',
        args: { 任务名称: '每日财报追踪', 当前调度: 'Cron: 0 9 * * 1-5（Asia/Shanghai）', 基准版本: 'v4' },
        confirm_token: 'sha256-company-task-resume',
      },
      {
        action: 'delete',
        name: '删除公司公共任务（移入回收站）',
        args: { 任务名称: '每日财报追踪', 推送概览: '开启（feishu:chat:oc_team_1）', 基准版本: 'v5' },
        confirm_token: 'sha256-company-task-delete',
      },
    ];

    for (const item of cases) {
      const intId = `int-company-task-${item.action}`;
      const req = {
        type: 'dalton_company_task_write',
        name: item.name,
        action: item.action,
        tool_call_id: `call-${item.action}`,
        args: item.args,
        confirm_token: item.confirm_token,
      };
      expect(isToolApprovalRequest(req)).toBe(true);

      // Live projection
      let liveMessages: ChatMessage[] = [bubble('a-1')];
      const setLiveMessages = ((updater: (prev: ChatMessage[]) => ChatMessage[]) => {
        liveMessages = updater(liveMessages);
      }) as StreamRuntime['setMessages'];
      const liveIds = ref(new Set<string>());
      const liveBoard = createAnswerBoard({
        pendingIds: liveIds,
        sessionEpoch: ref(0),
        setMessages: setLiveMessages,
      });
      const liveRt = {
        setMessages: setLiveMessages,
        pause: createPauseSlot(vi.fn(), liveBoard),
        currentRunIdRef: ref<string | null>('run-company-1'),
        renderedInterruptIdsRef: ref(new Set<string>()),
      } as unknown as StreamRuntime;
      const liveRefs = { contentOrderCounterRef: ref(0) } as unknown as StreamProcessorRefs;

      projectLiveInterrupt(
        liveRt,
        {
          type: 'interrupt',
          thread_id: 't-company-1',
          interrupt_id: intId,
          action_requests: [req],
          role: 'assistant',
          finish_reason: 'interrupt',
        } as unknown as SSEEvent,
        'a-1',
        liveRefs,
      );

      const liveCard = (liveMessages[0] as AssistantMessage).toolApprovals?.[intId];
      expect(liveCard).toMatchObject({
        status: 'pending',
        toolName: item.name,
        tool: item.name,
        args: item.args,
        confirmToken: item.confirm_token,
      });
      expect(liveIds.current.has(intId)).toBe(true);

      const approveEntry = liveBoard.decideToolCall(
        intId,
        intId,
        { index: 0, count: 1 },
        { approved: true },
        'dalton_company_task_write',
      );
      expect(approveEntry).toEqual({
        decisions: [{ type: 'approve', confirm_token: item.confirm_token }],
        order_decisions: {
          dalton_company_task_write: { type: 'approve', confirm_token: item.confirm_token },
        },
      });

      // History replay projection preserves confirm_token and echoes it on approve, omits on reject
      let histMessages: ChatMessage[] = [bubble('a-hist')];
      const setHistMessages = ((updater: (prev: ChatMessage[]) => ChatMessage[]) => {
        histMessages = updater(histMessages);
      }) as HistoryRuntime['setMessages'];
      const histRt = {
        setMessages: setHistMessages,
        renderedInterruptIdsRef: ref(new Set<string>()),
      } as unknown as HistoryRuntime;
      const histCtx: HistoryInterruptContext = {
        currentActivePairIndex: 0,
        assistantMessagesByPair: new Map([[0, 'a-hist']]),
        pairStateByPair: new Map([
          [0, { contentOrderCounter: 0, reasoningId: null, toolCallId: null, steeringBatches: 0 }],
        ]),
        pendingHistoryInterrupts: [],
        evidence: createApprovalEvidence(),
      };
      const histIntId = `hist-${intId}`;
      projectHistoryInterrupt(
        histRt,
        {
          type: 'interrupt',
          turn_index: 0,
          interrupt_id: histIntId,
          action_requests: [req],
        } as unknown as SSEEvent,
        histCtx,
      );
      expect((histMessages[0] as AssistantMessage).toolApprovals?.[histIntId]).toMatchObject({
        status: 'pending',
        tool: item.name,
        args: item.args,
        confirmToken: item.confirm_token,
      });
      expect(histCtx.pendingHistoryInterrupts[0]).toMatchObject({
        type: 'tool_approval',
        interruptId: histIntId,
        target: {
          kind: 'attempt',
          attemptId: 'dalton_company_task_write',
          index: 0,
          confirmToken: item.confirm_token,
        },
      });

      const histBoard = createAnswerBoard({
        pendingIds: ref(new Set([histIntId])),
        sessionEpoch: ref(0),
        setMessages: setHistMessages,
      });
      const histRejectEntry = histBoard.decideToolCall(
        histIntId,
        histIntId,
        { index: 0, count: 1 },
        { approved: false, message: '暂不修改' },
        'dalton_company_task_write',
      );
      expect(histRejectEntry).toEqual({
        decisions: [{ type: 'reject', message: '暂不修改' }],
        order_decisions: {
          dalton_company_task_write: { type: 'reject', message: '暂不修改' },
        },
      });
    }
  });
});
