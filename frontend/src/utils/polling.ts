/**
 * Shared timing helpers for the live-data polls (private and public maps).
 * Map views are often left open for days on wallboards: polls must survive a
 * bad refresh_interval, hung requests, sleeping tabs and network drops.
 */

/** Default and minimum refresh interval, in seconds. */
export const DEFAULT_REFRESH_S = 300;
export const MIN_REFRESH_S = 30;

/**
 * Sanitized refresh interval in seconds. A missing/NaN/non-positive value
 * falls back to the default (Math.max(NaN, x) is NaN, which would make
 * setInterval fire continuously), and the result is floored at 30 s.
 */
export function refreshSeconds(value: unknown): number {
  const n = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(n) || n <= 0) return DEFAULT_REFRESH_S;
  return Math.max(n, MIN_REFRESH_S);
}

/** Sanitized refresh interval in milliseconds. */
export function refreshMs(value: unknown): number {
  return refreshSeconds(value) * 1000;
}

/** A poll request is abandoned after 80% of the interval, so it never overlaps the next one. */
export function pollTimeoutMs(intervalMs: number): number {
  return Math.round(intervalMs * 0.8);
}

/** Structure refresh cadence in view mode: every N polls or after this long. */
export const STRUCTURE_REFRESH_POLLS = 10;
export const STRUCTURE_REFRESH_MS = 10 * 60 * 1000;

/** Retry delay for a failed map load: 10 s doubling, capped at 5 min. */
export function backoffDelayMs(attempt: number): number {
  return Math.min(10_000 * 2 ** Math.max(0, attempt), 5 * 60_000);
}

/**
 * Call `onWake` when the tab becomes visible again or the browser comes back
 * online (both typically mean the data on screen is stale). Returns the
 * unsubscribe function.
 */
export function onWake(onWake: () => void): () => void {
  const onVisibility = () => {
    if (document.visibilityState === "visible") onWake();
  };
  document.addEventListener("visibilitychange", onVisibility);
  window.addEventListener("online", onWake);
  return () => {
    document.removeEventListener("visibilitychange", onVisibility);
    window.removeEventListener("online", onWake);
  };
}
