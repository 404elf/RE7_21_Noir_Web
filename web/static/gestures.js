// Only the release position commits a play; moving back cancels the drag.
export function gestureAction(dx, dy, touch = false, overTable = false) {
  const lift = touch ? 28 : 24;
  if (Math.hypot(dx, dy) < lift) return null;
  if (overTable) return 'TRUMP';
  if (dx >= (touch ? 96 : 112) && Math.abs(dy) < dx * .55) return 'DISCARD';
  return null;
}
