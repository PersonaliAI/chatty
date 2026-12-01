import type { SignStandardWebhookOptions, StandardWebhookHeaderMap, VerifyWebhookSignatureOptions, WebhookVerificationResult } from "./types.js";
export declare const DEFAULT_WEBHOOK_TOLERANCE_SECONDS = 300;
/**
 * Produce Standard Webhooks (`webhook-id`, `webhook-timestamp`, `webhook-signature`) headers.
 */
export declare function signStandardWebhook(options: SignStandardWebhookOptions): StandardWebhookHeaderMap;
/**
 * Verify a Chatty webhook request signature.
 *
 * Supports BOTH:
 *   1. **Standard Webhooks** (`webhook-id` / `webhook-timestamp` / `webhook-signature: v1,<base64>`)
 *      with replay-window protection (`toleranceSeconds`, default 300s) and `crypto.timingSafeEqual`.
 *   2. **Legacy `X-Chatty-Signature`** (`sha256=<hex>` or bare `<hex>` HMAC-SHA256 over raw body).
 */
export declare function verifyWebhookSignature(options: VerifyWebhookSignatureOptions): WebhookVerificationResult;
