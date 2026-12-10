/**
 * The card state for a direct MCP tool call stopped for approval. Both
 * projections build it from the same action request so a reload renders the
 * card the live stream did.
 */

import streamParts from 'virtual:packs/chatStream';
import { mergeFields } from '@/packs/merge';
import type { PackApprovalFields } from '@/packs/wire';
import type { ToolApprovalState } from '@/types/chat';
import type { ActionRequest } from '@/types/sse';
import { isDirectToolName, parseDirectToolName } from '../../utils/directTools';

// DALTON-HOOK(notify-routes): conversational Feishu notify actions reuse the tool approval card.
// DALTON-HOOK(report-delivery): report_profile confirmation card reuses the same approval card & confirm_token flow.
// DALTON-HOOK(company-tasks-cos): company agent task write confirmation card reuses tool approval & confirm_token flow.
export const DALTON_NOTIFY_APPROVAL_TYPES = new Set([
  'dalton_notify_set_route',
  'dalton_notify_add_personal_target',
  'dalton_notify_test',
  'dalton_notify_update',
  'dalton_report_delivery_set',
  'dalton_company_task_write',
  // DALTON-HOOK(mandate): odds hurdle change card (before / after) reuses the approval card & confirm_token flow.
  'dalton_mandate_set',
  // DALTON-HOOK(card-push): card push from a chat (sender, targets, plain-text preview) reuses the approval card & confirm_token flow.
  'dalton_card_push',
  // DALTON-HOOK(cos-workspace-switches): workspace auto-filing / team memory switch card reuses the approval card & confirm_token flow.
  'dalton_workspace_setting',
  // DALTON-HOOK(account-defaults): account default model / effort / search engine card (before → after) reuses the approval card & confirm_token flow.
  'dalton_account_defaults',
]);

// DALTON-HOOK(personal-integrations): personal calendar/mail writes & Google MCP form elicitation cards.
export const DALTON_INTEGRATION_APPROVAL_TYPES = new Set([
  'dalton_google_mcp_elicitation',
  'dalton_calendar_create_event',
  'dalton_calendar_update_event',
  'dalton_calendar_delete_event',
  'dalton_mail_create_draft',
  'dalton_mail_send',
]);

const daltonConfirmTokens = new Map<string, string>();

export function isDaltonNotifyApprovalRequest(request: ActionRequest | undefined): boolean {
  return !!request?.type && DALTON_NOTIFY_APPROVAL_TYPES.has(request.type);
}

export function isDaltonIntegrationApprovalRequest(request: ActionRequest | undefined): boolean {
  return !!request?.type && DALTON_INTEGRATION_APPROVAL_TYPES.has(request.type);
}

export function getDaltonConfirmToken(
  approvalId: string,
  interruptId: string,
  index: number,
): string | undefined {
  return (
    daltonConfirmTokens.get(approvalId)
    ?? daltonConfirmTokens.get(`${interruptId}#${index}`)
    ?? (index === 0 ? daltonConfirmTokens.get(interruptId) : undefined)
  );
}

/** What each pack carries from a stopped call's request onto its card, in pack order. */
function packApprovalFields(request: ActionRequest): PackApprovalFields {
  return mergeFields('approval fields', streamParts.map(({ pack, part }) => [pack, part.approvalFields?.(request)] as const));
}

/**
 * Whether a pack takes the interrupt as a stopped call of its own. A claim
 * only routes it to a card: the card still asks the person, and nothing here
 * can answer it.
 */
function packClaims(kind: string | undefined, request: ActionRequest | undefined): boolean {
  return streamParts.some(({ part }) => part.claimsInterrupt?.(kind, request) === true);
}

/**
 * Whether an interrupt's first action request is a stopped tool call.
 *
 * A direct MCP name is the original signal and still the common one. A keyed
 * request is also one whatever it is named: a gate raises its own interrupt,
 * and a keyed request that fell past every branch would leave a call waiting
 * with no card to answer it. A pack may claim more.
 */
export function isToolApprovalRequest(request: ActionRequest | undefined): boolean {
  if (!request) return false;
  return (
    isDirectToolName(request.name)
    || isDaltonNotifyApprovalRequest(request) // DALTON-HOOK(notify-routes)
    || isDaltonIntegrationApprovalRequest(request) // DALTON-HOOK(personal-integrations)
    || !!request.attempt_id
    || packClaims(undefined, request)
  );
}

/**
 * The same question asked of a whole interrupt. A gate names what it raised,
 * which settles the routing even for a call that went out under a name and a
 * shape this build has never seen, whether or not the build carries the pack
 * whose gate it is: unclaimed, it gets the generic card with the tool's name
 * and arguments rather than none.
 */
export function isToolApprovalInterrupt(
  kind: string | undefined,
  request: ActionRequest | undefined,
): boolean {
  return (kind !== undefined && !!request?.name) || isToolApprovalRequest(request) || packClaims(kind, request);
}

export function buildToolApprovalState(
  request: ActionRequest,
  interruptId: string | undefined,
  actionIndex: number,
  actionCount: number,
): ToolApprovalState {
  // DALTON-HOOK(notify-routes): use request.name for title, fallback to request.type, and keep confirm_token for Dalton notify cards.
  // DALTON-HOOK(personal-integrations): also carry confirm_token and personal-integration L1/L2/elicitation metadata.
  const name = request.name || request.type || '';
  const parsed = parseDirectToolName(name) || { server: '', tool: name };
  const isDaltonIntegration = isDaltonIntegrationApprovalRequest(request);
  const confirmToken =
    (isDaltonNotifyApprovalRequest(request) || isDaltonIntegration)
    && typeof request.confirm_token === 'string'
    && request.confirm_token
      ? request.confirm_token
      : undefined;
  if (interruptId) {
    const slotKey = `${interruptId}#${actionIndex}`;
    if (confirmToken) {
      daltonConfirmTokens.set(slotKey, confirmToken);
      if (actionCount <= 1 && actionIndex === 0) {
        daltonConfirmTokens.set(interruptId, confirmToken);
      }
    } else {
      daltonConfirmTokens.delete(slotKey);
      if (actionCount <= 1 && actionIndex === 0) {
        daltonConfirmTokens.delete(interruptId);
      }
    }
  }
  return {
    toolName: name,
    server: parsed.server,
    tool: parsed.tool,
    args: request.args && typeof request.args === 'object' ? request.args : {},
    interruptId,
    actionIndex,
    actionCount,
    toolCallId: request.tool_call_id,
    attemptId: request.attempt_id,
    // Before the status, so no pack's fields can mark a call answered.
    ...packApprovalFields(request),
    status: 'pending',
    reason: null,
    ...(confirmToken ? { confirmToken } : {}), // DALTON-HOOK(notify-routes)
    // DALTON-HOOK(personal-integrations): attach L1/L2/elicitation metadata onto ToolApprovalState
    ...(isDaltonIntegration
      ? {
          actionType: request.type,
          approvalId: request.approval_id,
          payloadSha256: request.payload_sha256,
          requiresSecondConfirm: request.requires_second_confirm,
          riskLevel: request.risk_level,
          inputRequests: request.input_requests,
          webApprovalUrl: request.web_approval_url,
        }
      : {}),
  };
}

/**
 * Where one stopped call's verdict is looked up, decided once when the
 * interrupt is read rather than rebuilt from a card id's `#N` suffix.
 *
 * A keyed request is answered by the attempt it names, which is true however
 * the interrupt was re-raised or re-ordered. Position is the fallback for a
 * request that carried no attempt, and for a keyed one whose resume predates
 * the map.
 */
// DALTON-HOOK(notify-routes): carry confirmToken on DecisionTarget for Dalton notify cards.
export type DecisionTarget =
  | { kind: 'attempt'; attemptId: string; index: number; confirmToken?: string }
  | { kind: 'position'; index: number; confirmToken?: string };

/**
 * One card per stopped call, keyed so the two projections agree.
 *
 * A turn that places two orders arrives as ONE interrupt carrying both action
 * requests, and the resume must answer every one of them. Rendering only the
 * first left the second call invisible and the resume short a decision, which
 * the server rejects outright.
 */
export function toolApprovalCards(
  actionRequests: ActionRequest[],
  interruptId: string | undefined,
  fallbackId: string,
): Array<{ proposalId: string; target: DecisionTarget; state: ToolApprovalState }> {
  const base = interruptId || fallbackId;
  // DALTON-HOOK(notify-routes): key Dalton notify requests so paused history replay arms the answer board.
  // DALTON-HOOK(personal-integrations): key personal-integration requests by approval_id or type too.
  return actionRequests.map((request, index) => {
    const attemptId =
      request.attempt_id
      || (isDaltonNotifyApprovalRequest(request) ? request.type : undefined)
      || (isDaltonIntegrationApprovalRequest(request) ? (request.approval_id || request.type) : undefined);
    const proposalId = actionRequests.length > 1 ? `${base}#${index}` : base;
    const state = buildToolApprovalState(request, interruptId, index, actionRequests.length);
    if (state.confirmToken) {
      daltonConfirmTokens.set(proposalId, state.confirmToken);
      daltonConfirmTokens.set(`${base}#${index}`, state.confirmToken);
    } else {
      daltonConfirmTokens.delete(proposalId);
      daltonConfirmTokens.delete(`${base}#${index}`);
    }
    return {
      proposalId,
      target: attemptId
        ? {
            kind: 'attempt',
            attemptId,
            index,
            ...(state.confirmToken ? { confirmToken: state.confirmToken } : {}),
          }
        : {
            kind: 'position',
            index,
            ...(state.confirmToken ? { confirmToken: state.confirmToken } : {}),
          },
      state,
    };
  });
}

/**
 * The verdict to write on the cards of an interrupt that stopped several calls,
 * or null for an interrupt that stopped one, whose own verdict is knowable.
 *
 * A resume persists one answer per interrupt, never one per call: approving
 * AAPL and rejecting MSFT records exactly what rejecting both records (see
 * `hitl_answers` in the server's `process_hitl_response`). No reject in a batch
 * is attributable to a particular call, so these cards read approved instead of
 * taking the interrupt-level verdict onto every one of them. The other floor
 * puts a rejected badge on an order that is executing, and a user who reads
 * that places it a second time. It is a floor, not evidence: only a
 * per-decision record on the resume turn can replace it with the truth.
 *
 * That record is `hitl_decisions`, read by `resolveApprovalDecision`. This
 * floor is what a thread persisted before the server kept it still gets.
 */
export function batchToolApprovalFields(
  cardCount: number,
): { status: 'approved'; reason: null } | null {
  return cardCount > 1 ? { status: 'approved', reason: null } : null;
}

/** One entry of the resume's `hitl_decisions`, in the shape the server records
 *  a `HITLDecision` in: the verdict, plus the user's own message if they gave
 *  one. */
export interface HitlDecision {
  type?: string;
  message?: string | null;
}

/**
 * The per-interrupt decision lists a resume turn recorded, or undefined for a
 * thread persisted before the server kept them.
 */
export function readHitlDecisions(
  metadata: Record<string, unknown> | undefined,
): Record<string, HitlDecision[]> | undefined {
  const raw = metadata?.hitl_decisions;
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined;
  return raw as Record<string, HitlDecision[]>;
}

/**
 * The verdicts a resume turn recorded per order attempt, keyed by attempt id.
 *
 * This is the record that survives everything position cannot: a batch whose
 * cards were re-raised onto another bubble, a turn whose interrupt stopped
 * more calls than the one the user answered, an order retried under a fresh
 * attempt. Undefined for a thread whose resume recorded none, which is every
 * thread from before the ledger and every resume that answered no order.
 */
export function readOrderDecisions(
  metadata: Record<string, unknown> | undefined,
): Record<string, HitlDecision> | undefined {
  const raw = metadata?.order_decisions;
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined;
  return raw as Record<string, HitlDecision>;
}

/**
 * What one resume recorded, as the two shapes the wire carries. Either the
 * whole replay's accumulated evidence or a single resume's metadata can answer
 * these, which is why both settlement paths share one resolver.
 */
export interface DecisionLookup {
  /** `hitl_decisions[interruptId]`: slot i answers action request i. */
  positional: HitlDecision[] | undefined;
  /** `order_decisions`: the verdict for one attempt, whatever slot it sat in. */
  attempt: (attemptId: string) => HitlDecision | undefined;
}

/**
 * One card's own verdict, or null when the resume recorded none.
 *
 * Keyed first, then positional: this is the evidence `batchToolApprovalFields`
 * says can replace its floor, so a mixed batch replays each call the way the
 * user answered it, reject reason included.
 */
export function resolveApprovalDecision(
  target: DecisionTarget,
  lookup: DecisionLookup,
): { status: 'approved' | 'rejected'; reason: string | null } | null {
  const keyed = target.kind === 'attempt' ? lookup.attempt(target.attemptId) : undefined;
  return orderDecisionFields(keyed) ?? orderDecisionFields(lookup.positional?.[target.index]);
}

/** One decision read as card fields, whichever record it came out of: the
 *  positional list, or the map keyed by attempt id. */
export function orderDecisionFields(
  decision: HitlDecision | undefined,
): { status: 'approved' | 'rejected'; reason: string | null } | null {
  if (!decision || (decision.type !== 'approve' && decision.type !== 'reject')) {
    return null;
  }
  const rejected = decision.type === 'reject';
  const message = typeof decision.message === 'string' ? decision.message.trim() : '';
  return { status: rejected ? 'rejected' : 'approved', reason: rejected && message ? message : null };
}
