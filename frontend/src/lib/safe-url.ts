/**
 * Central URL, redirect, payment-gateway, postMessage origin, and CSP domain
 * validation helpers shared across the Chatty frontend.
 */

const CONTROL_CHAR_RE = /[\u0000-\u001F\u007F]/;
const CSP_FORBIDDEN_CHAR_RE = /[\s;'",<>\\?#@\u0000-\u001F\u007F]/;
const STRICT_DOMAIN_RE = /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/;
const LOCALHOST_RE = /^localhost$/;

export const DEFAULT_PUBLIC_ORIGIN = "https://chatty.personaliai.com";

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

/**
 * Ensures a post-auth `next` redirect target is strictly a relative in-app path.
 * Rejects protocol-relative URLs (//evil.com), backslash prefixes (/\evil.com),
 * full URLs, javascript: URIs, and ASCII control characters.
 */
export function safeRelativePath(
  next: string | null | undefined,
  fallback = "/dashboard",
): string {
  if (typeof next !== "string" || !next) return fallback;
  if (CONTROL_CHAR_RE.test(next)) return fallback;
  if (!/^\/(?!\/|\\)/.test(next)) return fallback;
  try {
    const parsed = new URL(next, "https://chatty.invalid");
    if (parsed.origin !== "https://chatty.invalid") return fallback;
    if (!/^\/(?!\/|\\)/.test(parsed.pathname)) return fallback;
    return `${parsed.pathname}${parsed.search}${parsed.hash}`;
  } catch {
    return fallback;
  }
}

/**
 * Validates an OAuth redirect_uri / redirect_url per RFC 8252:
 * allows https: origins or loopback http: (localhost, 127.0.0.1, [::1]).
 */
export function isSafeOAuthRedirectUrl(url: string | null | undefined): boolean {
  if (typeof url !== "string") return false;
  if (CONTROL_CHAR_RE.test(url)) return false;
  const trimmed = url.trim();
  if (!trimmed || trimmed.startsWith("//")) return false;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol === "https:") {
      return Boolean(parsed.hostname);
    }
    if (parsed.protocol === "http:") {
      const host = parsed.hostname.toLowerCase();
      return host === "localhost" || host === "127.0.0.1" || host === "[::1]";
    }
    return false;
  } catch {
    return false;
  }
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

/**
 * Validates and normalizes a tenant `allowed_domains` entry before interpolating
 * it into a `Content-Security-Policy: frame-ancestors ...` header.
 * Rejects any input with whitespace, semicolons, quotes, control chars, or
 * invalid hostname syntax to prevent CSP header injection.
 */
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
    // Strip optional trailing slash only (reject arbitrary paths/fragments)
    candidate = candidate.replace(/\/+$/, "");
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

/**
 * Builds the value for CSP `frame-ancestors` from a bot's `allowed_domains`.
 * Returns '*' when no allowlist is configured, or `'self' ...` with strictly
 * validated origins when configured.
 */
export function buildFrameAncestors(
  domains: readonly string[] | null | undefined,
): string {
  if (!domains || domains.length === 0) return "*";
  const parts = new Set<string>(["'self'"]);
  for (const raw of domains) {
    const clean = sanitizeAllowedDomainForCsp(raw);
    if (!clean) continue;
    if (clean === "localhost" || clean.startsWith("localhost:")) {
      parts.add(`http://${clean}`);
      parts.add(`https://${clean}`);
    } else {
      parts.add(`https://${clean}`);
      parts.add(`https://*.${clean}`);
    }
  }
  return Array.from(parts).join(" ");
}

/**
 * Resolves the embedding parent frame's origin safely without throwing.
 * Checks same-origin parent first, then falls back to parsing `document.referrer`.
 */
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

/**
 * Checks whether an incoming MessageEvent origin matches any valid domain in a
 * bot's `allowed_domains` list (exact hostname or subdomain match).
 */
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

/**
 * Validates whether an incoming `postMessage` origin is authorized to interact
 * with the embedded widget.
 */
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

/**
 * Resolves the canonical public origin for server-side redirects and checkout
 * return URLs. Always prefers `NEXT_PUBLIC_SITE_URL` / `NEXT_PUBLIC_APP_URL`
 * and never blindly trusts spoofed `x-forwarded-host` headers in production.
 */
export function resolvePublicOrigin(
  headers: Pick<Headers, "get">,
  fallbackUrl?: string,
  env: Record<string, string | undefined> = typeof process !== "undefined" ? process.env : {},
): string {
  const configured = (env.NEXT_PUBLIC_SITE_URL || env.NEXT_PUBLIC_APP_URL || "").trim();
  if (configured) {
    try {
      const parsed = new URL(configured);
      if (parsed.protocol === "https:" || parsed.protocol === "http:") {
        return parsed.origin;
      }
    } catch {
      // ignore malformed env value
    }
  }

  const rawHost = (headers.get("host") || "").split(",")[0].trim();
  const isValidHost = Boolean(rawHost) && /^[a-zA-Z0-9.-]+(?::\d{1,5})?$/.test(rawHost);
  const hostNameOnly = isValidHost ? rawHost.split(":")[0].toLowerCase() : "";
  const isLoopback = hostNameOnly === "localhost" || hostNameOnly === "127.0.0.1";

  const isProd = env.NODE_ENV === "production";
  if (isProd && !isLoopback) {
    return DEFAULT_PUBLIC_ORIGIN;
  }

  const rawProto = (headers.get("x-forwarded-proto") || "").split(",")[0].trim().toLowerCase();
  const proto = rawProto === "http" || rawProto === "https" ? rawProto : isLoopback ? "http" : "https";

  if (isValidHost) {
    return `${proto}://${rawHost}`;
  }

  if (fallbackUrl) {
    try {
      const parsed = new URL(fallbackUrl);
      if (parsed.protocol === "https:" || parsed.protocol === "http:") {
        return parsed.origin;
      }
    } catch {
      // ignore
    }
  }

  return DEFAULT_PUBLIC_ORIGIN;
}
