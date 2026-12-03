"use strict";
Object.defineProperty(exports, "__esModule", { value: true });
exports.ChattyServerClient = exports.ChattyApiError = void 0;
const node_crypto_1 = require("node:crypto");
const DEFAULT_BASE_URL = "https://api.chatty.personaliai.com";
const DEFAULT_TIMEOUT_MS = 15_000;
const DEFAULT_MAX_RETRIES = 3;
const DEFAULT_RETRY_BASE_MS = 250;
const SDK_VERSION = "1.0.0";
const MUTATING_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);
class ChattyApiError extends Error {
    status;
    detail;
    requestId;
    body;
    constructor(message, status, detail, requestId = null, body = null) {
        super(message);
        this.name = "ChattyApiError";
        this.status = status;
        this.detail = detail;
        this.requestId = requestId;
        this.body = body;
    }
}
exports.ChattyApiError = ChattyApiError;
function enc(value) {
    return encodeURIComponent(value);
}
function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
}
function parseRetryAfterMs(headerVal) {
    if (!headerVal)
        return null;
    const seconds = Number(headerVal.trim());
    if (Number.isFinite(seconds) && seconds >= 0) {
        return Math.min(seconds * 1000, 30_000);
    }
    const dateMs = Date.parse(headerVal);
    if (!Number.isNaN(dateMs)) {
        return Math.min(Math.max(0, dateMs - Date.now()), 30_000);
    }
    return null;
}
class ChattyServerClient {
    apiKey;
    baseUrl;
    timeoutMs;
    maxRetries;
    retryBaseMs;
    fetchImpl;
    userAgent;
    bots;
    knowledge;
    leads;
    webhooks;
    gdpr;
    orgs;
    plugins;
    constructor(options) {
        if (!options?.apiKey || !String(options.apiKey).trim()) {
            throw new RangeError("ChattyServerClient requires a non-empty apiKey");
        }
        this.apiKey = String(options.apiKey).trim();
        const rawBaseUrl = String(options.baseUrl || DEFAULT_BASE_URL);
        let baseEnd = rawBaseUrl.length;
        while (baseEnd > 0 && rawBaseUrl.charCodeAt(baseEnd - 1) === 47 /* '/' */) {
            baseEnd -= 1;
        }
        this.baseUrl = baseEnd === rawBaseUrl.length ? rawBaseUrl : rawBaseUrl.slice(0, baseEnd);
        this.timeoutMs = Math.max(100, options.timeoutMs ?? DEFAULT_TIMEOUT_MS);
        this.maxRetries = Math.max(0, options.maxRetries ?? DEFAULT_MAX_RETRIES);
        this.retryBaseMs = Math.max(10, options.retryBaseMs ?? DEFAULT_RETRY_BASE_MS);
        this.fetchImpl = options.fetch ?? globalThis.fetch;
        if (typeof this.fetchImpl !== "function") {
            throw new Error("No fetch implementation available (requires Node 18+ or custom fetch option)");
        }
        this.userAgent = options.userAgent
            ? `chatty-node/${SDK_VERSION} ${options.userAgent}`
            : `chatty-node/${SDK_VERSION}`;
        this.bots = {
            list: (opts) => this.request("GET", "/api/v1/bots", undefined, opts),
            get: (botId, opts) => this.request("GET", `/api/v1/bots/${enc(botId)}`, undefined, opts),
            create: (payload, opts) => this.request("POST", "/api/v1/bots", payload, opts),
            update: (botId, payload, opts) => this.request("PATCH", `/api/v1/bots/${enc(botId)}`, payload, opts),
            delete: (botId, opts) => this.request("DELETE", `/api/bots/${enc(botId)}`, undefined, opts),
        };
        this.knowledge = {
            uploadText: (input, opts) => {
                if (input.botId) {
                    return this.request("POST", `/api/v1/bots/${enc(input.botId)}/knowledge`, { name: input.name, content: input.content }, opts);
                }
                return this.request("POST", "/api/v1/knowledge", { type: "text", name: input.name, content: input.content }, opts);
            },
            crawlUrl: (input, opts) => this.request("POST", "/api/v1/knowledge", { type: "url", name: input.name || input.url, url: input.url }, opts),
            list: (opts) => this.request("GET", "/api/v1/knowledge", undefined, opts),
            delete: (sourceId, opts) => this.request("DELETE", `/api/v1/knowledge/${enc(sourceId)}`, undefined, opts),
        };
        this.leads = {
            list: (params, opts) => {
                const qs = new URLSearchParams();
                if (params?.limit !== undefined)
                    qs.set("limit", String(params.limit));
                if (params?.offset !== undefined)
                    qs.set("offset", String(params.offset));
                const suffix = qs.toString() ? `?${qs.toString()}` : "";
                return this.request("GET", `/api/v1/leads${suffix}`, undefined, opts);
            },
            export: (params, opts) => {
                if (params?.botId) {
                    return this.request("GET", `/api/bots/${enc(params.botId)}/leads`, undefined, opts);
                }
                const qs = new URLSearchParams();
                qs.set("limit", String(params?.limit ?? 200));
                qs.set("offset", String(params?.offset ?? 0));
                return this.request("GET", `/api/v1/leads?${qs.toString()}`, undefined, opts);
            },
        };
        this.webhooks = {
            list: (opts) => this.request("GET", "/api/v1/webhooks", undefined, opts),
            create: (input, opts) => this.request("POST", "/api/v1/webhooks", input, opts),
            delete: (webhookId, opts) => this.request("DELETE", `/api/v1/webhooks/${enc(webhookId)}`, undefined, opts),
        };
        this.gdpr = {
            exportContact: ({ botId }, opts) => this.request("GET", `/api/admin/inbox/contacts/export?bot_id=${enc(botId)}`, undefined, opts),
            eraseContact: ({ botId, contactId }, opts) => this.request("DELETE", `/api/admin/inbox/contacts/${enc(contactId)}?bot_id=${enc(botId)}`, undefined, opts),
        };
        this.orgs = {
            list: (opts) => this.request("GET", "/api/v1/orgs", undefined, opts),
            get: (orgId, opts) => this.request("GET", `/api/v1/orgs/${enc(orgId)}`, undefined, opts),
            create: (payload, opts) => this.request("POST", "/api/v1/orgs", payload, opts),
            verifyAuditChain: (orgId, params, opts) => {
                const suffix = params?.limit !== undefined ? `?limit=${enc(String(params.limit))}` : "";
                return this.request("GET", `/api/v1/orgs/${enc(orgId)}/audit/verify${suffix}`, undefined, opts);
            },
        };
        this.plugins = {
            validateManifest: (manifest, opts) => this.request("POST", "/api/v1/plugins/validate-manifest", manifest, opts),
            list: (botId, opts) => this.request("GET", `/api/v1/bots/${enc(botId)}/plugins`, undefined, opts),
            install: (botId, input, opts) => this.request("POST", `/api/v1/bots/${enc(botId)}/plugins`, input, opts),
            uninstall: (botId, pluginId, opts) => this.request("DELETE", `/api/v1/bots/${enc(botId)}/plugins/${enc(pluginId)}`, undefined, opts),
            listMcpServers: (botId, opts) => this.request("GET", `/api/v1/bots/${enc(botId)}/mcp-servers`, undefined, opts),
            addMcpServer: (botId, input, opts) => this.request("POST", `/api/v1/bots/${enc(botId)}/mcp-servers`, input, opts),
            deleteMcpServer: (botId, serverId, opts) => this.request("DELETE", `/api/v1/bots/${enc(botId)}/mcp-servers/${enc(serverId)}`, undefined, opts),
        };
    }
    /**
     * Send a chat turn via `POST /api/v1/chat`.
     */
    chat(input, options) {
        return this.request("POST", "/api/v1/chat", {
            text: input.text,
            ...(input.sessionId ? { session_id: input.sessionId } : {}),
            ...(input.visitorTimezone ? { visitor_timezone: input.visitorTimezone } : {}),
        }, options);
    }
    /**
     * Execute a low-level authenticated REST call with timeout, Idempotency-Key,
     * and exponential backoff on 429 / 5xx responses.
     */
    async request(method, path, body, options) {
        const upperMethod = method.toUpperCase();
        const url = `${this.baseUrl}${path.startsWith("/") ? path : `/${path}`}`;
        const timeoutMs = Math.max(100, options?.timeoutMs ?? this.timeoutMs);
        const headers = {
            Authorization: `Bearer ${this.apiKey}`,
            Accept: "application/json",
            "User-Agent": this.userAgent,
            ...(options?.headers ?? {}),
        };
        let serializedBody;
        if (body !== undefined) {
            headers["Content-Type"] = "application/json";
            serializedBody = JSON.stringify(body);
        }
        if (MUTATING_METHODS.has(upperMethod) && options?.idempotencyKey !== false) {
            headers["Idempotency-Key"] =
                typeof options?.idempotencyKey === "string" && options.idempotencyKey.trim()
                    ? options.idempotencyKey.trim()
                    : (0, node_crypto_1.randomUUID)();
        }
        let lastError;
        for (let attempt = 0; attempt <= this.maxRetries; attempt++) {
            const controller = new AbortController();
            const timer = setTimeout(() => controller.abort(new Error("Request timed out")), timeoutMs);
            const externalSignal = options?.signal;
            const onExternalAbort = () => controller.abort(externalSignal?.reason);
            if (externalSignal) {
                if (externalSignal.aborted) {
                    clearTimeout(timer);
                    throw externalSignal.reason ?? new Error("Request aborted");
                }
                externalSignal.addEventListener("abort", onExternalAbort, { once: true });
            }
            try {
                const response = await this.fetchImpl(url, {
                    method: upperMethod,
                    headers,
                    body: serializedBody,
                    signal: controller.signal,
                });
                clearTimeout(timer);
                if (externalSignal) {
                    externalSignal.removeEventListener("abort", onExternalAbort);
                }
                const requestId = response.headers.get("x-request-id");
                const isRetryable = response.status === 429 || (response.status >= 500 && response.status <= 599);
                if (isRetryable && attempt < this.maxRetries) {
                    const retryAfterMs = parseRetryAfterMs(response.headers.get("retry-after"));
                    const backoffMs = retryAfterMs ?? Math.round(this.retryBaseMs * 2 ** attempt + Math.random() * 50);
                    await sleep(backoffMs);
                    continue;
                }
                if (response.status === 204) {
                    return undefined;
                }
                const rawText = await response.text();
                let parsed = null;
                if (rawText) {
                    try {
                        parsed = JSON.parse(rawText);
                    }
                    catch {
                        parsed = rawText;
                    }
                }
                if (!response.ok) {
                    const detail = parsed && typeof parsed === "object" && "detail" in parsed
                        ? String(parsed.detail)
                        : rawText || `HTTP ${response.status}`;
                    throw new ChattyApiError(`Chatty API ${upperMethod} ${path} failed (${response.status}): ${detail}`, response.status, detail, requestId, parsed);
                }
                return parsed;
            }
            catch (err) {
                clearTimeout(timer);
                if (externalSignal) {
                    externalSignal.removeEventListener("abort", onExternalAbort);
                }
                if (err instanceof ChattyApiError) {
                    throw err;
                }
                lastError = err;
                const isExternalAbort = externalSignal?.aborted === true;
                if (isExternalAbort || attempt >= this.maxRetries) {
                    throw err;
                }
                const backoffMs = Math.round(this.retryBaseMs * 2 ** attempt + Math.random() * 50);
                await sleep(backoffMs);
            }
        }
        throw lastError;
    }
}
exports.ChattyServerClient = ChattyServerClient;
