import { createHmac, timingSafeEqual } from "node:crypto";

const MAX_TTL_SECONDS = 300;
const ATTR_KEY_RE = /^[a-zA-Z][a-zA-Z0-9_]{0,63}$/;
const RESERVED_KEYS = new Set([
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

function safeEqual(a, b) {
  const ba = Buffer.from(a, "utf8");
  const bb = Buffer.from(b, "utf8");
  if (ba.length !== bb.length) return false;
  return timingSafeEqual(ba, bb);
}

export function mintIdentityToken({
  botId,
  signingSecret,
  userId,
  email,
  name,
  phone,
  avatarUrl,
  customAttributes,
  ttlSeconds = 300,
  issuedAt,
}) {
  const cleanBotId = String(botId || "").trim();
  if (!cleanBotId) throw new Error("--bot-id is required");
  if (!signingSecret) throw new Error("--secret is required");
  const cleanUserId = String(userId || "").trim();
  if (!cleanUserId || cleanUserId.length > 200) {
    throw new Error("--user-id must be 1-200 characters");
  }
  const ttl = Number(ttlSeconds);
  if (!Number.isInteger(ttl) || ttl < 1 || ttl > MAX_TTL_SECONDS) {
    throw new Error("--ttl must be an integer between 1 and 300");
  }
  const iat = issuedAt !== undefined ? Math.floor(issuedAt) : Math.floor(Date.now() / 1000);

  const profile = {};
  if (name !== undefined) profile.name = String(name);
  if (email !== undefined) profile.email = String(email);
  if (phone !== undefined) profile.phone = String(phone);
  if (avatarUrl !== undefined) {
    if (avatarUrl && !String(avatarUrl).startsWith("https://")) {
      throw new Error("--avatar-url must start with https://");
    }
    profile.avatar_url = String(avatarUrl);
  }
  if (customAttributes && Object.keys(customAttributes).length > 0) {
    const cleanAttrs = {};
    for (const [k, v] of Object.entries(customAttributes)) {
      if (!ATTR_KEY_RE.test(k) || RESERVED_KEYS.has(k.toLowerCase())) {
        throw new Error(`Reserved or invalid custom attribute key: "${k}"`);
      }
      cleanAttrs[k] = v;
    }
    profile.custom_attributes = cleanAttrs;
  }

  const claims = {
    sub: cleanUserId,
    aud: `chatty:${cleanBotId}`,
    iss: "chatty-customer",
    iat,
    exp: iat + ttl,
  };
  if (Object.keys(profile).length > 0) {
    claims.profile = profile;
  }

  const header = { alg: "HS256", typ: "JWT" };
  const hB64 = Buffer.from(JSON.stringify(header), "utf8").toString("base64url");
  const pB64 = Buffer.from(JSON.stringify(claims), "utf8").toString("base64url");
  const sig = createHmac("sha256", signingSecret)
    .update(`${hB64}.${pB64}`, "utf8")
    .digest("base64url");
  return {
    token: `${hB64}.${pB64}.${sig}`,
    header,
    claims,
  };
}

export function decodeJwt(token) {
  const parts = String(token || "").split(".");
  if (parts.length !== 3) {
    throw new Error("Invalid JWT format (expected 3 dot-separated segments)");
  }
  const header = JSON.parse(Buffer.from(parts[0], "base64url").toString("utf8"));
  const claims = JSON.parse(Buffer.from(parts[1], "base64url").toString("utf8"));
  return { header, claims, signature: parts[2] };
}

function decodeStandardKey(secret) {
  const clean = String(secret || "").trim();
  if (clean.startsWith("whsec_")) {
    const b64Part = clean.slice(6);
    if (/^[A-Za-z0-9+/]*={0,2}$/.test(b64Part) && b64Part.length > 0 && b64Part.length % 4 === 0) {
      return Buffer.from(b64Part, "base64");
    }
    return Buffer.from(b64Part, "utf8");
  }
  return Buffer.from(clean, "utf8");
}

export function verifyWebhook({
  rawBody,
  secret,
  signature,
  webhookId,
  timestamp,
  toleranceSeconds = 300,
  nowSeconds,
}) {
  const cleanSecret = String(secret || "").trim();
  if (!cleanSecret) {
    return { valid: false, scheme: "none", reason: "missing_signing_secret" };
  }
  const bodyBuf = Buffer.isBuffer(rawBody) ? rawBody : Buffer.from(String(rawBody ?? ""), "utf8");
  const sigStr = String(signature || "").trim();
  if (!sigStr) {
    return { valid: false, scheme: "none", reason: "missing_signature" };
  }

  // Standard Webhooks mode when webhookId or timestamp or v1,<b64> is present
  if (webhookId || timestamp || sigStr.includes("v1,")) {
    if (!webhookId || !timestamp) {
      return { valid: false, scheme: "standard-webhooks", reason: "missing_webhook_id_or_timestamp" };
    }
    if (!/^-?\d+$/.test(String(timestamp).trim())) {
      return { valid: false, scheme: "standard-webhooks", reason: "invalid_timestamp" };
    }
    const tsInt = Number.parseInt(String(timestamp).trim(), 10);
    const now = nowSeconds !== undefined ? Math.floor(nowSeconds) : Math.floor(Date.now() / 1000);
    if (Math.abs(now - tsInt) > Math.max(0, Number(toleranceSeconds))) {
      return {
        valid: false,
        scheme: "standard-webhooks",
        reason: "timestamp_outside_replay_window",
        webhook_id: webhookId,
        timestamp: tsInt,
      };
    }

    const signed = Buffer.concat([Buffer.from(`${webhookId}.${tsInt}.`, "utf8"), bodyBuf]);
    const decodedKey = decodeStandardKey(cleanSecret);
    const rawKey = Buffer.from(cleanSecret, "utf8");
    const candidates = decodedKey.equals(rawKey) ? [decodedKey] : [decodedKey, rawKey];
    const tokens = sigStr.split(/\s+/).filter(Boolean);

    for (const key of candidates) {
      const expectedB64 = createHmac("sha256", key).update(signed).digest("base64");
      for (const tok of tokens) {
        const comma = tok.indexOf(",");
        if (comma <= 0) continue;
        if (tok.slice(0, comma) === "v1" && safeEqual(tok.slice(comma + 1), expectedB64)) {
          return {
            valid: true,
            scheme: "standard-webhooks",
            reason: "ok",
            webhook_id: webhookId,
            timestamp: tsInt,
          };
        }
      }
    }
    return {
      valid: false,
      scheme: "standard-webhooks",
      reason: "signature_mismatch",
      webhook_id: webhookId,
      timestamp: tsInt,
    };
  }

  // Legacy X-Chatty-Signature (`sha256=<hex>` or bare `<hex>`)
  const providedHex = sigStr.toLowerCase().startsWith("sha256=")
    ? sigStr.slice(7).trim().toLowerCase()
    : sigStr.toLowerCase();
  const expectedHex = createHmac("sha256", Buffer.from(cleanSecret, "utf8"))
    .update(bodyBuf)
    .digest("hex");
  if (safeEqual(providedHex, expectedHex)) {
    return { valid: true, scheme: "legacy-chatty", reason: "ok" };
  }
  return { valid: false, scheme: "legacy-chatty", reason: "signature_mismatch" };
}
