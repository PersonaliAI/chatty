/**
 * URL, payment-gateway, and postMessage origin validation helpers for the
 * standalone React widget SDK (mirrored from frontend/src/lib/safe-url.ts).
 */

const CONTROL_CHAR_RE = /[\u0000-\u001F\u007F]/;
const CSP_FORBIDDEN_CHAR_RE = /[\s;'",<>\\?#@\u0000-\u001F\u007F]/;
const STRICT_DOMAIN_RE = /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/;
const LOCALHOST_RE = /^localhost$/;

/**
 * Strictly validates that a URL uses http: or https: and is not protocol-relative,
 * control-character polluted, or using an executable/local scheme (javascript:,
 * data:, vbscript:, file:, etc.).
 */
export function isSafeHttpUrl(url: string | null | undefined): boolean {
  if (typeof url !== "string") return false;
  if (CONTROL_CHAR_RE.test(url)) return false;
  const trimmed = url.trim();
  if (!trimmed) return false;
  if (trimmed.startsWith("//") || trimmed.startsWith("\\\\")) return false;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "https:" || parsed.protocol === "http:";
  } catch {
    return false;
  }
}

/**
 * Returns a trimmed safe http(s) URL or null if the URL is invalid/unsafe.
 */
export function getSafeHref(url: string | null | undefined): string | null {
  if (!isSafeHttpUrl(url)) return null;
  return (url as string).trim();
}

export type VerifiedPaymentProvider = "stripe" | "polar" | "lemonsqueezy" | "paypal";

const VERIFIED_STRIPE_HOSTS = new Set(["checkout.stripe.com", "buy.stripe.com"]);
const VERIFIED_POLAR_HOSTS = new Set(["polar.sh", "checkout.polar.sh"]);

/**
 * Returns the verified payment gateway identity ONLY when the checkout URL uses
 * https: and points to a known, authentic payment provider domain.
 */
export function getVerifiedPaymentProvider(
  url: string | null | undefined,
): VerifiedPaymentProvider | null {
  const safe = getSafeHref(url);
  if (!safe) return null;
  try {
    const parsed = new URL(safe);
    if (parsed.protocol !== "https:") return null;
    const host = parsed.hostname.toLowerCase();
    if (VERIFIED_STRIPE_HOSTS.has(host)) return "stripe";
    if (VERIFIED_POLAR_HOSTS.has(host)) return "polar";
    if (host === "lemonsqueezy.com" || host.endsWith(".lemonsqueezy.com")) return "lemonsqueezy";
    if (
      host === "paypal.com" ||
      host === "sandbox.paypal.com" ||
      host.endsWith(".paypal.com")
    ) {
      return "paypal";
    }
    return null;
  } catch {
    return null;
  }
}

export function isVerifiedPaymentUrl(url: string | null | undefined): boolean {
  return getVerifiedPaymentProvider(url) !== null;
}

export function sanitizeAllowedDomainForCsp(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!trimmed || trimmed.length > 253) return null;
  if (CSP_FORBIDDEN_CHAR_RE.test(trimmed)) return null;

  let candidate = trimmed.toLowerCase();
  if (/^https?:\/\//.test(candidate)) {
    try {
      const parsed = new URL(candidate);
      if (parsed.protocol !== "https:" && parsed.protocol !== "http:") return null;
      if (parsed.username || parsed.password) return null;
      candidate = parsed.port ? `${parsed.hostname}:${parsed.port}` : parsed.hostname;
    } catch {
      return null;
    }
  } else {
    let end = candidate.length;
    while (end > 0 && candidate.charCodeAt(end - 1) === 47) {
      end -= 1;
    }
    candidate = end === candidate.length ? candidate : candidate.slice(0, end);
    if (candidate.includes("/")) return null;
  }

  if (candidate.startsWith("*.")) {
    candidate = candidate.slice(2);
  }
  if (candidate.includes("*")) return null;

  let host = candidate;
  let port = "";
  const colonIdx = candidate.lastIndexOf(":");
  if (colonIdx !== -1) {
    host = candidate.slice(0, colonIdx);
    port = candidate.slice(colonIdx + 1);
    if (!/^\d{1,5}$/.test(port)) return null;
    const portNum = Number.parseInt(port, 10);
    if (!Number.isFinite(portNum) || portNum < 1 || portNum > 65535) return null;
  }

  if (!STRICT_DOMAIN_RE.test(host) && !LOCALHOST_RE.test(host)) {
    return null;
  }

  return port ? `${host}:${port}` : host;
}

export function resolveParentOrigin(): string | null {
  if (typeof window === "undefined") return null;
  if (window.parent === window) {
    return window.location.origin && window.location.origin !== "null"
      ? window.location.origin
      : null;
  }
  try {
    const parentOrigin = window.parent?.location?.origin;
    if (parentOrigin && parentOrigin !== "null") {
      return parentOrigin;
    }
  } catch {
    // Cross-origin parent throws SecurityError — expected; check referrer next.
  }
  if (typeof document !== "undefined" && document.referrer) {
    try {
      const parsed = new URL(document.referrer);
      if (
        (parsed.protocol === "https:" || parsed.protocol === "http:") &&
        parsed.origin !== "null"
      ) {
        return parsed.origin;
      }
    } catch {
      // Malformed referrer
    }
  }
  return null;
}

export function originMatchesAllowedDomains(
  origin: string,
  allowedDomains: readonly string[],
): boolean {
  if (!origin || origin === "null") return false;
  let parsedOrigin: URL;
  try {
    parsedOrigin = new URL(origin);
    if (parsedOrigin.protocol !== "https:" && parsedOrigin.protocol !== "http:") {
      return false;
    }
  } catch {
    return false;
  }
  const originHost = parsedOrigin.hostname.toLowerCase();
  const originHostPort = parsedOrigin.port ? `${originHost}:${parsedOrigin.port}` : originHost;

  for (const raw of allowedDomains) {
    const clean = sanitizeAllowedDomainForCsp(raw);
    if (!clean) continue;
    if (clean.includes(":")) {
      if (originHostPort === clean) return true;
    } else if (originHost === clean || originHost.endsWith(`.${clean}`)) {
      return true;
    }
  }
  return false;
}

export function isOriginAllowedForEmbed(
  origin: string,
  ownOrigin: string,
  parentOrigin: string | null,
  allowedDomains: readonly string[] = [],
): boolean {
  if (!origin || origin === "null") return false;
  if (ownOrigin && origin === ownOrigin) return true;
  if (allowedDomains.length > 0) {
    return originMatchesAllowedDomains(origin, allowedDomains);
  }
  if (parentOrigin && origin === parentOrigin) return true;
  return false;
}
