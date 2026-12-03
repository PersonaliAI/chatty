import { randomUUID } from "node:crypto";
import type {
  AddMcpServerInput,
  AuditChainVerification,
  BotConfig,
  BotCreateInput,
  BotUpdateInput,
  ChattyServerClientOptions,
  CrawlUrlKnowledgeInput,
  CreateWebhookInput,
  ExternalMCPServerRecord,
  InstallPluginInput,
  InstalledPluginRecord,
  KnowledgeSource,
  LeadRecord,
  LeadsListResponse,
  OrganizationRecord,
  RequestOptions,
  UploadTextKnowledgeInput,
  WebhookSubscription,
} from "./types.js";

const DEFAULT_BASE_URL = "https://api.chatty.personaliai.com";
const DEFAULT_TIMEOUT_MS = 15_000;
const DEFAULT_MAX_RETRIES = 3;
const DEFAULT_RETRY_BASE_MS = 250;
const SDK_VERSION = "1.0.0";

const MUTATING_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);

export class ChattyApiError extends Error {
  public readonly status: number;
  public readonly detail: string;
  public readonly requestId: string | null;
  public readonly body: unknown;

  constructor(
    message: string,
    status: number,
    detail: string,
    requestId: string | null = null,
    body: unknown = null,
  ) {
    super(message);
    this.name = "ChattyApiError";
    this.status = status;
    this.detail = detail;
    this.requestId = requestId;
    this.body = body;
  }
}

function enc(value: string): string {
  return encodeURIComponent(value);
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function parseRetryAfterMs(headerVal: string | null): number | null {
  if (!headerVal) return null;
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

export class ChattyServerClient {
  private readonly apiKey: string;
  private readonly baseUrl: string;
  private readonly timeoutMs: number;
  private readonly maxRetries: number;
  private readonly retryBaseMs: number;
  private readonly fetchImpl: typeof globalThis.fetch;
  private readonly userAgent: string;

  public readonly bots: {
    list: (options?: RequestOptions) => Promise<BotConfig[]>;
    get: (botId: string, options?: RequestOptions) => Promise<BotConfig>;
    create: (payload: BotCreateInput, options?: RequestOptions) => Promise<BotConfig>;
    update: (botId: string, payload: BotUpdateInput, options?: RequestOptions) => Promise<BotConfig>;
    delete: (botId: string, options?: RequestOptions) => Promise<Record<string, unknown>>;
  };

  public readonly knowledge: {
    uploadText: (
      input: UploadTextKnowledgeInput,
      options?: RequestOptions,
    ) => Promise<Record<string, unknown>>;
    crawlUrl: (
      input: CrawlUrlKnowledgeInput,
      options?: RequestOptions,
    ) => Promise<Record<string, unknown>>;
    list: (options?: RequestOptions) => Promise<{ sources: KnowledgeSource[] }>;
    delete: (sourceId: string, options?: RequestOptions) => Promise<Record<string, unknown>>;
  };

  public readonly leads: {
    list: (
      params?: { limit?: number; offset?: number },
      options?: RequestOptions,
    ) => Promise<LeadsListResponse>;
    export: (
      params?: { botId?: string; limit?: number; offset?: number },
      options?: RequestOptions,
    ) => Promise<{ leads: LeadRecord[] } | LeadsListResponse>;
  };

  public readonly webhooks: {
    list: (options?: RequestOptions) => Promise<{ webhooks: WebhookSubscription[] }>;
    create: (input: CreateWebhookInput, options?: RequestOptions) => Promise<WebhookSubscription>;
    delete: (webhookId: string, options?: RequestOptions) => Promise<Record<string, unknown>>;
  };

  public readonly gdpr: {
    exportContact: (
      params: { botId: string },
      options?: RequestOptions,
    ) => Promise<{ contacts: Record<string, unknown>[] }>;
    eraseContact: (
      params: { botId: string; contactId: string },
      options?: RequestOptions,
    ) => Promise<{ ok: boolean }>;
  };

  public readonly orgs: {
    list: (options?: RequestOptions) => Promise<{ ok: boolean; organizations: OrganizationRecord[] }>;
    get: (
      orgId: string,
      options?: RequestOptions,
    ) => Promise<{ ok: boolean; organization: OrganizationRecord; role: string }>;
    create: (
      payload: { name: string; slug: string; plan?: string; settings?: Record<string, unknown> },
      options?: RequestOptions,
    ) => Promise<{ ok: boolean; organization: OrganizationRecord }>;
    verifyAuditChain: (
      orgId: string,
      params?: { limit?: number },
      options?: RequestOptions,
    ) => Promise<AuditChainVerification>;
  };

  public readonly plugins: {
    validateManifest: (
      manifest: Record<string, unknown>,
      options?: RequestOptions,
    ) => Promise<{ ok: boolean; valid: boolean; manifest: Record<string, unknown> }>;
    list: (
      botId: string,
      options?: RequestOptions,
    ) => Promise<{ ok: boolean; plugins: InstalledPluginRecord[] }>;
    install: (
      botId: string,
      input: InstallPluginInput,
      options?: RequestOptions,
    ) => Promise<{ ok: boolean; plugin: InstalledPluginRecord; signing_secret: string }>;
    uninstall: (
      botId: string,
      pluginId: string,
      options?: RequestOptions,
    ) => Promise<{ ok: boolean; deleted: boolean }>;
    listMcpServers: (
      botId: string,
      options?: RequestOptions,
    ) => Promise<{ ok: boolean; servers: ExternalMCPServerRecord[] }>;
    addMcpServer: (
      botId: string,
      input: AddMcpServerInput,
      options?: RequestOptions,
    ) => Promise<{ ok: boolean; server: ExternalMCPServerRecord }>;
    deleteMcpServer: (
      botId: string,
      serverId: string,
      options?: RequestOptions,
    ) => Promise<{ ok: boolean; deleted: boolean }>;
  };

  constructor(options: ChattyServerClientOptions) {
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
      list: (opts) => this.request<BotConfig[]>("GET", "/api/v1/bots", undefined, opts),
      get: (botId, opts) =>
        this.request<BotConfig>("GET", `/api/v1/bots/${enc(botId)}`, undefined, opts),
      create: (payload, opts) =>
        this.request<BotConfig>("POST", "/api/v1/bots", payload, opts),
      update: (botId, payload, opts) =>
        this.request<BotConfig>("PATCH", `/api/v1/bots/${enc(botId)}`, payload, opts),
      delete: (botId, opts) =>
        this.request<Record<string, unknown>>("DELETE", `/api/bots/${enc(botId)}`, undefined, opts),
    };

    this.knowledge = {
      uploadText: (input, opts) => {
        if (input.botId) {
          return this.request<Record<string, unknown>>(
            "POST",
            `/api/v1/bots/${enc(input.botId)}/knowledge`,
            { name: input.name, content: input.content },
            opts,
          );
        }
        return this.request<Record<string, unknown>>(
          "POST",
          "/api/v1/knowledge",
          { type: "text", name: input.name, content: input.content },
          opts,
        );
      },
      crawlUrl: (input, opts) =>
        this.request<Record<string, unknown>>(
          "POST",
          "/api/v1/knowledge",
          { type: "url", name: input.name || input.url, url: input.url },
          opts,
        ),
      list: (opts) =>
        this.request<{ sources: KnowledgeSource[] }>("GET", "/api/v1/knowledge", undefined, opts),
      delete: (sourceId, opts) =>
        this.request<Record<string, unknown>>(
          "DELETE",
          `/api/v1/knowledge/${enc(sourceId)}`,
          undefined,
          opts,
        ),
    };

    this.leads = {
      list: (params, opts) => {
        const qs = new URLSearchParams();
        if (params?.limit !== undefined) qs.set("limit", String(params.limit));
        if (params?.offset !== undefined) qs.set("offset", String(params.offset));
        const suffix = qs.toString() ? `?${qs.toString()}` : "";
        return this.request<LeadsListResponse>("GET", `/api/v1/leads${suffix}`, undefined, opts);
      },
      export: (params, opts) => {
        if (params?.botId) {
          return this.request<{ leads: LeadRecord[] }>(
            "GET",
            `/api/bots/${enc(params.botId)}/leads`,
            undefined,
            opts,
          );
        }
        const qs = new URLSearchParams();
        qs.set("limit", String(params?.limit ?? 200));
        qs.set("offset", String(params?.offset ?? 0));
        return this.request<LeadsListResponse>("GET", `/api/v1/leads?${qs.toString()}`, undefined, opts);
      },
    };

    this.webhooks = {
      list: (opts) =>
        this.request<{ webhooks: WebhookSubscription[] }>(
          "GET",
          "/api/v1/webhooks",
          undefined,
          opts,
        ),
      create: (input, opts) =>
        this.request<WebhookSubscription>("POST", "/api/v1/webhooks", input, opts),
      delete: (webhookId, opts) =>
        this.request<Record<string, unknown>>(
          "DELETE",
          `/api/v1/webhooks/${enc(webhookId)}`,
          undefined,
          opts,
        ),
    };

    this.gdpr = {
      exportContact: ({ botId }, opts) =>
        this.request<{ contacts: Record<string, unknown>[] }>(
          "GET",
          `/api/admin/inbox/contacts/export?bot_id=${enc(botId)}`,
          undefined,
          opts,
        ),
      eraseContact: ({ botId, contactId }, opts) =>
        this.request<{ ok: boolean }>(
          "DELETE",
          `/api/admin/inbox/contacts/${enc(contactId)}?bot_id=${enc(botId)}`,
          undefined,
          opts,
        ),
    };

    this.orgs = {
      list: (opts) =>
        this.request<{ ok: boolean; organizations: OrganizationRecord[] }>(
          "GET",
          "/api/v1/orgs",
          undefined,
          opts,
        ),
      get: (orgId, opts) =>
        this.request<{ ok: boolean; organization: OrganizationRecord; role: string }>(
          "GET",
          `/api/v1/orgs/${enc(orgId)}`,
          undefined,
          opts,
        ),
      create: (payload, opts) =>
        this.request<{ ok: boolean; organization: OrganizationRecord }>(
          "POST",
          "/api/v1/orgs",
          payload,
          opts,
        ),
      verifyAuditChain: (orgId, params, opts) => {
        const suffix = params?.limit !== undefined ? `?limit=${enc(String(params.limit))}` : "";
        return this.request<AuditChainVerification>(
          "GET",
          `/api/v1/orgs/${enc(orgId)}/audit/verify${suffix}`,
          undefined,
          opts,
        );
      },
    };

    this.plugins = {
      validateManifest: (manifest, opts) =>
        this.request<{ ok: boolean; valid: boolean; manifest: Record<string, unknown> }>(
          "POST",
          "/api/v1/plugins/validate-manifest",
          manifest,
          opts,
        ),
      list: (botId, opts) =>
        this.request<{ ok: boolean; plugins: InstalledPluginRecord[] }>(
          "GET",
          `/api/v1/bots/${enc(botId)}/plugins`,
          undefined,
          opts,
        ),
      install: (botId, input, opts) =>
        this.request<{ ok: boolean; plugin: InstalledPluginRecord; signing_secret: string }>(
          "POST",
          `/api/v1/bots/${enc(botId)}/plugins`,
          input,
          opts,
        ),
      uninstall: (botId, pluginId, opts) =>
        this.request<{ ok: boolean; deleted: boolean }>(
          "DELETE",
          `/api/v1/bots/${enc(botId)}/plugins/${enc(pluginId)}`,
          undefined,
          opts,
        ),
      listMcpServers: (botId, opts) =>
        this.request<{ ok: boolean; servers: ExternalMCPServerRecord[] }>(
          "GET",
          `/api/v1/bots/${enc(botId)}/mcp-servers`,
          undefined,
          opts,
        ),
      addMcpServer: (botId, input, opts) =>
        this.request<{ ok: boolean; server: ExternalMCPServerRecord }>(
          "POST",
          `/api/v1/bots/${enc(botId)}/mcp-servers`,
          input,
          opts,
        ),
      deleteMcpServer: (botId, serverId, opts) =>
        this.request<{ ok: boolean; deleted: boolean }>(
          "DELETE",
          `/api/v1/bots/${enc(botId)}/mcp-servers/${enc(serverId)}`,
          undefined,
          opts,
        ),
    };
  }

  /**
   * Send a chat turn via `POST /api/v1/chat`.
   */
  public chat(
    input: { text: string; sessionId?: string; visitorTimezone?: string },
    options?: RequestOptions,
  ): Promise<{ reply: string; session_id: string }> {
    return this.request<{ reply: string; session_id: string }>(
      "POST",
      "/api/v1/chat",
      {
        text: input.text,
        ...(input.sessionId ? { session_id: input.sessionId } : {}),
        ...(input.visitorTimezone ? { visitor_timezone: input.visitorTimezone } : {}),
      },
      options,
    );
  }

  /**
   * Execute a low-level authenticated REST call with timeout, Idempotency-Key,
   * and exponential backoff on 429 / 5xx responses.
   */
  public async request<T>(
    method: string,
    path: string,
    body?: unknown,
    options?: RequestOptions,
  ): Promise<T> {
    const upperMethod = method.toUpperCase();
    const url = `${this.baseUrl}${path.startsWith("/") ? path : `/${path}`}`;
    const timeoutMs = Math.max(100, options?.timeoutMs ?? this.timeoutMs);

    const headers: Record<string, string> = {
      Authorization: `Bearer ${this.apiKey}`,
      Accept: "application/json",
      "User-Agent": this.userAgent,
      ...(options?.headers ?? {}),
    };

    let serializedBody: string | undefined;
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      serializedBody = JSON.stringify(body);
    }

    if (MUTATING_METHODS.has(upperMethod) && options?.idempotencyKey !== false) {
      headers["Idempotency-Key"] =
        typeof options?.idempotencyKey === "string" && options.idempotencyKey.trim()
          ? options.idempotencyKey.trim()
          : randomUUID();
    }

    let lastError: unknown;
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
          const backoffMs =
            retryAfterMs ?? Math.round(this.retryBaseMs * 2 ** attempt + Math.random() * 50);
          await sleep(backoffMs);
          continue;
        }

        if (response.status === 204) {
          return undefined as T;
        }

        const rawText = await response.text();
        let parsed: unknown = null;
        if (rawText) {
          try {
            parsed = JSON.parse(rawText);
          } catch {
            parsed = rawText;
          }
        }

        if (!response.ok) {
          const detail =
            parsed && typeof parsed === "object" && "detail" in parsed
              ? String((parsed as { detail: unknown }).detail)
              : rawText || `HTTP ${response.status}`;
          throw new ChattyApiError(
            `Chatty API ${upperMethod} ${path} failed (${response.status}): ${detail}`,
            response.status,
            detail,
            requestId,
            parsed,
          );
        }

        return parsed as T;
      } catch (err) {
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
