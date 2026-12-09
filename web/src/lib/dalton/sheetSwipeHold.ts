import { useRef } from 'react';
import type React from 'react';

/**
 * Props for an upstream `DialogContent` that keep its phone sheet from being
 * swiped away while `busy`. The sheet's swipe listens on its inner scroll
 * area; stopping touches as they pass the sheet on their way down means no
 * drag starts, so the sheet never moves off its place and a refused dismiss
 * cannot leave it half pulled down. A gesture that began while busy stays
 * stopped until its last finger lifts, even if the request ends meanwhile:
 * its moves would otherwise reach the swipe without the start it measures
 * from. Taps and native scrolling still work, since nothing calls
 * preventDefault.
 */
export function useSheetSwipeHold(busy: boolean) {
  const holdingRef = useRef(false);

  const onTouchStartCapture = (event: React.TouchEvent) => {
    // A first finger starts a new gesture; a later one joins the current one.
    if (event.touches.length <= 1) holdingRef.current = busy;
    else if (busy) holdingRef.current = true;
    if (holdingRef.current) event.stopPropagation();
  };
  const onTouchMoveCapture = (event: React.TouchEvent) => {
    if (holdingRef.current) event.stopPropagation();
  };
  const onTouchEndCapture = (event: React.TouchEvent) => {
    if (!holdingRef.current) return;
    event.stopPropagation();
    if (event.touches.length === 0) holdingRef.current = false;
  };

  return {
    onTouchStartCapture,
    onTouchMoveCapture,
    onTouchEndCapture,
    onTouchCancelCapture: onTouchEndCapture,
  };
}
