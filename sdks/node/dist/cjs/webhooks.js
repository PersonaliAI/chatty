"use strict";
Object.defineProperty(exports, "__esModule", { value: true });
exports.DEFAULT_WEBHOOK_TOLERANCE_SECONDS = void 0;
exports.signStandardWebhook = signStandardWebhook;
exports.verifyWebhookSignature = verifyWebhookSignature;
const node_crypto_1 = require("node:crypto");
exports.DEFAULT_WEBHOOK_TOLERANCE_SECONDS = 300;
function toBuffer(rawBody) {
    if (Buffer.isBuffer(rawBody)) {
        return rawBody;
    }
    if (rawBody instanceof Uint8Array) {
        return Buffer.from(rawBody.buffer, rawBody.byteOffset, rawBody.byteLength);
    }
    return Buffer.from(String(rawBody ?? ""), "utf8");
}
function normalizeHeaders(headers) {
    const out = {};
    if (!headers || typeof headers !== "object") {
        return out;
    }
    for (const [k, v] of Object.entries(headers)) {
        if (v === undefined)
            continue;
        const val = Array.isArray(v) ? (v[0] ?? "") : String(v);
        out[k.toLowerCase()] = val.trim();
    }
    return out;
}
function decodeStandardWebhookKey(secret) {
    const clean = (secret || "").trim();
    if (clean.startsWith("whsec_")) {
        const b64Part = clean.slice(6);
        if (/^[A-Za-z0-9+/]*={0,2}$/.test(b64Part) && b64Part.length > 0 && b64Part.length % 4 === 0) {
            return Buffer.from(b64Part, "base64");
        }
        return Buffer.from(b64Part, "utf8");
    }
    return Buffer.from(clean, "utf8");
}
function safeEqualUtf8(a, b) {
    const bufA = Buffer.from(a, "utf8");
    const bufB = Buffer.from(b, "utf8");
    if (bufA.length !== bufB.length) {
        return false;
    }
    return (0, node_crypto_1.timingSafeEqual)(bufA, bufB);
}
/**
 * Produce Standard Webhooks (`webhook-id`, `webhook-timestamp`, `webhook-signature`) headers.
 */
function signStandardWebhook(options) {
    const bodyBuf = toBuffer(options.rawBody);
    const webhookId = options.webhookId || `msg_${(0, node_crypto_1.randomBytes)(16).toString("hex")}`;
    const timestamp = options.timestamp !== undefined
        ? Math.floor(options.timestamp)
        : Math.floor(Date.now() / 1000);
    const keyBuf = decodeStandardWebhookKey(options.secret);
    const signedContent = Buffer.concat([Buffer.from(`${webhookId}.${timestamp}.`, "utf8"), bodyBuf]);
    const sigB64 = (0, node_crypto_1.createHmac)("sha256", keyBuf).update(signedContent).digest("base64");
    return {
        "webhook-id": webhookId,
        "webhook-timestamp": String(timestamp),
        "webhook-signature": `v1,${sigB64}`,
    };
}
/**
 * Verify a Chatty webhook request signature.
 *
 * Supports BOTH:
 *   1. **Standard Webhooks** (`webhook-id` / `webhook-timestamp` / `webhook-signature: v1,<base64>`)
 *      with replay-window protection (`toleranceSeconds`, default 300s) and `crypto.timingSafeEqual`.
 *   2. **Legacy `X-Chatty-Signature`** (`sha256=<hex>` or bare `<hex>` HMAC-SHA256 over raw body).
 */
function verifyWebhookSignature(options) {
    const secret = String(options?.secret ?? "").trim();
    if (!secret) {
        return { valid: false, scheme: "none", reason: "missing_signing_secret" };
    }
    const bodyBuf = toBuffer(options.rawBody);
    const headers = normalizeHeaders(options.headers);
    const toleranceSeconds = options.toleranceSeconds !== undefined
        ? Math.max(0, Math.floor(options.toleranceSeconds))
        : exports.DEFAULT_WEBHOOK_TOLERANCE_SECONDS;
    const now = options.nowSeconds !== undefined
        ? Math.floor(options.nowSeconds)
        : Math.floor(Date.now() / 1000);
    const whId = headers["webhook-id"] || headers["svix-id"] || "";
    const whTs = headers["webhook-timestamp"] || headers["svix-timestamp"] || "";
    const whSig = headers["webhook-signature"] || headers["svix-signature"] || "";
    // Path 1: Standard Webhooks (preferred whenever any Standard Webhooks header is present)
    if (whId || whTs || whSig) {
        if (!whId || !whTs || !whSig) {
            return {
                valid: false,
                scheme: "standard-webhooks",
                reason: "missing_webhook_headers",
            };
        }
        if (!/^-?\d+$/.test(whTs)) {
            return {
                valid: false,
                scheme: "standard-webhooks",
                reason: "invalid_timestamp",
                webhookId: whId,
            };
        }
        const tsInt = Number.parseInt(whTs, 10);
        if (Math.abs(now - tsInt) > toleranceSeconds) {
            return {
                valid: false,
                scheme: "standard-webhooks",
                reason: "timestamp_outside_replay_window",
                webhookId: whId,
                timestamp: tsInt,
            };
        }
        const signedContent = Buffer.concat([Buffer.from(`${whId}.${tsInt}.`, "utf8"), bodyBuf]);
        const decodedKey = decodeStandardWebhookKey(secret);
        const rawUtf8Key = Buffer.from(secret, "utf8");
        const keyCandidates = [decodedKey];
        if (!decodedKey.equals(rawUtf8Key)) {
            keyCandidates.push(rawUtf8Key);
        }
        const tokens = whSig.split(/\s+/).filter(Boolean);
        for (const keyBuf of keyCandidates) {
            const expectedB64 = (0, node_crypto_1.createHmac)("sha256", keyBuf).update(signedContent).digest("base64");
            for (const token of tokens) {
                const commaIdx = token.indexOf(",");
                if (commaIdx <= 0)
                    continue;
                const version = token.slice(0, commaIdx);
                const provided = token.slice(commaIdx + 1);
                if (version === "v1" && safeEqualUtf8(provided, expectedB64)) {
                    return {
                        valid: true,
                        scheme: "standard-webhooks",
                        reason: "ok",
                        webhookId: whId,
                        timestamp: tsInt,
                    };
                }
            }
        }
        return {
            valid: false,
            scheme: "standard-webhooks",
            reason: "signature_mismatch",
            webhookId: whId,
            timestamp: tsInt,
        };
    }
    // Path 2: Legacy X-Chatty-Signature (`sha256=<hex>` or bare `<hex>`)
    const legacySig = headers["x-chatty-signature"] || "";
    if (legacySig) {
        const providedHex = legacySig.toLowerCase().startsWith("sha256=")
            ? legacySig.slice(7).trim().toLowerCase()
            : legacySig.trim().toLowerCase();
        const expectedHex = (0, node_crypto_1.createHmac)("sha256", Buffer.from(secret, "utf8"))
            .update(bodyBuf)
            .digest("hex");
        if (safeEqualUtf8(providedHex, expectedHex)) {
            return { valid: true, scheme: "legacy-chatty", reason: "ok" };
        }
        return { valid: false, scheme: "legacy-chatty", reason: "signature_mismatch" };
    }
    return { valid: false, scheme: "none", reason: "missing_signature_headers" };
}
