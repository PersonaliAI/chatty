export const DEFAULT_API_URL = "https://api.chatty.personaliai.com";

export interface ChattyColorScheme {
  header?: { bg?: string; text?: string };
  botBubble?: { bg?: string; text?: string };
  userBubble?: { bg?: string; text?: string };
  inputBar?: { bg?: string; text?: string };
  sendButton?: { bg?: string; text?: string };
  launcher?: { bg?: string; text?: string };
}

export interface ChattyTheme {
  name?: string;
  primary_color?: string;
  widget_style?: string;
  logo_url?: string | null;
  welcome_message?: string;
  send_button_style?: string;
  conversation_starters?: string[];
  teaser_message?: string;
  avatar_icon?: string;
  avatar_url?: string | null;
  hide_branding?: boolean;
  show_sender_tag?: boolean;
  color_scheme?: ChattyColorScheme | null;
  voice_enabled?: boolean;
  is_active?: boolean;
  agent_status?: "online" | "offline" | string;
  offline_message?: string | null;
}

export interface ChattyCitation {
  name: string;
  type: string;
  url?: string | null;
}

export interface ChattyVisitorIdentity {
  visitor_token: string;
  session_id: string;
  expires_at: string;
}

export interface ChattyChatResponse {
  reply: string;
  session_id: string;
  ai_paused?: boolean;
  sources?: ChattyCitation[];
}

export interface ChattyStreamResult {
  reply: string;
  sources: ChattyCitation[];
  aiPaused?: boolean;
}

export interface ChattyStreamCallbacks {
  onToken?: (token: string, accumulated: string) => void;
  onDone?: (result: ChattyStreamResult) => void;
  onPaused?: () => void;
  signal?: AbortSignal;
}

export interface ChattyPollMessage {
  content: string;
  created_at: string;
  sender: string;
  sender_name?: string;
}

export interface ChattyPollResponse {
  messages: ChattyPollMessage[];
  ai_paused?: boolean;
}

export interface ChattyVoiceToken {
  serverUrl: string;
  participantToken: string;
  roomName?: string;
  participantName?: string;
}

export interface ChattyPushRegistrationRequest {
  sessionId?: string;
  externalId?: string;
  subscriptionId?: string;
  platform?: "web" | "ios" | "android" | "react_native" | "flutter" | "webview";
  channel?: string;
  metadata?: Record<string, string>;
}

export interface ChattyPushRegistrationResponse {
  registered: boolean;
  id?: string | null;
}

export interface ChattyApiClientOptions {
  /** Chatty bot UUID. */
  botId: string;
  /** Chatty backend API origin (defaults to https://api.chatty.personaliai.com). */
  apiUrl?: string;
  /** Optional signed widget origin token (`X-Widget-Token`). */
  widgetToken?: string;
  /** Optional pre-established visitor capability token (`X-Chatty-Visitor`). */
  visitorToken?: string;
  /** Advisory host name forwarded in chat requests. */
  host?: string;
  /** Optional custom fetch implementation (useful for SSR, proxies, or unit tests). */
  fetch?: typeof globalThis.fetch;
}

export class ChattyApiError extends Error {
  readonly status: number;
  readonly detail?: string;

  constructor(message: string, status: number, detail?: string) {
    super(message);
    this.name = "ChattyApiError";
    this.status = status;
    this.detail = detail;
  }
}

export class ChattyRateLimitError extends ChattyApiError {
  constructor(detail?: string) {
    super(detail || "Chatty rate limit exceeded. Please wait a moment and try again.", 429, detail);
    this.name = "ChattyRateLimitError";
  }
}

export class ChattyDomainNotAllowedError extends ChattyApiError {
  constructor(detail?: string) {
    super(detail || "Chatty request rejected for this domain (403).", 403, detail);
    this.name = "ChattyDomainNotAllowedError";
  }
}

export class ChattyStreamError extends ChattyApiError {
  constructor(detail?: string) {
    super(detail || "Assistant streaming error", 500, detail);
    this.name = "ChattyStreamError";
  }
}

function detectTimezone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch {
    return "UTC";
  }
}

function stripTrailingSlashes(value: string): string {
  let end = value.length;
  while (end > 0 && value.charCodeAt(end - 1) === 47 /* '/' */) {
    end -= 1;
  }
  return end === value.length ? value : value.slice(0, end);
}

function buildUrl(baseUrl: string, path: string, params?: Record<string, string | undefined>): string {
  const normalizedBase = stripTrailingSlashes(baseUrl);
  const normalizedPath = path.startsWith("/") ? path : `/${path}`;
  const url = new URL(`${normalizedBase}${normalizedPath}`);
  if (params) {
    for (const [key, value] of Object.entries(params)) {
      if (value !== undefined) {
        url.searchParams.set(key, value);
      }
    }
  }
  return url.toString();
}

async function parseErrorDetail(response: Response): Promise<string | undefined> {
  try {
    const text = await response.text();
    if (!text) return undefined;
    try {
      const json = JSON.parse(text) as { detail?: unknown; message?: unknown };
      if (typeof json.detail === "string") return json.detail;
      if (typeof json.message === "string") return json.message;
    } catch {
      return text.slice(0, 300);
    }
  } catch {
    return undefined;
  }
  return undefined;
}

/**
 * Isomorphic TypeScript HTTP + SSE client for the Chatty Widget API (`/api/widget/*`).
 * Works in browser, React Server/Client Components, and Node.js runtimes.
 */
export class ChattyApiClient {
  readonly botId: string;
  readonly apiUrl: string;
  private readonly host?: string;
  private readonly fetchImpl: typeof globalThis.fetch;
  private widgetToken?: string;
  private visitorToken?: string;
  private currentSessionId?: string;

  constructor(options: ChattyApiClientOptions) {
    if (!options.botId) {
      throw new Error("ChattyApiClient requires a non-empty botId");
    }
    this.botId = options.botId;
    this.apiUrl = stripTrailingSlashes((options.apiUrl || DEFAULT_API_URL).trim());
    this.host = options.host;
    this.widgetToken = options.widgetToken;
    this.visitorToken = options.visitorToken;
    this.fetchImpl = options.fetch ?? globalThis.fetch.bind(globalThis);
  }

  /** Returns the current visitor capability token, if established via `identify()`. */
  getVisitorToken(): string | undefined {
    return this.visitorToken;
  }

  /** Returns the current identity session ID, if established via `identify()`. */
  getSessionId(): string | undefined {
    return this.currentSessionId;
  }

  /** Updates the signed widget origin token sent via `X-Widget-Token`. */
  setWidgetToken(token: string | undefined): void {
    this.widgetToken = token;
  }

  /** Updates the visitor capability token sent via `X-Chatty-Visitor`. */
  setVisitorToken(token: string | undefined): void {
    this.visitorToken = token;
  }

  /** Updates the cached session ID associated with the active visitor identity. */
  setSessionId(sessionId: string | undefined): void {
    this.currentSessionId = sessionId;
  }

  private buildHeaders(extra?: Record<string, string | undefined>): Record<string, string> {
    const headers: Record<string, string> = {};
    if (this.widgetToken) {
      headers["X-Widget-Token"] = this.widgetToken;
    }
    if (this.visitorToken) {
      headers["X-Chatty-Visitor"] = this.visitorToken;
    }
    if (extra) {
      for (const [key, value] of Object.entries(extra)) {
        if (value !== undefined) headers[key] = value;
      }
    }
    return headers;
  }

  private async throwForStatus(response: Response, operation: string): Promise<never> {
    const detail = await parseErrorDetail(response);
    if (response.status === 429) {
      throw new ChattyRateLimitError(detail);
    }
    if (response.status === 403) {
      throw new ChattyDomainNotAllowedError(detail);
    }
    throw new ChattyApiError(
      detail || `${operation} failed (${response.status})`,
      response.status,
      detail
    );
  }

  /** Fetches the bot's public widget theme, branding, and starters. */
  async getTheme(signal?: AbortSignal): Promise<ChattyTheme> {
    const url = buildUrl(this.apiUrl, "/api/widget/theme", {
      bot_id: this.botId,
      t: String(Date.now()),
    });
    const res = await this.fetchImpl(url, {
      method: "GET",
      headers: this.buildHeaders(),
      signal,
    });
    if (!res.ok) await this.throwForStatus(res, "getTheme");
    return (await res.json()) as ChattyTheme;
  }

  /**
   * Establishes an anonymous or server-verified visitor identity via `POST /api/widget/identity`.
   * Automatically attaches the resulting `X-Chatty-Visitor` header on subsequent API calls.
   */
  async identify(
    identityToken?: string,
    options?: { newConversation?: boolean; signal?: AbortSignal }
  ): Promise<ChattyVisitorIdentity> {
    const res = await this.fetchImpl(buildUrl(this.apiUrl, "/api/widget/identity"), {
      method: "POST",
      headers: this.buildHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({
        bot_id: this.botId,
        ...(identityToken ? { identity_token: identityToken } : {}),
        ...(options?.newConversation ? { new_conversation: true } : {}),
      }),
      cache: "no-store",
      signal: options?.signal,
    });
    if (!res.ok) await this.throwForStatus(res, "identify");
    const identity = (await res.json()) as ChattyVisitorIdentity;
    if (!identity.visitor_token || !identity.session_id) {
      throw new ChattyApiError("Invalid visitor identity response", 502);
    }
    this.visitorToken = identity.visitor_token;
    this.currentSessionId = identity.session_id;
    return identity;
  }

  /**
   * Ensures an anonymous or host-signed credentialed visitor session (`ci-*` + `X-Chatty-Visitor`)
   * via `POST /api/widget/identity`. Alias of `identify()` matching the Chatty mobile SDKs.
   */
  async ensureIdentity(
    identityToken?: string,
    options?: { newConversation?: boolean; signal?: AbortSignal }
  ): Promise<ChattyVisitorIdentity> {
    return this.identify(identityToken, options);
  }

  /**
   * Revokes the current visitor capability token via `POST /api/widget/identity/logout`
   * and clears local identity state.
   */
  async logout(signal?: AbortSignal): Promise<void> {
    const tokenToRevoke = this.visitorToken;
    this.visitorToken = undefined;
    this.currentSessionId = undefined;
    if (!tokenToRevoke) return;

    const res = await this.fetchImpl(buildUrl(this.apiUrl, "/api/widget/identity/logout"), {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        ...(this.widgetToken ? { "X-Widget-Token": this.widgetToken } : {}),
        "X-Chatty-Visitor": tokenToRevoke,
      },
      body: JSON.stringify({ bot_id: this.botId }),
      cache: "no-store",
      signal,
    });
    if (!res.ok && res.status !== 401) {
      await this.throwForStatus(res, "logout");
    }
  }

  /** Sends a non-streaming chat turn via `POST /api/widget/chat`. */
  async sendMessage(params: {
    sessionId: string;
    text: string;
    visitorName?: string;
    visitorEmail?: string;
    visitorTimezone?: string;
    signal?: AbortSignal;
  }): Promise<ChattyChatResponse> {
    const res = await this.fetchImpl(buildUrl(this.apiUrl, "/api/widget/chat"), {
      method: "POST",
      headers: this.buildHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({
        bot_id: this.botId,
        session_id: params.sessionId,
        text: params.text,
        visitor_name: params.visitorName,
        visitor_email: params.visitorEmail,
        visitor_timezone: params.visitorTimezone || detectTimezone(),
        host: this.host,
      }),
      signal: params.signal,
    });
    if (!res.ok) await this.throwForStatus(res, "sendMessage");
    return (await res.json()) as ChattyChatResponse;
  }

  /**
   * Streams an assistant reply via Server-Sent Events (`POST /api/widget/chat/stream`).
   * Parses Chatty's canonical SSE envelope (`{"type":"token"|"delta","text":...}`,
   * `{"type":"done","reply":...,"sources":...}`, `{"type":"paused"}`,
   * `{"type":"error","detail":...}`) as well as legacy `{"token":...}` payloads
   * across arbitrary TCP chunk boundaries without truncating trailing control frames.
   */
  async sendMessageStream(
    params: {
      sessionId: string;
      text: string;
      visitorName?: string;
      visitorEmail?: string;
      visitorTimezone?: string;
    },
    callbacks: ChattyStreamCallbacks = {}
  ): Promise<ChattyStreamResult> {
    const res = await this.fetchImpl(buildUrl(this.apiUrl, "/api/widget/chat/stream"), {
      method: "POST",
      headers: this.buildHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({
        bot_id: this.botId,
        session_id: params.sessionId,
        text: params.text,
        visitor_name: params.visitorName,
        visitor_email: params.visitorEmail,
        visitor_timezone: params.visitorTimezone || detectTimezone(),
        host: this.host,
      }),
      signal: callbacks.signal,
    });
    if (!res.ok) await this.throwForStatus(res, "sendMessageStream");
    if (!res.body) {
      throw new ChattyApiError("Streaming response body is unavailable", 502);
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let accumulated = "";
    let finalReply: string | undefined;
    let emittedAny = false;
    let sawDone = false;
    let aiPaused = false;
    let sources: ChattyCitation[] = [];

    const processDataLine = (rawJson: string): void => {
      if (!rawJson || rawJson === "[DONE]") return;
      let payload: {
        type?: string;
        text?: string;
        token?: string;
        reply?: string;
        done?: boolean;
        detail?: string;
        error?: string;
        sources?: ChattyCitation[];
      };
      try {
        payload = JSON.parse(rawJson);
      } catch {
        return;
      }

      if (payload.type === "error") {
        throw new ChattyStreamError(payload.detail || payload.error || "Assistant streaming error");
      }

      if (payload.type === "paused") {
        aiPaused = true;
        callbacks.onPaused?.();
        return;
      }

      if (payload.type === "token" || payload.type === "delta") {
        if (sawDone) return;
        const delta =
          typeof payload.text === "string"
            ? payload.text
            : typeof payload.token === "string"
              ? payload.token
              : "";
        if (delta.length > 0) {
          emittedAny = true;
          accumulated += delta;
          callbacks.onToken?.(delta, accumulated);
        }
        return;
      }

      if (payload.type === "done" || payload.done === true) {
        sawDone = true;
        if (typeof payload.reply === "string" && payload.reply.length > 0) {
          finalReply = payload.reply;
          if (!emittedAny) {
            emittedAny = true;
            accumulated = payload.reply;
            callbacks.onToken?.(payload.reply, accumulated);
          } else if (payload.reply !== accumulated) {
            accumulated = payload.reply;
          }
        }
        if (Array.isArray(payload.sources)) {
          sources = payload.sources;
        }
        return;
      }

      if (!sawDone && typeof payload.token === "string" && payload.token.length > 0) {
        emittedAny = true;
        accumulated += payload.token;
        callbacks.onToken?.(payload.token, accumulated);
      }
    };

    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });

        let newlineIdx: number;
        while ((newlineIdx = buffer.indexOf("\n")) >= 0) {
          const line = buffer.slice(0, newlineIdx).replace(/\r$/, "");
          buffer = buffer.slice(newlineIdx + 1);
          if (!line.startsWith("data:")) continue;
          processDataLine(line.slice(5).trim());
        }
      }

      buffer += decoder.decode();
      // Process any remaining trailing lines (e.g. a trailing {"type":"paused"} without a final newline)
      if (buffer.length > 0) {
        for (const rawLine of buffer.split(/\r?\n/)) {
          const line = rawLine.trim();
          if (!line.startsWith("data:")) continue;
          processDataLine(line.slice(5).trim());
        }
      }
    } finally {
      reader.releaseLock();
    }

    const result: ChattyStreamResult = {
      reply: finalReply ?? accumulated,
      sources,
      aiPaused,
    };
    callbacks.onDone?.(result);
    return result;
  }

  /** Polls for new human-agent messages since `after` (ISO-8601 timestamp). */
  async poll(sessionId: string, after: string, signal?: AbortSignal): Promise<ChattyPollResponse> {
    const url = buildUrl(this.apiUrl, "/api/widget/poll", {
      bot_id: this.botId,
      session_id: sessionId,
      after,
    });
    const res = await this.fetchImpl(url, {
      method: "GET",
      headers: this.buildHeaders(),
      signal,
    });
    if (!res.ok) await this.throwForStatus(res, "poll");
    return (await res.json()) as ChattyPollResponse;
  }

  /**
   * Mints a short-lived LiveKit participant token via `POST /api/widget/voice/token`.
   * Provider credentials never leave Chatty's backend.
   */
  async createVoiceToken(params: {
    sessionId: string;
    participantName?: string;
    visitorTimezone?: string;
    voiceLanguage?: string;
    roomNonce?: string;
    signal?: AbortSignal;
  }): Promise<ChattyVoiceToken> {
    const res = await this.fetchImpl(buildUrl(this.apiUrl, "/api/widget/voice/token"), {
      method: "POST",
      headers: this.buildHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({
        bot_id: this.botId,
        session_id: params.sessionId,
        participant_name: params.participantName || "Visitor",
        visitor_timezone: params.visitorTimezone || detectTimezone(),
        ...(params.voiceLanguage ? { voice_language: params.voiceLanguage } : {}),
        ...(params.roomNonce ? { room_nonce: params.roomNonce } : {}),
      }),
      cache: "no-store",
      signal: params.signal,
    });
    if (!res.ok) await this.throwForStatus(res, "createVoiceToken");
    return (await res.json()) as ChattyVoiceToken;
  }

  /**
   * Registers a web/native push notification subscription via `POST /api/widget/notifications/register`.
   */
  async registerPushToken(
    params: ChattyPushRegistrationRequest & { signal?: AbortSignal }
  ): Promise<ChattyPushRegistrationResponse> {
    const res = await this.fetchImpl(buildUrl(this.apiUrl, "/api/widget/notifications/register"), {
      method: "POST",
      headers: this.buildHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({
        bot_id: this.botId,
        session_id: params.sessionId ?? this.currentSessionId,
        external_id: params.externalId ?? params.sessionId ?? this.currentSessionId,
        subscription_id: params.subscriptionId,
        platform: params.platform ?? "web",
        channel: params.channel ?? "push",
        metadata: params.metadata ?? {},
      }),
      cache: "no-store",
      signal: params.signal,
    });
    if (!res.ok) await this.throwForStatus(res, "registerPushToken");
    return (await res.json()) as ChattyPushRegistrationResponse;
  }

  /** Submits a 1-5 CSAT rating for the current session. */
  async submitCsat(params: {
    sessionId: string;
    rating: number;
    comment?: string;
    signal?: AbortSignal;
  }): Promise<void> {
    const res = await this.fetchImpl(buildUrl(this.apiUrl, "/api/widget/csat"), {
      method: "POST",
      headers: this.buildHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({
        bot_id: this.botId,
        session_id: params.sessionId,
        rating: params.rating,
        comment: params.comment?.trim() || null,
      }),
      signal: params.signal,
    });
    if (!res.ok) await this.throwForStatus(res, "submitCsat");
  }
}
