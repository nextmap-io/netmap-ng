import type { ReactNode } from "react";
import { ErrorBoundary } from "../Layout/ErrorBoundary";
import { BUTTON_SM } from "../Editor/ui";

interface GraphBoundaryProps {
  /** The link shown: another link clears the error. */
  resetKey: string;
  onClose: () => void;
  children: ReactNode;
}

/** A crashing graph panel degrades to one line; the map stays up. */
export function GraphBoundary({ resetKey, onClose, children }: GraphBoundaryProps) {
  return (
    <ErrorBoundary
      area="the traffic graph"
      resetKey={resetKey}
      fallback={() => (
        <div
          role="alert"
          className="absolute bottom-0 left-0 right-0 z-20 bg-card border-t border-border px-4 py-3 flex items-center justify-between gap-3"
        >
          <p className="text-base text-foreground">
            Graph unavailable.{" "}
            <span className="text-sm text-muted-foreground">The map keeps updating.</span>
          </p>
          <button type="button" onClick={onClose} className={BUTTON_SM}>
            Close
          </button>
        </div>
      )}
    >
      {children}
    </ErrorBoundary>
  );
}
