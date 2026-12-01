import type { AddMcpServerInput, AuditChainVerification, BotConfig, BotCreateInput, BotUpdateInput, ChattyServerClientOptions, CrawlUrlKnowledgeInput, CreateWebhookInput, ExternalMCPServerRecord, InstallPluginInput, InstalledPluginRecord, KnowledgeSource, LeadRecord, LeadsListResponse, OrganizationRecord, RequestOptions, UploadTextKnowledgeInput, WebhookSubscription } from "./types.js";
export declare class ChattyApiError extends Error {
    readonly status: number;
    readonly detail: string;
    readonly requestId: string | null;
    readonly body: unknown;
    constructor(message: string, status: number, detail: string, requestId?: string | null, body?: unknown);
}
export declare class ChattyServerClient {
    private readonly apiKey;
    private readonly baseUrl;
    private readonly timeoutMs;
    private readonly maxRetries;
    private readonly retryBaseMs;
    private readonly fetchImpl;
    private readonly userAgent;
    readonly bots: {
        list: (options?: RequestOptions) => Promise<BotConfig[]>;
        get: (botId: string, options?: RequestOptions) => Promise<BotConfig>;
        create: (payload: BotCreateInput, options?: RequestOptions) => Promise<BotConfig>;
        update: (botId: string, payload: BotUpdateInput, options?: RequestOptions) => Promise<BotConfig>;
        delete: (botId: string, options?: RequestOptions) => Promise<Record<string, unknown>>;
    };
    readonly knowledge: {
        uploadText: (input: UploadTextKnowledgeInput, options?: RequestOptions) => Promise<Record<string, unknown>>;
        crawlUrl: (input: CrawlUrlKnowledgeInput, options?: RequestOptions) => Promise<Record<string, unknown>>;
        list: (options?: RequestOptions) => Promise<{
            sources: KnowledgeSource[];
        }>;
        delete: (sourceId: string, options?: RequestOptions) => Promise<Record<string, unknown>>;
    };
    readonly leads: {
        list: (params?: {
            limit?: number;
            offset?: number;
        }, options?: RequestOptions) => Promise<LeadsListResponse>;
        export: (params?: {
            botId?: string;
            limit?: number;
            offset?: number;
        }, options?: RequestOptions) => Promise<{
            leads: LeadRecord[];
        } | LeadsListResponse>;
    };
    readonly webhooks: {
        list: (options?: RequestOptions) => Promise<{
            webhooks: WebhookSubscription[];
        }>;
        create: (input: CreateWebhookInput, options?: RequestOptions) => Promise<WebhookSubscription>;
        delete: (webhookId: string, options?: RequestOptions) => Promise<Record<string, unknown>>;
    };
    readonly gdpr: {
        exportContact: (params: {
            botId: string;
        }, options?: RequestOptions) => Promise<{
            contacts: Record<string, unknown>[];
        }>;
        eraseContact: (params: {
            botId: string;
            contactId: string;
        }, options?: RequestOptions) => Promise<{
            ok: boolean;
        }>;
    };
    readonly orgs: {
        list: (options?: RequestOptions) => Promise<{
            ok: boolean;
            organizations: OrganizationRecord[];
        }>;
        get: (orgId: string, options?: RequestOptions) => Promise<{
            ok: boolean;
            organization: OrganizationRecord;
            role: string;
        }>;
        create: (payload: {
            name: string;
            slug: string;
            plan?: string;
            settings?: Record<string, unknown>;
        }, options?: RequestOptions) => Promise<{
            ok: boolean;
            organization: OrganizationRecord;
        }>;
        verifyAuditChain: (orgId: string, params?: {
            limit?: number;
        }, options?: RequestOptions) => Promise<AuditChainVerification>;
    };
    readonly plugins: {
        validateManifest: (manifest: Record<string, unknown>, options?: RequestOptions) => Promise<{
            ok: boolean;
            valid: boolean;
            manifest: Record<string, unknown>;
        }>;
        list: (botId: string, options?: RequestOptions) => Promise<{
            ok: boolean;
            plugins: InstalledPluginRecord[];
        }>;
        install: (botId: string, input: InstallPluginInput, options?: RequestOptions) => Promise<{
            ok: boolean;
            plugin: InstalledPluginRecord;
            signing_secret: string;
        }>;
        uninstall: (botId: string, pluginId: string, options?: RequestOptions) => Promise<{
            ok: boolean;
            deleted: boolean;
        }>;
        listMcpServers: (botId: string, options?: RequestOptions) => Promise<{
            ok: boolean;
            servers: ExternalMCPServerRecord[];
        }>;
        addMcpServer: (botId: string, input: AddMcpServerInput, options?: RequestOptions) => Promise<{
            ok: boolean;
            server: ExternalMCPServerRecord;
        }>;
        deleteMcpServer: (botId: string, serverId: string, options?: RequestOptions) => Promise<{
            ok: boolean;
            deleted: boolean;
        }>;
    };
    constructor(options: ChattyServerClientOptions);
    /**
     * Send a chat turn via `POST /api/v1/chat`.
     */
    chat(input: {
        text: string;
        sessionId?: string;
        visitorTimezone?: string;
    }, options?: RequestOptions): Promise<{
        reply: string;
        session_id: string;
    }>;
    /**
     * Execute a low-level authenticated REST call with timeout, Idempotency-Key,
     * and exponential backoff on 429 / 5xx responses.
     */
    request<T>(method: string, path: string, body?: unknown, options?: RequestOptions): Promise<T>;
}
