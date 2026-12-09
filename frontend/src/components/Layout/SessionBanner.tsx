import { useMapStore } from "@/hooks/useMapStore";

/**
 * Non-blocking notice shown when a background poll got a 401: the map keeps
 * displaying the last data received (a wallboard is never sent away to the
 * sign-in page on its own).
 */
export function SessionBanner() {
  const expired = useMapStore((s) => s.sessionExpired);
  if (!expired) return null;
  return (
    <div
      role="status"
      className="shrink-0 border-b border-border bg-background px-4 py-1.5 flex flex-wrap items-baseline gap-x-2 text-sm"
    >
      <span className="font-semibold text-warning">Session expired</span>
      <span className="text-foreground-secondary">Live data has stopped; the map shows the last values received.</span>
      <a href="/auth/login" className="text-link hover:underline">
        Sign in again
      </a>
    </div>
  );
}
