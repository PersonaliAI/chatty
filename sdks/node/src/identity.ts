import { createHmac, timingSafeEqual } from "node:crypto";
import type {
  IdentityTokenClaims,
  IdentityTokenProfile,
  MintIdentityTokenOptions,
  ScalarAttributeValue,
} from "./types.js";

const MAX_TTL_SECONDS = 300;
const MAX_PROFILE_BYTES = 8192;
const MAX_CUSTOM_ATTRIBUTES = 30;
const ATTR_KEY_RE = /^[a-zA-Z][a-zA-Z0-9_]{0,63}$/;

export const RESERVED_ATTRIBUTE_KEYS = new Set<string>([
  "role",
  "roles",
  "permissions",
  "token",
  "secret",
  "password",
  "user_id",
  "bot_id",
  "contact_id",
  "identity_verified",
  "session_id",
]);

function encodeBase64Url(input: string | Buffer): string {
  return Buffer.from(input).toString("base64url");
}

function validateCustomAttributes(
  attrs: Record<string, ScalarAttributeValue>,
): Record<string, ScalarAttributeValue> {
  if (attrs === null || typeof attrs !== "object" || Array.isArray(attrs)) {
    throw new RangeError("customAttributes must be a plain object");
  }
  const keys = Object.keys(attrs);
  if (keys.length > MAX_CUSTOM_ATTRIBUTES) {
    throw new RangeError(`customAttributes cannot exceed ${MAX_CUSTOM_ATTRIBUTES} keys`);
  }
  const clean: Record<string, ScalarAttributeValue> = {};
  for (const key of keys) {
    if (!ATTR_KEY_RE.test(key) || RESERVED_ATTRIBUTE_KEYS.has(key.toLowerCase())) {
      throw new RangeError(`Reserved or invalid custom attribute key: "${key}"`);
    }
    const val = attrs[key];
    if (val === undefined) {
      continue;
    }
    if (val !== null) {
      const t = typeof val;
      if (t === "string") {
        if ((val as string).length > 500) {
          throw new RangeError(`Custom attribute "${key}" exceeds 500 character limit`);
        }
      } else if (t === "number") {
        if (!Number.isFinite(val as number)) {
          throw new RangeError(`Custom attribute "${key}" must be a finite number`);
        }
      } else if (t !== "boolean") {
        throw new RangeError(
          `Custom attribute "${key}" must be a scalar (string, number, boolean, or null)`,
        );
      }
    }
    clean[key] = val;
  }
  return clean;
}

/**
 * Mint an HS256 Contact Identity JWT matching Chatty's `POST /api/widget/identity` contract.
 *
 * Enforces:
 *  - `aud: "chatty:<botId>"`
 *  - `iss: "chatty-customer"`
 *  - `exp <= iat + 300` (integer Unix timestamps)
 *  - Strict scalar validation on `profile.custom_attributes` and <= 8 KB serialized profile size
 */
export function mintIdentityToken(options: MintIdentityTokenOptions): string {
  const botId = String(options?.botId ?? "").trim();
  if (!botId) {
    throw new RangeError("botId is required");
  }
  const signingSecret = String(options?.signingSecret ?? "");
  if (!signingSecret) {
    throw new RangeError("signingSecret is required");
  }
  const userId = String(options?.userId ?? "").trim();
  if (!userId || userId.length > 200) {
    throw new RangeError("userId must be a non-empty string of at most 200 characters");
  }

  const ttl = options.ttlSeconds ?? MAX_TTL_SECONDS;
  if (!Number.isInteger(ttl) || ttl < 1 || ttl > MAX_TTL_SECONDS) {
    throw new RangeError(`ttlSeconds must be an integer between 1 and ${MAX_TTL_SECONDS}`);
  }

  const iat =
    options.issuedAt !== undefined ? Math.floor(options.issuedAt) : Math.floor(Date.now() / 1000);
  if (!Number.isInteger(iat) || iat <= 0) {
    throw new RangeError("issuedAt must be a positive Unix timestamp in seconds");
  }

  const profile: IdentityTokenProfile = {};
  for (const [optKey, claimKey, maxLen] of [
    ["name", "name", 200],
    ["email", "email", 200],
    ["phone", "phone", 200],
    ["avatarUrl", "avatar_url", 2048],
  ] as const) {
    const rawVal = options[optKey];
    if (rawVal !== undefined && rawVal !== null) {
      if (typeof rawVal !== "string" || rawVal.length > maxLen) {
        throw new RangeError(`${optKey} must be a string of at most ${maxLen} characters`);
      }
      if (optKey === "avatarUrl" && rawVal.length > 0 && !rawVal.startsWith("https://")) {
        throw new RangeError("avatarUrl must use https://");
      }
      profile[claimKey] = rawVal;
    }
  }

  if (options.customAttributes !== undefined) {
    profile.custom_attributes = validateCustomAttributes(options.customAttributes);
  }

  if (Object.keys(profile).length > 0) {
    const profileBytes = Buffer.byteLength(JSON.stringify(profile), "utf8");
    if (profileBytes > MAX_PROFILE_BYTES) {
      throw new RangeError(`Serialized profile exceeds ${MAX_PROFILE_BYTES} byte limit`);
    }
  }

  const claims: IdentityTokenClaims = {
    sub: userId,
    aud: `chatty:${botId}`,
    iss: "chatty-customer",
    iat,
    exp: iat + ttl,
  };
  if (Object.keys(profile).length > 0) {
    claims.profile = profile;
  }

  const headerPart = encodeBase64Url(JSON.stringify({ alg: "HS256", typ: "JWT" }));
  const payloadPart = encodeBase64Url(JSON.stringify(claims));
  const signingInput = `${headerPart}.${payloadPart}`;
  const signature = createHmac("sha256", signingSecret)
    .update(signingInput, "utf8")
    .digest("base64url");

  return `${signingInput}.${signature}`;
}

/**
 * Verify an HS256 Contact Identity JWT locally using constant-time HMAC comparison.
 */
export function verifyIdentityToken(
  token: string,
  signingSecret: string,
  botId: string,
  nowSeconds?: number,
): IdentityTokenClaims {
  const parts = String(token || "").split(".");
  if (parts.length !== 3) {
    throw new Error("Invalid JWT structure");
  }
  const [headerB64, payloadB64, sigB64] = parts as [string, string, string];
  const header = JSON.parse(Buffer.from(headerB64, "base64url").toString("utf8")) as {
    alg?: string;
  };
  if (header.alg !== "HS256") {
    throw new Error(`Unsupported JWT algorithm: ${String(header.alg)}`);
  }

  const expectedSig = createHmac("sha256", signingSecret)
    .update(`${headerB64}.${payloadB64}`, "utf8")
    .digest();
  const actualSig = Buffer.from(sigB64, "base64url");
  if (expectedSig.length !== actualSig.length || !timingSafeEqual(expectedSig, actualSig)) {
    throw new Error("Invalid JWT signature");
  }

  const claims = JSON.parse(
    Buffer.from(payloadB64, "base64url").toString("utf8"),
  ) as IdentityTokenClaims;
  const now = nowSeconds ?? Math.floor(Date.now() / 1000);
  if (claims.iss !== "chatty-customer") {
    throw new Error("Invalid JWT issuer");
  }
  if (claims.aud !== `chatty:${botId}`) {
    throw new Error("Invalid JWT audience");
  }
  if (
    !Number.isInteger(claims.iat) ||
    !Number.isInteger(claims.exp) ||
    claims.exp - claims.iat <= 0 ||
    claims.exp - claims.iat > MAX_TTL_SECONDS ||
    claims.iat > now ||
    claims.exp <= now
  ) {
    throw new Error("Invalid or expired JWT lifetime");
  }
  return claims;
}
