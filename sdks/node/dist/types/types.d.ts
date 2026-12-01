/**
 * Shared TypeScript types for `@personaliai/chatty-node`.
 */
export type ScalarAttributeValue = string | number | boolean | null;
export interface MintIdentityTokenOptions {
    /** Target Chatty bot UUID (`aud` will be set to `chatty:<botId>`). */
    botId: string;
    /** Bot's website contact-identity HS256 signing secret. */
    signingSecret: string;
    /** Verified customer user identifier (`sub` claim, 1-200 chars). */
    userId: string;
    /** Optional customer email address (<= 200 chars). */
    email?: string;
    /** Optional customer display name (<= 200 chars). */
    name?: string;
    /** Optional customer phone number (<= 200 chars). */
    phone?: string;
    /** Optional HTTPS avatar URL (<= 2048 chars). */
    avatarUrl?: string;
    /** Optional flat scalar attributes (<= 30 keys, non-reserved). */
    customAttributes?: Record<string, ScalarAttributeValue>;
    /** Token lifetime in seconds (1..300; defaults to 300). */
    ttlSeconds?: number;
    /** Optional Unix timestamp (seconds) override for deterministic tests. */
    issuedAt?: number;
}
export interface IdentityTokenProfile {
    name?: string;
    email?: string;
    phone?: string;
    avatar_url?: string;
    custom_attributes?: Record<string, ScalarAttributeValue>;
}
export interface IdentityTokenClaims {
    sub: string;
    aud: string;
    iss: "chatty-customer";
    iat: number;
    exp: number;
    profile?: IdentityTokenProfile;
}
export type WebhookHeaders = Record<string, string | string[] | undefined>;
export interface VerifyWebhookSignatureOptions {
    /** Exact raw request body bytes or UTF-8 string BEFORE JSON parsing. */
    rawBody: string | Buffer | Uint8Array;
    /** Incoming HTTP request headers (case-insensitive). */
    headers: WebhookHeaders;
    /** Endpoint signing secret (`whsec_<base64>` or raw string). */
    secret: string;
    /** Maximum timestamp age/skew in seconds for Standard Webhooks (default 300). */
    toleranceSeconds?: number;
    /** Optional Unix timestamp (seconds) override for deterministic tests. */
    nowSeconds?: number;
}
export interface WebhookVerificationResult {
    valid: boolean;
    scheme: "standard-webhooks" | "legacy-chatty" | "none";
    reason: string;
    webhookId?: string;
    timestamp?: number;
}
export interface SignStandardWebhookOptions {
    rawBody: string | Buffer | Uint8Array;
    secret: string;
    webhookId?: string;
    timestamp?: number;
}
export interface StandardWebhookHeaderMap {
    "webhook-id": string;
    "webhook-timestamp": string;
    "webhook-signature": string;
}
export interface RequestOptions {
    /** Custom Idempotency-Key header for mutating requests, or `false` to omit. */
    idempotencyKey?: string | false;
    /** Per-request timeout override in milliseconds. */
    timeoutMs?: number;
    /** Additional per-request HTTP headers. */
    headers?: Record<string, string>;
    /** Optional AbortSignal to cancel the request externally. */
    signal?: AbortSignal;
}
export interface ChattyServerClientOptions {
    /** Chatty API key (`chatty_sk_...`), OAuth2 token, or operator JWT. */
    apiKey: string;
    /** Base API URL (defaults to `https://api.chatty.personaliai.com`). */
    baseUrl?: string;
    /** Default timeout per HTTP attempt in milliseconds (default 15000). */
    timeoutMs?: number;
    /** Maximum retry attempts on 429/5xx/network errors (default 3). */
    maxRetries?: number;
    /** Base exponential backoff delay in milliseconds (default 250). */
    retryBaseMs?: number;
    /** Custom `fetch` implementation (defaults to global `fetch`). */
    fetch?: typeof globalThis.fetch;
    /** Custom User-Agent suffix. */
    userAgent?: string;
}
export interface BotConfig {
    id: string;
    name: string;
    welcome_message?: string;
    system_instructions?: string;
    primary_color?: string;
    selected_model?: string;
    widget_style?: string;
    response_language?: string;
    strict_mode?: boolean;
    lead_capture_enabled?: boolean;
    created_at?: string;
    updated_at?: string;
    [key: string]: unknown;
}
export interface BotCreateInput {
    name: string;
    welcome_message?: string;
    system_instructions?: string;
    selected_model?: string;
    primary_color?: string;
    response_language?: string;
}
export interface BotUpdateInput {
    name?: string;
    welcome_message?: string;
    system_instructions?: string;
    selected_model?: string;
    primary_color?: string;
    widget_style?: string;
    response_language?: string;
    strict_mode?: boolean;
    lead_capture_enabled?: boolean;
    [key: string]: unknown;
}
export interface KnowledgeSource {
    id: string;
    type: "text" | "url" | "file" | string;
    name: string;
    status?: string;
    char_count?: number;
    created_at?: string;
    [key: string]: unknown;
}
export interface UploadTextKnowledgeInput {
    name: string;
    content: string;
    /** Optional bot ID to target `/api/v1/bots/{botId}/knowledge` (OAuth token). */
    botId?: string;
}
export interface CrawlUrlKnowledgeInput {
    url: string;
    name?: string;
}
export interface LeadRecord {
    id: string;
    bot_id?: string;
    name?: string;
    email?: string;
    phone?: string;
    created_at?: string;
    [key: string]: unknown;
}
export interface LeadsListResponse {
    leads: LeadRecord[];
    limit: number;
    offset: number;
    total: number;
}
export interface WebhookSubscription {
    id: string;
    url: string;
    events: string[];
    active?: boolean;
    secret?: string;
    created_at?: string;
}
export interface CreateWebhookInput {
    url: string;
    events: string[];
}
export interface OrganizationRecord {
    id: string;
    name: string;
    slug: string;
    owner_user_id?: string;
    plan?: string;
    caller_role?: string;
    created_at?: string;
    [key: string]: unknown;
}
export interface AuditChainVerification {
    ok: boolean;
    org_id: string;
    valid: boolean;
    checked_count: number;
    first_broken_index: number | null;
    reason: string | null;
}
export interface InstalledPluginRecord {
    id?: string;
    bot_id: string;
    plugin_id: string;
    version: string;
    manifest: Record<string, unknown>;
    enabled: boolean;
    has_config?: boolean;
    has_signing_secret?: boolean;
    [key: string]: unknown;
}
export interface InstallPluginInput {
    manifest: Record<string, unknown>;
    config?: Record<string, unknown>;
    enabled?: boolean;
}
export interface ExternalMCPServerRecord {
    id: string;
    bot_id: string;
    name: string;
    url: string;
    auth_type: "none" | "bearer" | "api_key" | "basic";
    auth_header: string;
    allowed_tools: string[];
    timeout_ms: number;
    enabled: boolean;
    has_auth_secret?: boolean;
}
export interface AddMcpServerInput {
    name: string;
    url: string;
    auth_type?: "none" | "bearer" | "api_key" | "basic";
    auth_header?: string;
    auth_secret?: string;
    allowed_tools?: string[];
    timeout_ms?: number;
    enabled?: boolean;
}
