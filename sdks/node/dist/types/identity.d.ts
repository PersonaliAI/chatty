import type { IdentityTokenClaims, MintIdentityTokenOptions } from "./types.js";
export declare const RESERVED_ATTRIBUTE_KEYS: Set<string>;
/**
 * Mint an HS256 Contact Identity JWT matching Chatty's `POST /api/widget/identity` contract.
 *
 * Enforces:
 *  - `aud: "chatty:<botId>"`
 *  - `iss: "chatty-customer"`
 *  - `exp <= iat + 300` (integer Unix timestamps)
 *  - Strict scalar validation on `profile.custom_attributes` and <= 8 KB serialized profile size
 */
export declare function mintIdentityToken(options: MintIdentityTokenOptions): string;
/**
 * Verify an HS256 Contact Identity JWT locally using constant-time HMAC comparison.
 */
export declare function verifyIdentityToken(token: string, signingSecret: string, botId: string, nowSeconds?: number): IdentityTokenClaims;
