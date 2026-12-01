"use client";

import React from "react";
import { AlertTriangle, RotateCcw } from "lucide-react";

export interface ChattyErrorBoundaryFallbackProps {
  error: Error;
  reset: () => void;
}

export interface ChattyErrorBoundaryProps {
  children: React.ReactNode;
  /** Optional custom fallback element or render function. */
  fallback?: React.ReactNode | ((props: ChattyErrorBoundaryFallbackProps) => React.ReactNode);
  /** Short title shown in the default fallback UI. */
  title?: string;
  /** Helpful explanation shown in the default fallback UI. */
  description?: string;
  /** Changing this key resets any caught error state (e.g. active dashboard tab). */
  resetKey?: string | number;
  /** Compact variant suitable for embedded widgets or narrow cards. */
  compact?: boolean;
  /** Optional callback for external error reporting/telemetry. */
  onError?: (error: Error, errorInfo: React.ErrorInfo) => void;
}

interface ChattyErrorBoundaryState {
  error: Error | null;
}

/**
 * Reusable React ErrorBoundary that isolates runtime crashes inside individual
 * dashboard tabs, flow editors, or widget panes and offers a one-click recovery.
 */
export class ChattyErrorBoundary extends React.Component<
  ChattyErrorBoundaryProps,
  ChattyErrorBoundaryState
> {
  constructor(props: ChattyErrorBoundaryProps) {
    super(props);
    this.state = { error: null };
  }

  static getDerivedStateFromError(error: Error): ChattyErrorBoundaryState {
    return { error };
  }

  componentDidCatch(error: Error, errorInfo: React.ErrorInfo): void {
    console.error("[ChattyErrorBoundary] Uncaught render error:", error, errorInfo);
    this.props.onError?.(error, errorInfo);
  }

  componentDidUpdate(prevProps: ChattyErrorBoundaryProps): void {
    if (this.state.error && prevProps.resetKey !== this.props.resetKey) {
      this.setState({ error: null });
    }
  }

  reset = (): void => {
    this.setState({ error: null });
  };

  render(): React.ReactNode {
    const { error } = this.state;
    if (!error) {
      return this.props.children;
    }

    const { fallback, title, description, compact } = this.props;
    if (typeof fallback === "function") {
      return fallback({ error, reset: this.reset });
    }
    if (fallback !== undefined) {
      return fallback;
    }

    return (
      <div
        role="alert"
        className={`flex flex-col items-center justify-center text-center ${
          compact
            ? "p-4 min-h-[200px]"
            : "p-8 min-h-[320px] m-4 sm:m-6 rounded-2xl border border-neutral-200 dark:border-neutral-800 bg-white dark:bg-neutral-900 shadow-xs"
        }`}
      >
        <div className="size-11 rounded-full bg-red-50 dark:bg-red-950/50 border border-red-200/80 dark:border-red-900/70 flex items-center justify-center text-red-600 dark:text-red-400 mb-3">
          <AlertTriangle className="size-5" />
        </div>
        <h3 className="text-sm sm:text-base font-semibold text-neutral-900 dark:text-neutral-100">
          {title || "Something went wrong in this section"}
        </h3>
        <p className="mt-1.5 max-w-md text-xs text-neutral-500 dark:text-neutral-400 leading-relaxed">
          {description ||
            "An unexpected rendering error occurred. The rest of your workspace is unaffected — try reloading this section."}
        </p>
        {process.env.NODE_ENV !== "production" && error.message && (
          <pre className="mt-3 max-w-lg overflow-x-auto rounded-lg bg-neutral-100 dark:bg-neutral-950 border border-neutral-200 dark:border-neutral-800 px-3 py-2 text-[11px] font-mono text-red-700 dark:text-red-300 text-left">
            {error.message}
          </pre>
        )}
        <button
          type="button"
          onClick={this.reset}
          className="mt-4 inline-flex items-center gap-1.5 rounded-xl bg-neutral-900 dark:bg-white text-white dark:text-neutral-900 px-4 py-2 text-xs font-semibold hover:opacity-90 active:scale-[0.99] transition cursor-pointer"
        >
          <RotateCcw className="size-3.5" />
          <span>Try again</span>
        </button>
      </div>
    );
  }
}

export default ChattyErrorBoundary;
