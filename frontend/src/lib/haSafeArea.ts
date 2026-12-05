/**
 * HA 2026.8 iframe safe-area subscription with strict event.source === window.parent verification.
 * Gracefully falls back to CSS env(safe-area-inset-*) on HA 2026.2-2026.7 and :8098 standalone.
 */

export function initHaSafeAreaSubscription(): () => void {
  const root = document.documentElement;
  root.style.setProperty('--sh-safe-top', 'env(safe-area-inset-top, 0px)');
  root.style.setProperty('--sh-safe-right', 'env(safe-area-inset-right, 0px)');
  root.style.setProperty('--sh-safe-bottom', 'env(safe-area-inset-bottom, 0px)');
  root.style.setProperty('--sh-safe-left', 'env(safe-area-inset-left, 0px)');

  if (typeof window === 'undefined' || window.parent === window) {
    return () => {};
  }

  const onMessage = (event: MessageEvent): void => {
    if (event.source !== window.parent) return;
    const data = event.data as Record<string, unknown> | null;
    if (!data || typeof data !== 'object') return;

    const props = data.properties as Record<string, unknown> | undefined;
    const insets = (data.safeAreaInsets ?? props?.safeAreaInsets) as
      | Record<string, unknown>
      | undefined;
    if (!insets || typeof insets !== 'object') return;

    if (typeof insets.top === 'number' && Number.isFinite(insets.top) && insets.top >= 0) {
      root.style.setProperty('--sh-safe-top', `${insets.top}px`);
    }
    if (typeof insets.right === 'number' && Number.isFinite(insets.right) && insets.right >= 0) {
      root.style.setProperty('--sh-safe-right', `${insets.right}px`);
    }
    if (typeof insets.bottom === 'number' && Number.isFinite(insets.bottom) && insets.bottom >= 0) {
      root.style.setProperty('--sh-safe-bottom', `${insets.bottom}px`);
    }
    if (typeof insets.left === 'number' && Number.isFinite(insets.left) && insets.left >= 0) {
      root.style.setProperty('--sh-safe-left', `${insets.left}px`);
    }
  };

  window.addEventListener('message', onMessage);
  window.parent.postMessage(
    { type: 'home-assistant/subscribe-properties', handleSafeArea: true },
    '*'
  );

  return () => {
    window.removeEventListener('message', onMessage);
  };
}
