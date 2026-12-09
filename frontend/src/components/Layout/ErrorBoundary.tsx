import { Component, type ErrorInfo, type ReactNode } from "react";
import { BUTTON } from "../Editor/ui";

interface ErrorBoundaryProps {
  /** Where it broke, for the message: "Something went wrong in <area>." */
  area: string;
  children: ReactNode;
  /** A change (map id, link id…) clears the error and renders the children again. */
  resetKey?: unknown;
  /** Custom fallback; the default is a short message and a Reload button. */
  fallback?: (props: { error: Error; reset: () => void }) => ReactNode;
  /**
   * Wallboards: reload the page by itself after this delay — once the server
   * answers, so an outage does not leave the browser on its own error page.
   */
  autoReloadMs?: number;
  /** Classes of the default fallback's container (replace the centered default). */
  className?: string;
}

interface ErrorBoundaryState {
  error: Error | null;
  resetKey: unknown;
}

/** Retry delay of the auto-reload while the server does not answer. */
const PROBE_RETRY_MS = 30_000;

/**
 * Keeps a render error in one area from blanking the whole page. Logs to the
 * console; the fallback follows the Ledger style (plain text on the ground,
 * one neutral button, no colored box).
 */
export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { error: null, resetKey: this.props.resetKey };
  private reloadTimer: ReturnType<typeof setTimeout> | null = null;

  static getDerivedStateFromError(error: Error): Partial<ErrorBoundaryState> {
    return { error };
  }

  static getDerivedStateFromProps(
    props: ErrorBoundaryProps,
    state: ErrorBoundaryState,
  ): Partial<ErrorBoundaryState> | null {
    if (props.resetKey !== state.resetKey) return { error: null, resetKey: props.resetKey };
    return null;
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error(`[ErrorBoundary] ${this.props.area}:`, error, info.componentStack);
    this.armReload(this.props.autoReloadMs);
  }

  componentDidUpdate(): void {
    if (!this.state.error) this.clearReload();
  }

  componentWillUnmount(): void {
    this.clearReload();
  }

  private clearReload(): void {
    if (this.reloadTimer) clearTimeout(this.reloadTimer);
    this.reloadTimer = null;
  }

  private armReload(delay: number | undefined): void {
    if (!delay || this.reloadTimer) return;
    this.reloadTimer = setTimeout(() => {
      this.reloadTimer = null;
      // Reload only when the app is reachable; otherwise try again later.
      fetch("/", { cache: "no-store" })
        .then((res) => {
          if (res.ok) window.location.reload();
          else this.armReload(PROBE_RETRY_MS);
        })
        .catch(() => this.armReload(PROBE_RETRY_MS));
    }, delay);
  }

  private reset = (): void => {
    this.clearReload();
    this.setState({ error: null });
  };

  render(): ReactNode {
    const { error } = this.state;
    if (!error) return this.props.children;
    if (this.props.fallback) return this.props.fallback({ error, reset: this.reset });

    const minutes = this.props.autoReloadMs ? Math.round(this.props.autoReloadMs / 60_000) : 0;
    return (
      <div role="alert" className={this.props.className ?? "flex items-center justify-center bg-background px-4 py-8"}>
        <div className="max-w-sm">
          <p className="text-base text-foreground">Something went wrong in {this.props.area}.</p>
          <p className="mt-1 text-sm text-muted-foreground">
            {minutes > 0
              ? `The page reloads by itself in ${minutes} min, or reload it now.`
              : "Reload the page to try again."}
          </p>
          <button type="button" onClick={() => window.location.reload()} className={`${BUTTON} mt-3`}>
            Reload
          </button>
        </div>
      </div>
    );
  }
}
