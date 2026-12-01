"use client";

import { useEffect } from "react";
import { usePathname } from "next/navigation";
import { isSupported, getAnalytics } from "firebase/analytics";
import { firebaseApp } from "@/lib/firebase";

const ANALYTICS_CONSENT_KEY = "chatty_analytics_consent";

function isAnalyticsExcludedPath(pathname: string | null): boolean {
  if (!pathname) return false;
  const normalized = pathname.toLowerCase();
  return (
    normalized === "/embed" ||
    normalized.startsWith("/embed/") ||
    normalized === "/kb" ||
    normalized.startsWith("/kb/")
  );
}

function hasAnalyticsConsent(): boolean {
  if (typeof window === "undefined") return false;
  try {
    const value = window.localStorage.getItem(ANALYTICS_CONSENT_KEY);
    return value === "granted" || value === "true";
  } catch {
    return false;
  }
}

/**
 * Initializes Firebase Analytics once, client-side only, strictly after the
 * user has opted in (`localStorage.chatty_analytics_consent === "granted"`)
 * and never on customer-facing embedded routes (`/embed/*`) or public
 * knowledge-base portals (`/kb/*`).
 */
export function FirebaseAnalytics() {
  const pathname = usePathname();

  useEffect(() => {
    if (isAnalyticsExcludedPath(pathname)) return;

    let cancelled = false;
    let initialized = false;

    const tryInit = () => {
      if (cancelled || initialized || !hasAnalyticsConsent()) return;
      initialized = true;
      isSupported()
        .then((supported) => {
          if (supported && !cancelled) {
            getAnalytics(firebaseApp);
          }
        })
        .catch(() => {
          // Analytics is optional — never let its failure affect the app.
        });
    };

    tryInit();

    const handleConsentChange = () => tryInit();
    const handleStorage = (event: StorageEvent) => {
      if (event.key === ANALYTICS_CONSENT_KEY || event.key === null) {
        tryInit();
      }
    };

    window.addEventListener("chatty:analytics-consent", handleConsentChange);
    window.addEventListener("storage", handleStorage);

    return () => {
      cancelled = true;
      window.removeEventListener("chatty:analytics-consent", handleConsentChange);
      window.removeEventListener("storage", handleStorage);
    };
  }, [pathname]);

  return null;
}
