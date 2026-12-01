"use client";

import React, { useEffect, useRef, useState } from "react";
import { getSafeHref } from "./safe-url";
import {
  useChattyChat,
  type ChattyChatMessage,
  type UseChattyChatOptions,
} from "./use-chatty-chat";

export interface ChattyChatProps extends UseChattyChatOptions {
  /** Optional custom header title (falls back to the bot's configured name). */
  title?: string;
  /** Optional placeholder text for the message composer input. */
  placeholder?: string;
  /** Optional className applied to the outer container. */
  className?: string;
  /** Optional inline styles applied to the outer container. */
  style?: React.CSSProperties;
  /** Accent color override (falls back to the bot's primary_color). */
  primaryColor?: string;
  /** Show the reset/clear conversation button in the header (defaults to true). */
  showClearButton?: boolean;
  /** Optional custom message renderer for full UI customization. */
  renderMessage?: (message: ChattyChatMessage) => React.ReactNode;
}

/**
 * Self-contained inline React chat component powered by `useChattyChat`.
 * Mounts directly inside any layout container without Shadow DOM or iframe chrome.
 */
export function ChattyChat({
  title,
  placeholder = "Ask a question…",
  className,
  style,
  primaryColor,
  showClearButton = true,
  renderMessage,
  ...hookOptions
}: ChattyChatProps) {
  const {
    theme,
    ready,
    messages,
    sending,
    aiPaused,
    error,
    sendText,
    clearChat,
  } = useChattyChat(hookOptions);

  const [draft, setDraft] = useState("");
  const listRef = useRef<HTMLDivElement>(null);

  const accent = primaryColor || theme?.primary_color || "#f97316";
  const headerTitle = title || theme?.name || "AI Assistant";
  const starters = theme?.conversation_starters?.filter(Boolean) ?? [];
  const hasUserMessages = messages.some((m) => m.role === "user");

  useEffect(() => {
    const el = listRef.current;
    if (el) {
      el.scrollTop = el.scrollHeight;
    }
  }, [messages, sending]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const text = draft.trim();
    if (!text || sending || !ready) return;
    setDraft("");
    await sendText(text);
  };

  return (
    <section
      aria-label={headerTitle}
      className={className}
      style={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: "360px",
        borderRadius: "16px",
        border: "1px solid #e5e7eb",
        backgroundColor: "#ffffff",
        color: "#111827",
        overflow: "hidden",
        fontFamily: "system-ui, -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif",
        ...style,
      }}
    >
      {/* Header */}
      <header
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: "12px",
          padding: "12px 16px",
          backgroundColor: accent,
          color: "#ffffff",
          flexShrink: 0,
        }}
      >
        <div style={{ minWidth: 0 }}>
          <div style={{ fontSize: "14px", fontWeight: 700, lineHeight: 1.25 }}>
            {headerTitle}
          </div>
          <div style={{ fontSize: "11px", opacity: 0.9 }}>
            {!ready ? "Connecting…" : aiPaused ? "Live support connected" : "Online"}
          </div>
        </div>
        {showClearButton && (
          <button
            type="button"
            onClick={() => void clearChat()}
            style={{
              background: "rgba(255,255,255,0.18)",
              color: "#ffffff",
              border: "none",
              borderRadius: "8px",
              padding: "5px 10px",
              fontSize: "11px",
              fontWeight: 600,
              cursor: "pointer",
            }}
          >
            New chat
          </button>
        )}
      </header>

      {/* Message List */}
      <div
        ref={listRef}
        role="log"
        aria-live="polite"
        style={{
          flex: 1,
          overflowY: "auto",
          padding: "14px 16px",
          display: "flex",
          flexDirection: "column",
          gap: "10px",
          backgroundColor: "#fafafa",
        }}
      >
        {messages.map((msg) => {
          if (renderMessage) {
            return <React.Fragment key={msg.id}>{renderMessage(msg)}</React.Fragment>;
          }
          const isUser = msg.role === "user";
          return (
            <div
              key={msg.id}
              style={{
                display: "flex",
                flexDirection: "column",
                alignItems: isUser ? "flex-end" : "flex-start",
              }}
            >
              {!isUser && msg.role === "agent" && (
                <span style={{ fontSize: "10px", fontWeight: 600, color: "#6b7280", marginBottom: "2px" }}>
                  {msg.senderName || "Support Agent"}
                </span>
              )}
              <div
                style={{
                  maxWidth: "84%",
                  borderRadius: isUser ? "14px 14px 4px 14px" : "14px 14px 14px 4px",
                  padding: "9px 12px",
                  fontSize: "13px",
                  lineHeight: 1.5,
                  whiteSpace: "pre-wrap",
                  wordBreak: "break-word",
                  backgroundColor: isUser ? accent : "#ffffff",
                  color: isUser ? "#ffffff" : "#111827",
                  border: isUser ? "none" : "1px solid #e5e7eb",
                }}
              >
                {msg.text || (sending ? "…" : "")}
              </div>
              {msg.sources && msg.sources.length > 0 && (
                <div
                  style={{
                    display: "flex",
                    flexWrap: "wrap",
                    gap: "6px",
                    marginTop: "6px",
                    maxWidth: "84%",
                  }}
                >
                  {msg.sources.map((src, idx) => {
                    const href = getSafeHref(src.url);
                    return href ? (
                      <a
                        key={`${msg.id}-src-${idx}`}
                        href={href}
                        target="_blank"
                        rel="noopener noreferrer"
                        style={{
                          fontSize: "11px",
                          color: accent,
                          backgroundColor: "#ffffff",
                          border: "1px solid #e5e7eb",
                          borderRadius: "999px",
                          padding: "2px 8px",
                          textDecoration: "none",
                        }}
                      >
                        {src.name}
                      </a>
                    ) : (
                      <span
                        key={`${msg.id}-src-${idx}`}
                        style={{
                          fontSize: "11px",
                          color: "#4b5563",
                          backgroundColor: "#ffffff",
                          border: "1px solid #e5e7eb",
                          borderRadius: "999px",
                          padding: "2px 8px",
                        }}
                      >
                        {src.name}
                      </span>
                    );
                  })}
                </div>
              )}
            </div>
          );
        })}

        {/* Conversation Starters */}
        {ready && !hasUserMessages && starters.length > 0 && (
          <div style={{ display: "flex", flexWrap: "wrap", gap: "6px", marginTop: "4px" }}>
            {starters.map((starter) => (
              <button
                key={starter}
                type="button"
                disabled={sending}
                onClick={() => void sendText(starter)}
                style={{
                  borderRadius: "999px",
                  border: "1px solid #e5e7eb",
                  backgroundColor: "#ffffff",
                  color: "#374151",
                  padding: "6px 12px",
                  fontSize: "12px",
                  cursor: "pointer",
                }}
              >
                {starter}
              </button>
            ))}
          </div>
        )}
      </div>

      {/* Error Banner */}
      {error && (
        <div
          role="alert"
          style={{
            padding: "8px 14px",
            fontSize: "12px",
            color: "#b91c1c",
            backgroundColor: "#fef2f2",
            borderTop: "1px solid #fecaca",
          }}
        >
          {error}
        </div>
      )}

      {/* Composer */}
      <form
        onSubmit={(e) => void handleSubmit(e)}
        style={{
          display: "flex",
          alignItems: "center",
          gap: "8px",
          padding: "10px 12px",
          borderTop: "1px solid #e5e7eb",
          backgroundColor: "#ffffff",
          flexShrink: 0,
        }}
      >
        <input
          type="text"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          placeholder={placeholder}
          aria-label={placeholder}
          disabled={!ready || sending}
          style={{
            flex: 1,
            minWidth: 0,
            height: "36px",
            borderRadius: "10px",
            border: "1px solid #d1d5db",
            padding: "0 12px",
            fontSize: "13px",
            outline: "none",
          }}
        />
        <button
          type="submit"
          disabled={!ready || sending || !draft.trim()}
          style={{
            height: "36px",
            padding: "0 14px",
            borderRadius: "10px",
            border: "none",
            backgroundColor: accent,
            color: "#ffffff",
            fontSize: "13px",
            fontWeight: 600,
            cursor: !ready || sending || !draft.trim() ? "not-allowed" : "pointer",
            opacity: !ready || sending || !draft.trim() ? 0.55 : 1,
          }}
        >
          {sending ? "…" : "Send"}
        </button>
      </form>
    </section>
  );
}

export default ChattyChat;
