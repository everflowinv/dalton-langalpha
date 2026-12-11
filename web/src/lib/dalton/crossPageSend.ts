/**
 * Module-local handoff table and settlement helpers for cross-page sends
 * (Dashboard, ThreadGallery, MarketView -> ChatView). Functions cannot live in
 * `location.state`, so the sending page parks its composer settle callbacks
 * here and passes only the string token across `navigate()`.
 *
 * A reload or tab close before the target page settles drops this map; the
 * in-flight copy stays in localStorage under the originating composer's key
 * and surfaces as "may already have gone through" on the next visit.
 */

export interface CrossPageSendCallbacks {
  onAccepted?: () => void;
  onNotTaken?: () => void;
}

export interface CrossPageSendOptions extends CrossPageSendCallbacks {
  onHandedOff?: () => void;
}

const parked = new Map<string, CrossPageSendCallbacks>();
let nextSeq = 1;

export function parkCrossPageSend(callbacks: CrossPageSendCallbacks): string {
  const token = `${Date.now().toString(36)}-${nextSeq++}`;
  parked.set(token, callbacks);
  return token;
}

export function takeCrossPageSend(
  token: string | undefined | null,
): CrossPageSendCallbacks | undefined {
  if (!token) return undefined;
  const entry = parked.get(token);
  if (entry) parked.delete(token);
  return entry;
}

/**
 * Hands a composer send across `navigate()`. When `onHandedOff` is present,
 * marks the send handed off and attaches only the string `inFlightSendToken`
 * to navigation state. If `navigate()` throws synchronously, cancels the
 * handoff by removing the token and invoking `onNotTaken` so the draft
 * restores immediately before rethrowing.
 */
export function navigateWithCrossPageSend<S extends Record<string, unknown>>(
  options: CrossPageSendOptions,
  navigate: (to: string, opts?: { state?: unknown }) => void | Promise<void>,
  to: string,
  state: S,
): void {
  if (!options.onHandedOff) {
    navigate(to, { state });
    return;
  }
  options.onHandedOff();
  const inFlightSendToken = parkCrossPageSend({
    onAccepted: options.onAccepted,
    onNotTaken: options.onNotTaken,
  });
  try {
    navigate(to, { state: { ...state, inFlightSendToken } });
  } catch (err) {
    takeCrossPageSend(inFlightSendToken)?.onNotTaken?.();
    throw err;
  }
}

/**
 * Consumes a parked cross-page send token on the target page and returns a
 * runner that injects `{ onAccepted, onHandedOff, onNotTaken }` into the
 * target send call and settles fallback outcomes:
 * - `false` or rejection without an explicit settle -> `onNotTaken`
 * - `true` without `onAccepted`, `onNotTaken`, or an internal retry handoff
 *   (`onHandedOff`) -> `onAccepted`
 */
export function takeCrossPageSendRunner(
  token: string | undefined | null,
): (invoke: (callbacks: CrossPageSendOptions) => Promise<boolean> | boolean) => Promise<boolean> {
  const entry = takeCrossPageSend(token);
  return (invoke) => {
    if (!entry) return Promise.resolve(invoke({}));
    let settled = false;
    let handedOffToRetry = false;
    const callbacks: CrossPageSendOptions = {
      onAccepted: () => {
        settled = true;
        entry.onAccepted?.();
      },
      onHandedOff: () => {
        handedOffToRetry = true;
      },
      onNotTaken: () => {
        settled = true;
        entry.onNotTaken?.();
      },
    };
    let result: Promise<boolean> | boolean;
    try {
      result = invoke(callbacks);
    } catch {
      if (!settled) entry.onNotTaken?.();
      return Promise.resolve(false);
    }
    return Promise.resolve(result).then(
      (sent) => {
        if (!settled) {
          if (sent === false) entry.onNotTaken?.();
          else if (sent === true && !handedOffToRetry) entry.onAccepted?.();
        }
        return sent;
      },
      () => {
        if (!settled) entry.onNotTaken?.();
        return false;
      },
    );
  };
}
