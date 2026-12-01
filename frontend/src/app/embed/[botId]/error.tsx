"use client";

import { useEffect } from "react";
import { AlertCircle, RotateCcw } from "lucide-react";

export default function EmbedWidgetError({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  useEffect(() => {
    console.error("[EmbedWidgetError]", error);
  }, [error]);

  return (
    <div
      role="alert"
      className="flex h-dvh w-full flex-col items-center justify-center bg-white dark:bg-neutral-950 p-6 text-center"
    >
      <div className="size-10 rounded-full bg-amber-50 dark:bg-amber-950/50 border border-amber-200 dark:border-amber-900 flex items-center justify-center text-amber-600 dark:text-amber-400 mb-3">
        <AlertCircle className="size-5" />
      </div>
      <h2 className="text-sm font-semibold text-neutral-900 dark:text-neutral-100">
        Chat widget failed to load
      </h2>
      <p className="mt-1.5 max-w-[260px] text-xs text-neutral-500 dark:text-neutral-400 leading-relaxed">
        We ran into a temporary issue loading this assistant. Please try again.
      </p>
      <button
        type="button"
        onClick={reset}
        className="mt-4 inline-flex items-center gap-1.5 rounded-xl bg-neutral-900 dark:bg-white text-white dark:text-neutral-900 px-4 py-2 text-xs font-semibold hover:opacity-90 transition cursor-pointer"
      >
        <RotateCcw className="size-3.5" />
        <span>Reload chat</span>
      </button>
    </div>
  );
}
