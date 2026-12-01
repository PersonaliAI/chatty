"use client";

import { useEffect } from "react";
import Link from "next/link";
import { AlertTriangle, RotateCcw, Home } from "lucide-react";

export default function DashboardError({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  useEffect(() => {
    console.error("[DashboardError]", error);
  }, [error]);

  return (
    <div className="min-h-screen flex items-center justify-center bg-neutral-50 dark:bg-neutral-950 p-6">
      <div
        role="alert"
        className="w-full max-w-md rounded-2xl border border-neutral-200 dark:border-neutral-800 bg-white dark:bg-neutral-900 p-7 text-center shadow-sm"
      >
        <div className="mx-auto size-12 rounded-full bg-red-50 dark:bg-red-950/50 border border-red-200 dark:border-red-900 flex items-center justify-center text-red-600 dark:text-red-400 mb-4">
          <AlertTriangle className="size-5" />
        </div>
        <h2 className="text-base font-bold text-neutral-950 dark:text-white">
          Dashboard encountered an unexpected error
        </h2>
        <p className="mt-2 text-xs text-neutral-500 dark:text-neutral-400 leading-relaxed">
          Your bots and data are safe. Click retry to recover this view, or return to the home page.
        </p>
        {error.digest && (
          <p className="mt-2 text-[10px] font-mono text-neutral-400">
            Reference: {error.digest}
          </p>
        )}
        <div className="mt-5 flex items-center justify-center gap-2.5">
          <button
            type="button"
            onClick={reset}
            className="inline-flex items-center gap-1.5 rounded-xl bg-neutral-950 dark:bg-white text-white dark:text-neutral-950 px-4 py-2 text-xs font-semibold hover:opacity-90 transition cursor-pointer"
          >
            <RotateCcw className="size-3.5" />
            <span>Retry</span>
          </button>
          <Link
            href="/"
            className="inline-flex items-center gap-1.5 rounded-xl border border-neutral-200 dark:border-neutral-800 px-4 py-2 text-xs font-semibold text-neutral-700 dark:text-neutral-200 hover:bg-neutral-100 dark:hover:bg-neutral-800 transition"
          >
            <Home className="size-3.5" />
            <span>Home</span>
          </Link>
        </div>
      </div>
    </div>
  );
}
