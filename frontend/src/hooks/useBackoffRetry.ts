import { useCallback, useEffect, useRef, useState } from "react";
import { backoffDelayMs, onWake } from "@/utils/polling";

/**
 * Retry a failed load with backoff (10 s doubling to 5 min), and right away
 * when the tab becomes visible or the browser comes back online.
 *
 * `failed`: the load failed and may be retried (not a 404/403…).
 * `succeeded`: the data is there — resets the backoff.
 * Returns the current delay (for the message) and a manual `retryNow`.
 */
export function useBackoffRetry(
  failed: boolean,
  succeeded: boolean,
  retry: () => void,
): { delayMs: number; retryNow: () => void } {
  const [attempt, setAttempt] = useState(0);
  // Adjusted during render rather than in an effect.
  if (succeeded && attempt !== 0) setAttempt(0);

  const retryRef = useRef(retry);
  useEffect(() => {
    retryRef.current = retry;
  });

  const delayMs = backoffDelayMs(attempt);

  useEffect(() => {
    if (!failed) return;
    const fire = () => {
      setAttempt((a) => a + 1);
      retryRef.current();
    };
    const timer = setTimeout(fire, delayMs);
    const off = onWake(fire);
    return () => {
      clearTimeout(timer);
      off();
    };
  }, [failed, delayMs]);

  const retryNow = useCallback(() => retryRef.current(), []);
  return { delayMs, retryNow };
}
