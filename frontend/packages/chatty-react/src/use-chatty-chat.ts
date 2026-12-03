"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ChattyApiClient,
  ChattyApiError,
  ChattyDomainNotAllowedError,
  ChattyRateLimitError,
  ChattyStreamError,
  type ChattyApiClientOptions,
  type ChattyCitation,
  type ChattyPushRegistrationRequest,
  type ChattyPushRegistrationResponse,
  type ChattyTheme,
  type ChattyVisitorIdentity,
  type ChattyVoiceToken,
} from "./chat-client";

export type ChattyMessageRole = "user" | "assistant" | "agent";

export interface ChattyChatMessage {
  id: string;
  role: ChattyMessageRole;
  text: string;
  createdAt: string;
  sources?: ChattyCitation[];
  senderName?: string;
}

export interface UseChattyChatOptions extends ChattyApiClientOptions {
  /** Storage namespace for local session & message caching (defaults to "web"). */
  hostKey?: string;
  /** Human-agent polling interval in ms (set to 0 to disable polling). Defaults to 4000. */
  pollIntervalMs?: number;
  /** Optional visitor timezone override (auto-detected via Intl when omitted). */
  visitorTimezone?: string;
  /** Optional visitor name sent on chat turns. */
  visitorName?: string;
  /** Optional visitor email sent on chat turns. */
  visitorEmail?: string;
  /** Persist conversation history in localStorage (defaults to true). */
  persistHistory?: boolean;
}

export interface UseChattyChatResult {
  client: ChattyApiClient;
  theme: ChattyTheme | null;
  ready: boolean;
  sessionId: string | null;
  messages: ChattyChatMessage[];
  sending: boolean;
  aiPaused: boolean;
  identified: boolean;
  error: string | null;
  sendText: (text: string) => Promise<void>;
  identify: (identityToken: string) => Promise<ChattyVisitorIdentity>;
  logout: () => Promise<void>;
  clearChat: () => Promise<void>;
  createVoiceToken: (options?: {
    participantName?: string;
    voiceLanguage?: string;
  }) => Promise<ChattyVoiceToken>;
  registerPushToken: (
    options: ChattyPushRegistrationRequest
  ) => Promise<ChattyPushRegistrationResponse>;
}

let localSessionCounter = 0;

function generateLocalSessionId(): string {
  const cryptoApi = globalThis.crypto;
  if (cryptoApi && typeof cryptoApi.randomUUID === "function") {
    return cryptoApi.randomUUID();
  }
  if (cryptoApi && typeof cryptoApi.getRandomValues === "function") {
    const bytes = new Uint8Array(16);
    cryptoApi.getRandomValues(bytes);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }
  localSessionCounter += 1;
  return `web-${Date.now()}-${localSessionCounter}`;
}

function safeLocalStorageGet(key: string): string | null {
  if (typeof window === "undefined") return null;
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function safeLocalStorageSet(key: string, value: string): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Storage may be unavailable in private browsing or restricted iframes
  }
}

function safeLocalStorageRemove(key: string): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.removeItem(key);
  } catch {
    // ignore
  }
}

/**
 * Headless React hook driving a complete Chatty conversation lifecycle:
 * theme fetching, visitor identity/session management, SSE streaming with
 * automatic REST fallback, human-agent polling, voice token minting, and push
 * subscription registration.
 */
export function useChattyChat(options: UseChattyChatOptions): UseChattyChatResult {
  const {
    botId,
    apiUrl,
    widgetToken,
    visitorToken,
    host,
    fetch: customFetch,
    hostKey = "web",
    pollIntervalMs = 4000,
    visitorTimezone,
    visitorName,
    visitorEmail,
    persistHistory = true,
  } = options;

  const client = useMemo(
    () =>
      new ChattyApiClient({
        botId,
        apiUrl,
        widgetToken,
        visitorToken,
        host,
        fetch: customFetch,
      }),
    [botId, apiUrl, widgetToken, visitorToken, host, customFetch]
  );

  const [theme, setTheme] = useState<ChattyTheme | null>(null);
  const [ready, setReady] = useState(false);
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChattyChatMessage[]>([]);
  const [sending, setSending] = useState(false);
  const [aiPaused, setAiPaused] = useState(false);
  const [identified, setIdentified] = useState(Boolean(visitorToken));
  const [error, setError] = useState<string | null>(null);

  const lastPollAtRef = useRef<string>(new Date().toISOString());
  const activeStreamAbortRef = useRef<AbortController | null>(null);

  const sessionStorageKey = `chatty_sdk_sid_${botId}_${hostKey}`;
  const visitorTokenStorageKey = `chatty_sdk_vtok_${botId}_${hostKey}`;
  const messagesStorageKey = `chatty_sdk_msgs_${botId}_${hostKey}`;

  const persistMessages = useCallback(
    (next: ChattyChatMessage[]) => {
      if (!persistHistory) return;
      safeLocalStorageSet(messagesStorageKey, JSON.stringify(next.slice(-100)));
    },
    [messagesStorageKey, persistHistory]
  );

  const bootstrapAnonymousSession = useCallback(
    async (opts?: { newConversation?: boolean; signal?: AbortSignal }): Promise<string> => {
      try {
        const identity = await client.ensureIdentity(undefined, opts);
        safeLocalStorageSet(sessionStorageKey, identity.session_id);
        safeLocalStorageSet(visitorTokenStorageKey, identity.visitor_token);
        return identity.session_id;
      } catch {
        const fallbackSid = generateLocalSessionId();
        safeLocalStorageSet(sessionStorageKey, fallbackSid);
        return fallbackSid;
      }
    },
    [client, sessionStorageKey, visitorTokenStorageKey]
  );

  // Initialize theme, credentialed session ID / visitor token, and cached history
  useEffect(() => {
    let cancelled = false;
    const initController = new AbortController();

    setReady(false);
    setError(null);

    let hasCachedMessages = false;
    if (persistHistory) {
      const cached = safeLocalStorageGet(messagesStorageKey);
      if (cached) {
        try {
          const parsed = JSON.parse(cached) as ChattyChatMessage[];
          if (Array.isArray(parsed) && parsed.length > 0) {
            setMessages(parsed);
            hasCachedMessages = true;
          }
        } catch {
          // ignore malformed cache
        }
      }
    }

    (async () => {
      try {
        const savedVisitorToken = safeLocalStorageGet(visitorTokenStorageKey);
        if (savedVisitorToken && !client.getVisitorToken()) {
          client.setVisitorToken(savedVisitorToken);
        }

        let resolvedSessionId = safeLocalStorageGet(sessionStorageKey);
        // Never reuse an uncredentialed or orphaned sessionId (e.g., `ci-*` after page reload
        // without a matching `X-Chatty-Visitor` token, which would fail with HTTP 401).
        if (!resolvedSessionId || !client.getVisitorToken()) {
          resolvedSessionId = await bootstrapAnonymousSession({ signal: initController.signal });
        } else {
          client.setSessionId(resolvedSessionId);
        }

        const loadedTheme = await client.getTheme(initController.signal);
        if (cancelled) return;

        setSessionId(resolvedSessionId);
        setTheme(loadedTheme);
        if (!hasCachedMessages && loadedTheme.welcome_message) {
          const welcome: ChattyChatMessage = {
            id: "welcome",
            role: "assistant",
            text: loadedTheme.welcome_message,
            createdAt: new Date().toISOString(),
          };
          setMessages([welcome]);
          persistMessages([welcome]);
        }
        setReady(true);
      } catch (err) {
        if (!cancelled && !(err instanceof DOMException && err.name === "AbortError")) {
          setError(err instanceof Error ? err.message : String(err));
        }
      }
    })();

    return () => {
      cancelled = true;
      initController.abort();
      activeStreamAbortRef.current?.abort();
    };
  }, [
    client,
    messagesStorageKey,
    sessionStorageKey,
    visitorTokenStorageKey,
    persistHistory,
    persistMessages,
    bootstrapAnonymousSession,
  ]);

  // Poll for human-agent takeover messages
  useEffect(() => {
    if (!sessionId || !ready || pollIntervalMs <= 0) return;
    let cancelled = false;
    const timer = setInterval(async () => {
      try {
        const res = await client.poll(sessionId, lastPollAtRef.current);
        if (cancelled) return;
        if (res.messages.length > 0) {
          lastPollAtRef.current = res.messages[res.messages.length - 1].created_at;
          setMessages((prev) => {
            const appended: ChattyChatMessage[] = [
              ...prev,
              ...res.messages.map((m, idx) => ({
                id: `agent-${Date.now()}-${idx}`,
                role: "agent" as const,
                text: m.content,
                createdAt: m.created_at,
                senderName: m.sender_name,
              })),
            ];
            persistMessages(appended);
            return appended;
          });
        }
        setAiPaused(Boolean(res.ai_paused));
      } catch {
        // Silent — transient polling glitches should not disrupt the conversation
      }
    }, pollIntervalMs);

    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [client, sessionId, ready, pollIntervalMs, persistMessages]);

  const sendText = useCallback(
    async (rawText: string) => {
      const text = rawText.trim();
      if (!sessionId || !text) return;

      activeStreamAbortRef.current?.abort();
      const streamController = new AbortController();
      activeStreamAbortRef.current = streamController;

      const userMsg: ChattyChatMessage = {
        id: `user-${Date.now()}`,
        role: "user",
        text,
        createdAt: new Date().toISOString(),
      };
      const replyId = `assistant-${Date.now()}`;

      setMessages((prev) => {
        const next: ChattyChatMessage[] = [
          ...prev,
          userMsg,
          { id: replyId, role: "assistant", text: "", createdAt: new Date().toISOString() },
        ];
        persistMessages(next);
        return next;
      });

      setSending(true);
      setError(null);

      try {
        const result = await client.sendMessageStream(
          {
            sessionId,
            text,
            visitorName,
            visitorEmail,
            visitorTimezone,
          },
          {
            signal: streamController.signal,
            onToken: (_token, accumulated) => {
              setMessages((prev) => {
                const idx = prev.findIndex((m) => m.id === replyId);
                if (idx === -1) return prev;
                const next = [...prev];
                next[idx] = { ...next[idx], text: accumulated };
                return next;
              });
            },
            onPaused: () => {
              setAiPaused(true);
            },
          }
        );

        if (result.aiPaused) {
          setAiPaused(true);
        }

        setMessages((prev) => {
          const idx = prev.findIndex((m) => m.id === replyId);
          if (idx === -1) return prev;
          const next = [...prev];
          if (!result.reply) {
            next.splice(idx, 1);
          } else {
            next[idx] = {
              ...next[idx],
              text: result.reply,
              sources: result.sources.length ? result.sources : undefined,
            };
          }
          persistMessages(next);
          return next;
        });
      } catch (streamErr) {
        if (streamController.signal.aborted) return;

        // Do NOT resend via non-streaming POST /api/widget/chat if the server
        // already accepted the user turn and emitted a mid-stream {"type":"error"},
        // or explicitly rejected with 401/403/429 (prevents duplicate user turns).
        const isTerminalStreamError =
          streamErr instanceof ChattyStreamError ||
          streamErr instanceof ChattyRateLimitError ||
          streamErr instanceof ChattyDomainNotAllowedError ||
          (streamErr instanceof ChattyApiError &&
            (streamErr.status === 401 || streamErr.status === 403 || streamErr.status === 429));

        if (isTerminalStreamError) {
          setMessages((prev) => {
            const cleaned = prev.filter((m) => m.id !== replyId);
            persistMessages(cleaned);
            return cleaned;
          });
          setError(streamErr instanceof Error ? streamErr.message : String(streamErr));
          return;
        }

        // Fall back to non-streaming /api/widget/chat only for transport/unsupported stream errors
        try {
          setMessages((prev) => prev.filter((m) => m.id !== replyId));
          const res = await client.sendMessage({
            sessionId,
            text,
            visitorName,
            visitorEmail,
            visitorTimezone,
          });
          setAiPaused(Boolean(res.ai_paused));
          if (!res.ai_paused && res.reply) {
            setMessages((prev) => {
              const next: ChattyChatMessage[] = [
                ...prev,
                {
                  id: `assistant-${Date.now()}`,
                  role: "assistant",
                  text: res.reply,
                  createdAt: new Date().toISOString(),
                  sources: res.sources,
                },
              ];
              persistMessages(next);
              return next;
            });
          }
        } catch (fallbackErr) {
          const message =
            fallbackErr instanceof Error
              ? fallbackErr.message
              : streamErr instanceof Error
                ? streamErr.message
                : String(fallbackErr);
          setError(message);
        }
      } finally {
        if (activeStreamAbortRef.current === streamController) {
          activeStreamAbortRef.current = null;
        }
        setSending(false);
      }
    },
    [client, sessionId, visitorName, visitorEmail, visitorTimezone, persistMessages]
  );

  const identify = useCallback(
    async (identityToken: string): Promise<ChattyVisitorIdentity> => {
      activeStreamAbortRef.current?.abort();
      const identity = await client.identify(identityToken);
      setSessionId(identity.session_id);
      safeLocalStorageSet(sessionStorageKey, identity.session_id);
      safeLocalStorageSet(visitorTokenStorageKey, identity.visitor_token);
      lastPollAtRef.current = new Date().toISOString();
      setIdentified(true);
      setAiPaused(false);
      setError(null);
      return identity;
    },
    [client, sessionStorageKey, visitorTokenStorageKey]
  );

  const logout = useCallback(async () => {
    activeStreamAbortRef.current?.abort();
    try {
      await client.logout();
    } catch {
      // Always clear local credentials & rotate to a fresh anonymous session
    }
    safeLocalStorageRemove(sessionStorageKey);
    safeLocalStorageRemove(visitorTokenStorageKey);
    safeLocalStorageRemove(messagesStorageKey);

    const freshSid = await bootstrapAnonymousSession();
    setSessionId(freshSid);
    lastPollAtRef.current = new Date().toISOString();
    setIdentified(false);
    setAiPaused(false);
    setError(null);
    if (theme?.welcome_message) {
      const welcome: ChattyChatMessage = {
        id: "welcome",
        role: "assistant",
        text: theme.welcome_message,
        createdAt: new Date().toISOString(),
      };
      setMessages([welcome]);
      persistMessages([welcome]);
    } else {
      setMessages([]);
      persistMessages([]);
    }
  }, [
    client,
    sessionStorageKey,
    visitorTokenStorageKey,
    messagesStorageKey,
    bootstrapAnonymousSession,
    theme,
    persistMessages,
  ]);

  const clearChat = useCallback(async () => {
    activeStreamAbortRef.current?.abort();
    const freshSid = await bootstrapAnonymousSession({
      newConversation: Boolean(client.getVisitorToken()),
    });
    setSessionId(freshSid);
    lastPollAtRef.current = new Date().toISOString();
    setAiPaused(false);
    setError(null);
    if (theme?.welcome_message) {
      const welcome: ChattyChatMessage = {
        id: "welcome",
        role: "assistant",
        text: theme.welcome_message,
        createdAt: new Date().toISOString(),
      };
      setMessages([welcome]);
      persistMessages([welcome]);
    } else {
      setMessages([]);
      persistMessages([]);
    }
  }, [client, bootstrapAnonymousSession, theme, persistMessages]);

  const createVoiceToken = useCallback(
    async (opts?: { participantName?: string; voiceLanguage?: string }) => {
      const sid = sessionId || generateLocalSessionId();
      return client.createVoiceToken({
        sessionId: sid,
        participantName: opts?.participantName ?? visitorName,
        visitorTimezone,
        voiceLanguage: opts?.voiceLanguage,
      });
    },
    [client, sessionId, visitorName, visitorTimezone]
  );

  const registerPushToken = useCallback(
    async (opts: ChattyPushRegistrationRequest) => {
      return client.registerPushToken({
        ...opts,
        sessionId: opts.sessionId ?? sessionId ?? undefined,
      });
    },
    [client, sessionId]
  );

  return {
    client,
    theme,
    ready,
    sessionId,
    messages,
    sending,
    aiPaused,
    identified,
    error,
    sendText,
    identify,
    logout,
    clearChat,
    createVoiceToken,
    registerPushToken,
  };
}
